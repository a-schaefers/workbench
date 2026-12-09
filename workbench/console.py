"""The operator's log: one file for the whole machine, written by every wb process, and the only
thing the web app's Console shows.

The owner's request (2026-12-06): Settings gets a Console "like almost any serious dashboard app
for a backend server", and log levels across the whole codebase, two only: **normal** logs
everything that should be logged, **verbose** everything that can be logged, and neither logs
anything that should not be logged. Until then wb had no log of its own: a refusal went to the
caller's stderr and nowhere else, the server's output to a journal wb cannot read back, and a
detached child's outcome to /dev/null.

    console.say("server", "started", port=8090, kept_by="systemd")    # normal: always written
    console.detail("git", console.argv(cmd), exit=0, ms=12)           # only at level verbose

The file is ``<store.machine_dir()>/logs/wb.log`` (one older file beside it, ``wb.log.1``, and
the level in ``logs/level.json``), a line per event::

    2026-12-06T14:03:21.512-08:00 N server[4242] started port=8090 kept_by=systemd

What every caller relies on, each a real incident of this codebase (the 2026-12-06 design):

- Nothing here prints. Both of a wb command's streams are parsed (the mod JSON-parses them
  joined, Settings takes the last line as what wb said, a run takes the last stderr line as the
  reason), so a logger that wrote to either would break its readers.
- Nothing here raises from say or detail, and nothing is kept between calls: a line is one
  open, one write, one close. A full disk, an agent's lane (which may not write the state
  directory), a test's WB_HOME removed under a late writer: each is a line lost, never a command
  failed, a thread, a handle or a lock left behind.
- The scrubber runs on every line at write time, the same at both levels (scrub): verbose adds
  events, never payloads. What has no shape (a prompt, a message, a file's text) is never passed:
  callers pass names, ids, paths, kinds, counts, sizes, exit codes, durations and hosts, and use
  argv, err, foreign, where and size for the rest.

Standard library only, and of the package it imports store alone: store itself and the modules
below cli import it inside the function that logs. lane.py, gitguard.py, schema.py, story.py,
ask_mcp.py's agent side, completion.live and bin/wb never import it: their callers log the outcome.
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path

from . import store

DIR = "logs"            # under store.machine_dir(): in cli.EVENT_SKIP, outside every agent's lane
LOG = "wb.log"
OLD = "wb.log.1"        # the one older file
LEVEL = "level.json"    # {"level": "verbose", "by": …, "ts": …}; missing or unreadable is normal
ROTATE_LOCK = "rotate.lock"
LEVELS = ("normal", "verbose")
MAX_BYTES = 2 * 1024 * 1024  # a write that finds the file past this renames it to wb.log.1 first
LINE_MAX = 2000         # characters: one line, never more
LEVEL_SECS = 2.0        # how old the cached level may be: a server follows a change by then
TAIL_MAX = 5000         # the most lines one tail() answers
REDACTED = "[redacted]"  # the one replacement word, whatever was there

# ---- the scrubber's shapes ----------------------------------------------------------------------
# Copied here, since this module imports nothing of the package (keyhole pulls in privacy, chat the
# whole server): each beside its source, and tests/test_console.py's drift guard compares them, so
# a shape added there fails a test until it is added here (2026-12-06: five redactors had five
# lists and three replacement words).
KEYLIKE = (r"(?<![A-Za-z0-9])(?:sk-ant|sk-or|sk|xai|gsk|dsk)-(?:[A-Za-z0-9_\-*.…]|\\u2026){4,}",
           r"(?i:bearer)\s+\S+")  # keyhole.KEYLIKE[0:2]: provider keys, a bearer credential
MIRROR_SECRETS = (                # chat.MIRROR_SECRETS
    r"(?i:bearer)\s+\S+",
    r"\b(?:gh[oprsu]_\w+|github_pat_\w+)",
    r"(?<![A-Za-z0-9])wb[au]-[A-Za-z0-9_\-]{20,}",
    r"\bAKIA[0-9A-Z]{16}\b", r"\bAIza[0-9A-Za-z_\-]{35}", r"\bxox[abprs]-[A-Za-z0-9\-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)")
TOKEN = r"\b(?:gh[oprsu]_\w+|github_pat_\w+)"  # patches.TOKEN: GitHub's tokens
USERINFO = r"\w+://[^/@\s:]*:[^/@\s]+@"        # runner.USERINFO: a URL with a password
# The names that say a variable holds a credential: privacy.SECRET_ENV's credential words, without
# its vendor prefixes and agent sockets. Those keep a whole family out of an agent's environment,
# which is right there and wrong here: by value, GITHUB_ACTIONS=true would take the word "true"
# out of every line CI writes, CLAUDE_CONFIG_DIR every path under it and CLAUDE_CODE_SESSION_ID
# the session ids the log is read for. Every real credential under those prefixes (GH_TOKEN,
# ANTHROPIC_API_KEY, AWS_SECRET_ACCESS_KEY) carries one of these words too.
SECRET_ENV = (r"TOKEN|SECRET|PASSW|CREDENTIAL|API_?KEY|ACCESS_KEY|PRIVATE_KEY|"
              r"_(PASS|PASSPHRASE|PWD|DSN|JWT|PAT|KEY)$|^(PASS|PASSPHRASE|KEY)$|"
              r"(^|_)PASS_|WEBHOOK|^BW_SESSION$|^OP_SESSION_")
ENV_KEEP = frozenset({"HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE",  # privacy.ENV_KEEP
                      "HF_ENDPOINT", "HF_HUB_DISABLE_TELEMETRY", "TRANSFORMERS_OFFLINE",
                      "TOKENIZERS_PARALLELISM", "AWS_REGION", "AWS_DEFAULT_REGION",
                      "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_REGION"})
# foreign()'s extra rule, keyhole.KEYLIKE[2]: any run long enough to be a key. Never on wb's own
# fields: every commit hash, session id and task path would go (chat.mirror_text's note).
LONG_RUN = r"[A-Za-z0-9_\-]{32,}"

# What makes a name a credential's, wherever in it it stands: SECRET_ENV's words, as an assignment,
# a JSON body or a dict writes them (the reviewers, 2026-12-06: `SECRET_KEY=…`, `passphrase=…` and
# `{"refresh_token": "…"}` were written whole). The match starts at the word, so nothing is
# scanned before it (a name's prefix stays where it is) and a long run costs one look a character.
# `token` not before s or iz: tokens=1,204 is a count and TOKENIZERS_PARALLELISM a switch. A bare
# `key`, `k`, `pass`, `pwd` or `auth` is a field of wb's own lines (a Settings row's key): those
# go only in text wb did not make (_HARD_SHAPES) and in a query string.
_NAMED = (r"(?:(?:token(?!s|iz)|secret|passw|passphrase|credential|api[-_]?key|access[-_]?key|private[-_]?key|"
          r"signature)[A-Za-z0-9_\-]{0,32}|(?<=[_\-])(?:key|pass|pwd|dsn|jwt|pat))")
_BARE = r"(?<![A-Za-z0-9_\-])(?:auth|pass|pwd|key|tokens|cookie|sig)"
# A pair's value: quoted (an escaped quote inside it too), a JSON string inside a JSON string,
# else up to the next space or quote, never only to a comma (`token=abc,DEF` lost its first half
# alone). What was elided or replaced already stays as it is.
_VALUE = (r"(?!<[\d,]+ chars?>|\[redacted\])"
          r"(?:\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'|\\\"(?:[^\"\\]|\\[^\"])*\\\"|\\[\"'][^\s\"'\\]+|[^\s\"']+)")

# Each shape, and whether a group's text is kept before the replacement (a label: the scheme of a
# URL, the name of a pair). Mine before the copies they widen: of two alternatives matching at
# one place the first wins. `(?<!\w)` before each `\w+://`: without it the scheme was tried from
# every character of a word run and gave the whole run back each time, 6 s for one
# 40,000-character word and 3.8 s for a tail of 200 long lines (the reviewers, 2026-12-06).
_SHAPES: tuple[tuple[str, bool], ...] = (
    # any userinfo, a password or not: a token is a user name to GitHub and Azure (patches._shown_url)
    (r"(?P<L>(?<!\w)\w+://)[^/@\s]+(?=@)", True),
    # an agent's, a delegate's and the installed app's tokens, from 8 characters as the hosts' fences
    (r"(?<![A-Za-z0-9])wb[aui]-[A-Za-z0-9_\-]{8,}", False),
    # the page's session cookie and its proof header; any Authorization header, whatever its scheme
    (r"(?P<L>wb_session\w{0,40}=)[^;\s\"']+", True),
    (r"(?P<L>(?i:x-wb-session)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]+", True),
    (r"(?P<L>(?i:authorization)[\"']?\s*[:=]\s*[\"']?)(?:[A-Za-z]+\s+)?[^\s\"',;]+", True),
    (r"(?i:bearer)\s+[^\s\"']+", False),  # the copies' bearer, but for the quote that closes a field
    # a Cookie or Set-Cookie header: each pair of it
    (r"(?P<L>(?i:cookie)[\"']?\s*:\s*[\"']?)[^\s\"',;]+(?:;\s*[^\s\"',;=]+=[^\s\"',;]*)*", True),
    # Basic's credential has a digit or base64's punctuation: "a basic settings page" stays
    (r"(?i:basic)\s+(?=[A-Za-z0-9+/=]*[0-9+/=])[A-Za-z0-9+/=]{8,}", False),
    (r"(?P<L>(?i:vapid)\s+t=)[^\s,;\"']+", True),  # Web Push's JWT
    (r"\bglpat-[A-Za-z0-9_\-]{8,}", False),         # GitLab's
    (r"(?P<L>(?i:(?:x-)?(?:goog-)?api-?key)[\"']?\s*:\s*[\"']?)[^\s\"',;]+", True),  # a provider's key header
    # any other header that carries one: X-Auth-Token, PRIVATE-TOKEN, X-Hub-Signature
    (r"(?P<L>(?i:-(?:token|key|secret|auth|signature))[\"']?\s*:\s*[\"']?)[^\s\"',;]+", True),
    # a secret pair in a query string or a fragment: the app's ?k= and ?install=, the link's
    # #token=, an OAuth ?code=
    (r"(?P<L>[?&#](?i:[A-Za-z0-9_.\-]{0,32}(?:token|secret|passw|credential|key|sig|auth|install)"
     r"[A-Za-z0-9_.\-]{0,32}|k|code)=)[^&\s\"'#]+", True),
    # and assigned anywhere (`name=value`, or `"name": value` as JSON and a dict's repr write it):
    # the name kept, the value replaced
    (rf"(?P<L>(?i:{_NAMED})(?:[\"']?\s*=\s*|\\?[\"']\s*:\s*)){_VALUE}", True),
    # the copies, each once (chat's list repeats the keyhole's bearer and patches' tokens)
    *((p, False) for p in dict.fromkeys((*KEYLIKE, *MIRROR_SECRETS, TOKEN, r"(?<!\w)" + USERINFO))),
)
# foreign()'s alone, for text wb did not make (an HTTP error's body, a child's stderr): a pair
# written `name: value` too (`password: hunter2`, a header), and the bare names that are fields
# of wb's own lines; then the any-long-run rule.
_HARD_SHAPES: tuple[tuple[str, bool], ...] = (
    (rf"(?P<L>(?i:{_NAMED}|{_BARE})\\?[\"']?\s*[:=]\s*){_VALUE}", True),
    (LONG_RUN, False),
)


def _compiled(shapes) -> tuple[re.Pattern, dict[str, str | None]]:
    """One pattern for every shape (one pass, so a replacement is never matched again), and each
    alternative's label group."""
    parts, labels = [], {}
    for i, (pat, label) in enumerate(shapes):
        parts.append(f"(?P<g{i}>{pat.replace('(?P<L>', f'(?P<l{i}>')})")
        labels[f"g{i}"] = f"l{i}" if label else None
    return re.compile("|".join(parts)), labels


