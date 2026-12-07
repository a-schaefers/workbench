"""An optional decision model (#1722): a small model that ranks options before the orchestrator
looks, so it reads less. Off by default; never anything that grants authority (spend,
permissions, posting, deletes).

A decision model takes a state (text, optionally images) and typed questions, and answers each
with calibrated probabilities from one prefill: `noul` (yes/no: P(yes)), `choice` (named options
with criteria: the pick and a probability per option), `score` (ordered levels). Ollama's
`/v1/systemone`, OneJev's server (`qev serve`, the local runner of the open decision models) and
TypeSafe's hosted API speak one request shape, `{model, state, questions}` → `{answers}`; they
differ only in how images ride along (IMAGE_FORMS). The format's sources and date: ARCHITECTURE.md,
*The decision model*.

Or a command speaks it for wb (decide.json `command`, in place of `url`): `tureen decide`, or one
taking its flags and printing its `--json` events (`_ask_command`); a command counts as this
machine, and where it sends the request is its own business. What an endpoint can't take (a
question type, too many questions, an image format) is refused in one line, never left out of
the request (`TAKES`, `_fits`): wb has no image converter.

The config is decide.json beside routes.json (`{"mode", "url" | "command", "model", "hosted",
"images", "provider", "timeout", "via"}`; `via` where it runs, which Settings' setup offer sets up:
`missing`, settings.DECIDE_HELP): missing is off, unreadable an error (never read as on). `record` asks
and writes $WB_HOME/decide.jsonl, changing nothing the orchestrator sees; `suggest` also shows
the answer. A url off this machine is refused unless `hosted` is on, which only the user turns
on (never under a model: it sends text off the machine), and never for a local-only place
(privacy.local_only_place). The ledger holds hashes, ids, choices and probabilities, never the
user's text; `outcome` joins the real result later, so `wb decide` says how often they agreed.

Points of use: `wb image pick` (a choice over the takes, the brief the state; `wb image kept` and
the web app's Keep the outcome; on record, `wb image` asks it itself after a batch, with no cue) and a flow's `decide` stage (runs.py: a noul over each finding
before an expensive verifier). Not built, by measurement (E0 on #1722): check-in wakes and the
role or size (no traffic, nothing to save), thread routing (no threads yet).
"""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import re
import shlex
import shutil
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urlparse

from . import console, store

MODES = ("off", "record", "suggest")
MODE_WORDS = {"off": "off (the default)", "record": "record only: asks and records, shows nothing",
              "suggest": "suggest: asks, records and shows the answer"}
# How images ride along, by server: Ollama's top-level `images` (base64), OneJev's `media` items
# that `<image:N>` placeholders in the state name, TypeSafe's `assets` keyed by a placeholder
# (with its TypeSafe-Danger-Zone-Images header). The state names each image the same way in all.
IMAGE_FORMS = ("ollama", "media", "assets")
ENDPOINT = "/v1/systemone"
TIMEOUT_S = 30.0       # a 9B model's first call loads it; a later one is a prefill
STATUS_TIMEOUT_S = 2.0
IMAGE_MAX = 4 << 20    # bytes per image: Ollama's cloud limit, the smallest of the three
TAKES_MAX = 8          # images in one pick (the web app's shortlist)
ERROR_CUT = 160
# What each endpoint takes, by decide.json `images` (and "command"): its question types, the most
# questions a request, the image formats, the most images. Read 2026-12-03 (ARCHITECTURE.md, *The
# decision model*, *What an endpoint takes*): Ollama's schema says `maxProperties: 64` and three
# types; TypeSafe's and OpenRouter's assets are png/jpg/jpeg, with box questions too; OneJev's qev
# names no limit; tureen decide takes eight images and converts them for its host itself. A
# request one can't take is refused, named, before it goes: never sent with a part left out.
QUESTION_TYPES = ("noul", "choice", "score", "box")
TAKES = {
    "ollama": {"types": QUESTION_TYPES[:3], "questions": 64, "formats": ("png", "jpeg", "webp"), "images": None},
    "media": {"types": QUESTION_TYPES[:3], "questions": None, "formats": ("png", "jpeg", "webp"), "images": None},
    "assets": {"types": QUESTION_TYPES, "questions": None, "formats": ("png", "jpeg"), "images": None},
    "command": {"types": QUESTION_TYPES, "questions": None, "formats": ("png", "jpeg", "webp"), "images": 8},
}
SERVER_NAMES = {"ollama": "Ollama", "media": "OneJev's qev serve", "assets": "an assets server (TypeSafe's)"}
LEVELS_MAX = 10        # a score's levels: Ollama's schema, OneJev's MAX_SCORE_LEVELS, tureen decide's
# Ollama's cloud (a url off this machine, or a model tagged `cloud`): 4 images, 8 MiB in all
OLLAMA_CLOUD_IMAGES, OLLAMA_CLOUD_BYTES = 4, 8 << 20
_CLOUD_TAG = re.compile(r"[:-]cloud\Z")
ARG_MAX = 128 << 10    # one argv string on Linux (MAX_ARG_STRLEN): the most a command's --state carries
FORMAT_WORDS = {"png": "PNG", "jpeg": "JPEG", "webp": "WebP"}
last_by: dict = {}     # the host and model the last command's answer reported (record and wb decide ask read it)
_ID = re.compile(r"^[A-Za-z0-9._:#~@+-]{1,96}\Z")  # no "/": a path is text
# Settings' Recommended badge (the owner, 2026-12-03, on #1722): {point: one short reason}, set BY HAND
# from the measurement on #1722 (e.g. {"image-takes": "picked the kept take 9 of 12 in our tests"}),
# never computed at run time; empty, no badge (image picks hold one since the 2026-12-04 measurement). Non-empty, the row's Suggest reads "(recommended)".
# Measured 2026-12-04 (#1722): image picks only. Role choice was measured too and is not recommended
# (#1722, comment 7399871664): no point for it here.
RECOMMENDED: dict[str, str] = {"image-takes": "the model measured picked the human favourite of 4 images 61% of the time (chance 25%) on HPDv2's test set, whose images came from different generators; with close takes from one engine it is nearer chance, so it only orders which take to open first"}
# Where it runs, the user's choice in plain words (decide.json `via`; Settings' Decision model runs on):
# what the setup offer sets up. "gpu" only with a GPU found with GPU_MIN_BYTES; "tureen" only on PATH.
VIAS = ("gpu", "jev", "tureen", "url")
VIA_WORDS = {"gpu": "This GPU (a local decision model)", "jev": "Jev (TypeSafe, hosted)",
             "tureen": "Tureen (tureen decide)", "url": "Another server (URL)"}
