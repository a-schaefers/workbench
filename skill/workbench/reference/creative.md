# Creative tools: the cheapest one that does the job

Read from the /workbench skill when the project needs media edited, not only made: a picture
retouched or cut out, a clip trimmed or titled, a sound cleaned or levelled, a slideshow, an ad.

Four rungs, from free and offline to paid and online. Start at the lowest that can do the job and
climb only when it can't; tell the user which rung you are on and why.

1. **ffmpeg, ffprobe, ImageMagick (`magick`).** Convert, trim, join, scale, crop or pad to a
   platform's size, fade, loudness (`loudnorm`), burn in subtitles, a strip of frames to look at.
   Free, offline, usually installed already. Most one-step edits end here.
2. **ArtCraft's apps** (getartcraft.com): open-source, offline clones of the Adobe suite, each with
   a headless CLI and an MCP server built in. PhotoCraft (Photoshop: layers, masks, cut-outs,
   text), FilmCraft (Premiere: cuts, titles, colour, export presets), EffectCraft (After Effects:
   motion graphics, compositing), LightCraft (Lightroom: raw develop, batch), SoundCraft (Pro
   Tools: multitrack, mixing, LUFS on export), VectorCraft (Illustrator: logos, SVG), DesignCraft
   (InDesign: page layout, PDF/X). Use them for layered or many-step work ffmpeg can't express, or
   when the user wants a project file to open and keep editing. They are alpha: check every
   result (a frame, a probe, the numbers), never trust a silent export.
3. **Local generation**, for what doesn't exist yet: `wb image`, `wb audio`, `wb video` and their
   `--list` (`reference/images.md`, `reference/audio.md`, `reference/video.md`).
4. **The user's own paid or online generators**: an MCP server or API they set up (look at the
   tools your session has). Each call may cost money and sends their material off the machine:
   use one when the user asks for it or the rungs below can't do the job, and say so first.

Rungs combine: a background made locally (3), composited in PhotoCraft (2), the ad cut and sized
with ffmpeg (1).

## Skills for the ArtCraft apps

Two community collections, for different readers:

- **github.com/a-schaefers/artcraft-skills-lite**: a few KB each, one command per app
  (`photocraft-lite` first; its README lists the apps covered so far), tested recipes, and checks
  a model without vision can read. Linux and Flatpak only. For small local models, and the size
  the agents' skill library takes (`reference/skills.md`: 8,000 bytes at most).
- **github.com/midasmatterhorn/artcraft-skills**: thorough and evidence-backed, every app on every
  platform, 45–60 KB each. For a large model; too big for the agents' library.

**What the user has:** `flatpak list --app | grep ai.storyteller` (the apps), `command -v
photocraft-lite` (and the other `-lite` commands), `command -v ffmpeg magick`.

**Offer, never install unasked.** When a job fits rung 2 and the app or its skill is missing, say
what it would take in one line: the lite repo's `install.sh` adds ArtCraft's signed Flatpak
remote, the app and the skill, all for the user alone (no sudo). Go on with what is installed if
they decline.

## Agents and these tools

Agents can run `magick`, but not ffmpeg, ffprobe or a Flatpak app: none is on their shell
allowlist, and a Flatpak's sandbox inside their lane is untested. So media editing is yours:
run it yourself, or have the agent write the code around it and do the media step at review.
