"""Local video generation, art-directed by Claude: one more generator kind beside images and audio.

Claude writes the brief, `wb video` has a video model of the user's make a few candidates, and
checks each one in the ways Claude can: its length and size against the ones asked for, measured by
ffprobe when it is here, and a strip of frames across the clip (ffmpeg) that Claude looks at as it
looks at an image. Claude keeps its best by those and says which; the user watches first only when
Asking first asks about media-picks (#1720). The clip it keeps goes into the project, committed like any other change. Every clip gets
a .json sidecar with its prompt, seed, length, size and engine, so it can be made again.

Engines are described in ~/.config/workbench/videos.json (`$WB_VIDEOS`), name -> entry, shaped
like images.json. Command engines only, to start (#1652, 2026-11-28: a video server's API is
nothing like a standard yet):
  {"command": "<argv template>"}   placeholders {prompt} {out} {seconds} {width} {height} {seed}
plus optional "format" (the container the engine writes, which {out}'s suffix says: mp4, the
default, webm, mov, mkv or gif), "seconds" (the default length, else 5), "size" (the default
WIDTHxHEIGHT, else 1280x720), "label", "notes" (licence, what it is good at: shown to Claude),
"timeout" (s, default 3600), "gpu" (false: not this machine's GPU). The first entry is the
default, unless "default": "<engine name>" names another (`wb video --default NAME`). No model is
named here: the user installs one and describes it.

A generation on the GPU holds the GPU lock and first unloads the coding models, as `wb image` does
(media.turns); a command engine exits when it's done, so its memory is free again.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import console, media, store

PLACEHOLDERS = ("prompt", "out", "seconds", "width", "height", "seed")
FORMATS = {"mp4": ".mp4", "webm": ".webm", "mov": ".mov", "mkv": ".mkv", "gif": ".gif", "avi": ".avi"}
DEFAULT_SECONDS = 5
DEFAULT_SIZE = (1280, 720)
FRAMES = 4  # the frames in a clip's strip: its first, then evenly across it
SIZE_RE = re.compile(r"^(\d+)x(\d+)$")


def config_path() -> Path:
    return Path(os.environ.get("WB_VIDEOS") or Path.home() / ".config/workbench/videos.json")


def engines() -> dict[str, dict]:
    """videos.json's engines: the user's own, which every-engine loops read (wb scout). A pick reads
    pickable()."""
    return media.load(config_path())


def pickable() -> dict[str, dict]:
    """Every engine a run or a role can pick: the user's own, then each online service's video
    models ("<service>/<model>", services.engines; 2026-12-04), a local name winning."""
    from . import services
    have = engines()
    return {**have, **{k: v for k, v in services.engines("video").items() if k not in have}}


def ready(e: dict) -> str:
    """'' when the engine can run, else why not."""
    if e.get("url") and not e.get("command"):
        return "not usable: a video engine is a command for now (no url engines yet)"
    # a hand-written list or object there raised TypeError in the membership test, a traceback out
    # of wb video --list, wb scout and wb route (#596's kind; the #1652 review, 2026-11-28)
    if "format" in e and not (isinstance(e["format"], str) and e["format"] in FORMATS):
        return f"not usable: format must be one of {', '.join(FORMATS)}"
    if "size" in e and not (isinstance(e["size"], str) and SIZE_RE.match(e["size"])):
        return "not usable: size must be WIDTHxHEIGHT, e.g. 1280x720"
    return media.ready(e, base=config_path().parent)


def engine(name: str | None) -> tuple[str, dict]:
    have = pickable()
    if not have:
        raise KeyError(f"no video engine: describe one in {config_path()}")
    if name is None:
        name = default_name(have)
        if name is None:  # only services' models, none the default: a paid one is never taken unasked
            raise KeyError("no default video engine: name one with --engine (wb video --list)")
    if name not in have:
        raise KeyError(f"no video engine {name!r} (have: {media.have_said(have)})")
    return name, have[name]


def default_name(have: dict[str, dict]) -> str | None:
    """The engine `wb video` runs without --engine: videos.json's "default" (a service's model too),
    else the first of the user's own; never a service's model unnamed."""
    named = media.named_default(config_path(), "default")
    return named if named in have else next((k for k, e in have.items() if not media.is_service(e)), None)


def set_default(name: str) -> str:
    """`wb video --default NAME`: videos.json's "default", the line saying so."""
    have = pickable()
    if name not in have:
        raise KeyError(f"no video engine {name!r} (have: {media.have_said(have)})" if have
                       else f"no video engine: describe one in {config_path()}")
    media.set_default(config_path(), "default", name)
    return f"default video engine: {name}"