# Compiled at the first line written, not at import: every wb call imports this module (a
# completion's TAB aside) and most write no line, and the two patterns cost 4 ms between them.
_PATTERNS: dict[bool, tuple] = {}  # hard or not -> _compiled's
_SECRET_NAME = re.compile(SECRET_ENV, re.I)
_CONTROL = re.compile("[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_ELIDED = re.compile(r"<[\d,]+ chars?>")
_KEY = re.compile(r"[^A-Za-z0-9_]+")  # what a field's name may not hold: a space or an = would read as another field
_LINE = re.compile(r"(\S+) ([NV]) ([a-z0-9_-]+)\[(\d+)\] ?(.*)")

# What the process knows, each keyed by what it was read from and bounded (_bounded; the names by
# the environment itself: _by_value): the tests swap WB_HOME within one process, thousands of times.
_DIRS: dict[tuple, str] = {}         # (WB_HOME, HOME) -> the log's directory
_LEVELS: dict[tuple, tuple] = {}     # (WB_HOME, HOME) -> (fresh until, level.json's stamp, verbose)
_TOKENS: dict[str, tuple] = {}       # the chat token's path -> (its stamp, its value)
_NAMES: dict[str, bool] = {}         # an environment variable's name -> whether it names a credential
_SECRETS: set[str] = set()           # secret(): what this process holds
_VALUES: list = [None, None]         # the values last scrubbed by, and their pattern
# The clocks as they were at import: a test that patches time.time or time.monotonic for the code
# it tests (a list of answers, one per call) must not find the log taking one of them.
_clock = time.monotonic              # the level cache's (the tests move this one)
_now, _local = time.time, time.localtime


def _bounded(cache: dict) -> dict:
    if len(cache) > 256:
        cache.clear()
    return cache


def _key() -> tuple:
    return os.environ.get("WB_HOME"), os.environ.get("HOME")


# ---- where ---------------------------------------------------------------------------------------
def _where(write: bool = False) -> str | None:
    """The log's directory, or None while the state directory isn't there: the log never makes
    $WB_HOME for a command that would not (wb doctor once made the user's chat token just by
    looking). Resolved on each call, since the tests swap WB_HOME within one process.

    It is store.machine_dir()'s (a machine's own on a network home), found without what that
    costs: every wb command asks the level, a quiet poll too, and on macOS store.network_fs is a
    `mount` child and store.machine an `ioreg` one, a fork and exec added to each `wb ack` and
    `wb status` of the hosts' minute (the reviewers, 2026-12-06). So: a home with `machines/` in
    it has been taken as shared, and store answers (as it does for every command there already);
    one whose `logs/` is there is this machine's alone, decided before; and only the first line
    written into a home with neither (``write``) asks the mount table, once."""
    key = _key()
    d = _DIRS.get(key)
    if d is None:
        h = store.home()
        if not os.path.isdir(h):  # before machine_dir, which makes its own on a network home
            return None
        here = os.path.isdir(h / DIR)
        if os.path.isdir(h / "machines") or write and not here:
            d, here = str(store.machine_dir() / DIR), True
        else:
            d = str(h / DIR)
        if here:  # decided; a look at a home with no log yet decides nothing
            _bounded(_DIRS)[key] = d
    return d


def path() -> Path:
    """The log file, there or not."""
    try:
        d = _where()
    except OSError:  # a network home whose own directory can't be made
        d = None
    return Path(d or store.home() / DIR) / LOG


# ---- the level -----------------------------------------------------------------------------------
def _stamp(p: str) -> tuple | None:
    try:
        st = os.stat(p)
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size, st.st_ino


def verbose() -> bool:
    """Whether the level is verbose: what detail() asks, and what a caller asks before it builds
    costly fields. A hot path pays a dictionary lookup: level.json is looked at again at most
    every LEVEL_SECS, so a long-lived process (the server, a runner) follows `wb logs level`
    without a restart. No environment variable: one switch, one place."""
    try:
        key = _key()
        hit = _LEVELS.get(key)
        now = _clock()
        if hit is not None and now < hit[0]:
            return hit[2]
        d = _where()
        stamp = _stamp(os.path.join(d, LEVEL)) if d else None
        if hit is not None and stamp == hit[1]:
            on = hit[2]
        else:
            got = store.read_json(Path(d, LEVEL), {}) if stamp else {}
            on = isinstance(got, dict) and got.get("level") == "verbose"
        _bounded(_LEVELS)[key] = (now + LEVEL_SECS, stamp, on)
        return on
    except Exception:  # a level that can't be read is normal
        return False


def level() -> str:
    """`normal` or `verbose`."""
    return LEVELS[verbose()]


def set_level(new: str, by: str | None = None) -> None:
    """Set the level for every wb process of this machine, and say so in the log (who set it):
    one normal line. Unlike say, this is a command's own write: it makes the directory and raises
    what goes wrong (ValueError for a word that is no level)."""
    if new not in LEVELS:
        raise ValueError(f"{new}: the log level is {' or '.join(LEVELS)}")
    was = level()
    where = _where(write=True)
    d = Path(where) if where else store.machine_dir() / DIR  # no state directory yet: this makes it
    os.makedirs(d, 0o700, exist_ok=True)
    tmp = d / f".{LEVEL}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump({"level": new, "by": by, "ts": store.now()}, fh)
            fh.write("\n")
        os.replace(tmp, d / LEVEL)  # a reader never sees half a file
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _LEVELS.pop(_key(), None)  # this process at once; the others within LEVEL_SECS
    say("console", f"level {new}", was=was, by=by)


# ---- the scrubber --------------------------------------------------------------------------------
def secret(value) -> None:
    """A live secret this process holds (a provider's key, the keyhole's token, an OpenCode
    server's password): scrubbed by value from now on, whatever its shape. A str, or bytes (the
    keyhole holds its key as bytes: decoded as UTF-8); of 4 characters or more once stripped, and
    anything else is ignored (None, a number, an empty key). Only what was known to the process is
    caught this way: a key with no shape that nothing registered is not."""
    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8", "replace")
    if isinstance(value, str) and len(value.strip()) >= 4:
        _SECRETS.add(value)


def _token_path() -> str:
    """chat.token_path(), which this module can't import (the drift guard compares them)."""
    return os.environ.get("WB_CHAT_TOKEN") or str(Path.home() / ".config" / "workbench" / "chat-token")


def _chat_token() -> str:
    """The user's chat token, the web app's whole auth: it has no prefix and no shape (43 url-safe
    characters), so it is known only by reading its file, as chat.mirror_text does, and read
    again when the file's stamp changes (a new token while the server runs)."""
    p = _token_path()
    stamp = _stamp(p)
    hit = _TOKENS.get(p)
    if hit is None or hit[0] != stamp:
        got = ""
        if stamp is not None:
            try:
                with open(p, encoding="utf-8", errors="replace") as fh:
                    got = fh.read(4096).strip()
            except OSError:  # an agent's lane hides it
                got = ""
        hit = _bounded(_TOKENS)[p] = (stamp, got if len(got) >= 16 else "")
    return hit[1]


def _plain(v: str) -> bool:
    """A value too plain to be a credential, which by value would take an ordinary word out of
    every line: GCM_CREDENTIAL_STORE=cache (every ~/.cache), a *_TOKEN_TTL=3600, an on or a true."""
    return len(v) < 8 and (v.isalpha() or v.isdigit())


def _forms(v: str) -> set[str]:
    """A secret as it may stand in a line: as it is, without the padding or the newline it was
    pasted with (the usual CI mistake: MY_API_KEY='…\\n'), and with its control characters and
    runs of space as a line has them. Each of 4 characters or more."""
    # stripped each: a form that kept its padding took the space after it out of the line too
    return {f for f in (v.strip(), _CONTROL.sub(" ", v).strip(), " ".join(v.split())) if len(f) >= 4}


def _by_value() -> re.Pattern | None:
    """The pattern of every secret known by value: the chat token, each environment value whose
    name says credential (SECRET_ENV, 4 characters or more, as services._redact; not ENV_KEEP, not
    a plain word) and what secret() was given, each in its forms (_forms). The longest first, so
    one inside another goes whole."""
    vals = set(_SECRETS)
    if tok := _chat_token():
        vals.add(tok)
    env = os.environ
    # the names are the environment's, so it bounds them; cleared at 256, a shell of nix, conda
    # or direnv (300 to 700 variables) matched every name again on every line, 0.4 to 0.9 ms
    # each (the reviewers, 2026-12-06)
    if len(_NAMES) > 4 * len(env) + 1024:
        _NAMES.clear()
    for name, v in env.items():
        if len(v) < 4:
            continue
        named = _NAMES.get(name)
        if named is None:
            # nor one of wb's own path variables: WB_CHAT_TOKEN names a file, and its value, a
            # path, went out of every line that named the push key beside it (2026-12-07)
            named = _NAMES[name] = (name not in ENV_KEEP and name not in store.PATH_VARS
                                    and bool(_SECRET_NAME.search(name)))
        if named and len(core := v.strip()) >= 4 and not _plain(core):
            vals.add(v)
    if vals != _VALUES[0]:
        forms = {f for v in vals for f in _forms(v)}
        _VALUES[:] = [vals, re.compile("|".join(re.escape(v) for v in sorted(forms, key=len, reverse=True)))
                      if forms else None]
    return _VALUES[1]


def _values() -> re.Pattern | None:
    try:
        return _by_value()
    except Exception:  # an environment or a token file that can't be read: the shapes still run
        return None


def _shapes(text: str, hard: bool = False) -> str:
    got = _PATTERNS.get(hard)
    if got is None:
        got = _PATTERNS[hard] = _compiled((*_SHAPES, *_HARD_SHAPES) if hard else _SHAPES)
    pat, labels = got

    def swap(m: re.Match) -> str:
        label = labels.get(m.lastgroup or "")
        return (m.group(label) if label else "") + REDACTED
    return pat.sub(swap, text)


def scrub(text, hard: bool = False) -> str:
    """``text`` with every secret replaced by [redacted]: first by value (_by_value), then by shape
    (provider keys, bearer and basic credentials, GitHub's, GitLab's and wb's own tokens, the
    session cookie, an Authorization, Cookie or key header, a URL's userinfo, Web Push's JWT, a
    private key, and secret pairs in a query, an assignment or a JSON body, the name kept: _NAMED).
    It runs on every line as it is written, the same at both levels, in time that grows with the
    text's length and no faster. ``hard`` is foreign's, never for wb's own fields: a pair
    written `name: value`, the bare names (key, pass, pwd, auth, tokens, cookie, sig) and any run
    of 32 characters."""
    text = text if isinstance(text, str) else str(text)
    if (known := _values()) is not None:
        text = known.sub(REDACTED, text)
    return _shapes(text, hard)


def foreign(text, n: int = 200) -> str:
    """Text wb did not make (an HTTP error's body, a child's stderr line, an exception's message
    from urllib or http.client), fit for a line: its first line, printable, scrubbed hard (a
    `name: value` pair and the any-32-character-run rule too, as keyhole.redact: such text quotes
    keys with no shape), cut to ``n`` characters. Never for wb's own fields: commit hashes, session ids and paths must
    stay readable. None is no text: ``""``."""
    try:
        if text is None:
            return ""
        if isinstance(text, bytes):
            text = text.decode("utf-8", "replace")
        text = str(text)[:64 * 1024]
        line = next((ln for ln in text.splitlines() if ln.strip()), "").strip()
        # scrubbed before the cut: a secret cut in two has no shape
        line = scrub(line[:max(n, 0) * 8 + 4096], hard=True)
        return "".join(c if c.isprintable() else " " for c in line)[:max(n, 0)]
    except Exception:
        return ""


def where(p) -> str:
    """A path with ~ for the home: shorter, and the same line on every account. None is no path:
    ``""``."""
    if p is None:
        return ""
    s, home = os.fsdecode(p) if isinstance(p, bytes) else str(p), os.path.expanduser("~")
    if home not in ("", "/", "~") and (s == home or s.startswith(home.rstrip(os.sep) + os.sep)):
        return "~" + s[len(home.rstrip(os.sep)):]
    return s


def size(text) -> str:
    """`1,204 chars, 31 lines`: what a line says of private text (a prompt, a message, a spec, a
    note, a diff) instead of the text."""
    text = "" if text is None else text if isinstance(text, (str, bytes)) else str(text)
    nl = b"\n" if isinstance(text, bytes) else "\n"
    chars, lines = len(text), (text.count(nl) + (not text.endswith(nl))) if text else 0
    return f"{chars:,} char{'' if chars == 1 else 's'}, {lines:,} line{'' if lines == 1 else 's'}"


def _chars(n: int) -> str:
    return f"<{n:,} char{'' if n == 1 else 's'}>"


def elide(text) -> str:
    """`<N chars>`: what stands in a line for a value that is text (argv's own word for one, and
    cli's for a wb command's text arguments). argv leaves one as it is."""
    return _chars(len(text if isinstance(text, (str, bytes)) else str(text)))


# An exception whose message IS what it was given, with no shape a scrubber knows: http.client's
# (InvalidURL: `nonnumeric port: 'pw@host'`, the `password@host` of a URL with userinfo and no
# port, no scheme before it; or the path and query whole; BadStatusLine: what a server answered),
# ipaddress's (the host as written), and a plain ValueError of the URL code: urllib's `unknown url
# type: '<the URL>'`, urlsplit's `netloc '…' contains invalid characters` and `Port could not be
# cast to integer value as '…'`, http.client's `Invalid header value b'Bearer …'`. Said by its
# type alone. The models lane's line for each request (`models POST … err="InvalidURL: nonnumeric
# port: 'pw@host'"`) wrote an image server's password once it ran beside the media lane's canary
# (the 2026-12-07 merge); two lanes had each built this rule for themselves (media._net_why,
# patches.err_said) and a third had not.
_QUOTING = frozenset({"HTTPException", "AddressValueError", "NetmaskValueError"})
_QUOTES_URL = re.compile(r"url|netloc|\bport\b|header|\bhost|scheme|ipv[46]|\baddress|control char", re.I)
_URL_CODE = tuple(os.sep + d + os.sep + f for d, f in (("urllib", "parse.py"), ("urllib", "request.py"),
                                                        ("http", "client.py"))) + (os.sep + "ipaddress.py",)


def _quotes_its_input(e) -> bool:
    """Whether ``e``'s message is the URL, header or address it was given (_QUOTING): one of the
    named kinds; a plain ValueError (never a subclass: a JSON or a codec error says where, not
    what) raised in the standard library's URL code or whose words say so; a URLError whose
    reason is such words (`unknown url type: <the user name of a URL with no scheme>`)."""
    kinds = {c.__name__ for c in type(e).__mro__}
    if kinds & _QUOTING:
        return True
    if type(e) is ValueError:
        tb, last = getattr(e, "__traceback__", None), None
        while tb is not None:
            tb, last = tb.tb_next, tb
        if last is not None and last.tb_frame.f_code.co_filename.endswith(_URL_CODE):
            return True
        return bool(_QUOTES_URL.search(str(e)))
    return "URLError" in kinds and isinstance(getattr(e, "reason", None), str) and bool(_QUOTES_URL.search(e.reason))


def err(e) -> str:
    """An exception fit for a line: its type, an OSError's errno and file, and its message's first
    line scrubbed as foreign text. A timed-out or failed child says only how it ended and what
    program it was: `str()` of TimeoutExpired or CalledProcessError is the whole argv, which for an
    opencode or claude child is the round's prompt or the user's message. One whose message is
    the URL, header or address it was given (_quotes_its_input) is its type alone. Never ``repr(e)``."""
    try:
        kind = type(e).__name__
        if kind in ("TimeoutExpired", "CalledProcessError") and hasattr(e, "cmd"):
            cmd = e.cmd
            first = cmd.split()[:1] if isinstance(cmd, str) else [str(w) for w in list(cmd or ())[:1]]
            prog = foreign(os.path.basename(first[0]), 60) if first else "?"
            if kind == "TimeoutExpired":
                return f"timed out after {getattr(e, 'timeout', 0):g} s ({prog})"
            return f"exit {getattr(e, 'returncode', '?')} ({prog})"
        if isinstance(e, OSError) and e.errno is not None:
            said = f"{kind}: [Errno {e.errno}] {foreign(e.strerror or '')}"
            return said + (f": {where(e.filename)}" if isinstance(e.filename, (str, os.PathLike)) else "")
        if _quotes_its_input(e):
            return kind
        said = foreign(str(e))
        return f"{kind}: {said}" if said else kind
    except Exception:
        return "error"


# ---- a child's command line ----------------------------------------------------------------------
# Flags whose VALUE is text or a credential, in wb's own commands and in the children it runs
# (git, gh, opencode, claude, curl-like engines): shown as `<N chars>`. A new flag that takes
# text joins this list in the commit that adds it; one whose name says so needs no listing (_texty).
VALUE_FLAGS = frozenset("""--text --message -m --said --title --why --reason --notes --brief --state
    --question --questions --reply --answer-of --args --used-for --about --what --did --learned
    --expect --spec-gap --test --setup --start --stop --command --how --label --body -b -f -F -H
    --header -u --user --key --api-key --token --password -d --data --append-system-prompt
    --system-prompt""".split())
# K=V: the K kept, the V elided (git's -c credential.helper=…, sh -c's script whole)
PAIR_FLAGS = frozenset({"--param", "-c", "--config-env"})
# The same when a NAME=value follows, a switch when none does (sudo -E, systemd-run's --setenv)
ENV_FLAGS = frozenset({"-E", "-e", "--setenv", "--env"})
URL_FLAGS = frozenset({"--url"})           # scheme://host[:port], never its path, query or userinfo
# Flags whose value is a path, kept whatever it looks like (a `-` is stdin)
PATH_FLAGS = frozenset("""--spec --file --body-file --context-file --lyrics --image --ref --out
    --schema --files --palette""".split())
# What a one-letter flag (and --user) means is its program's: -m is git's message, python's
# module and opencode's model; --user is curl's credential and systemctl's switch. One flat list
# wrote `systemctl --user <7 chars> wb-chat.service` for a restart and `-m <16 chars>` for every
# runner's module (the reviewers, 2026-12-06). So: a program named here has its own of these
# and no other of AMBIGUOUS; one that is not has all of AMBIGUOUS, the careful side.
AMBIGUOUS = frozenset({"-m", "-b", "-f", "-F", "-H", "-u", "-d", "--user"})
PROGRAM_FLAGS: dict[str, frozenset] = {
    "git": frozenset({"-m", "-F"}),
    "gh": frozenset({"-t", "-b", "-f", "-F", "-H"}),
    "curl": frozenset({"-H", "-u", "-d", "-F", "-b", "--user"}),
    "wget": frozenset({"--user"}),
    "wb": frozenset({"-m"}),      # --message's short form
    "claude": frozenset({"-p"}),  # its prompt, when one follows
    "agy": frozenset({"-p"}),     # its prompt, when one follows
    **dict.fromkeys(("systemctl", "journalctl", "loginctl", "systemd-run", "systemd-inhibit", "launchctl",
                     "python", "opencode", "tmux", "sh", "bash", "zsh", "node", "bun", "ffmpeg", "ffprobe",
                     "nvidia-smi", "ollama", "llama-server", "tar", "rm", "cp", "mv", "ln", "mkdir",
                     "caffeinate", "kill"), frozenset()),
}
# A flag nobody listed whose name says its value is text or a credential (--hf-token,
# --client-secret, -passin, --data-raw, --raw-field, --prompt): a part of the name that is one of
# _TEXTY, or holds one of _TEXTY_IN. Whatever the case, one dash or two, `_` as `-`.
_TEXTY = frozenset("key pass passin passout pw prompt header headers data field message msg text body cookie".split())
_TEXTY_IN = ("token", "secret", "passw", "passphrase", "credential", "apikey", "auth")
_FLAG = re.compile(r"--[a-z][a-z0-9-]*")
_ASSIGN = re.compile(r"([A-Za-z_][A-Za-z0-9_.\-]*)=(.*)", re.S)
_ENV_NAME = re.compile(r"[A-Z_][A-Z0-9_]+")  # NAME=value with such a name is an environment's, wherever it stands
_URL = re.compile(r"([A-Za-z][A-Za-z0-9+.\-]*://)(?:[^/@\s]*@)?([^/?#\s]+)")
_QUERY = re.compile(r"(\w+://[^\s?#]*)[?#]\S*")
_WRAPPERS = frozenset({"env", "sudo", "nohup", "setsid", "exec", "nice", "time"})  # before the program, an environment's words too
WORD_MAX = 200  # a longer word, or one with a space in it, is text: a script after `sh -c`, a prompt


def _texty(flag: str) -> bool:
    parts = re.split(r"[-_]+", flag.lstrip("-").lower())
    return any(part in _TEXTY or any(word in part for word in _TEXTY_IN) for part in parts)


def _program(words: list[str]) -> str:
    """The program a command line runs, as PROGRAM_FLAGS names it: the first word that is no
    wrapper, no NAME=value and no flag, its directory and version left off (python3.14 is python);
    `python … bin/wb` is wb."""
    for i, w in enumerate(words):
        if w in _WRAPPERS or w.startswith("-") or _ASSIGN.fullmatch(w):
            continue
        name = re.sub(r"[\d.]+$", "", os.path.basename(w)) or os.path.basename(w)
        if name == "python":
            for nxt in words[i + 1:i + 6]:
                if os.path.basename(nxt) == "wb":
                    return "wb"
        return name
    return ""


def argv(words) -> str:
    """A command line safe to log: a child's (git, gh, opencode, claude, systemctl, an engine) or a
    wb command's own, as a list of words or as one shell string (split as a shell would, so a
    quoted value is one word; one that can't be split keeps its first word alone).

    Everything from a bare ``--`` on is cut (`-- <N chars>`: the prompt of `opencode run … --
    <prompt>`, the user's message of `claude -p … -- <text>`). The value of a flag that takes text
    or a credential is elided, as `--flag value`, `--flag=value`, `-fvalue` and after a bundle of
    one-letter flags (`-am value`): the flags of VALUE_FLAGS (its one-letter ones and --user
    only where the program means text by them: PROGRAM_FLAGS) and any flag whose name says so
    (_texty). A pair's value too (PAIR_FLAGS, `-cK=V`); a URL keeps its scheme and host; a
    path-valued flag keeps its path (PATH_FLAGS). Any other word with a space in it or past
    WORD_MAX is text and elided, and a URL anywhere loses its query. It never logs an
    environment: a NAME=value word loses its value before the program, after a flag that sets one
    (ENV_FLAGS), and anywhere when NAME is an environment's (capitals) or a credential's
    (SECRET_ENV). Then the scrubber.

    What it cannot know: a ONE-WORD value of a flag nobody listed and whose name says nothing,
    or a one-word positional, is shown. Text goes after ``--`` or in a listed flag."""
    try:
        if isinstance(words, bytes):
            words = words.decode("utf-8", "replace")
        if isinstance(words, str):
            import shlex
            try:
                words = shlex.split(words)
            except ValueError:  # a quote never closed: nothing after the program can be told apart
                first, _, rest = words.strip().partition(" ")
                return scrub(f"{_word(first)} {_chars(len(rest))}" if rest else _word(first))
        words = [w if isinstance(w, str) else os.fsdecode(w) if isinstance(w, bytes) else str(w) for w in words]
        prog = _program(words)
        valued = VALUE_FLAGS - AMBIGUOUS | PROGRAM_FLAGS[prog] if prog in PROGRAM_FLAGS else VALUE_FLAGS

        def kind(flag: str) -> str | None:
            return ("path" if flag in PATH_FLAGS else "url" if flag in URL_FLAGS else "pair" if flag in PAIR_FLAGS
                    else "env" if flag in ENV_FLAGS else "text" if flag in valued
                    else "text" if flag not in AMBIGUOUS and len(flag) > 2 and _texty(flag) else None)

        out: list[str] = []
        i, head = 0, True  # head: still before the program, among `env NAME=value` words
        while i < len(words):
            w = words[i]
            i += 1
            if w == "--":
                rest = " ".join(words[i:])
                out.append(f"-- {_chars(len(rest))}" if rest else "--")
                break
            if not w.startswith("-") or len(w) < 2:
                m = _ASSIGN.fullmatch(w)
                if m and (head or _ENV_NAME.fullmatch(m.group(1)) or _SECRET_NAME.search(m.group(1))):
                    out.append(f"{m.group(1)}={_chars(len(m.group(2)))}")
                    continue
                head = head and w in _WRAPPERS
                out.append(_word(w))
                continue
            flag, eq, glued = w.partition("=")
            if not eq:
                glued = None
            what = kind(flag)
            short = glued is None  # a one-letter flag, or a bundle of them: a next word in `-` is a flag
            if what is None and w[1] != "-" and len(w) > 2:
                if w[:2] in PAIR_FLAGS and (m := _ASSIGN.fullmatch(w[2:])):  # -cK=V
                    out.append(f"{w[:2]}{m.group(1)}={_chars(len(m.group(2)))}")
                    continue
                if glued is None and w[:2] in valued:  # -mTEXT, -H"X: y": the value glued on
                    out.append(w[:2] + _chars(len(w) - 2))
                    continue
                if glued is None and w[1:].isalpha():  # -am TEXT, -sH "X: y", -lc SCRIPT: the last letter's
                    what = kind("-" + w[-1])
            elif len(flag) > 2:
                short = False
            if what is None:
                if glued is None:
                    out.append(_word(w))
                elif (m := _ASSIGN.fullmatch(glued)) and flag.lower().endswith("env"):
                    out.append(f"{flag}={m.group(1)}={_chars(len(m.group(2)))}")
                else:  # --format=%H %s: the flag stays, whatever its value is
                    out.append(f"{flag}={_word(glued)}")
                continue
            if glued is None:
                # the next word is its value, unless that is plainly a flag itself: wb update
                # --stop --when-idle (--stop is a switch there, a command for wb model add); for
                # a one-letter flag any word in `-` is (git add -f -N)
                nxt = words[i] if i < len(words) else None
                if nxt is None or nxt == "--" or what != "path" and (
                        _FLAG.fullmatch(nxt) or short and nxt.startswith("-") and len(nxt) > 1) \
                        or what == "env" and not _ASSIGN.fullmatch(nxt):
                    out.append(flag)
                    continue
                value = nxt
                i += 1
            else:
                value = glued
            out.append(flag + ("=" if glued is not None else " ") + _value(what, value))
        return scrub(" ".join(out))
    except Exception:  # never a command line half shown
        return "<a command line>"


def _value(what: str, value: str) -> str:
    if _ELIDED.fullmatch(value):  # elided once already (cli's own record)
        return value
    if what == "path":
        return f'"{value}"' if any(c.isspace() for c in value) else value
    if what == "url":
        m = _URL.match(value)
        if not m:
            return _chars(len(value))
        # host[:port], the port kept only when it is one (digits; a bracketed IPv6 address whole):
        # `--url http://host:<a word>/v1` was shown with the word (the 2026-12-07 smoke test), and
        # what stands where a port goes in a mistyped URL is as likely the password
        host = m.group(2)
        if not host.endswith("]") and "]:" not in host:
            name, *rest = host.split(":")
            host = name + (f":{rest[0]}" if len(rest) == 1 and rest[0].isdigit() else "")
        elif "]:" in host and not host.rpartition("]:")[2].isdigit():
            host = host.rpartition("]:")[0] + "]"
        return m.group(1) + host
    if what in ("pair", "env") and (m := _ASSIGN.fullmatch(value)):
        return f"{m.group(1)}={_chars(len(m.group(2)))}"
    return _chars(len(value))


def _word(w: str) -> str:
    if len(w) > WORD_MAX or any(c.isspace() for c in w):
        return w if _ELIDED.fullmatch(w) else _chars(len(w))
    return _QUERY.sub(lambda m: m.group(1) + "?…", w)  # never a query string, nor the link's #token=


# ---- writing -------------------------------------------------------------------------------------
def _field(k, v, known: re.Pattern | None) -> str:
    """`k=v`: the key as a name ([A-Za-z0-9_]), the value as text (bytes decoded), cut, without
    the secrets known by value (``known``) while it is still as it was given, then on one line
    and inside "…" when it has a space or a quote: its quotes change there, after which a secret
    that held one is no longer a value the pattern knows (the reviewers, 2026-12-06)."""
    v = v if isinstance(v, str) else bytes(v).decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)
    v = v[:LINE_MAX * 4]
    v = _CONTROL.sub(" ", known.sub(REDACTED, v) if known is not None else v)
    if not v or '"' in v or any(c.isspace() for c in v):
        v = '"' + v.replace('"', "'") + '"'
    return f"{_KEY.sub('_', str(k)) or '_'}={v}"