TUREEN = "tureen decide"
# a GPU with room for a small decision model: a 4-bit 7-9B and its short window (an educated guess,
# #1722: the open decision models are about that size); unknown memory is never room
GPU_MIN_BYTES = 6 * 10 ** 9


class DecideError(RuntimeError):
    """A one-line reason; never the request's text."""


class DecideBusy(DecideError):
    """Not asked now: a task holds this machine's GPU and the decision model isn't loaded, so
    asking would load it beside (or over) the leased model. A flow's stage passes the item on
    unasked and asks again next time; never `decide_off`."""


def path() -> Path:
    from . import routes
    return routes.path().parent / "decide.json"


def ledger() -> Path:
    return store.home() / "decide.jsonl"


def config() -> dict:
    """decide.json, checked: {} when missing (off); DecideError for a file that can't be read or
    holds what wb can't keep, never read as off or on."""
    p = path()
    try:
        raw = p.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except OSError as e:
        raise DecideError(f"{p} can't be read ({e.strerror or e})") from None
    try:
        doc = json.loads(raw)
    except ValueError:
        raise DecideError(f"{p} isn't JSON: fix or remove it") from None
    if not isinstance(doc, dict):
        raise DecideError(f"{p} isn't a JSON object: fix or remove it")
    if doc.get("mode", "off") not in MODES:
        raise DecideError(f"{p}: mode is one of {', '.join(MODES)}")
    if doc.get("images", "ollama") not in IMAGE_FORMS:
        raise DecideError(f"{p}: images is one of {', '.join(IMAGE_FORMS)}")
    for k in ("url", "model", "provider", "command"):
        if doc.get(k) is not None and not isinstance(doc[k], str):
            raise DecideError(f"{p}: {k} is text")
    if doc.get("command") is not None:
        if doc.get("url"):
            raise DecideError(f"{p}: url or command, not both")
        try:
            command_argv(doc["command"])
        except ValueError as e:
            raise DecideError(f"{p}: command {e}") from None
    if not isinstance(doc.get("hosted", False), bool):
        raise DecideError(f"{p}: hosted is true or false")
    if doc.get("via") is not None and doc["via"] not in VIAS:
        raise DecideError(f"{p}: via is one of {', '.join(VIAS)}")
    t = doc.get("timeout")
    if t is not None and (isinstance(t, bool) or not isinstance(t, (int, float)) or not 0 < t <= 600):
        raise DecideError(f"{p}: timeout is seconds, 0 to 600")
    return doc


def mode() -> str:
    """The mode, "off" when decide.json is missing; DecideError when it can't be read."""
    return config().get("mode", "off")


def mode_or_off() -> tuple[str, str]:
    """(mode, why it is off): a point of use's read, which degrades to off with one line."""
    try:
        return mode(), ""
    except DecideError as e:
        return "off", str(e)


def on_this_machine(url: str) -> bool:
    from . import models
    return models._this_host(urlparse(url).hostname, dns=False)


# --- where it runs, and what is missing (the setup offer, #1722) ---------------------------------

def gpu_room() -> tuple[bool, str]:
    """(This GPU is offered, why not): the GPU budget read fresh (models.budget_devices, hardware.py's
    cards; WB_FAKE_GPU_GB in tests) holds GPU_MIN_BYTES. Unknown is never room, and says so."""
    from . import hardware, models
    try:
        have = models.budget_devices()[0]
    except Exception as e:  # noqa: BLE001 — a models.json gpu_gb that isn't a number, a driver's surprise
        return False, f"the GPU's memory can't be read ({' '.join(str(e).split())[:ERROR_CUT]})"
    if have is None:
        return False, "no GPU found with memory wb can read"
    if have < GPU_MIN_BYTES:
        return False, f"the GPU has {hardware.size(have)}, under the {hardware.size(GPU_MIN_BYTES)} a small decision model needs"
    return True, ""


def tureen_found() -> bool:
    return bool(shutil.which(command_argv(TUREEN)[0]))


def offered() -> tuple[list[str], str]:
    """(the VIAS Settings offers now, why This GPU isn't among them or "")."""
    room, why = gpu_room()
    return [v for v in VIAS if (v != "gpu" or room) and (v != "tureen" or tureen_found())], why


def via(cfg: dict) -> str | None:
    """Where ``cfg`` runs: its `via`, else read from its endpoint (a terminal's `wb decide <mode>
    --url` sets none): a tureen command, a url on this machine (gpu) or off it with assets (jev),
    any other url; None with nothing set (or a command of another program)."""
    if cfg.get("via") in VIAS:
        return cfg["via"]
    if cfg.get("command"):
        try:
            return "tureen" if Path(command_argv(cfg["command"])[0]).name == "tureen" else None
        except ValueError:
            return None
    if url := cfg.get("url"):
        if on_this_machine(url):
            return "gpu"
        return "jev" if cfg.get("images") == "assets" else "url"
    return None


