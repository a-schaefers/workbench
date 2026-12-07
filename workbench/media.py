"""What `wb image` and `wb audio` share: engines described in a JSON file, a command line filled
in without a shell, the GPU to themselves, and candidates published under names nothing has.

An engine file maps a name to an entry: {"command": "<argv template>"} or {"url": "…"}, plus
whatever the kind of media adds. The first entry is the default, unless a top-level string key
names another (`named_default`, #1047); non-object values are ignored.
"""
from __future__ import annotations

import contextlib
import http.client
import ipaddress
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

from . import console, models, store

# The operator's log's stopwatch (console.py, 2026-12-06), bound at import as console's own clocks
# are: a test that patches time.monotonic or time.time with a list of answers finds none of them
# taken by a log line.
_CLOCK = time.monotonic


def _ms(t0: float) -> int:
    return int((_CLOCK() - t0) * 1000)


def _prog(argv) -> str:
    """A child's program, by its name alone: what the log says of a command nobody described."""
    try:
        return os.path.basename(os.fsdecode(argv[0]))[:60] or "?"
    except Exception:  # not a list of words (a test's stand-in): never the log's to raise
        return "?"


def run_group(argv: list[str], timeout: float, *, src: str | None = "media", said: str | None = None,
              quiet: bool = False, **kw) -> subprocess.CompletedProcess:
    """subprocess.run, with ``argv`` in a session of its own whose whole group is killed when it
    is done, on a timeout, or when wb is ended (cli._ends_cleanly makes SIGTERM a SystemExit).
    subprocess.run killed only its direct child: an engine that is a wrapper script left its
    worker running, holding the GPU, after the lease was gone (#589, the audit of 1.90).
    TimeoutExpired past ``timeout``, as subprocess.run.

    Every engine, adapter, listener and driver child passes here, so here is its line in the
    operator's log (console.py, 2026-12-06), from ``src``: VERBOSE with its exit status and
    milliseconds; NORMAL when it timed out or could not start (what a non-zero exit means is its
    caller's to say), unless ``quiet``: the caller says that outcome in a line of its own (a
    batch's end, a refresh's), and this one stays VERBOSE. ``said`` is what the line says of the
    command: an engine's name and its unfilled template (engine_said), a command through
    console.argv. ``src`` None: no line from here at all, for a caller outside the media commands
    that says every outcome of its child at its own choke point (models' and the keyhole's
    OpenCode calls, a schedule's driver, the decision model's command): until the 2026-12-07
    merge each of those was a second line, and under `media` (`media child: opencode` for a
    catalog read; `media child timed out` beside the schedule's own line of the night's driver).
    Never ``argv`` itself, which for an engine is the filled one (the prompt, the
    text and the lyrics are in it): without ``said`` the line names the program alone."""
    t0, what = _CLOCK(), said or _prog(argv)
    silent = lambda *a, **k: None  # noqa: E731
    detail = silent if src is None else console.detail
    loud = silent if src is None else detail if quiet else console.say
    try:
        p = subprocess.Popen(argv, start_new_session=True, **kw)
    except OSError as e:
        loud(src, f"child could not start: {what}", why=console.err(e))
        raise
    try:
        out, err = p.communicate(timeout=timeout)
    except BaseException as e:
        _kill_group(p)
        _reap(p)
        # after the group is gone: nothing between a SIGTERM and the kill
        if isinstance(e, subprocess.TimeoutExpired):
            loud(src, f"child timed out, its group killed: {what}", limit_s=timeout, ms=_ms(t0))
        else:
            detail(src, f"child stopped, its group killed: {what}", by=type(e).__name__, ms=_ms(t0))
        raise
    _kill_group(p)  # what it left running behind it
    detail(src, f"child: {what}", exit=p.returncode, ms=_ms(t0))
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def engine_said(name, e: dict, what: str = "engine") -> str:
    """What the operator's log says of an engine's child in its argv's place (run_group's ``said``):
    its name and its command as the entry writes it, unfilled ({prompt} stays {prompt}), through
    console.argv (a key written into a template is a flag's value there, elided). Never raises."""
    try:
        return f"{what} {str(name)[:80]}: {console.argv(str(e.get('command') or ''))}"
    except Exception:
        return f"{what} {str(name)[:80]}"


def _reap(p: subprocess.Popen) -> None:
    """p.wait() once its group is killed, without Popen's lock. Its wait with a timeout polls,
    taking `_waitpid_lock` a line before its `try`: a SIGTERM that _ends_cleanly made a SystemExit
    right there left the lock held, and the p.wait() after it blocked on it for ever, wb hung
    past its kill (CI run 46082261068, wb audio; found 2026-12-05). waitpid needs no lock."""
    if p.returncode is not None:
        return
    try:
        _, status = os.waitpid(p.pid, 0)
    except ChildProcessError:  # Popen's own poll reaped it before the signal landed
        return
    p.returncode = os.waitstatus_to_exitcode(status)


