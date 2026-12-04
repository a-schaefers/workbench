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
Workbench knows no service, names none, and never reads or prints a key (the adapter reads it from
`key`'s variable; wb only says whether this shell has it set).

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
from pathlib import Path

from . import store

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
    """A generation's log, read after its run: for a service's model (media.is_service) every key's
    value replaced in the file and the text returned. The adapter runs with the key in its
    environment, and its stderr went into engine.log and, on a failure, its last lines into wb's
    error, a generator task's status and its notice (the review, 2026-12-04)."""
    from . import media
    text = log.read_text(errors="replace")  # one bad byte: #743
    if media.is_service(e):
        clean = _redact(text, {"key": e.get("service_key") or ""})
        if clean != text:
            log.write_text(clean)
        text = clean
    return text


def _redact(text: str, e: dict) -> str:
    """``text`` without any key's value: the service's own variable's, and every *_API_KEY,
    *_TOKEN or *_SECRET of this environment (an adapter that echoes its request on an error)."""
    names = {e.get("key") or ""} | {k for k in os.environ if re.search(r"_(API_KEY|TOKEN|SECRET)$", k)}
    for k in names:
        v = os.environ.get(k) if k else None
        if v and len(v) >= 4:
            text = text.replace(v, "[key]")
    return text


def _fetch(name: str, e: dict) -> list[dict]:
    """Run ``name``'s models command: its models, or RuntimeError with one line saying why (never a
    key's value)."""
    from . import media
    timeout = min(MODELS_TIMEOUT, float(e.get("timeout") or MODELS_TIMEOUT))
    try:
        r = media.run_group(_split(e["models"]), timeout, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"the models command took over {timeout:.0f} s") from None
    except OSError as err:
        raise RuntimeError(f"the models command can't run ({err.strerror or err})") from None
    said = (r.stderr or b"").decode(errors="replace").strip().splitlines()
    if r.returncode:
        raise RuntimeError(f"the models command exited {r.returncode}" + (f": {said[-1]}" if said else ""))
    try:
        return parse_models(r.stdout or b"")
    except ValueError as err:
        raise RuntimeError(f"the models command printed no JSON list ({str(err)[:80]})") from None


def refresh(names: list[str] | None = None) -> dict[str, dict]:
    """Run the models command of each of ``names`` (every usable service when None) and keep what
    it lists in the cache; a failure keeps the last good list and records its line. {name: the
    cache row}. KeyError for a name services.json has no usable entry of."""
    have, bad = load()
    for n in names or ():
        if n not in have:
            raise KeyError(f"no service {n!r} in {config_path()}: {bad[n]}" if n in bad else
                           f"no service {n!r} in {config_path()}" + (f" (have: {', '.join(have)})" if have else ""))
    todo = {n: have[n] for n in (names or have)}
    got: dict[str, dict] = {}
    for n, e in todo.items():
        try:
            got[n] = {"models": _fetch(n, e)}
        except RuntimeError as err:
            line = " ".join(_redact(str(err), e).split())
            got[n] = {"error": line[:ERROR_MAX] + ("…" if len(line) > ERROR_MAX else "")}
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
    environment has: the web app's server holds no keys, and its refresh would only record a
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
    stale = _stale(have, read_cache()["services"])
    if not stale:
        return False
    _spawned = True
    root = str(Path(__file__).resolve().parent.parent)
    code = f"import sys; sys.path.insert(0, {root!r}); from workbench import services; services.refresh_stale()"
    try:
        subprocess.Popen([sys.executable, "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    except OSError:
        return False
    return True


def refresh_stale() -> None:
    """refresh_later's child: the stale lists, one refresh at a time (another under way: nothing)."""
    try:
        with store.locked(store.home() / "locks" / "services-refresh.lock", blocking=False):
            have, _ = load()
            if stale := _stale(have, read_cache()["services"]):
                refresh(stale)
    except BlockingIOError:
        pass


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
    """Whether this shell has the service's key variable set (never its value); None: it names none."""
    return bool(os.environ.get(e["key"], "").strip()) if e.get("key") else None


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
    bits = [f"key {e['key']} {'set' if key_set(e) else 'not set in this shell'}" if e.get("key") else "no key named"]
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
        state = why or ("needs " + svc["key"] + ", not set in this shell" if nokey else "ready")
        out.append(f"  {name} ({(e['kind'] + ', ') if kind == 'audio' else ''}online, paid"
                   f"{', default' if name in marked else ''}): {e['label'][:60]}"
                   + (f" · {e['price']}" if e.get("price") else "")
                   + f" · {state}")
    return out


def report() -> list[str]:
    """`wb services`: each service, its key (set or not, never the value), its models by kind, the
    list's age and last error, and the entries skipped with why."""
    have, bad = load()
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