def _set_up_for(v: str, cfg: dict) -> bool:
    """Whether ``cfg``'s endpoint is one for ``v``."""
    if v == "tureen":
        return via({**cfg, "via": None}) == "tureen"
    if not (cfg.get("url") and cfg.get("model")):
        return False
    here = on_this_machine(cfg["url"])
    return here if v == "gpu" else (not here and bool(cfg.get("hosted"))) if v == "jev" else True


def missing(cfg: dict) -> str:
    """What keeps an on decision model from asking, in one line, "" when nothing does (or it is off):
    `wb decide`'s status and the setup offer's test, so a half-set state is never silent."""
    m = cfg.get("mode", "off")
    if m == "off":
        return ""
    v = cfg.get("via")
    if not (cfg.get("command") or cfg.get("url")):
        return f"on, no endpoint: Settings › Decision model runs on (or wb decide {m} --url URL --model NAME)"
    if cfg.get("url") and not cfg.get("model"):
        return f"on, no model: wb decide {m} --model NAME"
    if v and not _set_up_for(v, cfg):
        return f"set to run on {VIA_WORDS[v]}, not set up for it yet: Settings › Decision model runs on"
    return ""


def command_argv(command: str) -> list[str]:
    """decide.json's `command` as an argv, never through a shell (`~` expanded, as images.py's
    engines); ValueError for one that is empty or doesn't split."""
    try:
        argv = [os.path.expanduser(t) for t in shlex.split(command)]
    except ValueError as e:
        raise ValueError(f"doesn't split ({e})") from None
    if not argv:
        raise ValueError("is empty: e.g. \"tureen decide\"")
    return argv


def shown_command(command: str) -> str:
    """A command as wb prints it: its first two words; the rest (a flag could hold a key) as …."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return "(a command that can't be read)"
    return shlex.join(argv[:2]) + (" …" if len(argv) > 2 else "")


def check_url(url: str) -> str:
    """``url`` as the endpoint (`/v1/systemone` added to a bare server root); ValueError for one
    that isn't http(s)."""
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"{url!r}: an http(s) URL, e.g. http://127.0.0.1:11434")
    return url.rstrip("/") + ENDPOINT if u.path in ("", "/") else url


def write(change: dict) -> dict:
    """decide.json with ``change`` merged in (store.edit_config: locked, never over a change made
    meanwhile); every other key kept."""
    def read():
        return dict(config())
    path().parent.mkdir(parents=True, exist_ok=True)
    with store.edit_config(path(), read, "decide") as doc:
        doc.update(change)
    # the operator's log (console.py, 2026-12-06): which keys, and the three that are a choice;
    # never the url, the command or the model's name as typed
    console.say("decide", "config changed", changed=",".join(sorted(map(str, change))), mode=change.get("mode"),
                via=change.get("via"), hosted=change.get("hosted"))
    return config()


def _refused_here(cfg: dict, place, sources=()) -> str:
    """Why ``cfg`` may not be asked here, "" when it may. Hosted, every place whose bytes go out is
    checked (``place``, the cwd when None, and each of ``sources``' directories: an @FILE, an
    image), and a local-only mark that can't be read refuses: never read as unmarked. A command
    counts as this machine: where it sends the request is its own business."""
    if cfg.get("command"):
        try:
            command_argv(cfg["command"])
        except ValueError as e:
            return f"the command {e}"
        return ""
    url = cfg.get("url") or ""
    if not url:
        return "no endpoint: wb decide record --url URL --model NAME (or --command \"tureen decide\")"
    if not cfg.get("model"):
        return "no model: wb decide record --model NAME"
    try:
        check_url(url)
    except ValueError as e:
        return str(e)
    if on_this_machine(url):
        return ""
    if not cfg.get("hosted"):
        return f"{urlparse(url).hostname} is off this machine, and hosted is off (the user's: wb decide hosted on)"
    from . import privacy
    places = [Path(place or Path.cwd()).expanduser()]
    for src in sources:
        src = Path(src).expanduser()
        places.append(src if src.is_dir() else src.resolve().parent)
    for where in places:
        try:
            key = privacy.local_only_place(where)
        except Exception as e:  # commands.json unreadable (RuntimeError) or worse: a refusal, never unmarked
            return f"the local-only marks can't be read ({' '.join(str(e).split())[:ERROR_CUT]}): a hosted decision model isn't asked"
        if key:
            return f"{key} is local-only: a hosted decision model never sees it"
    return ""


def _busy_gpu(url: str, model: str) -> str:
    """Why asking this machine's server now would load the decision model beside a leased one, ""
    when it wouldn't: a task holds the GPU (gpu.json) and the server's Ollama doesn't list the
    model as loaded. A server that isn't Ollama (no /api/ps) holds its own model: asked."""
    from . import models
    try:
        held = models.holders()
    except Exception as e:
        held = {}
        _say_holders(console.err(e))
    else:
        _say_holders("")
    if not held:
        return ""
    u = urlparse(url)
    body = models._get(f"{u.scheme}://{u.netloc}/api/ps")
    loaded = body.get("models") if isinstance(body, dict) else None
    if not isinstance(loaded, list):
        return ""
    if models._matches(model, {x.get("name") for x in loaded if isinstance(x, dict)}):
        return ""
    task = next((h.get("task") for h in held.values() if h.get("task")), None) or "a task"
    return f"{task} holds the GPU and {model} isn't loaded: not asked, so it never evicts the leased model"


_HOLDERS = " holders"  # _SAID's key for gpu.json's holders: no endpoint's host has a space in it