def _kill_group(p: subprocess.Popen) -> None:
    try:
        store.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:  # a worker of it may live on, holding the GPU: said, as nothing else says it
        console.say("media", "a child's group could not be killed: a worker of it may still run",
                    pid=p.pid, why="PermissionError")


def load(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text())
    except ValueError as e:
        raise RuntimeError(f"{path} doesn't parse ({e}); fix it by hand") from None
    return {k: v for k, v in data.items() if isinstance(v, dict)} if isinstance(data, dict) else {}


def named_default(path: Path, key: str) -> str | None:
    """The engine file's top-level string ``key`` (images.json's "default", audio.json's
    "default_<kind>", #1047), or None; the caller ignores a name that isn't an engine of its kind.
    A string, so load() skips it and a wb older than it reads the file unchanged."""
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):  # load() says so when the engines are read
        return None
    v = data.get(key) if isinstance(data, dict) else None
    return v if isinstance(v, str) else None


def set_default(path: Path, key: str, name: str) -> None:
    """``key`` set to ``name`` in the engine file, under the config files' lock and written through
    a link (store.edit_config), every other key and entry kept in its order; a key already there
    keeps its place. Refused, nothing written, for an engine named ``key``: an entry, not a choice."""
    def read():
        try:
            data = json.loads(path.read_text())
        except ValueError as e:
            raise RuntimeError(f"{path} doesn't parse ({e}); fix it by hand") from None
        if not isinstance(data, dict):
            raise RuntimeError(f"{path} isn't a JSON object; fix it by hand")
        if isinstance(data.get(key), dict):
            raise RuntimeError(f"an engine is named {key} in {path}: rename it, then set the default")
        return data
    with store.edit_config(path, read, f"the default engine ({key})") as data:
        data[key] = name
    console.say("media", "default engine set", key=key, name=name, file=console.where(path))


STRINGS = ("command", "url", "ref_arg", "model", "unload", "label", "notes", "key", "api", "beside")


def problem(e: dict, kinds: tuple[str, ...] = ()) -> str:
    """What makes a hand-written entry unusable, or ''. Checked before anything runs: a quote left
    open in a command, "timeout": "10m" or "voices": "af_heart" used to end `wb scout` and the
    listings in a traceback, crash a generation after the lease was taken and the models unloaded,
    or be misread (the voice "a", a substring test; #596)."""
    for k in STRINGS:
        if k in e and not isinstance(e[k], str):
            return f"{k} must be a string"
    for k in ("url", "unload"):
        if e.get(k) and (why := _not_url(e[k])):
            return f"{k} isn't a URL ({why})"
    if e.get("command"):
        try:
            if not shlex.split(e["command"]):
                return "command is blank"
        except ValueError as err:
            return f"command doesn't split ({err})"
    for k in ("timeout", "seconds"):
        if k in e and (isinstance(e[k], bool) or not isinstance(e[k], (int, float)) or e[k] <= 0):
            return f"{k} must be a number of seconds"
    if "voices" in e and not (isinstance(e["voices"], list)
                              and all(isinstance(v, str) and v for v in e["voices"])):
        return "voices must be a list of names"
    if "gpu" in e and not isinstance(e["gpu"], bool):
        return "gpu must be true or false"
    if "online" in e and not isinstance(e["online"], bool):
        return "online must be true or false"
    if "devices" in e and (isinstance(e["devices"], bool) or not isinstance(e["devices"], (str, int))
                           or not str(e["devices"]).strip()):
        return 'devices must name cards as CUDA_VISIBLE_DEVICES does ("1", "0,1" or a UUID)'
    if "unload_body" in e and not isinstance(e["unload_body"], dict):
        return "unload_body must be a JSON object"
    if kinds and "kind" in e and e["kind"] not in kinds:
        return f"kind must be one of {', '.join(kinds)}"
    return ""


def _not_url(url: str) -> str:
    """Why ``url`` can't be posted to, or ''. A placeholder left in it (`:port`), a port past
    65535 or a missing `:` ended `wb scout`, the listings and generation in a traceback from
    http.client or urlparse, neither OSError nor RuntimeError (#748)."""
    try:
        u = urlparse(url)
        u.port  # raises on a port that isn't a number in range
    except ValueError as err:
        return str(err)
    if u.scheme not in ("http", "https"):
        return "it needs http:// or https://"
    return "" if u.hostname else "it names no host"


def starts(path: Path) -> str:
    """What a file that isn't the media asked for starts with, for the refusal (#592, #744)."""
    with open(path, "rb") as f:
        head = " ".join(f.read(48).decode(errors="replace").split())
    return f"it starts {head!r}" if head else "an empty file"