def _line(mark: str, src, text, fields: dict) -> str:
    """`<ISO 8601 local time with ms and offset> <N|V> <src>[<pid>] <text> k=v …`: one line, the
    control characters and newlines spaces, scrubbed, cut at LINE_MAX."""
    now = _now()
    lt = _local(now)
    off = lt.tm_gmtoff or 0
    ts = (time.strftime("%Y-%m-%dT%H:%M:%S", lt) + f".{int(now * 1000) % 1000:03d}"
          + f"{'-' if off < 0 else '+'}{abs(off) // 3600:02d}:{abs(off) // 60 % 60:02d}")
    src = re.sub(r"[^a-z0-9_-]", "", str(src).lower())[:16] or "wb"
    text = text if isinstance(text, str) else str(text)
    # each field by value first, as it was given (_field): once its quotes are changed, a secret
    # that held one is another string (one that held a newline or a tab is known as a line has
    # it too: _forms). Cut before the scrub only to bound its work, and after it for the line
    # (a secret cut in two has no shape)
    known = _values() if fields else None
    body = " ".join([text, *(_field(k, v, known) for k, v in fields.items() if v is not None)])
    body = scrub(_CONTROL.sub(" ", body[:LINE_MAX * 4]))
    return f"{ts} {mark} {src}[{os.getpid()}] {body}"[:LINE_MAX]