def choices() -> dict:
    """`wb models --json`'s media.video (Settings' Video engine row and a role's generator
    choices, #1652): the default and each engine, with whether it needs this GPU; a service's model
    with its service, label and price (media.choice)."""
    have = pickable()
    return {"default": default_name(have), "engines": [media.choice(k, e) for k, e in have.items()]}


def lines(services: bool = True) -> list[str]:
    """Each engine for `wb video --list` and `wb scout`: whether it's ready, its notes; with
    ``services`` (--list, not scout) each online service's video models after them (services.lines)."""
    from . import services as svc
    out, have = [], engines()
    marked = media.named_default(config_path(), "default")
    for name, e in have.items():
        why = ready(e)
        out.append(f"  {name}{' (default)' if name == marked else ''}{'' if media.on_gpu(e) else ' (off the GPU)'}: "
                   f"{str(e.get('label') or e.get('command') or e.get('url') or '')[:60]}"
                   f" · {'ready' if not why else why}"
                   + media.online_mark(e)
                   + (f"\n    {e['notes']}" if e.get("notes") else
                      "\n    licence: not noted (check it, then put it in notes)"))
    return out + (svc.lines("video", {marked} if marked else set()) if services else [])


def size_of(e: dict, size: tuple[int, int] | None) -> tuple[int, int]:
    if size:
        return size
    m = SIZE_RE.match(str(e.get("size") or ""))
    return (int(m.group(1)), int(m.group(2))) if m else DEFAULT_SIZE


# --- what a file holds --------------------------------------------------------------------------

def kind(path: Path) -> str | None:
    """The container a file's first bytes say it is (a FORMATS key), or None: an engine that wrote
    an HTML error page or a log is never published as a clip (images' #744, audio's #592)."""
    with open(path, "rb") as f:
        head = f.read(64)
    if head[4:8] == b"ftyp":
        return "mov" if head[8:12] == b"qt  " else "mp4"
    if head.startswith(b"\x1aE\xdf\xa3"):
        return "webm" if b"webm" in head else "mkv"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"AVI ":
        return "avi"
    return None


def _exe(name: str) -> str | None:
    """ffprobe or ffmpeg on PATH, or None: never required, each check said missing instead."""
    return shutil.which(name)