def auth(e: dict, base: Path | None = None) -> dict:
    """The url engine's `key` (OpenCode's `{env:NAME}` and `{file:path}` work, a relative path
    from the engine file's directory, ``base``) as a Bearer header: a server started with an API
    key failed 401 on every generation (#597). The key is this process's secret from here on: the
    operator's log scrubs it by value, whatever its shape (known)."""
    key = models._expand(e.get("key") or "", agent=False, base=base or Path.cwd())
    known(key)
    return {"Authorization": f"Bearer {key}"} if key else {}


def known(value) -> None:
    """console.secret for a key this process now holds (an engine's, a service's): scrubbed by
    value from every line of the operator's log. But for a plain word (under 8 characters, all
    letters or all digits: a local server's "none", "local" or "ollama"), which by value would take
    that word out of every line, as console's own rule for the environment's values has it."""
    if isinstance(value, str) and not (len(value) < 8 and (value.isalpha() or value.isdigit())):
        console.secret(value)


def _gist(raw: bytes) -> str:
    text = " ".join(raw.decode(errors="replace").split())
    return text[:300] + ("…" if len(text) > 300 else "")


def shown(url) -> str:
    """An engine's URL as an error, a listing or a say may show it: without its userinfo, its query
    and its fragment, every other byte as the entry has it. A `user:password@host` or a `?key=…`
    in an entry's url was printed whole in each failure's line, on stderr and, for a generator
    task, in its status and its notice (the readers of console.py's design, 2026-12-06)."""
    s = re.sub(r"^([A-Za-z][A-Za-z0-9+.\-]*://)[^/?#]*@", r"\1", str(url))
    return re.split(r"[?#]", s, maxsplit=1)[0]


def host(url) -> str:
    """scheme://host[:port] of ``url``, all the operator's log says of where an engine is; "" for
    one that doesn't parse. Never raises."""
    try:
        u = urlparse(str(url))
        name, port = u.hostname or "", u.port
    except ValueError:
        return ""
    if not name:
        return ""
    return f"{u.scheme}://{f'[{name}]' if ':' in name else name}" + (f":{port}" if port else "")


def _path(url) -> str:
    """A URL's path for a log line: never its query or its fragment."""
    try:
        return urlparse(str(url)).path[:120]
    except ValueError:
        return ""


def called(method: str, url, t0: float, status=None, size: int | None = None,
           err: BaseException | None = None, path: bool = True) -> None:
    """One HTTP call to an engine in the operator's log (console.py, 2026-12-06): VERBOSE when it
    answered, NORMAL when it failed (an error status, a reply cut off, nothing answering), with
    its method, scheme://host, path (``path`` false: the host alone, for a URL a server gave),
    status, bytes and milliseconds. Never its query, its headers (the key is one), what was sent
    or what came back."""
    where = {"host": host(url), "path": _path(url) if path else None}
    if err is None:
        console.detail("media", method, **where, status=status, bytes=size, ms=_ms(t0))
    else:
        console.say("media", f"{method} failed", **where, status=status, ms=_ms(t0),
                    why=_net_why(err) if status is None else None)


def _net_why(err: BaseException) -> str:
    """Why a call never got its answer, for the operator's log: an HTTPException or a ValueError
    by its type alone (http.client's InvalidURL quotes the URL's `password@host`, a BadStatusLine
    the bytes the server sent, urllib's ValueError the whole URL), anything else as `why` has it."""
    return type(err).__name__ if isinstance(err, (http.client.HTTPException, ValueError)) else why(err)


def refusal(msg: str, said: str) -> RuntimeError:
    """A RuntimeError whose message quotes what a line of the operator's log may not (a server's
    reply, a listener's stderr, a file's first bytes, a name made from the prompt): ``said`` is
    what the log says in its place (why)."""
    e = RuntimeError(msg)
    e.said = said
    return e


def why(err: BaseException) -> str:
    """An exception as a line of the operator's log says it: a refusal's own ``said``; an OSError
    by its number and words, without its file (a candidate's path is named after the prompt);
    else console.err (its type and first line, as text wb did not make; a timed-out child by its
    program alone)."""
    said = getattr(err, "said", None)
    if isinstance(said, str):
        return said
    if isinstance(err, OSError) and err.errno is not None:
        return f"{type(err).__name__}: [Errno {err.errno}] {console.foreign(err.strerror or '')}"
    return console.err(err)


def _keyless(text: str, head: dict) -> str:
    """A server's words without the key that was sent to it (``head``, auth's): a 401's body often
    quotes the key it refused, and post's error says the body."""
    key = str(head.get("Authorization") or "").partition(" ")[2]
    return text.replace(key, "[key]") if len(key) >= 4 else text