def _say_holders(said: str) -> None:
    """gpu.json's holders unreadable (``said``: console.err of why; "" when they read), in the
    operator's log at NORMAL: with none read the model is asked, and may load beside a leased one
    (2026-12-06). Said when it is news in this process, as _say_reach: every ask of a decide stage
    passes _busy_gpu (runs._decide_pass's item loop), each still answered, so a stage of 60 pending
    items wrote the same line 60 times a pass (the review of 2026-12-06). Once more when the error
    changes, and one line when they read again."""
    if _SAID.get(_HOLDERS, "") == said:
        return
    _SAID[_HOLDERS] = said
    if said:
        console.say("decide", "the GPU's holders can't be read: asked as if none held it", err=said)
    else:
        console.say("decide", "the GPU's holders are read again")


def _read_images(images) -> list[tuple[Path, str, bytes]]:
    """(path, format, bytes) of each image, checked: one that can't be read, is over IMAGE_MAX or
    isn't a whole PNG, JPEG or WebP is a DecideError naming it."""
    from . import images as imgs
    got = []
    for p in images:
        p = Path(p)
        try:
            data = p.read_bytes()
        except OSError as e:
            raise DecideError(f"{p.name}: {e.strerror or e}") from None
        if len(data) > IMAGE_MAX:
            raise DecideError(f"{p.name} is over {IMAGE_MAX >> 20} MiB")
        try:
            kind = imgs.sniff(data)
        except ValueError as e:
            raise DecideError(f"{p.name}: {e}") from None
        if not kind:
            raise DecideError(f"{p.name} isn't a PNG, JPEG or WebP image")
        got.append((p, kind[0], data))
    return got


def endpoint(cfg: dict) -> str:
    """The key of TAKES that ``cfg`` asks: "command", or its `images` form (the server's kind)."""
    return "command" if cfg.get("command") else cfg.get("images", "ollama")


def _ollama_cloud(cfg: dict) -> bool:
    """An Ollama request its cloud answers: a url off this machine, or a model tagged `cloud`
    (`<name>:<size>-cloud`, run by a local Ollama on its cloud)."""
    return endpoint(cfg) == "ollama" and (not on_this_machine(cfg.get("url") or "")
                                          or bool(_CLOUD_TAG.search(cfg.get("model") or "")))


def _fits(cfg: dict, questions: dict, imgs: list) -> str:
    """Why the endpoint ``cfg`` names can't take this request whole, "" when it can: a question type
    it doesn't take, more questions or images than it takes, a score past LEVELS_MAX levels, an
    image format it refuses (wb converts none). One line naming what and why; never a part dropped."""
    kind = endpoint(cfg)
    takes = TAKES[kind]
    where = SERVER_NAMES.get(kind) or Path(command_argv(cfg["command"])[0]).name
    for name, q in questions.items():
        t = q.get("type") if isinstance(q, dict) else None
        if t not in takes["types"]:
            return f"question {name!r} is a {t} question, which {where} doesn't take ({', '.join(takes['types'])})"
        if t == "score" and isinstance(q.get("criteria"), list) and len(q["criteria"]) > LEVELS_MAX:
            return f"question {name!r} has {len(q['criteria'])} levels: a score takes at most {LEVELS_MAX}"
    if takes["questions"] and len(questions) > takes["questions"]:
        return f"{len(questions)} questions, and {where} takes at most {takes['questions']} a request"
    for p, fmt, _ in imgs:
        if fmt not in takes["formats"]:
            words = " or ".join(FORMAT_WORDS[f] for f in takes["formats"])
            return f"{p.name} is {FORMAT_WORDS[fmt]}, and {where} takes only {words} (wb converts no images)"
    most = takes["images"]
    if _ollama_cloud(cfg):
        most = OLLAMA_CLOUD_IMAGES
        if sum(len(d) for *_, d in imgs) > OLLAMA_CLOUD_BYTES:
            return f"the images are over {OLLAMA_CLOUD_BYTES >> 20} MiB in all, the most Ollama's cloud takes"
        where = "Ollama's cloud"
    if most and len(imgs) > most:
        return f"{len(imgs)} images, and {where} takes at most {most} a request"
    return ""


def _named(imgs: list, form: str) -> tuple[dict, dict]:
    """(how the state names each image, the request's image keys) in ``form``: every image is named
    in the state (an assets server refuses an asset the state doesn't name)."""
    raw = [(fmt, base64.b64encode(data).decode()) for _, fmt, data in imgs]
    if not raw:
        return {}, {}
    if form == "media":
        return ({f"image {i + 1}": f"<image:{i + 1}>" for i in range(len(raw))},
                {"media": [{"type": "image", "data": b} for _, b in raw]})
    if form == "assets":
        holes = [f"img-{uuid.uuid4().hex}" for _ in raw]
        return ({f"image {i + 1}": h for i, h in enumerate(holes)},
                {"assets": {h: {"type": "image", "format": "jpg" if fmt == "jpeg" else fmt, "data_base64": b}
                            for h, (fmt, b) in zip(holes, raw)}})
    return ({f"image {i + 1}": f"the attached image {i + 1}" for i in range(len(raw))},
            {"images": [b for _, b in raw]})


def _server_said(body: bytes) -> str:
    """A server's own error message, one line, cut: never the request."""
    try:
        doc = json.loads(body)
    except ValueError:
        return ""
    msg = doc.get("error") if isinstance(doc, dict) else None
    if msg is None and isinstance(doc, dict) and isinstance(doc.get("detail"), list) and doc["detail"]:
        msg = (doc["detail"][0] or {}).get("msg") if isinstance(doc["detail"][0], dict) else None
    elif msg is None and isinstance(doc, dict):
        msg = doc.get("detail")
    return " ".join(str(msg).split())[:ERROR_CUT] if isinstance(msg, str) else ""


_CLOCK = time.monotonic  # bound now: a test that patches time.monotonic with a list of answers loses none to a line