def _rotate(d: str) -> None:
    """wb.log renamed to wb.log.1 (the one older file, replacing the last) under a non-blocking
    flock on rotate.lock: looked at again once held, since another process may have just done it,
    and skipped when another holds it. Never held across a write."""
    import fcntl
    lock = os.open(os.path.join(d, ROTATE_LOCK), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        p = os.path.join(d, LOG)
        if os.stat(p).st_size > MAX_BYTES:
            os.replace(p, os.path.join(d, OLD))
    finally:
        os.close(lock)  # and with it the lock


def _open(d: str) -> int:
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC
    p = os.path.join(d, LOG)
    try:
        return os.open(p, flags, 0o600)
    except FileNotFoundError:
        try:
            os.mkdir(d, 0o700)  # never its parents: only where the state directory is
        except FileExistsError:  # another process's first line, just now
            pass
        return os.open(p, flags, 0o600)


def _write(mark: str, src, text, fields: dict) -> None:
    """One line appended: one open (append, close-on-exec, 0600), one write, one close. No handle
    kept, no thread, no atexit, no lock held across the write, and nothing raised or printed: a
    full disk, a lane that may not write here, a temp WB_HOME removed under a late writer are
    each a line lost and nothing more."""
    try:
        d = _where(write=True)
        if d is None:
            return
        data = _line(mark, src, text, fields).encode("utf-8", "backslashreplace") + b"\n"
        fd = _open(d)
        try:
            if os.fstat(fd).st_size > MAX_BYTES:
                try:
                    _rotate(d)
                except OSError:  # another process is rotating, or just did: write where we are
                    pass
                else:
                    os.close(fd)
                    fd = -1
                    fd = _open(d)
            os.write(fd, data)
        finally:
            if fd >= 0:
                os.close(fd)
    except Exception:
        pass


def say(src, text, /, **fields) -> None:
    """A NORMAL line: always written. What an operator of a backend server expects: a process's
    life, a state change, a wb command that changed state, an error, a warning, a refusal.
    ``src`` is a short lowercase word for the part that speaks (server, wb, runner, keyhole, run,
    schedule, headless, models, gpu, update, media, git, store, console): lowercased, cut to
    [a-z0-9_-]{1,16}. Never raises, never prints.

    ``fields`` are written `k=v`: any name (src= and text= too: the two parameters are
    positional), its characters outside [A-Za-z0-9_] as `_`; the value through str() (bytes
    decoded), a value with a space inside "…", a None left out. A dict, a list or a Path is its
    repr or its full path, so pass what a line may say: where(path), size(text), argv(cmd),
    err(e), foreign(what a child or a server said), a name, an id, a count.

    The scrubber reads the line as text and cannot tell wb's words from a secret's, so:
    - a field (or a word of the text) whose name holds token, secret, passw, passphrase,
      credential, api_key, access_key, private_key or signature, or ends _key, _pass, _pwd, _dsn,
      _jwt or _pat, has its value replaced: `token=hermes` is written `token=[redacted]`. Name a
      token, a key or a row with name=, id=, key= or row= (key=, k= and tokens= are free);
    - `Authorization: x`, `Cookie: x`, `Bearer x` and `Basic <base64>` lose what follows them,
      in prose too ("bearer of bad news"): say `no authorization header`, never `authorization:
      missing`."""
    _write("N", src, text, fields)


def detail(src, text, /, **fields) -> None:
    """A VERBOSE line: written only at level verbose. Everything that can be logged: each request,
    each child at its choke point, each decision with its inputs as ids, names, counts and sizes.
    A line per decision or per I/O, never per byte, chunk or loop pass. Fields and their reserved
    names as say's. Never raises, never prints."""
    if verbose():
        _write("V", src, text, fields)


# ---- reading -------------------------------------------------------------------------------------
def _parsed(raw: bytes) -> dict:
    line = raw.decode("utf-8", "replace")
    m = _LINE.fullmatch(line)
    if not m:  # a cursor that landed inside a line, or a file something else wrote to
        return {"ts": "", "level": "normal", "src": "", "pid": 0, "text": scrub(line)}
    # scrubbed again as it is read: a token made, or a key registered, since the line was written
    return {"ts": m.group(1), "level": LEVELS[m.group(2) == "V"], "src": m.group(3),
            "pid": int(m.group(4)), "text": scrub(m.group(5))}


def _head(fd: int) -> str:
    """Which file this is, for a cursor: a rotation leaves another under the same name. Its first
    line's checksum (lines are written whole, so a file's first line never changes), "0" for an
    empty one."""
    import zlib
    first = os.pread(fd, 256, 0).split(b"\n", 1)[0]
    return f"{zlib.crc32(first):08x}" if first else "0"


def _last(fd: int, n: int) -> tuple[list[bytes], int]:
    """A file's last ``n`` whole lines, and the offset just past them."""
    end = os.fstat(fd).st_size
    buf, at = b"", end
    while at > 0 and buf.count(b"\n") <= n:
        step = min(64 * 1024, at)
        at -= step
        buf = os.pread(fd, step, at) + buf
    cut = buf.rfind(b"\n") + 1  # a last line still being written isn't one yet
    lines = buf[:cut].split(b"\n")[:-1]
    if at > 0:
        lines = lines[1:]  # the first piece began inside a line
    return lines[-n:], at + cut


def _onward(fd: int, at: int, n: int) -> tuple[list[bytes], int]:
    """Up to ``n`` whole lines from offset ``at``, and the offset just past them."""
    end, step = os.fstat(fd).st_size, 256 * 1024
    lines: list[bytes] = []
    while at < end and len(lines) < n:
        chunk = os.pread(fd, min(step, end - at), at)
        used = 0
        while len(lines) < n and (nl := chunk.find(b"\n", used)) >= 0:
            lines.append(chunk[used:nl])
            used = nl + 1
        if not used:
            if len(chunk) < step:
                break  # the last line, still being written: not one yet
            lines.append(chunk)  # a line longer than a chunk: nothing wb wrote, taken in pieces
            used = len(chunk)
        at += used
    return lines, at


def tail(after=None, n: int = 200) -> dict:
    """The log's lines for a reader: ``{"lines": [{"ts", "level", "src", "pid", "text"}], "next":
    cursor, "reset": bool}``, each line's level `normal` or `verbose`. No ``after``: the last
    ``n`` (the older file's too when the newer is short of them). With ``after``, a cursor a
    tail gave (or a plain byte offset): the lines after it, ``n`` at most (TAIL_MAX at most), so
    a follower asks again while it gets ``n``. A cursor of the file a rotation has just made the
    older one goes on there, then into the new file, with nothing lost and ``reset`` false: a
    follower once lost every line written between its last look and the rotation, in the burst
    that crossed the size (the reviewers, 2026-12-06). A cursor past its file, or of a file that
    is neither (two rotations behind, not a cursor of ours), answers from the oldest line of the
    current file, with ``reset`` true. Never raises: a log that isn't there has no lines."""
    try:
        n = max(1, min(int(n), TAIL_MAX))
    except (TypeError, ValueError, OverflowError):
        n = 200
    off, want = 0, None
    if after is not None:
        head, _, num = str(after).rpartition(".")
        try:
            off, want = int(num), head or None
        except ValueError:
            off, want = -1, None  # no cursor of ours: from the oldest
    p = path()
    try:
        fd = os.open(p, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return {"lines": [], "next": "0.0", "reset": after is not None and off != 0}
    try:
        head = _head(fd)
        reset = False
        if after is None:
            lines, end = _last(fd, n)
            if len(lines) < n:
                try:
                    old = os.open(p.with_name(OLD), os.O_RDONLY | os.O_CLOEXEC)
                except OSError:
                    pass
                else:
                    try:
                        lines = _last(old, n - len(lines))[0] + lines
                    finally:
                        os.close(old)
        elif want is not None and want != head and (want, off) != ("0", 0):
            # another file's cursor: the older one's, when a rotation came since the last look
            # (("0", 0), a cursor from before the first line was written, loses nothing)
            lines, reset = [], True
            try:
                old = os.open(p.with_name(OLD), os.O_RDONLY | os.O_CLOEXEC)
            except OSError:
                old = -1
            if old >= 0:
                try:
                    if _head(old) == want and 0 <= off <= os.fstat(old).st_size:
                        lines, at = _onward(old, off, n)
                        reset = False
                        if len(lines) >= n:  # more of it than one answer holds: still its cursor
                            return {"lines": [_parsed(raw) for raw in lines], "next": f"{want}.{at}", "reset": False}
                finally:
                    os.close(old)
            more, end = _onward(fd, 0, n - len(lines))
            lines += more
        else:
            reset = off < 0 or off > os.fstat(fd).st_size
            lines, end = _onward(fd, 0 if reset else off, n)
        return {"lines": [_parsed(raw) for raw in lines], "next": f"{head}.{end}", "reset": reset}
    except Exception:
        return {"lines": [], "next": "0.0", "reset": True}
    finally:
        os.close(fd)