def post(e: dict, url: str, data: bytes, ctype: str, timeout: float,
         base: Path | None = None) -> tuple[bytes, str]:
    """POST to a url engine; its reply and Content-Type. An error status is a RuntimeError with
    the server's own words: "HTTP Error 400: Bad Request" hid "voice not found" (#597). Every
    engine's POST passes here: its line in the operator's log is `called`'s."""
    head = auth(e, base)
    req = urllib.request.Request(url, data, {"Content-Type": ctype, **head})
    t0 = _CLOCK()
    try:
        with models._open(req, timeout=timeout) as r:
            got = r.read(), r.headers.get("Content-Type") or ""
        called("POST", url, t0, getattr(r, "status", None),
               len(got[0]) if isinstance(got[0], (bytes, bytearray)) else None)
        return got
    except urllib.error.HTTPError as err:
        called("POST", url, t0, err.code, err=err)
        try:
            said = _keyless(_gist(err.read()), head)
        except OSError:
            said = ""
        raise refusal(f"{shown(url)} answered HTTP {err.code}" + (f": {said}" if said else "")
                      + (" (it wants an API key: `key` in the engine's entry)"
                         if err.code in (401, 403) and not e.get("key") else ""),
                      f"HTTP {err.code} from {host(url)}") from None
    except http.client.HTTPException as err:
        called("POST", url, t0, err=err)
        raise cut_off(url, err) from None
    except OSError as err:  # nothing answers, a timeout: said in the log, then as before
        called("POST", url, t0, err=err)
        raise


def cut_off(url: str, err: http.client.HTTPException, shows: str | None = None) -> RuntimeError:
    """A reply that broke off (IncompleteRead: a server OOM-killed or restarted mid-body closed the
    connection cleanly) or wasn't HTTP: an HTTPException, not an OSError, so `wb image` and `wb
    audio` ended in a traceback instead of one line naming the server (#925). The URL as `shown`
    gives it, or as ``shows`` says it."""
    # http.client's InvalidURL quotes `password@host` of a URL with a userinfo and no port: its
    # words without them, as the URL is shown without them
    said = repr(err)
    try:
        u = urlparse(str(url))
        for part in sorted((p for p in (u.password, u.username) if p and len(p) >= 4), key=len, reverse=True):
            said = said.replace(part, "[key]")
    except ValueError:
        pass
    return refusal(f"{shows or shown(url)}: the reply was cut off ({said})",
                   f"the reply from {host(url)} was cut off ({type(err).__name__})")


def unload(used: list[dict], say, what: str, base: Path | None = None) -> None:
    """A server engine keeps its model in GPU memory while it runs; each the batch used with an
    `unload` URL is asked to let it go after the batch (`unload_body`, a JSON object, else {}:
    ComfyUI's /free wants {"unload_models": true, "free_memory": true}, LocalAI's
    /backend/shutdown {"model": …}), each URL once. Audio's listener too (#594); images had none,
    so an image server kept 6-12 GB beside the next task's model (#749)."""
    done = set()
    for e in used:
        if not e.get("unload") or e["unload"] in done:
            continue
        done.add(e["unload"])
        try:
            post(e, e["unload"], json.dumps(e.get("unload_body") or {}).encode(), "application/json",
                 30, base)
            console.say("media", f"{what} server unloaded", host=host(e["unload"]))
        except (OSError, RuntimeError, ValueError, http.client.HTTPException) as err:
            say(f"couldn't unload the {what} server ({shown(e['unload'])}: {err}); it may still hold GPU memory")
            # NORMAL once: post's own line has said a call that failed (an error status, nothing
            # answering); what never reached the server (a URL urllib refuses) is said here
            at_post = isinstance(err, OSError) or isinstance(getattr(err, "said", None), str)
            (console.detail if at_post else console.say)(
                "media", f"{what} server not unloaded: it may still hold GPU memory", host=host(e["unload"]),
                why=_net_why(err))


@contextlib.contextmanager
def unloading(used: list[dict], say, what: str, base: Path | None = None):
    """`unload` when the block ends, however it ends."""
    try:
        yield
    finally:
        unload(used, say, what, base)


def ready(e: dict, kinds: tuple[str, ...] = (), base: Path | None = None) -> str:
    """'' when the engine can run, else why not."""
    if why := problem(e, kinds):
        return f"not usable: {why}"
    if e.get("command"):
        try:
            exe = os.path.expanduser(shlex.split(e["command"])[0])
        except (ValueError, IndexError) as err:  # problem() says so first; a backstop
            return f"not usable: command doesn't split ({err})"
        return "" if shutil.which(exe) or Path(exe).is_file() else f"{exe} not found"
    if e.get("url"):
        root = re.sub(r"/v1/.*$", "", e["url"])
        t0 = _CLOCK()
        try:  # no proxy to this machine (models._open)
            models._open(urllib.request.Request(root, headers=auth(e, base)), timeout=2).close()
        except urllib.error.HTTPError as err:  # something answers
            console.detail("media", "probe", host=host(root), status=err.code, ms=_ms(t0))
            if err.code in (401, 403):  # it was listed as ready, then failed every generation (#597)
                return (f"{shown(root)} refused the key (HTTP {err.code})" if e.get("key")
                        else f"{shown(root)} wants an API key (HTTP {err.code}): `key` in its entry")
        except (OSError, ValueError, http.client.HTTPException) as err:  # ValueError and InvalidURL: a backstop (#748)
            # a probe's answer, on every listing and Settings read: never a NORMAL line
            console.detail("media", "probe: nothing answers", host=host(root), ms=_ms(t0), why=_net_why(err))
            return f"nothing answers at {shown(root)}"
        else:
            console.detail("media", "probe", host=host(root), status="ok", ms=_ms(t0))
        return ""
    return "neither command nor url"