def _say_ask(say, text: str, began: float, seen: dict, state, questions, images, **more) -> None:
    """One ask in the operator's log (console.py, 2026-12-06): where it went (a url's host and
    path, never its userinfo or query; a command's first two words, as shown_command), the model's
    name, the HTTP status or the exit status, the milliseconds, and the request as counts and a
    size. Never the state, a question's text, an image, the server's answer or its error's words."""
    try:
        counts = {"questions": len(questions), "images": len(images)}
    except TypeError:
        counts = {}
    say("decide", text, **{**seen, **counts, "state": console.size(state),
                           "ms": round((_CLOCK() - began) * 1000), **more})


def _url_seen(url: str) -> dict:
    """{host, path} of an endpoint for a line of the log: host[:port], never the userinfo netloc
    carries, and the path without its query."""
    try:
        u = urlparse(url)
        return {"host": (u.hostname or "") + (f":{u.port}" if u.port else ""), "path": u.path}
    except ValueError:
        return {}


def ask(state: str, questions: dict, images=(), timeout: float | None = None, place=None,
        cfg: dict | None = None, sources=()) -> dict:
    """The answers, keyed as ``questions``, from the configured model; DecideError with one line
    for a refusal (no endpoint, off the machine without hosted, a local-only place among ``place``,
    the images and ``sources``, the files the state was read from), an unreachable server, a
    broken answer, or one of another shape; DecideBusy when a leased GPU would load it; and for a
    request the endpoint can't take whole (_fits), never sent with a part left out. Through
    models._open (this machine direct, no HTTP proxy), or the configured command (_ask_command).
    Every ask passes here, so here is its line in the operator's log (_say_ask): VERBOSE when it
    was answered or not asked for a leased GPU, NORMAL when it failed or was refused."""
    seen: dict = {}
    began = _CLOCK()
    try:
        answers = _ask(state, questions, images, timeout, place, cfg, sources, seen)
    except DecideBusy:
        _say_ask(console.detail, "not asked: a task holds the GPU and the model isn't loaded", began, seen,
                 state, questions, images)
        raise
    except DecideError:
        _say_ask(console.say, "ask failed", began, seen, state, questions, images)
        raise
    except Exception as e:  # noqa: BLE001 — said and raised on: its type alone (a message can quote the request)
        _say_ask(console.say, "ask failed", began, seen, state, questions, images, err=type(e).__name__)
        raise
    if console.verbose():
        _say_ask(console.detail, "asked", began, seen, state, questions, images)
    return answers


def _ask(state, questions: dict, images, timeout, place, cfg, sources, seen: dict) -> dict:
    """ask's work. ``seen``: what its line in the log may say, filled as it goes (`why`: wb's own
    word for how it failed, never the DecideError's text, which can quote the server)."""
    from . import models
    cfg = config() if cfg is None else cfg
    last_by.clear()
    if why := _refused_here(cfg, place, (*images, *sources)):
        seen["why"] = "refused here"
        raise DecideError(why)
    if cfg.get("command"):  # this machine's, and not an Ollama wb can read: asked, as a server that isn't
        seen["via"] = "command"
        imgs = _read_images(images)
        if why := _fits(cfg, questions, imgs):
            seen["why"] = "the endpoint can't take it"
            raise DecideError(why)
        return _ask_command(cfg, state, questions, imgs, float(timeout or cfg.get("timeout") or TIMEOUT_S), seen)
    url = check_url(cfg["url"])
    seen.update(via="url", **_url_seen(url), model=cfg.get("model"))
    if on_this_machine(url) and (why := _busy_gpu(url, cfg["model"])):
        raise DecideBusy(why)
    imgs = _read_images(images)
    if why := _fits(cfg, questions, imgs):
        seen["why"] = "the endpoint can't take it"
        raise DecideError(why)
    named, extra = _named(imgs, cfg.get("images", "ollama"))
    body = {"model": cfg["model"], "state": {"text": state, "images": named} if named else state,
            "questions": questions, **extra}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    if "assets" in extra:  # TypeSafe's docs: for assets or box questions (a box comes with its image)
        req.add_header("TypeSafe-Danger-Zone-Images", "true")
    if cfg.get("provider") and not on_this_machine(url):
        if key := models.auth_key(cfg["provider"]):
            console.secret(key)  # by value from now on: no line of this process may carry it
            req.add_header("Authorization", f"Bearer {key}")
    host = urlparse(url).netloc
    try:
        with models._open(req, timeout=float(timeout or cfg.get("timeout") or TIMEOUT_S)) as r:
            raw = r.read()
            seen["status"] = getattr(r, "status", None)
    except urllib.error.HTTPError as e:
        seen.update(status=e.code, why="an HTTP error")  # the status: never the body's words
        try:
            said = _server_said(e.read() or b"")
        except (OSError, http.client.HTTPException):
            said = ""
        raise DecideError(f"{host} answered HTTP {e.code}" + (f": {said}" if said else "")) from None
    except (OSError, ValueError) as e:  # refused, timed out, a bad URL
        why = getattr(e, "reason", None) or e
        seen.update(why="unreachable",
                    err=console.err(why) if isinstance(why, BaseException) else console.foreign(why, 80))
        raise DecideError(f"{host} unreachable ({' '.join(str(why).split())[:ERROR_CUT]})") from None
    except http.client.HTTPException as e:
        # not an OSError: a non-HTTP answer (BadStatusLine: the url names another port) or a body
        # cut short (IncompleteRead: the server killed mid-answer) went up through the run's
        # driver as its crash and out of wb image pick as a traceback (the #1722 review, 2026-12-03)
        seen.update(why="a broken answer", err=type(e).__name__)
        raise DecideError(f"{host} sent a broken answer ({type(e).__name__})") from None
    try:
        answers = json.loads(raw)["answers"]
    except (ValueError, KeyError, TypeError):
        seen["why"] = "no answers"
        raise DecideError(f"{host} sent no answers") from None
    if not isinstance(answers, dict) or any(not isinstance(answers.get(q), dict) for q in questions):
        seen["why"] = "not every question answered"
        raise DecideError(f"{host} didn't answer every question")
    return answers