def _run(name: str, *args: str, timeout: int = 300) -> subprocess.CompletedProcess | None:
    """ffprobe or ffmpeg with ``args``, or None without one. Every one of the video checks passes
    here: its line in the operator's log (2026-12-06) is VERBOSE with its exit status and
    milliseconds, and NORMAL when it timed out or could not run, which the checks then read as the
    program missing. Never its arguments (a clip's path is named after the prompt) nor its output."""
    exe = _exe(name)
    if not exe:
        return None
    t0 = media._CLOCK()
    try:
        r = subprocess.run([exe, "-hide_banner", *args], capture_output=True, stdin=subprocess.DEVNULL,
                           encoding="utf-8", errors="replace", timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        console.say("media", f"{name} did not run: read as no {name}", why=console.err(e), ms=media._ms(t0))
        return None
    console.detail("media", f"child: {name}", exit=r.returncode, ms=media._ms(t0))
    return r


def _rate(text) -> float | None:
    try:
        num, _, den = str(text).partition("/")
        v = float(num) / float(den or 1)
    except (ValueError, ZeroDivisionError):
        return None
    return round(v, 3) if v > 0 else None


def probe(path: Path) -> dict | None:
    """What ffprobe measures of a clip: {duration, width, height, fps, frames, codec}, or
    {"unreadable": why} when ffprobe can't read a video stream in it; None with no ffprobe."""
    r = _run("ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height,avg_frame_rate,nb_frames,codec_name:format=duration", "-of", "json", str(path))
    if r is None:
        return None
    try:
        doc = json.loads(r.stdout or "{}")
    except ValueError:
        doc = {}
    stream = (doc.get("streams") or [None])[0] if isinstance(doc, dict) else None
    if r.returncode or not isinstance(stream, dict) or not stream.get("width"):
        said = " ".join((r.stderr or "").split())[:200]
        return {"unreadable": "ffprobe finds no video stream" + (f" ({said})" if said else "")}
    found: dict = {"width": int(stream["width"]), "height": int(stream.get("height") or 0),
                   "fps": _rate(stream.get("avg_frame_rate")), "codec": stream.get("codec_name")}
    try:
        found["duration"] = round(float((doc.get("format") or {}).get("duration")), 2)
    except (TypeError, ValueError):
        found["duration"] = None
    try:
        found["frames"] = int(stream.get("nb_frames"))
    except (TypeError, ValueError):
        pass
    return found


def strip(path: Path, png: Path, duration: float | None) -> bool:
    """A picture of the clip for Claude to look at: FRAMES frames across it, side by side (the first
    frame first), or the first frame alone when it is too short to say or the strip fails. False
    with no ffmpeg."""
    if duration and duration > 0.2:
        r = _run("ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf",
                 f"fps={FRAMES / duration:.6f},scale=320:-2,tile={FRAMES}x1", "-frames:v", "1", "-y", str(png))
        if r is None:
            return False
        if r.returncode == 0 and png.is_file() and png.stat().st_size:
            return True
    r = _run("ffmpeg", "-nostdin", "-v", "error", "-i", str(path), "-vf", "scale=640:-2", "-frames:v", "1",
             "-y", str(png))
    return bool(r and r.returncode == 0 and png.is_file() and png.stat().st_size)


def summary(found: dict, seconds: float, size: tuple[int, int]) -> str:
    """One line of checks, for Claude."""
    if found.get("measured") is None:
        return "length and size unchecked: no ffprobe"
    m = found["measured"]
    bits = []
    if m.get("duration") is not None:
        d = m["duration"]
        bits.append(f"{d:g} s" + (f" (asked {seconds:g}{', cut short' if d < 0.8 * seconds else ''})"
                                  if abs(d - seconds) > 0.25 else ""))
    else:
        bits.append("length unknown")
    bits.append(f"{m['width']}x{m['height']}" + ("" if (m["width"], m["height"]) == tuple(size)
                                                   else f" (asked {size[0]}x{size[1]})"))
    if m.get("fps"):
        bits.append(f"{m['fps']:g} fps")
    if m.get("frames"):
        bits.append(f"{m['frames']} frames")
    if m.get("codec"):
        bits.append(m["codec"])
    return " · ".join(bits)


# --- generation ---------------------------------------------------------------------------------

def _command(e: dict, values: dict, log: Path, name: str = "") -> None:
    argv = media.fill(e["command"], {k: values[k] for k in PLACEHOLDERS})
    from . import services
    try:
        with open(log, "a") as f:  # a service's key from the login shell too (services.env_for, 2026-12-04)
            # the operator's log gets the engine's name and its template, never this argv: the prompt is in it
            r = media.run_group(argv, float(e.get("timeout", 3600)), said=media.engine_said(name, e),
                                quiet=True,  # the batch's end says a failure
                                stdin=subprocess.DEVNULL, stdout=f,
                                stderr=subprocess.STDOUT, env=services.env_for(e))
    finally:  # a timeout or a kill too: the key an adapter echoed never stays in engine.log (the review, 2026-12-04)
        text = services.scrub(e, log)  # a service's key never in the log or the error (2026-12-04)
    if r.returncode or not Path(values["out"]).is_file():
        tail = "\n".join(text.strip().splitlines()[-8:])  # one bad byte: #743
        raise RuntimeError(f"the engine exited {r.returncode} without a video:\n{tail}")


def generate(prompt: str, out_dir: Path, n: int = 2, seconds: float | None = None,
             size: tuple[int, int] | None = None, seed: int | None = None, name: str | None = None,
             say=print, wait: bool = False) -> list[Path]:
    """Make n clips (seeds seed, seed+1, …); returns their paths, each with a .json sidecar and,
    with ffmpeg here, a .png strip of its frames. While anything holds the GPU it refuses at once
    (RuntimeError), unless ``wait``, as `wb image` does."""
    with media.batch("video", n) as log:  # its start, each clip and its end in the operator's log
        name, e = engine(name)
        log.engine(name, e)
        if why := ready(e):
            raise RuntimeError(f"video engine {name}: {why}")
        seconds = float(seconds if seconds is not None else e.get("seconds") or DEFAULT_SECONDS)
        size = size_of(e, size)
        suffix = FORMATS[e.get("format") or "mp4"]
        out_dir = Path(out_dir).resolve()  # absolute: an engine that changes directory (images' #751)
        out_dir.mkdir(parents=True, exist_ok=True)
        seed = int(time.time()) % 1_000_000 if seed is None else seed
        made = []
        with media.turns("wb video", say, wait, e):
            for i in range(n):
                s = seed + i
                stem = f"{media.slug(prompt, 'video')}-{s}"
                # made in a directory of its own, then published under a name nothing has (#267)
                with tempfile.TemporaryDirectory(prefix=store.scratch(".wb-video-"), dir=out_dir) as tmp:
                    fresh = Path(tmp) / f"{stem}{suffix}"
                    values = {"prompt": prompt, "out": fresh, "seconds": seconds, "width": size[0],
                              "height": size[1], "seed": s}
                    t0 = time.time()
                    _command(e, values, out_dir / "engine.log", name)
                    secs = round(time.time() - t0, 1)
                    if fresh.is_symlink() or not fresh.is_file() or not fresh.stat().st_size:
                        raise RuntimeError(f"video engine {name} wrote no video")
                    fmt = kind(fresh)
                    if not fmt:  # the file's first bytes are the engine's output: on stderr, never in the log
                        raise media.refusal(f"video engine {name} wrote no video ({media.starts(fresh)})",
                                            "the engine's file is no video")
                    measured = probe(fresh)
                    if measured and "unreadable" in measured:  # nothing published, no sidecar
                        # ffprobe's words name the clip's path, the prompt's first words in it
                        raise media.refusal(f"video engine {name} wrote an unreadable video ({measured['unreadable']})",
                                            "ffprobe finds no video stream in the engine's file")
                    if FORMATS[fmt] != fresh.suffix:  # published under its real suffix (images' #744)
                        fresh = fresh.rename(fresh.with_suffix(FORMATS[fmt]))
                    found = {"measured": measured}
                    drew = strip(fresh, fresh.with_suffix(".png"), (measured or {}).get("duration") or seconds)
                    store.write_json(fresh.with_suffix(".json"), {
                        "prompt": prompt, "seed": s, "seconds": seconds, "width": size[0], "height": size[1],
                        "engine": name, "secs": secs, "ts": store.now(), "format": fmt, **found})
                    out = media.free(out_dir, stem, fresh.suffix, (".png",))
                    media.publish(fresh, out, (".png",))
                say(f"{out}  ({secs} s)\n  {summary(found, seconds, size)}"
                    + (f"\n  frames: {out.with_suffix('.png')}" if drew and out.with_suffix(".png").is_file()
                       else "\n  frames: no ffmpeg to draw them" if not _exe("ffmpeg") else ""))
                m = measured if isinstance(measured, dict) else {}
                log.one(secs, out_dir, seed=s, format=fmt, duration=m.get("duration"),
                        size=f"{m.get('width')}x{m.get('height')}" if m.get("width") else None,
                        frames_drawn="yes" if drew else "no")
                made.append(out)
        return made