class _Batch:
    """One generation batch's lines in the operator's log (batch)."""

    def __init__(self, kind: str, n: int):
        self.kind, self.n, self.name, self.made, self.t0 = kind, n, None, 0, _CLOCK()

    def engine(self, name, e: dict) -> None:
        """The engine is known: the batch has started. Where it runs is read off the entry alone
        (nothing is asked of a server or of the models for a line): a command on this machine's GPU
        or off it, a url engine's host, or the online service or host the brief goes to."""
        self.name = str(name)[:80]
        try:
            if e.get("online") is True:
                runs = "online:" + str((e.get("service") if is_service(e) else host(e.get("url") or "")) or "a service")
            elif e.get("command"):
                runs = "off-gpu" if e.get("gpu") is False else "gpu"
            else:
                runs = host(e.get("url") or "") or None
            paid = e.get("paid") is True
        except Exception:  # a hand-written entry the checks below refuse: the line never raises
            runs, paid = None, None
        console.say("media", f"{self.kind} batch started", engine=self.name, n=self.n, runs=runs,
                    paid="yes" if paid else None)

    def one(self, secs, out_dir, **what) -> None:
        """A candidate was made and published: its number of the batch, its seconds, what it was
        measured as, and its directory. Never its file's name, which is the prompt's first words."""
        self.made += 1
        console.say("media", f"{self.kind} made", engine=self.name, n=f"{self.made}/{self.n}", s=secs,
                    **what, dir=console.where(out_dir))

    def ended(self, how: str, **fields) -> None:
        console.say("media", f"{self.kind} batch {how}", engine=self.name, made=f"{self.made}/{self.n}",
                    s=f"{_CLOCK() - self.t0:.1f}", **fields)


@contextlib.contextmanager
def batch(kind: str, n: int):
    """One generation batch (`wb image`, `wb audio`, `wb video`, a generator task's) in the
    operator's log (console.py, 2026-12-06): NORMAL lines for its start (`engine`, once the engine
    is known), each candidate (`one`) and its end: done, refused (before an engine was found),
    failed (why: media.why, never the prompt, the engine's output or a server's reply) or stopped
    (Ctrl-C, or SIGTERM as cli._ends_cleanly's SystemExit). Until then a failed generation was a
    sentence on the caller's stderr and nowhere else. Whatever ends it goes on unchanged."""
    log = _Batch(kind, n)
    try:
        yield log
    except Exception as err:
        log.ended("failed" if log.name else "refused", why=why(err))
        raise
    except BaseException as err:
        log.ended("stopped", by=type(err).__name__)
        raise
    log.ended("done")


def _text(v) -> str:
    """A placeholder's value: a whole float without its ".0" (`--seconds 30` reached the engine
    as "30.0" where the entry's default gave "30": #596)."""
    return str(int(v)) if isinstance(v, float) and v.is_integer() else str(v)


def fill(command: str, values: dict) -> list[str]:
    """The command's argv with each `{name}` of ``values`` filled in, token by token, never
    through a shell. One pass: a filled-in value is never scanned again, so a prompt that says
    "{seed}" reaches the engine verbatim (the 2026-11-16 audit: it got the seed and the out path)."""
    pat = re.compile(r"\{(" + "|".join(map(re.escape, values)) + r")\}")
    argv = []
    for tok in shlex.split(command):
        tok = os.path.expanduser(tok)  # no shell expands ~ for us; the values are filled in after
        argv.append(pat.sub(lambda m: _text(values[m.group(1)]), tok))
    return argv


def slug(text: str, fallback: str) -> str:
    return "-".join(re.findall(r"[a-z0-9]+", text.lower())[:6]) or fallback


