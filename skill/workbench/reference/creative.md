# Media: who does the work, and with what

Read from the /workbench skill for any media work: making a picture, a sound, music or a clip,
editing one the project has (a cut-out, a trim, a title, a levelled sound, a slideshow, an ad), or
a tool the user names (Higgsfield, Grok Imagine, PixelLab, ComfyUI, Aseprite, an ArtCraft app).

## The user named a tool

"Use Higgsfield to …", "do it in PhotoCraft": the choice is made, so skip the ladder below. Find
it (a tool your session has, an engine in `wb image|audio|video --list`, a command on PATH) and
use it. Missing: say in one line what would add it, and stop there. A paid one: their naming it is
the yes for this request; make one candidate, say what it cost when the tool tells you, and ask
before making more.

## Otherwise: the cheapest tool that does the job

Start at the lowest rung that can do it, climb only when it can't, and say which rung and why.

1. **ffmpeg, ffprobe, ImageMagick (`magick`).** Convert, trim, join, scale, crop or pad to a
   platform's size, fade, loudness (`loudnorm`), burn in subtitles, a strip of frames to look at.
2. **ArtCraft's apps** (getartcraft.com): open-source, offline clones of the Adobe suite, each with
   a headless CLI. PhotoCraft (Photoshop: layers, masks, cut-outs, text), FilmCraft (Premiere: cuts,
   titles, colour), EffectCraft (After Effects: motion graphics), LightCraft (Lightroom: raw, batch),
   SoundCraft (Pro Tools: multitrack, mixing), VectorCraft (Illustrator: logos, SVG), DesignCraft
   (InDesign: layout, PDF/X). Also Aseprite for pixel art. For layered or many-step work ffmpeg
   can't express, or a project file the user keeps editing. ArtCraft is alpha: check every result.
3. **Local generation**, for what doesn't exist yet: `wb image`, `wb audio`, `wb video`
   (`reference/images.md`, `reference/audio.md`, `reference/video.md`).
4. **Paid or online generators** (below): only when the user asks or nothing cheaper can.

Rungs combine: a background made locally (3), composited in PhotoCraft (2), cut and sized with
ffmpeg (1).

## Who runs it

By the shape of the work, not the tool:

| The work | Who | How |
|---|---|---|
| **Make** from a brief: a picture, a voice line, a sound, music, a clip | you direct, the engine makes | `wb image\|audio\|video` for a quick try; a generator role's task (`wb start --role <r>`) when slow or many. No agent in between: the brief is the prompt, and writing it is your art direction |
| **One edit**: a command or two | you | run it: a spec would cost more than the edit |
| **Many edits**: steps or files in a loop, each checked (forty clips to 9:16, a slideshow, a batch of sprites) | an agent | `wb start`, the role by size as for code; it may run `ffmpeg`, `ffprobe` and `magick`. Hand it a library skill that fits; review its probes and a frames strip as you review a diff |
| **ArtCraft apps, Aseprite** | you | not in the agents' lane: a Flatpak can't write its runtime files there, and Aseprite loads the user's extensions (paid ones too). Use the lite command (`photocraft-lite …`) or the app's CLI |
| **A live app** the user watches | you | its control channel or MCP tools |
| **Judging** motion, timing, sound | the user | you shortlist and say why |

## Paid and online generators

Higgsfield, Grok Imagine (x.ai), PixelLab or any API cost money and send the user's material off
the machine.

- **Only you call one, never an agent**: agents have no MCP servers and no keys. A cheaper model
  between you and the generator only rewrites your brief: two bills for one picture.
- One candidate at a time (local engines make four); more on the user's word. Say what each one
  cost when the tool tells you: `wb spend` doesn't count it.
- A repo kept off API models (`local_only`: `wb start` refuses an API model for it) sends nothing
  to one either, references and frames included, until the user lifts it.
- An engine of `wb image|audio|video` on such a service is marked `online` in its `--list`, and
  wb keeps these rules for it: one candidate unless `--n` asks, refused in a `local_only` repo, its
  cost left for you to say.

## Skills for the ArtCraft apps

- **github.com/a-schaefers/artcraft-skills-lite**: a few KB each, one command per app
  (`photocraft-lite` first; its README lists the apps covered so far), tested recipes, checks a
  model without vision can read. Linux and Flatpak. For small models, and the size the agents'
  skill library takes (`reference/skills.md`: 8,000 bytes at most).
- **github.com/midasmatterhorn/artcraft-skills**: thorough and evidence-backed, every app on every
  platform, 45–60 KB each. For a large model; too big for the agents' library.

**What the user has:** `flatpak list --app | grep ai.storyteller`, `command -v photocraft-lite
ffmpeg magick aseprite`, `wb image|audio|video --list`, and the tools your session has.
**Offer, never install unasked:** one line on what it would take (the lite repo's `install.sh`
adds ArtCraft's signed Flatpak remote, the app and the skill, for the user alone, no sudo); go on
with what is installed if they decline.