# --- a command that speaks it: tureen decide's flags and --json events ---------------------------

def _command_question(prog: str, name: str, q: dict) -> list[str]:
    """One question as tureen decide's flags: `--question=NAME=TYPE[:a,b]` and `--criteria=NAME=TEXT`.
    Its `criteria` is what is asked (our `instructions`); a choice's options and a score's levels
    ride after the colon. A description no flag carries (a choice option's, a noul outcome's) is
    written into the criteria text, never dropped; what can't be carried at all (a comma in an option
    or level, an `=` in a name) is a DecideError saying so."""
    if not name or name != name.strip() or "=" in name:
        raise DecideError(f"question {name!r}: {prog}'s --question takes a name with no '=' or edge spaces")
    t, crit = q.get("type"), q.get("criteria")
    told = [str(q["instructions"]).strip()] if str(q.get("instructions") or "").strip() else []
    head = f"{name}={t}"
    if t == "choice":
        if not isinstance(crit, dict) or not crit:
            raise DecideError(f"question {name!r}: a choice names its options in criteria")
        for k in crit:
            if not k or "," in k or k != k.strip():
                raise DecideError(f"question {name!r}: option {k!r} can't go after {prog}'s colon "
                                  "(no commas or edge spaces)")
        head += ":" + ",".join(crit)
        if said := [f"{k}: {v}" for k, v in crit.items() if v not in (None, "") and str(v) != k]:
            told.append("The options: " + "; ".join(said) + ".")
    elif t == "score":
        if not isinstance(crit, list) or not crit or not all(isinstance(x, str) and x.strip() for x in crit):
            raise DecideError(f"question {name!r}: a score lists its levels, lowest first, in criteria")
        if any("," in x for x in crit):
            raise DecideError(f"question {name!r}: a level holds a comma, which {prog}'s --question can't carry")
        head += ":" + ",".join(x.strip() for x in crit)
    elif t == "noul" and isinstance(crit, dict):
        if set(crit) - {"true", "false"}:
            raise DecideError(f"question {name!r}: a noul's criteria describe only true and false")
        if said := [f"{'Yes' if k == 'true' else 'No'} means: {v}" for k, v in crit.items() if v not in (None, "")]:
            told.append("; ".join(said) + ".")
    elif crit not in (None, {}, [], ""):
        raise DecideError(f"question {name!r}: a {t} question's criteria have no flag in {prog}")
    return [f"--question={head}"] + ([f"--criteria={name}={' '.join(told)}"] if told else [])


def _command_answer(prog: str, name: str, a) -> dict:
    """tureen's answer to one question (`{type, answer, confidence, probabilities, legend, box}`) in
    the wire shape the rest of wb reads (`{type, noul|choice|score|box, …}`); a refusal, a missing
    or invalid answer is a DecideError naming the question."""
    if not isinstance(a, dict):
        raise DecideError(f"{prog} didn't answer {name!r}")
    t = a.get("type")
    words = {"refusal": "was refused", "missing": "wasn't answered", "invalid": "got no valid answer"}
    if t in words:
        raise DecideError(f"{prog}: question {name!r} {words[t]}")
    out = {"type": t, t: a.get("box") if t == "box" else a.get("answer")}
    for k in ("probabilities", "legend", "confidence"):
        if a.get(k) is not None:
            out[k] = a[k]
    return out