def settle(say, timeout: float = 90, keep=(), pinned: frozenset | None = None) -> None:
    """Wait until the unloaded models have let go of the VRAM. free_gpu's unload returns before
    the memory does: seen 2026-11-16, an engine starting a second later found 1.1 GB free of 16.
    Only what free_gpu(keep) lets go of is waited for (models.freed): a server it can't stop, or
    another host's model, used to cost every generation the whole timeout (the 2026-11-16 audit),
    and so did a model it keeps loaded (#467), and would one on another card than ``pinned`` (#752)."""
    if models._fake():
        return
    t0 = _CLOCK()
    deadline, seen = time.time() + timeout, {}
    while any(models.freed(m, keep) and not (m.engine == "ollama" and models.apart_cards(pinned, m.root, seen))
              for m in models.resident()) and time.time() < deadline:
        time.sleep(1)
    if not models.released(max(deadline - time.time(), 0)):  # then until the used VRAM stops falling
        say(f"the GPU's memory was still being released after {timeout:.0f} s; generating anyway")
        console.say("media", "the GPU's memory was still being released; generating anyway", limit_s=timeout)
    else:
        console.detail("media", "the GPU's memory was released", ms=_ms(t0))


def on_gpu(e: dict) -> bool:
    """Whether the engine needs this machine's GPU: not one that says "gpu": false (a CPU build),
    nor, unless it says "gpu": true, a url engine on another host. A remote or CPU image engine
    took the exclusive lease, unloaded the coding models and refused while any task ran (#587).
    A host whose GPU is this one (shares_gpu: WSL2's Windows host) is this machine's (#750)."""
    if "gpu" in e:
        return e["gpu"] is not False
    if isinstance(e.get("url"), str) and not e.get("command"):
        try:
            host = urlparse(e["url"]).hostname
        except ValueError:  # a url that doesn't parse: listed as not usable, never run (#748)
            return True
        return models._this_host(host) or shares_gpu(host)
    return True


# a name that is the user's own network's, never a service's (a tailnet's too)
LAN_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal", ".localdomain", ".ts.net")


def online(e: dict) -> str:
    """Where an engine sends the brief and its references when that is a service off the user's
    machines and network (a hosted generator, most of them paid), else "". Its `online` says it
    (true: the url's host, or "a service online" for a command that calls one; false: never, for
    the user's own server at a public address), else a url engine on a public address or domain
    that isn't a box the tasks use (`boxes`) or this machine's GPU (`shares_gpu`). The owner,
    2026-12-02: a paid API set up as an engine spent with no word of it and took a local-only
    repo's brief and references off the machine; wb now makes one candidate by default, refuses
    it in a local-only repo and says it is online (cli._online)."""
    if "online" in e:
        if e["online"] is not True:
            return ""
        if is_service(e):  # a services.json service's model: the service, by its name (2026-12-04)
            return e["service"]
        try:
            return urlparse(str(e.get("url") or "")).hostname or "a service online"
        except ValueError:
            return "a service online"
    if e.get("command") or not isinstance(e.get("url"), str):
        return ""
    try:
        host = (urlparse(e["url"]).hostname or "").lower()
    except ValueError:  # listed as not usable, never run (#748)
        return ""
    if not host or models._this_host(host, dns=False):
        return ""
    try:
        if not ipaddress.ip_address(host).is_global:
            return ""  # loopback, the LAN, a tailnet's 100.64/10
    except ValueError:
        if "." not in host or host.endswith(LAN_SUFFIXES):
            return ""
    return "" if boxes(e) or shares_gpu(host) else host


def listed(name: str, e: dict) -> dict:
    """An engine as `wb models --json`'s media lists it (images|audio|videos.choices): its name,
    whether it needs this GPU (on_gpu), its `label` when it has one, and `online` and `paid` (an
    online engine marked `"paid": true`, the documented way, or with a key of its own and no
    `"paid": false`) so Settings marks a service where a role picks its engine (2026-12-04: the
    owner's "Art on VidLab" role showed nothing of where its art was made, and an engine set up as
    the docs say, `paid` and no `key`, was still shown as only online)."""
    away = bool(online(e))
    paid = e.get("paid") is True or (e.get("paid") is not False and bool(e.get("key")))
    return {"name": name, "gpu": on_gpu(e), **({"label": e["label"]} if isinstance(e.get("label"), str) and e["label"].strip() else {}),
            "online": away, "paid": away and paid}


def is_service(e: dict | None) -> bool:
    """Whether an engine is an online service's model (services.entry, 2026-12-04), not an entry of
    the user's engine files."""
    return bool(e) and isinstance(e.get("service"), str) and bool(e.get("service_model"))


def choice(name: str, e: dict) -> dict:
    """One engine of a kind's choices (`wb models --json`'s media, Settings' pickers): `listed`'s
    name, GPU, label, online and paid; a service's model adds its service (its name, and its label,
    the picker's group) and price."""
    out = listed(name, e)
    if is_service(e):
        out.update(service=e["service"], service_label=e.get("service_label") or e["service"],
                   label=e.get("label") or name, online=True, paid=True)
        if e.get("price"):
            out["price"] = e["price"]
    return out


