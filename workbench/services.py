"""Online media services as engines (`wb services`; the owner, 2026-12-04: "if I add APIs like
… any number, i expect them to auto appear like our opencode /connect models do … in a separate
category of studio from the local tools, but they are definitely something that Claude can use").

A service is described in ~/.config/workbench/services.json (`$WB_SERVICES`), short name -> entry:
  {"label": "…", "key": "<ENV_VAR holding its key>", "models": "<argv: prints its models as JSON>",
   "command": "<argv: one generation>", "timeout": seconds, "notes": "…", "ref_arg": "…"}
Only `models` and `command` are needed. The models command prints a JSON list of {"id", "kind"
("image", "video", "audio", or audio's own "speech", "sfx", "music": "audio" alone is speech),
"label", "price" (short text: "$0.04", "$0.10/s")}; anything else is skipped. The command takes
{model}, {kind} and the kind's own placeholders (images' {prompt} {out} {width} {height} {seed},
audio's {text} {out} {seed} {seconds} {voice} {lyrics}, video's {prompt} {out} {seconds} {width}
{height} {seed}; {prompt} and {text} are one brief, and a placeholder the kind lacks is ""). Both
are the service's own glue, an adapter the orchestrator writes from the service's how-to or docs:
Workbench knows no service, names none, and never prints or stores a key (the adapter reads it from
`key`'s variable; wb only says whether it is set). The web app runs under systemd or launchd, which
never read the user's shell startup files, so a key exported there is missing in the server and in
the conversations it starts: a key not in the environment is asked of the user's login shell once
(`key_value`), kept in memory only and handed to the adapter's environment (`env_for`).

The models are cached in $WB_HOME/service-models.json, refreshed when older than a day, when the
models command changes, or by `wb services refresh`; a read never waits on a service: a stale list
is refreshed by a detached `wb services refresh` (`refresh_later`). Each cached model is an engine of
its kind named "<service>/<model id>" (`engines`), online, paid and off the GPU: the kinds' pickers
(`images.pickable`, `audio.pickable`, `videos.pickable`) list it beside the user's own engines, and
a local engine of the same name wins. Every-engine loops (wb scout's licence check, the image
servers' ports, studio's generator items) read the local files only.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import console, store

KINDS = ("image", "audio", "video")
AUDIO_KINDS = ("speech", "sfx", "music")
TTL = 86400            # s: a list older than this is refreshed (the owner's "auto appear", daily)
RETRY = 3600           # s: a failed refresh is tried again after this, not on every read
MODELS_TIMEOUT = 60    # s for a models command (or the entry's timeout, when shorter)
MODELS_MAX = 2000      # models kept of one service: a list, not a catalogue dump
LABEL_MAX = 80
PRICE_MAX = 40
ERROR_MAX = 200
# a service's short name: the part before the "/" of its engines' names, so never a "/" or ":"
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,39}$")
KEY_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")
# a model id: no space (an argv token, a generator's "image:<engine>"), no ":" (routes.GENERATOR_RE),
# no brace (filled into the command before the kind's placeholders: one pass, as media.fill's), no
# leading "~" (media.fill expands one)
ID_RE = re.compile(r"^[^\s{}:~\x00-\x1f\x7f][^\s{}:\x00-\x1f\x7f]{0,199}$")
BRIEF = {"image": "prompt", "audio": "text", "video": "prompt"}
SLOTS = ("model", "kind", "prompt", "text", "out", "width", "height", "seed", "seconds", "voice", "lyrics")

_spawned = False  # refresh_later's one detached refresh a process
# The operator's log (console.py, 2026-12-06): its stopwatch, bound at import as console's own
# clocks are (a test that patches time.monotonic finds none of its answers taken by a log line),
# and what this process has said already of what every listing reads again: services.json's
# unusable entries, a VERBOSE line when they change. In this process's memory, so it can keep
# only a VERBOSE line down: a wb command is a new process, and what a read finds is never a
# NORMAL line (_noted).
_CLOCK = time.monotonic
_said_bad: dict = {}
_said_login: list = [""]  # how the last ask of the login shell ended ("": it answered), for env_for's line

# A key the environment lacks, asked of the user's login shell (2026-12-04, the owner: the web app
# runs under systemd or launchd, which never read ~/.bashrc, so Studio said the key wasn't set and a
# generation from there failed): {name: (value or None, when asked)} for every name asked (what
# _redact hides), in this process's memory only, never written to a file, a log, the page or an
# error. The shell runs once for every name (its exported environment, _login_env): one shell a
# name, one after another inside a web request, cost a slow startup file LOGIN_TIMEOUT a name (the
# review, 2026-12-04). A miss is asked again after LOGIN_MISS_S (the user exported it since); a hit
# is kept for the process's life
_login: dict[str, tuple[str | None, float]] = {}
_login_env: dict = {}                # {"env": the login shell's exported environment, "ts": when read}
_login_lock = threading.Lock()       # the web app's requests share one shell, never one each
LOGIN_TIMEOUT = 5      # s for the login shell to print it: a startup file that waits on a terminal is cut
LOGIN_MISS_S = 300     # s before a name the login shell lacked is asked again
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")  # a variable name, nothing a shell would read more into
# the environment framed, so a startup file that prints (a greeting, `fortune`) is never taken for it
LOGIN_BEGIN, LOGIN_END = "wb-key-begin-7d1f", "wb-key-end-7d1f"
# what the login shell runs: this Python (isolated: no user site, no PYTHON* variables) printing
# its exported environment as JSON, framed. Exported only, as the driver's shell would see it: a
# variable a startup file sets without `export` is no key (the review, 2026-12-04)
# (double quotes only: shlex.quote then wraps it whole in single ones, which every shell reads alike)
LOGIN_DUMP = ('import json,os,sys;sys.stdout.write("%s"+json.dumps(dict(os.environ))+"%s");sys.stdout.flush()'
              % (LOGIN_BEGIN, LOGIN_END))


def config_path() -> Path:
    return Path(os.environ.get("WB_SERVICES") or Path.home() / ".config/workbench/services.json")


def cache_path() -> Path:
    return store.home() / "service-models.json"


def _lock_path() -> Path:
    return store.home() / "locks" / "services.lock"


def _split(cmd: str) -> list[str]:
    return [os.path.expanduser(t) for t in shlex.split(cmd)]


def problem(name: str, e) -> str:
    """Why services.json's entry ``name`` can't be used, or ''."""
    if not NAME_RE.match(name):
        return "a service's name is letters, digits, '.', '_' or '-' (no '/' or ':'), at most 40"
    if not isinstance(e, dict):
        return "not a JSON object"
    for k in ("label", "key", "notes", "ref_arg"):
        if k in e and not isinstance(e[k], str):
            return f"{k} must be a string"
    if e.get("key") and not KEY_RE.match(e["key"]):
        return "key is the name of the environment variable holding the key (e.g. MY_SERVICE_API_KEY), never the key"
    for k in ("models", "command"):
        if not isinstance(e.get(k), str) or not e[k].strip():
            return f"{k} is needed: a command line" if k not in e else f"{k} must be a command line"
        try:
            if not shlex.split(e[k]):
                return f"{k} is blank"
        except ValueError as err:
            return f"{k} doesn't split ({err})"
    if "{out}" not in e["command"]:
        return "command needs {out}: where the generation is written"
    if "timeout" in e and (isinstance(e["timeout"], bool) or not isinstance(e["timeout"], (int, float))
                           or e["timeout"] <= 0):
        return "timeout must be a number of seconds"
    return ""


def load() -> tuple[dict[str, dict], dict[str, str]]:
    """services.json's usable entries, and each skipped one's reason ({"services.json": why} for a
    file that doesn't parse). Never raises: a broken services.json never stops the user's own
    engines (wb services says why)."""
    good, bad = _read()
    return good, _noted(bad)


def _read() -> tuple[dict[str, dict], dict[str, str]]:
    """load, without a line in the operator's log: refresh and report say what is skipped
    themselves (_noted, loud)."""
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError) as e:
        return {}, {path.name: f"doesn't parse ({e}); fix it by hand"}
    if not isinstance(data, dict):
        return {}, {path.name: "isn't a JSON object"}
    good, bad = {}, {}
    for name, e in data.items():
        if not isinstance(e, dict):
            continue  # a top-level string (a comment) is ignored, as the engine files' are
        if why := problem(name, e):
            bad[name] = why
        else:
            good[name] = e
    return good, bad


def _noted(bad: dict[str, str], loud: bool = False) -> dict[str, str]:
    """``bad`` (services.json's skipped entries) in the operator's log; only `wb services` ever
    showed why a service's models were missing. From a read (load: every picker, listing and
    Settings read, and `wb models --json`, which Settings and the hosts' panes run as a child at
    each poll) it is VERBOSE, and in one process only when it changes. NORMAL (``loud``) where
    someone acts on the services: a refresh (`wb services refresh`, the background one) and `wb
    services` itself, once a call. Never NORMAL from a read: "when it changes" was this process's
    memory, a wb command is a new process, and one misnamed entry was a normal line at every poll
    for as long as it stayed (the review of the 2026-12-06 design). An entry's name is the user's
    own text: said only when it reads as a service's name (NAME_RE), else counted."""
    try:
        path = config_path()
        now = tuple(sorted(bad.items()))
        if loud or _said_bad.get(str(path), ()) != now:
            _said_bad[str(path)] = now  # said: a read after it in this process adds no verbose line
            for name, why in now:
                (console.say if loud else console.detail)(
                    "services", "a service's entry is skipped" if name != path.name
                    else "the services file can't be used", file=console.where(path),
                    name=name if name != path.name and NAME_RE.match(name) else None,
                    why=console.foreign(why))
    except Exception:  # the log's alone: a listing never fails for it
        pass
    return bad


def _stamp(e: dict) -> str:
    return hashlib.sha256(e["models"].encode()).hexdigest()[:12]


def read_cache() -> dict:
    doc = store.read_json(cache_path(), {})
    if not (isinstance(doc, dict) and doc.get("v") == 1 and isinstance(doc.get("services"), dict)):
        return {"v": 1, "services": {}}
    doc["services"] = {k: v for k, v in doc["services"].items() if isinstance(v, dict)}
    return doc


def parse_models(raw: bytes | str) -> list[dict]:
    """The models a models command printed: a JSON list of {"id", "kind", "label"?, "price"?}, each
    one wb can't use (an id with a space, a kind it doesn't make) skipped. ValueError when it isn't a
    JSON list."""
    data = json.loads(raw)
    if not isinstance(data, list):
        raise ValueError("printed no JSON list")
    out, seen = [], set()
    for m in data:
        if not isinstance(m, dict) or not isinstance(m.get("id"), str) or not ID_RE.match(m["id"]):
            continue
        kind = m.get("kind")
        if kind not in (*KINDS, *AUDIO_KINDS) or m["id"] in seen:
            continue
        seen.add(m["id"])
        row = {"id": m["id"], "kind": kind}
        for k, most in (("label", LABEL_MAX), ("price", PRICE_MAX)):
            if isinstance(m.get(k), str) and (v := " ".join(m[k].split())[:most]):
                row[k] = v
        out.append(row)
        if len(out) >= MODELS_MAX:
            break
    return out


def kind_of(m: dict) -> str:
    """A cached model's engine kind: image, audio or video."""
    return "audio" if m.get("kind") in AUDIO_KINDS else m.get("kind")


def scrub(e: dict, log: Path) -> str:
    """A generation's log, read after its run: every key's value replaced in the file and the text
    returned. The adapter runs with the key in its environment, and its stderr went into engine.log
    and, on a failure, its last lines into wb's error, a generator task's status and its notice
    (the review, 2026-12-04). A service's model's by its own variable too (_redact); a user's own
    engine's by the environment's keys (keyless): its adapter runs with them as well, and only a
    service's log was scrubbed (the readers of console.py's design, 2026-12-06)."""
    from . import media
    text = log.read_text(errors="replace")  # one bad byte: #743
    clean = _redact(text, {"key": e.get("service_key") or ""}) if media.is_service(e) else keyless(text)
    if clean != text:
        log.write_text(clean)
        console.say("services", "a key's value was taken out of an engine's log",
                    service=e.get("service") if media.is_service(e) else None, file=console.where(log))
    return clean


def keyless(text: str) -> str:
    """``text`` without any key's value, for what a child that is no service's adapter said (a
    user's own engine's log, a listener's stderr): _redact's rule by value, no service named, and
    never a value that is no key: a plain word (under 8 characters, all letters or all digits) or a
    path (WB_CHAT_TOKEN names a file), which by value would take that word out of every line of an
    engine's own log."""
    return _redact(text, {}, wordy=False)


def _redact(text: str, e: dict, wordy: bool = True) -> str:
    """``text`` without any key's value: the service's own variable's, every *_API_KEY, *_TOKEN or
    *_SECRET of this environment (an adapter that echoes its request on an error), and every key the
    login shell gave (key_value). ``wordy`` false: but for a plain word or a path (keyless)."""
    names = {e.get("key") or ""} | {k for k in os.environ if re.search(r"_(API_KEY|TOKEN|SECRET)$", k)}
    values = {os.environ.get(k) for k in names if k} | {v for v, _ in _login.values()}
    for v in sorted((v for v in values if v and len(v) >= 4), key=len, reverse=True):
        if wordy or not (os.path.isabs(v) or len(v) < 8 and (v.isalpha() or v.isdigit())):
            text = text.replace(v, "[key]")
    return text


def _login_read() -> dict[str, str]:
    """The user's login shell's exported environment ($SHELL, else /bin/sh; an interactive login
    shell, so ~/.bashrc's exports count), in one run: {} when it can't be asked (no such shell, no
    Python path) or prints nothing framed. No name goes into the code: the shell runs this Python
    (LOGIN_DUMP), which prints them all. stdin closed, stderr dropped, stdout read for the frame
    alone. LOGIN_TIMEOUT up (a startup file that stalls, or a program it starts in the background
    holding stdout open) keeps what was printed before the cut: the frame is often whole by then."""
    from . import media
    shell = os.environ.get("SHELL") or "/bin/sh"
    if not os.path.isabs(shell) or not sys.executable:
        _login_said("no shell to run", shell)
        return {}
    code = f"{shlex.quote(sys.executable)} -I -c {shlex.quote(LOGIN_DUMP)}"
    t0 = _CLOCK()
    try:
        # the log's line names the shell alone: its stdout is the user's whole environment
        # quiet: a startup file that stalls is cut every time, its frame often whole by then
        out = media.run_group([shell, "-lic", code], LOGIN_TIMEOUT, src="services", quiet=True,
                              said=f"login shell {os.path.basename(shell)[:40]}", stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout
    except subprocess.TimeoutExpired as err:
        out = err.output
    except (OSError, subprocess.SubprocessError) as err:
        _login_said("it could not run", shell, why=console.err(err))
        return {}
    text = (out or b"").decode(errors="replace")
    head = text.rfind(LOGIN_BEGIN)
    tail = text.find(LOGIN_END, head + len(LOGIN_BEGIN)) if head >= 0 else -1
    if tail < 0:
        _login_said("it printed no environment", shell, ms=int((_CLOCK() - t0) * 1000))
        return {}
    try:
        env = json.loads(text[head + len(LOGIN_BEGIN):tail])
    except ValueError:
        _login_said("its environment doesn't parse", shell)
        return {}
    got = {k: v for k, v in env.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(env, dict) else {}
    # how many variables, never one of them: neither a name nor a value
    _said_login[0] = ""  # it answered: env_for's line names no failure
    console.detail("services", "the login shell's environment read", shell=console.where(shell), vars=len(got),
                   ms=int((_CLOCK() - t0) * 1000))
    return got


def _login_said(how: str, shell: str, **fields) -> None:
    """The login shell could not be asked for a key (``how``): VERBOSE here, where it is asked,
    and remembered for the NORMAL line at the point of use (env_for's `an adapter runs without its
    key … login_shell=<how>`). The user saw only "needs NAME: export it…" for a key that was
    exported, with no word of why. Never NORMAL at the ask: every listing whose key is not in the
    environment asks (engines -> refresh_later -> _stale -> key_set), each wb command is a new
    process, and "when it changes" in this process's memory was a normal line a command (the
    review of the 2026-12-06 design); a second process's view may also differ from the first's
    (the web app's server has systemd's $SHELL), so a stamp kept in a file would flap."""
    _said_login[0] = how
    console.detail("services", f"the login shell can't be asked for a key: {how}; one exported there reads as not set",
                   shell=console.where(shell), **fields)


def _from_login(name: str) -> str | None:
    """``name``'s value as the user's login shell exports it (_login_read, its environment read
    once for every name, again after LOGIN_MISS_S when it lacked ``name``): None when it has none,
    or for a name that isn't a plain variable name (no shell runs for one)."""
    if not ENV_NAME.fullmatch(name or ""):
        return None
    with _login_lock:
        env, ts = _login_env.get("env"), _login_env.get("ts", 0.0)
        if env is None or (name not in env and store.now() - ts >= LOGIN_MISS_S):
            env = _login_read()
            _login_env.update(env=env, ts=store.now())
        return (env.get(name) or "").strip() or None


def _login_off() -> bool:
    """The tests' fake world never runs the user's login shell (their real HOME's startup files):
    a test that asks one turns this off with a shell of its own."""
    from . import models
    return models._fake()


def key_value(name: str) -> str | None:
    """The value of key variable ``name``: this environment's, else the login shell's (_from_login).
    Memory only: never written, logged or said. Never the login shell's in an agent's shell
    (WB_TASK): the runner keeps every key out of an agent's environment on purpose (SECRET_ENV),
    and a GPU agent's `wb image --engine <service>/<model>` would spend on the user's paid service
    with the key its lane can't otherwise reach (the review, 2026-12-04)."""
    if not name:
        return None
    if v := os.environ.get(name, "").strip():
        _known(v)  # whatever its variable is called: the log scrubs it by value from here on
        return v
    if _login_off() or store.caller_kind() == "agent":
        return None
    hit = _login.get(name)
    if hit and (hit[0] is not None or store.now() - hit[1] < LOGIN_MISS_S):
        return hit[0]
    v = _from_login(name)
    _known(v)  # before the first line that could carry it
    _login[name] = (v, store.now())
    # the variable's NAME, which services.json itself holds; never its value. VERBOSE: every
    # picker and listing asks (a service set up without its key would say so at each command);
    # where it costs something, an adapter about to run without it, is env_for's NORMAL line
    console.detail("services", "a key read from the login shell" if v else
                   "a key is set nowhere: neither this environment nor the login shell has it", var=name)
    return v


def _known(value) -> None:
    """console.secret for a key's value (media.known's rule, which this module can't import at its
    top): never a plain word (under 8 characters, all letters or all digits), which by value would
    take that word out of every line of the operator's log."""
    if isinstance(value, str) and not (len(value) < 8 and (value.isalpha() or value.isdigit())):
        console.secret(value)


def env_for(e: dict) -> dict[str, str] | None:
    """The environment a service's adapter runs in: this one, with its key from the login shell when
    this one lacks it (key_value), else None (this one as it is). ``e`` a services.json entry (its
    `key`) or an engine entry of a service's model (its `service_key`)."""
    from . import media
    # a service's model (its engine entry), or a services.json entry (its models command): never a
    # user's own engine, whose fields are its own
    name = e.get("service_key") if media.is_service(e) else e.get("key") if "models" in e else ""
    if not name or os.environ.get(name, "").strip():
        return None
    v = key_value(name)
    if v:
        console.detail("services", "the adapter's environment: its key from the login shell", var=name)
    else:  # it will fail at the service, and its own words are all the user sees: the name, never a value
        console.say("services", "an adapter runs without its key: neither this environment nor the login shell has it",
                    var=name, login_shell=_said_login[0] or None)
    return {**os.environ, name: v} if v else None


def _fetch(name: str, e: dict) -> list[dict]:
    """Run ``name``'s models command: its models, or RuntimeError with one line saying why (never a
    key's value)."""
    from . import media
    timeout = min(MODELS_TIMEOUT, float(e.get("timeout") or MODELS_TIMEOUT))
    try:
        # the log's line: the service's name and its models command as services.json writes it
        r = media.run_group(_split(e["models"]), timeout, src="services", quiet=True,  # refresh says a failure
                            said=media.engine_said(name, {"command": e["models"]}, "models of"),
                            stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env_for(e))
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"the models command took over {timeout:.0f} s") from None
    except OSError as err:
        raise RuntimeError(f"the models command can't run ({err.strerror or err})") from None
    said = (r.stderr or b"").decode(errors="replace").strip().splitlines()
    if r.returncode:
        # the adapter's own last line is for the cache's `error` (redacted there): never the log's
        raise media.refusal(f"the models command exited {r.returncode}" + (f": {said[-1]}" if said else ""),
                            f"the models command exited {r.returncode}")
    try:
        return parse_models(r.stdout or b"")
    except ValueError as err:
        raise media.refusal(f"the models command printed no JSON list ({str(err)[:80]})",
                            "the models command printed no JSON list") from None


def refresh(names: list[str] | None = None) -> dict[str, dict]:
    """Run the models command of each of ``names`` (every usable service when None) and keep what
    it lists in the cache; a failure keeps the last good list and records its line. {name: the
    cache row}. KeyError for a name services.json has no usable entry of."""
    have, bad = _read()
    _noted(bad, loud=True)  # someone acts on the services: what is skipped is a NORMAL line here
    for n in names or ():
        if n not in have:
            raise KeyError(f"no service {n!r} in {config_path()}: {bad[n]}" if n in bad else
                           f"no service {n!r} in {config_path()}" + (f" (have: {', '.join(have)})" if have else ""))
    todo = {n: have[n] for n in (names or have)}
    got: dict[str, dict] = {}
    from . import media
    for n, e in todo.items():
        t0 = _CLOCK()
        try:
            got[n] = {"models": _fetch(n, e)}
            # the list refreshed: the service's name and its models by kind, counted
            console.say("services", "models listed", service=n, **counts(got[n]["models"]),
                        s=f"{_CLOCK() - t0:.1f}")
        except RuntimeError as err:
            line = " ".join(_redact(str(err), e).split())
            got[n] = {"error": line[:ERROR_MAX] + ("…" if len(line) > ERROR_MAX else "")}
            # the last good list is kept (below); why, without the adapter's own words
            console.say("services", "models not listed: the last list is kept", service=n, why=media.why(err),
                        s=f"{_CLOCK() - t0:.1f}")
    with store.locked(_lock_path()):
        doc = read_cache()
        now = store.now()
        for n, res in got.items():
            row = doc["services"].get(n) or {}
            row.update(ts=now, stamp=_stamp(todo[n]))
            if "models" in res:
                row.update(models=res["models"], ok_ts=now)
                row.pop("error", None)
            else:
                row["error"] = res["error"]
                row.setdefault("models", [])
            doc["services"][n] = row
        store.write_json(cache_path(), doc)
    return {n: doc["services"][n] for n in got}


def due(e: dict, row: dict | None, now: float | None = None) -> bool:
    """Whether a service's cached list wants a refresh: none yet, its models command changed, or
    older than TTL (RETRY after a failure)."""
    if not row or row.get("stamp") != _stamp(e):
        return True
    ts = row.get("ts")
    if not isinstance(ts, (int, float)):
        return True
    return (store.now() if now is None else now) - ts >= (RETRY if row.get("error") else TTL)


def _stale(have: dict[str, dict], rows: dict) -> list[str]:
    """The services a background refresh takes: due, and whose key (when one is named) this
    environment or the login shell has (key_value): without it a refresh would only record a
    failure over a list the driver's shell can read (2026-12-04)."""
    return [n for n, e in have.items() if due(e, rows.get(n)) and key_set(e) is not False]


def refresh_later() -> bool:
    """Start one detached `wb services refresh` of the stale lists, at most once a process and never
    in the tests' fake world: a read (a listing, the web app's Settings, a look) never waits on a
    service. Whether one was started."""
    global _spawned
    from . import models
    if _spawned or models._fake():
        return False
    have, _ = load()
    rows = read_cache()["services"]
    stale = _stale(have, rows)
    if not stale:
        return False
    _spawned = True
    root = str(Path(__file__).resolve().parent.parent)
    code = f"import sys; sys.path.insert(0, {root!r}); from workbench import services; services.refresh_stale()"
    try:
        proc = subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError as err:
        console.say("services", "the background refresh could not start: the stale lists stay",
                    services=",".join(stale), why=console.err(err))
        return False
    # its outcome is the child's own lines (refresh's, refresh_stale's): its streams are /dev/null
    console.say("services", "background refresh started", services=",".join(stale), pid=getattr(proc, "pid", None),
                due=",".join(f"{n}:{_due_word(have[n], rows.get(n))}" for n in stale) if console.verbose() else None)
    return True


def _due_word(e: dict, row: dict | None) -> str:
    """Why `due` says a list wants a refresh, as a word for the operator's log."""
    if not row:
        return "never-listed"
    if row.get("stamp") != _stamp(e):
        return "command-changed"
    return "retry" if row.get("error") else "old"


def refresh_stale() -> None:
    """refresh_later's child: the stale lists, one refresh at a time (another under way: nothing)."""
    try:
        with store.locked(store.home() / "locks" / "services-refresh.lock", blocking=False):
            have, _ = _read()  # what is skipped is refresh's own line, when there is one to make
            if stale := _stale(have, read_cache()["services"]):
                refresh(stale)
    except BlockingIOError:
        console.detail("services", "background refresh: another is under way, nothing done")
    except Exception as err:
        # this child's stdout and stderr are /dev/null: a crash here was never seen by anyone
        console.say("services", "background refresh crashed", why=console.err(err))
        raise


def bind(command: str, model: str, kind: str, audio_kind: str = "") -> str:
    """The service's command for one model: {model} and {kind} filled, {prompt}/{text} the kind's
    brief, the kind's placeholders kept for media.fill and the others "". Token by token, never a
    shell; a model id holds no brace (ID_RE), so nothing filled here is filled again."""
    from . import audio, images, videos
    own = {"image": images.PLACEHOLDERS, "audio": audio.PLACEHOLDERS, "video": videos.PLACEHOLDERS}[kind]
    pat = re.compile(r"\{(" + "|".join(SLOTS) + r")\}")

    def fill(m: re.Match) -> str:
        k = m.group(1)
        if k == "model":
            return model
        if k == "kind":
            return audio_kind or kind
        if k in ("prompt", "text"):
            return "{" + BRIEF[kind] + "}"
        return m.group(0) if k in own else ""
    return shlex.join(pat.sub(fill, tok) for tok in _split(command))


def entry(name: str, e: dict, m: dict) -> dict:
    """The engine entry of service ``name``'s model ``m``: a command engine, online, paid, off the GPU."""
    kind = kind_of(m)
    sub = m["kind"] if m["kind"] in AUDIO_KINDS else "speech" if kind == "audio" else ""
    # its service said once: a model's own label often names it already ("… (PixelForge)"), and with it
    # added again the picker read "… (PixelForge) · PixelForge" (the UX review, 2026-12-04)
    own, svc = m.get("label") or m["id"], e.get("label") or name
    out = {"command": bind(e["command"], m["id"], kind, sub), "online": True, "paid": True, "gpu": False,
           "service": name, "service_label": svc, "service_model": m["id"], "service_key": e.get("key") or "",
           "label": own if svc.casefold() in own.casefold() else f"{own} · {svc}"}
    if m.get("price"):
        out["price"] = m["price"]
    out["notes"] = "; ".join(x for x in (f"price {m['price']}" if m.get("price") else "price not listed",
                                         e.get("notes") or "") if x)
    if kind == "audio":
        out["kind"] = sub
    for k in ("timeout", "ref_arg"):
        if k in e:
            out[k] = e[k]
    return out


def engines(kind: str) -> dict[str, dict]:
    """Every service model of ``kind`` (image, audio or video) as an engine, "<service>/<id>", from
    the cache (a stale one refreshed in the background, refresh_later)."""
    have, _ = load()
    if not have:
        return {}
    rows = read_cache()["services"]
    refresh_later()
    out = {}
    for name, e in have.items():
        for m in (rows.get(name) or {}).get("models") or []:
            if isinstance(m, dict) and isinstance(m.get("id"), str) and kind_of(m) == kind:
                out[f"{name}/{m['id']}"] = entry(name, e, m)
    return out


def key_set(e: dict) -> bool | None:
    """Whether the service's key variable is set here or in the user's login shell (key_value; never
    its value); None: it names none."""
    return bool(key_value(e["key"])) if e.get("key") else None


def needs_key(name: str) -> str:
    """What a key set nowhere needs, said alike to a terminal and to the web app's server (whose
    "this shell" was systemd's, 2026-12-04)."""
    return f"needs {name}: export it in your shell's startup file"


def ready(e: dict) -> str:
    """'' when the service's adapter can run here, else why not (the command's program found)."""
    import shutil
    try:
        exe = _split(e["command"])[0]
    except (ValueError, IndexError):
        return "not usable: command doesn't split"
    return "" if shutil.which(exe) or Path(exe).is_file() else f"{exe} not found"


def counts(models: list[dict]) -> dict[str, int]:
    out = {k: 0 for k in KINDS}
    for m in models:
        if isinstance(m, dict) and kind_of(m) in out:
            out[kind_of(m)] += 1
    return {k: v for k, v in out.items() if v}


def ago(ts) -> str:
    if not isinstance(ts, (int, float)):
        return "never"
    s = max(0, store.now() - ts)
    return ("just now" if s < 60 else f"{int(s // 60)} min ago" if s < 3600 else
            f"{int(s // 3600)} h ago" if s < 86400 else f"{int(s // 86400)} d ago")


def summary(name: str, e: dict, row: dict | None) -> str:
    """One service's line for `wb services`."""
    row = row or {}
    by = counts(row.get("models") or [])
    bits = [(f"key {e['key']} set" if key_set(e) else needs_key(e["key"])) if e.get("key") else "no key named"]
    bits.append(", ".join(f"{n} {k}" for k, n in by.items()) + " models" if by else "no models listed")
    bits.append(f"listed {ago(row.get('ok_ts'))}" if row.get("ok_ts") else "never listed")
    if why := ready(e):
        bits.append(why)
    if row.get("error"):
        bits.append(f"last refresh failed {ago(row.get('ts'))}: {row['error']}")
    label = f" ({e['label']})" if e.get("label") and e["label"] != name else ""
    return f"  {name}{label}: " + " · ".join(bits)


def lines(kind: str, marked: set[str] = frozenset()) -> list[str]:
    """``kind``'s service models for `wb image|audio|video --list`: a heading, then one line each
    (its kind for audio, the default mark, its label and price, whether it can run here)."""
    have, _ = load()
    found = engines(kind)
    if not found:
        return []
    out = [f"  online services' models (wb services; online and paid: one candidate unless asked):"]
    why_of = {n: ready(e) for n, e in have.items()}
    for name, e in found.items():
        svc = have.get(e["service"]) or {}
        why = why_of.get(e["service"], "")
        nokey = svc.get("key") and not key_set(svc)
        # never "ready" beside a missing key in one line (the review, 2026-12-04); a variable, not a
        # nested f-string reusing its quotes, which Python 3.11 (CI's floor) can't parse
        state = why or (needs_key(svc["key"]) if nokey else "ready")
        out.append(f"  {name} ({(e['kind'] + ', ') if kind == 'audio' else ''}online, paid"
                   f"{', default' if name in marked else ''}): {e['label'][:60]}"
                   + (f" · {e['price']}" if e.get("price") else "")
                   + f" · {state}")
    return out


def report() -> list[str]:
    """`wb services`: each service, its key (set here or in the login shell, or not; never the value), its models by kind, the
    list's age and last error, and the entries skipped with why."""
    have, bad = _read()
    _noted(bad, loud=True)  # as its own `skipped` lines below: asked for, never a poll's
    rows = read_cache()["services"]
    out = [f"services ({config_path()}):"]
    if not have:
        out.append("  none: describe one in services.json (the skill's online services step)")
    out += [summary(n, e, rows.get(n)) for n, e in have.items()]
    out += [f"  skipped {n}: {why}" for n, why in bad.items()]
    if [n for n, e in have.items() if due(e, rows.get(n))]:
        out.append("  stale lists: refreshing in the background" if refresh_later()
                   else "  stale lists: wb services refresh")
    return out