def _ask_command(cfg: dict, state, questions: dict, imgs: list, timeout: float, seen: dict | None = None) -> dict:
    """The answers from decide.json's `command`, run with media.run_group (its group killed after,
    or past ``timeout``) and our questions as its flags; its `--json` events read for the closing
    RUN_FINISHED (`result.structured.answers`) or RUN_ERROR. The host and model it reports go in
    ``last_by``. Every failure one line (DecideError). ``seen``: ask's, for its line in the
    operator's log: the command's first two words (the rest of the argv is the state and the
    questions' text), its exit status, wb's word for how it failed."""
    from . import media
    seen = {} if seen is None else seen
    argv = command_argv(cfg["command"])
    prog = Path(argv[0]).name
    seen.update(cmd=console.argv(argv[:2]), model=cfg.get("model"))
    if imgs:
        state = json.dumps({"text": state, "images": {f"image {i + 1}": f"the attached image {i + 1}"
                                                     for i in range(len(imgs))}}, ensure_ascii=False)
    elif not isinstance(state, str):
        state = json.dumps(state, ensure_ascii=False)
    if len(state.encode()) > ARG_MAX - 16:
        raise DecideError(f"the state is {len(state.encode()) >> 10} KiB, over the {ARG_MAX >> 10} KiB "
                          f"one argument to {prog} carries")
    argv += ["--json", f"--state={state}"]
    for name, q in questions.items():
        argv += _command_question(prog, name, q)
    argv += [f"--image={p}" for p, _, _ in imgs]
    if cfg.get("model"):
        argv.append(f"--model={cfg['model']}")
    try:
        r = media.run_group(argv, timeout, src=None,  # its outcome is `decide asked`'s (seen)
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    except FileNotFoundError:
        seen["why"] = "not on PATH"
        raise DecideError(f"{argv[0]} isn't on PATH (decide.json's command)") from None
    except subprocess.TimeoutExpired:
        seen["why"] = "timed out"
        raise DecideError(f"{prog} took over {timeout:.0f} s") from None
    except OSError as e:
        seen.update(why="can't run", err=console.err(e))
        raise DecideError(f"{prog} can't run ({e.strerror or e})") from None
    seen["exit"] = r.returncode
    closing = None
    for line in (r.stdout or b"").decode(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") in ("RUN_FINISHED", "RUN_ERROR"):
            closing = ev
    if r.returncode or (closing or {}).get("type") == "RUN_ERROR":
        said = (closing or {}).get("message") if (closing or {}).get("type") == "RUN_ERROR" else None
        if not said:
            tail = (r.stderr or b"").decode(errors="replace").strip().splitlines()
            said = tail[-1].removeprefix(f"{prog}:").strip() if tail else ""
        said = " ".join(str(said).split())[:ERROR_CUT]
        seen["why"] = "the command failed"
        raise DecideError(f"{prog} exited {r.returncode}" + (f": {said}" if said else ""))
    result = (closing or {}).get("result")
    found = (result.get("structured") or {}).get("answers") if isinstance(result, dict) else None
    if not isinstance(found, dict):
        seen["why"] = "no answers"
        raise DecideError(f"{prog} sent no answers")
    answers = {name: _command_answer(prog, name, found.get(name)) for name in questions}
    model = (result.get("structured") or {}).get("model") or result.get("model")
    host = result.get("host")
    # its text names the host as the user does ("<model> on <host> answered …"); the id otherwise
    if isinstance(model, str) and isinstance(result.get("text"), str) and result["text"].startswith(f"{model} on "):
        host = result["text"][len(model) + 4:].partition(" answered")[0] or host
    last_by.update({k: str(v)[:96] for k, v in (("model", model), ("host", host)) if isinstance(v, str) and v})
    return answers


def reachable(cfg: dict) -> str:
    """"reachable", or why not, from one short GET of the server's root: any HTTP answer is a
    server there; for a command, whether its program is on PATH (nothing is run)."""
    from . import models
    if cfg.get("command"):
        try:
            prog = command_argv(cfg["command"])[0]
        except ValueError as e:
            return f"the command {e}"
        return "on PATH" if shutil.which(prog) else f"{prog} isn't on PATH"
    url = cfg.get("url")
    if not url:
        return "no endpoint"
    try:
        u = urlparse(check_url(url))
    except ValueError as e:
        return str(e)
    if not on_this_machine(url) and not cfg.get("hosted"):
        return "off this machine, hosted off: not asked"
    began = _CLOCK()
    try:
        with models._open(f"{u.scheme}://{u.netloc}/", timeout=STATUS_TIMEOUT_S) as r:
            return _say_reach(url, began, "reachable", status=getattr(r, "status", None))
    except urllib.error.HTTPError as e:
        return _say_reach(url, began, "reachable", status=e.code)
    except (OSError, ValueError) as e:
        why = getattr(e, "reason", None) or e
        return _say_reach(url, began, f"unreachable ({' '.join(str(why).split())[:ERROR_CUT]})",
                          err=console.err(why) if isinstance(why, BaseException) else console.foreign(why, 80))
    except http.client.HTTPException as e:  # something answers there, not as HTTP
        return _say_reach(url, began, f"unreachable (a broken answer: {type(e).__name__})", err=type(e).__name__)


# what this process said last of an endpoint's status check (_say_reach, by host) and of gpu.json's
# holders (_say_holders, _HOLDERS): a line when it is news, never one a look or an ask
_SAID: dict = {}


def _say_reach(url: str, began: float, answer: str, **more) -> str:
    """reachable's ``answer``, handed back as it is, and its GET in the operator's log (console.py,
    2026-12-06) at VERBOSE: the host, `/`, the status and milliseconds, said when it is news of
    that host in this process and not at every look (Settings asks each time it is drawn)."""
    if console.verbose():
        host, word = _url_seen(url).get("host", ""), answer.split(" ", 1)[0]
        if _SAID.get(host) != word:
            if len(_SAID) >= 64:
                _SAID.clear()
            _SAID[host] = word
            console.detail("decide", f"status check: {word}", host=host, path="/",
                           ms=round((_CLOCK() - began) * 1000), **more)
    return answer


def shown_url(url: str) -> str:
    """``url`` as wb prints it: scheme, host, port and path; never a userinfo or a query, which can
    hold a key."""
    try:
        u = urlparse(url)
        host = u.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        port = f":{u.port}" if u.port else ""
    except ValueError:
        return "(a url that can't be read)"
    return f"{u.scheme}://{host}{port}{u.path}"


# --- the ledger: hashes, ids, choices and probabilities; never the user's text -------------------

def key_of(*parts) -> str:
    return hashlib.sha256("\0".join(map(str, parts)).encode()).hexdigest()[:16]


def _plain(v):
    """A ledger value: a number, a bool, None, or an id; any other text hashed."""
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return v if _ID.match(v) else "h:" + key_of(v)
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v][:64]
    if isinstance(v, dict):
        return {(k if _ID.match(str(k)) else "h:" + key_of(k)): _plain(x) for k, x in list(v.items())[:64]}
    return "h:" + key_of(v)


def probabilities(answer: dict) -> dict:
    p = answer.get("probabilities") if isinstance(answer, dict) else None
    return {str(k): float(v) for k, v in p.items() if isinstance(v, (int, float)) and not isinstance(v, bool)} \
        if isinstance(p, dict) else {}


def record(point: str, key: str, answer: dict, extra: dict | None = None) -> dict:
    """A decision in the ledger: its point, key, the model's pick (extra's `pick`, else the
    answer's choice) and probability, the probabilities by option (no legend: that is text)."""
    extra = dict(extra or {})
    probs = probabilities(answer)
    pick = extra.pop("pick", None) or answer.get("choice")
    p = answer.get("noul") if isinstance(answer.get("noul"), (int, float)) else probs.get(str(pick))
    cfg = config()
    row = _plain({"ts": store.now(), "kind": "decision", "point": point, "key": key, "mode": cfg.get("mode", "off"),
                  "pick": pick, "p": p, **({"probs": probs} if probs else {}), **extra})
    # the model's name as the user set it (`org/name` too): the config's, never the user's text; a
    # command's, the model and host it reported answering (last_by), as its config names them
    by = dict(last_by)
    last_by.clear()
    out = store.append_jsonl(ledger(), {**row, "model": by.get("model") or str(cfg.get("model") or "")[:96] or None,
                                        **({"by": by} if by else {})})
    if console.verbose():
        # what it ranked, as the ledger has it (_plain: ids, hashes, numbers; the takes as a count)
        takes = row.get("takes")
        console.detail("decide", "ranked", point=row.get("point"), key=row.get("key"), pick=row.get("pick"),
                       p=row.get("p"), mode=row.get("mode"), options=len(row.get("probs") or ()) or None,
                       takes=len(takes) if isinstance(takes, list) else None,
                       **{k: row[k] for k in ("run", "stage", "threshold", "dropped") if k in row})
    return out


def outcome(point: str, key: str, actual) -> dict:
    """The real result of decision ``key`` at ``point``: agreement reads it back."""
    row = _plain({"ts": store.now(), "kind": "outcome", "point": point, "key": key, "actual": actual})
    out = store.append_jsonl(ledger(), row)
    console.detail("decide", "outcome", point=row.get("point"), key=row.get("key"), actual=row.get("actual"))
    return out


def rows() -> list[dict]:
    return [r for r in store.read_jsonl(ledger())[0] if isinstance(r, dict)]


def agreement() -> dict:
    """{point: {"decisions", "graded", "agreed", "picks"}}: each key's newest decision, its newest
    outcome against its pick (the same question asked again counts once, as last answered).
    `picks`: {pick: {"decisions", "graded", "outcomes": {actual: n}}}, for a point whose outcome
    isn't a pick (a flow's: the verifier's `confirmed` or `refuted`, never "was it a duplicate"),
    where `agreed` means nothing and `wb decide` prints these instead."""
    got: dict = {}
    last: dict = {}
    pick: dict = {}
    for r in rows():
        k = (r.get("point"), r.get("key"))
        if r.get("kind") == "outcome":
            last[k] = r.get("actual")
        elif r.get("kind") == "decision":
            pick[k] = r.get("pick")
    for (point, key), p in pick.items():
        g = got.setdefault(point, {"decisions": 0, "graded": 0, "agreed": 0, "picks": {}})
        by = g["picks"].setdefault(str(p), {"decisions": 0, "graded": 0, "outcomes": {}})
        g["decisions"] += 1
        by["decisions"] += 1
        if (point, key) in last:
            g["graded"] += 1
            g["agreed"] += last[(point, key)] == p
            by["graded"] += 1
            by["outcomes"][str(last[(point, key)])] = by["outcomes"].get(str(last[(point, key)]), 0) + 1
    return got


# --- point A: the takes of a generated batch ----------------------------------------------------

def take_id(p) -> str:
    return key_of(Path(p).resolve())


def pick_takes(files: list, brief: str, place=None) -> tuple[str, list[tuple[float, Path]], str]:
    """(mode, takes ranked best first as (probability, path), why it fell back): asked only in
    record and suggest; off, or the model unreachable, the takes as given with no probability
    (None) and the one line why."""
    files = [Path(f) for f in files]
    m, why = mode_or_off()
    if m == "off":
        return "off", [(None, f) for f in files], why
    if len(files) < 2:
        return m, [(None, f) for f in files], "one take: nothing to rank"
    opts = {f"take{i + 1}": f"image {i + 1}" for i in range(len(files))}
    q = {"pick": {"type": "choice", "instructions": "Which image fits the brief best: its subject, style, "
                  "composition and the use it names?", "criteria": opts}}
    t0 = time.time()
    try:
        ans = ask(f"The brief:\n{brief}", q, images=files, place=place)["pick"]
    except DecideError as e:
        return m, [(None, f) for f in files], str(e)
    except Exception as e:  # noqa: BLE001 — a bug of ours or the server's: the takes as they are, never a traceback
        return m, [(None, f) for f in files], f"the decision model failed ({type(e).__name__})"
    probs = probabilities(ans)
    ids = [take_id(f) for f in files]
    by = {ids[i]: probs.get(f"take{i + 1}", 0.0) for i in range(len(files))}
    choice = ans.get("choice")
    pick = ids[int(choice[4:]) - 1] if isinstance(choice, str) and choice[4:].isdigit() \
        and 1 <= int(choice[4:]) <= len(files) else max(by, key=by.get)
    try:
        record("image", key_of(brief, *sorted(ids)), {"probabilities": by}, {"pick": pick, "takes": ids,
                                                                      "ms": round((time.time() - t0) * 1000)})
    except (OSError, DecideError) as e:
        # the ledger is a measurement: never the pick's failure
        console.detail("decide", "pick not recorded", takes=len(ids), err=console.err(e))
    ranked = sorted(((by[ids[i]], f) for i, f in enumerate(files)), key=lambda x: -x[0])
    return m, ranked, ""


def kept_image(p) -> dict | None:
    """The outcome of the newest image decision whose takes include ``p``, the take kept (`wb
    image kept`, the web app's Keep); None when no decision had it, or decide is off (off writes
    nothing)."""
    if mode_or_off()[0] == "off":
        return None
    tid = take_id(p)
    for r in reversed(rows()):
        if r.get("kind") == "decision" and r.get("point") == "image" and tid in (r.get("takes") or ()):
            out = outcome("image", r["key"], tid)
            return {**out, "pick": r.get("pick")}
    return None