def have_said(have: dict[str, dict], most: int = 12) -> str:
    """The engines named in a refusal's "(have: …)": the user's own, then as many services' models as
    fit, the rest counted (a service lists hundreds)."""
    own = [k for k, e in have.items() if not is_service(e)]
    svc = [k for k, e in have.items() if is_service(e)]
    shown = own + svc[:max(0, most - len(own))]
    rest = len(have) - len(shown)
    return ", ".join(shown) + (f" and {rest} more: --list shows them" if rest > 0 else "")


def online_mark(e: dict) -> str:
    """An online engine's mark in `wb image|audio|video --list`, or ""."""
    return f" · online ({host}): the brief leaves this machine, one candidate unless asked" if (host := online(e)) else ""


def shares_gpu(host: str | None) -> bool:
    """Whether a server on another host runs on this machine's GPU: what models.same_gpu says of
    the discovered models there, else whether it is WSL2's Windows host (models.windows_host)."""
    host = (host or "").lower()
    at = [m for m in models.discover().values()
          if m.remote and not m.cloud and (urlparse(m.root).hostname or "").lower() == host]
    if at:
        return any(models.same_gpu(m) for m in at)
    return bool(host) and host == (models.windows_host() or "").lower()


def cards(e: dict) -> frozenset | None:
    """The cards an engine is pinned to (#752): `beside` a discovered model id, the cards its
    Ollama uses (models.server_devices); `devices`, a CUDA_VISIBLE_DEVICES-style list
    (models.named_cards). None when it names neither or they can't be told: then it shares every
    card, its lease waits for every task and free_gpu empties every card, as before. On a box with
    one Ollama per GPU, a generation on the idle card was refused while a task ran on the other,
    then unloaded both cards' models."""
    if isinstance(e.get("beside"), str):
        m = models.discover().get(e["beside"])
        return models.server_devices(m.root) if m and m.engine == "ollama" and not m.remote else None
    if isinstance(e.get("devices"), (str, int)) and not isinstance(e.get("devices"), bool):
        return models.named_cards(str(e["devices"]).strip())
    return None


def serving(*engines: dict) -> list[str]:
    """The discovered models on the server a url engine is (one LocalAI or vLLM serving both
    coding and images): free_gpu keeps them, or it stopped the server just before the POST (#587)."""
    roots = {models.server_key(re.sub(r"/v1/.*$", "", e["url"]))
             for e in engines if isinstance(e.get("url"), str) and not e.get("command")}
    if not roots:
        return []
    return [m.id for m in models.discover().values() if m.server in roots]


@contextlib.contextmanager
def gpu(who: str, say, wait: bool, keep=(), pinned: frozenset | None = None):
    """The GPU to itself, queued with the tasks (`models.GpuLease` with no model), the coding
    models unloaded (except ``keep``: the engine's own server) and their memory released. While
    anything holds it, it refuses at once unless ``wait``: queued behind a running task, `wb image`
    used to block silently past the Bash tool's limit, and Claude couldn't answer that task's
    question meanwhile (the 2026-11-16 audit). ``pinned``: the engines' cards (`cards`): only
    those, beside tasks on other cards, and only the Ollamas on them freed (#752)."""
    console.detail("media", "GPU turn asked", who=who, wait=wait, keep=len(keep),
                   cards=",".join(sorted(map(str, pinned))) if pinned else "all")
    with models.GpuLease(None, who, say, wait=wait, cards=pinned):
        models.free_gpu(keep=keep, say=say, cards=pinned)
        settle(say, keep=keep, pinned=pinned)
        yield


def boxes(e: dict) -> list:
    """The remote servers the coding tasks use on the host a url engine is on (a `wb remote`
    box, WSL2's Windows host): one discovered model per lease pool there. An engine there took no
    turn and posted while a task's model was loaded on that card, so one of them spilled or
    crashed (#750). None for a command engine, one that says "gpu": false, or one on this host;
    a model on this GPU after all (models.same_gpu) takes this machine's turn instead."""
    if e.get("command") or e.get("gpu") is False or not isinstance(e.get("url"), str):
        return []
    try:
        host = (urlparse(e["url"]).hostname or "").lower()
    except ValueError:
        return []
    if not host or models._this_host(host):
        return []
    found: dict = {}
    for m in models.discover().values():  # one on this GPU after all takes this machine's turn
        if m.remote and not models.same_gpu(m) and (urlparse(m.root).hostname or "").lower() == host:
            found.setdefault(models.pool(m), m)
    return list(found.values())


@contextlib.contextmanager
def turns(who: str, say, wait: bool, *engines: dict):
    """Every GPU turn a batch needs: this machine's (`gpu`) for an engine on its GPU, and one on
    each remote box an engine shares with the coding tasks (`boxes`): queued with that box's
    tasks (`GpuLease(None, …, on=)`, as `wb optimize` does), refused at once unless ``wait``,
    and that box's Ollama models unloaded (keep_loaded kept). That lease is this machine's
    alone: another client's model there was unloaded in the middle of its round, its next
    request paying a reload it was never told of (#944). So, as a coding task's load waits
    (box_quiet, #812), the unload waits until such a model has gone quiet; without ``wait`` it is
    refused, naming it."""
    remote = {models.pool(m): m for e in engines for m in boxes(e)}
    here = [e for e in engines if on_gpu(e) and not boxes(e)]
    # the placement, by counts and hosts: which engines take this machine's GPU, which a box's turn
    console.detail("media", "turns", who=who, engines=len(engines), on_this_gpu=len(here),
                   boxes=",".join(host(m.root) for _, m in sorted(remote.items())) or None, wait=wait)
    with contextlib.ExitStack() as stack:
        if here:
            pins = [cards(e) for e in here]  # one engine that can't say: every card, as before
            pinned = frozenset().union(*pins) if all(pins) else None
            stack.enter_context(gpu(who, say, wait, serving(*engines), pinned))
        # one order for every batch, whatever its engines': this machine's pool, then the boxes'
        # by pool name. In engine order, a wb audio whose generator was on box B and listener on
        # A held B waiting for A while another's (its own audio.json, one shared lease directory)
        # held A waiting for B, and with --wait neither ever ran (#945)
        for _, m in sorted(remote.items()):
            stack.enter_context(models.GpuLease(None, who, say, wait=wait, on=m))
            if m.engine == "ollama" and not models._fake():
                held = models.keep_loaded(drivers=False)  # the box to itself, as free_gpu
                names = [n for n in models._ollama_loaded(m.root) if n and not models._kept_name(n, held)]
                mine = models.box_mine(m.root)  # this machine's own loads there (#893 watches them)
                theirs = [n for n in names if not any(models._matches(x, {n}) for x in mine)]
                if names and wait:
                    models.box_quiet(m, names, say, say, mine=mine, act=f"unloading it for {who}")
                elif theirs and models._stamps({m.root: theirs}):
                    console.say("media", "refused: another client's model is loaded on the box",
                                who=who, host=host(m.root), models=len(theirs))
                    raise RuntimeError(
                        f"{', '.join(theirs)} on {urlparse(m.root).hostname} is another client's of "
                        f"that wb remote box: {who} would unload it in the middle of its round. Run "
                        f"it with --wait, in the background, to take the box once it has gone "
                        f"{models.BOX_QUIET} s without a request")
                for name in names:
                    say(f"unloading {name} on {shown(m.root)}")
                    try:
                        models._post(f"{m.root}/api/generate", {"model": name, "keep_alive": 0}, timeout=120)
                        console.say("media", "a box's model unloaded", who=who, model=name, host=host(m.root))
                    except Exception as err:  # as models._unload: its server may be gone
                        # an error status's words are the server's reply (models._post): its kind alone
                        console.say("media", "a box's model not unloaded: it may still be loaded there",
                                    who=who, model=name, host=host(m.root),
                                    why=console.err(err) if isinstance(err, OSError) else type(err).__name__)
        yield


def free(out_dir: Path, stem: str, suffix: str, extra: tuple[str, ...] = ()) -> Path:
    """`<stem><suffix>`, or `<stem>-2<suffix>` and on, whichever has neither the file nor its
    .json sidecar (nor any ``extra`` file beside it), claimed by creating its sidecar empty
    (O_EXCL): an earlier candidate is never replaced (#267), and two runs at once (CPU engines
    take no lease) never pick one name, which left one take and two runs reporting it (#591)."""
    for k in range(1, 10_000):
        p = out_dir / f"{stem}{'' if k == 1 else f'-{k}'}{suffix}"
        if any(os.path.lexists(p.with_suffix(s)) for s in (suffix, ".json", *extra)):
            continue
        try:
            os.close(os.open(p.with_suffix(".json"), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644))
        except FileExistsError:
            continue
        return p
    # the stem is the prompt's first words: on stderr, never in the log
    raise refusal(f"{out_dir} holds 9,999 files named {stem}: pick another directory",
                  "the output directory holds 9,999 files of the candidate's name")


def publish(fresh: Path, out: Path, extra: tuple[str, ...] = ()) -> None:
    """Move a candidate made in its own temporary directory, its sidecar (and any ``extra``
    suffixes beside it, such as a spectrogram) to ``out``'s name, which `free` claimed: the
    sidecar first, so a file is never seen without its record."""
    os.replace(fresh.with_suffix(".json"), out.with_suffix(".json"))
    for suf in extra:
        if fresh.with_suffix(suf).is_file():
            os.replace(fresh.with_suffix(suf), out.with_suffix(suf))
    os.replace(fresh, out)
