# Landscape: creative and game apps, how to drive them, where tools come from

Read from `reference/creative.md` or `reference/skills.md` when the user names an app you don't know,
when you choose how to drive an app (a connection, its command line, a how-to), or before you
suggest, install or update an MCP server or a skill.

**Checked 2026-12-02. Picks change**: this is a starting map, not a verdict. `wb studio` says what
this machine has; it wins over this file. Before you recommend a repo, re-read its last commit,
licence and archived flag (`gh api repos/<owner>/<repo>`). Every app here is "if installed": never
assume the user has one.

## How to use this

Find the job, read that row, and read the vetting section below only before you suggest an install.

| Job | File | Section |
|---|---|---|
| sprites, pixel art, painting, vector, atlases, normal maps | `reference/artapps.md` | Painting, pixel art, vector, 2D |
| 3D models, glTF size, voxels, rigging, Mixamo | `reference/artapps.md` | 3D, voxels, rigging |
| free textures, HDRIs, models | `reference/artapps.md` | Free asset libraries |
| a Godot project, other engines | `reference/gameapps.md` | Godot; Other engines |
| levels (Tiled, LDtk) | `reference/gameapps.md` | Level editors |
| skeletal 2D animation | `reference/gameapps.md` | 2D skeletal animation |
| sound effects, chiptune, music, middleware | `reference/gameapps.md` | Sound and music |
| branching dialogue | `reference/gameapps.md` | Dialogue and writing |
| a trailer, a devlog, a bug clip | `reference/gameapps.md` | Capture |
| itch.io, Steam, Git LFS, GPU frame debugging | `reference/gameapps.md` | Shipping and GPU debugging |
| cut, join, captions, reframe, loudness, platform exports | this file | Video and audio edits: ffmpeg |
| ComfyUI, other local generators, upscaling | this file | Local generation |

Each table row puts the pick first. "Open" says whether the user must have the app running (yes:
creative.md's consult line for an app that must be open). Install what a job needs and say it in
one line (creative.md; asked first only where Asking first asks before `installs`). Name a paid or
online one as such.

## Choosing how to drive an app

1. **Its command line or batch mode, plus a short skill.** Smallest in context, deterministic,
   checkable by exit code, works with the window closed. Blender `-b -P`, Godot `--headless`,
   Aseprite `-b`, Inkscape `--export-*`, GIMP `-i -b`, ffmpeg.
2. **Edit the file when it's text**: Godot `.tscn`/`.gd`, Tiled `.tmj`, LDtk `.ldtk`, SVG, Ink,
   Yarn, Twee, LMMS `.mmp`. Then check it with the app's CLI.
3. **An MCP server for live state** only: a scene the user has open, editor state, a running game.
   Prefer few, coarse tools; one or two servers in a session at most for a small local model.

**Who runs the command.** An agent's lane runs `godot`, `ffmpeg`, `ffprobe`, `magick` and
`rsvg-convert` (creative.md's *Who runs it*). Every other CLI here (Blender, Inkscape, GIMP, LMMS,
Laigter, FluidSynth, glTF Transform through `npx` or `uvx`) is yours to run, and Aseprite is never
an agent's.

Why CLI first (vendor measurements, indicative): one tool definition costs about 250–350 tokens;
choosing the right tool gets worse as the count grows, and small models fail at the choice, not the
arguments. A skill costs about 100 tokens until it is loaded. Claude Code defers MCP tool
definitions (tool search); OpenCode's Code Mode (on by default) puts a server's tools behind one
`execute` tool. Whether Code Mode helps a weak local model is unmeasured.

Tools that return pictures (screenshots, renders, canvas grabs) break a session that can't see
pictures (`wb studio`'s "Sees pictures:"). Prefer tools that answer in numbers (state as JSON, a
pixel's colour) and `wb studio check`.

## Video and audio edits: ffmpeg

Plain `ffmpeg`/`ffprobe` is the default: one command, checked with `wb studio check` (size,
duration, loudness, true peak). An agent's lane runs both.

For multi-step edits (captions from speech, reframing for a phone, silence removal, loudness to a
platform's target, HDR to SDR, a delivery check), **github.com/kajisho5/ffmpeg-skill** (MIT,
widely used, active): 41 Python scripts (standard library only) over local FFmpeg 6.1+, a
machine-readable contract (`npx ffmpeg-skill contract --json`) and an MCP server; no network, no
key, no telemetry. Install: `npx ffmpeg-skill setup` (Claude Code's `~/.claude/skills`, which
OpenCode reads too). Its copies don't update themselves: `npx ffmpeg-skill` again refreshes one.
Its SKILL.md is about 15 KB: worth loading for an edit with several steps, not for a one-line
trim or convert. You run its scripts; an agent gets plain ffmpeg. Speech captions need a local
speech engine, installed separately (offer it; its first run downloads a model).

## Local generation: ComfyUI and other engines

`wb image|audio|video` (rung 3) hold the GPU, free what they loaded, check every output and keep a
sidecar. Go beyond them when one command can't do the job: a chain (concept, cut-out, upscale,
sheet), a reference-conditioned edit, a draft 3D mesh.

| App | For | How to drive it | Open | Install & update |
|---|---|---|---|---|
| ComfyUI | a node graph for images, edits, video, sound, 3D, upscaling, cut-outs | wb image's `comfyui` url engine; comfy-cli (`comfy run --workflow f.json --wait`, every command `--json`); Comfy-Org/comfy-mcp (official, 42 tools, asks before installs; yours only) | the server, not the UI (`comfy launch --background`) | `pip install comfy-cli`; `comfy update`, `comfy update all --exit-on-fail`, `comfy node save-snapshot` first |
| artokun/comfyui-mcp | community; authoring, node installs, downloads | its compact mode (`--compact`: 3 meta-tools) for a small model | the server | pin `npx -y comfyui-mcp@<version>` |
| Comfy Cloud MCP | ComfyUI on Comfy's GPUs | `cloud.comfy.org/mcp` | no | paid and online: the user's word only, never a `local_only` repo |
| A1111, Forge, reForge, SD.Next | older image front-ends | `/sdapi/v1` on 7860: wb image's `a1111` api | the server | original Forge has had no commit since 2025-07; reForge and SD.Next are maintained |
| SwarmUI, InvokeAI | front-ends | SwarmUI 7801 (ComfyUI behind it: use that port); InvokeAI 9090 (its own REST API) | the server | their updaters |
| chaiNNer | batch upscaling and restoration chains | `chainner run chain.chn --override o.json` (experimental CLI) after a chain is built in the GUI | no | GitHub releases |

- **Upscaling**: pixel art always takes `magick … -filter point`, never a model. Otherwise
  ESRGAN-family weights from OpenModelDB (licence per model; prefer `.safetensors`), run by wb
  image's runtime (`sd-cli -M upscale`), ComfyUI, chaiNNer or Upscayl's `upscayl-ncnn` (Vulkan).
  Upscalers invent detail: check faces and lettering.
- **Text to sound** (effects, music, speech): wb audio's runtime first; ComfyUI's audio templates and
  node packs next. A ComfyUI audio graph needs a small command wrapper to be a wb engine.
- **Image to 3D**: ComfyUI's `3d_*` templates (shape is native; textures need wrapper node packs);
  output `.glb`, then Blender to decimate, retopologise, UV and rig. Upstream research code is often
  NVIDIA and Linux only, some at 24 GB. Licences vary: one leading vendor's excludes the EU, the UK
  and South Korea; read the text.
- **Finding current models**, by category: Hugging Face's lists by task (text-to-image,
  text-to-audio, text-to-speech, image-to-3d) sorted by trending; `comfy templates ls --runnable`;
  the Comfy Registry; OpenModelDB. Licence first: non-commercial, revenue lines, gated community
  licences and territory exclusions are common in 3D and audio.

ComfyUI gotchas that change a decision:
- **No authentication.** A graph posted to `/prompt` runs whatever its custom nodes can (shell and
  eval nodes exist), and Manager pip-installs from git. Keep it on 127.0.0.1; over 1,000 exposed
  instances were targeted by a mining botnet in 2026. An agent's lane doesn't block TCP to 8188: never
  put ComfyUI's address or a ComfyUI server in a spec, skill or `mcp` entry. Manager 3.38+ with
  ComfyUI 0.3.76+ fixes CVE-2025-67303. Prefer Registry-installed, pinned node packs.
- **Money**: `api_*` templates and partner nodes spend Comfy credits; a comfy-cli signed in to the
  cloud gives local graphs a partner token. `--disable-partner-nodes` (or `--offline`) keeps a local
  install free. Treat the rest as paid and online (creative.md).
- **Memory**: it keeps every model until `POST /free` (`{"unload_models": true, "free_memory":
  true}`), applied after the running job. Unload the local LLM server's model first when they share
  the card; `--vram-headroom N` keeps N GB free. Rough guide: 24 GB makes local generation a good
  default; 8–24 GB is fine for images, slow or infeasible for video; under 8 GB, don't.
- Comfy Desktop listens on 8000, or the next free port (its `port-locks` folder says which).
  comfy-cli's analytics are opt-in; core's tips go off with `--disable-product-tips`.
- comfy-cli bundles 23 skills (`comfy skills install --target claude-code`; OpenCode reads that
  folder too). The main one is 80 KB: yours to read, too big for the agents' library. The
  Comfy-Org/comfy-skills plugin registers its server as `comfy-local`.

## Before you suggest, install or update one

### Where MCP servers and skills come from

In order of trust:

1. **The app's own project**: Blender Lab's Blender server, Ardour's built-in MCP, Defold's editor
   API, Comfy Org's comfy-mcp.
2. **First-party catalogues**: Anthropic's plugin marketplaces (`claude-plugins-official`, which
   auto-updates; `claude-plugins-community`, each entry pinned to a commit); anthropics/skills
   (Apache-2.0 in each skill folder, no repo-level licence file); Docker's `mcp/` images (signed,
   with an SBOM).
3. **The official MCP Registry** (registry.modelcontextprotocol.io): it proves who published
   (`io.github.<user>/…`), vets no code, and is still a preview API; search matches names only. Good
   for version checks of a server that publishes there; poor for finding creative-app servers: the
   most-starred Blender, Godot, Aseprite and Unity servers aren't in it.
4. **Discovery hubs**, most useful first: Glama (glama.ai/mcp/servers: about 135k servers indexed;
   sort by stars or date updated; grades tool descriptions, not security); GitHub's MCP registry
   (github.com/mcp: curates its own entries, not only the official registry's); PulseMCP (visitor
   estimates; submissions paused); punkpeye/awesome-mcp-servers (thin on desktop creative apps);
   mcp.so and the long-tail directories (low trust: undocumented review, ads).

Skills: anthropics/skills; skills.sh and its `npx skills` CLI (installs into many agents; a lockfile
with each skill's commit and content hash; telemetry on by default, and its audits are advisory and
go off with the telemetry: scan skills yourself); hesreallyhim/awesome-claude-code;
awesome-opencode/awesome-opencode; gamedev-skills/awesome-gamedev-agent-skills (engines,
publishing). OpenCode has no store: it reads skill folders and remote `index.json` catalogues.

Dead or to avoid: **Smithery** (bought by Arcade; its proxy, `server.smithery.ai` and `run.tools`
URLs, API and CLI shut down 2026-10-31: a config pointing there is broken, move it to the vendor's
own URL); **ClawHub** (repeated malware waves in 2026: use a skill from there only if it also lives
in a reputable repo); appcypher/awesome-mcp-servers and mcp-get (archived) and Cline's marketplace
(no push since 2025-06): guides that recommend them are stale. Directories' star counts, tool counts
and grades drift: re-read the GitHub repo itself.

### Vetting one before you suggest it

1. **Maintainer**: the app's own project, then an active individual (a commit in the last ~3
   months, issues answered), then stars alone.
2. **Licence** present (none: don't import or fork it); not archived.
3. **What it can do.** A run-code tool (Python, Lua, GDScript, JavaScript, `eval`, `call_api`) runs
   in the user's app with their rights, outside any lane. Nearly every live bridge has one.
4. **Network**: listens on 127.0.0.1 only, never 0.0.0.0. Most live bridges have no token, so any
   local process can drive the app while it's open; a wildcard CORS header lets a web page drive it
   too: don't recommend that.
5. **Context cost**: the tool count and description size; a compact mode or a selectable subset
   helps.
6. **Defaults that phone home**: telemetry, a cloud account, paid upsells (and how to turn each
   off).
7. **A pinnable install**: an exact npm or PyPI version, a git commit, a `.mcpb` sha256, an image
   digest. An unpinned `npx pkg` serves what its cache holds, even with `@latest`, and an unpinned
   `uvx pkg` floats.
8. **Name collisions**: PyPI and npm often hold an unrelated project under the obvious name.
   Install the name the repo's README gives, and check that the package links back to the repo.

Then read the code. A scanner is a gate, not a proof (Snyk's scan of 3,984 skills from ClawHub and
skills.sh found 13.4% with a critical issue and 76 malicious). cisco-ai-defense/mcp-scanner has an
offline mode (YARA, no key). snyk/agent-scan sends tool descriptions and skill text to Snyk and
needs an account: only on the user's yes. modelcontextprotocol/inspector lists a server's tools and
descriptions. Scanners start a stdio server to read it: scan only what you would run anyway.

**Agents.** wb hands an agent a server only when commands.json `mcp` names it and it holds no
credential (creative.md). Never suggest naming one whose tools run code in an app (any live bridge,
any ComfyUI server): through it an agent's code runs outside its lane.

### Installing, per driver

**Claude Code**
- `claude mcp add [--scope local|project|user] <name> -- <command>` for stdio, `claude mcp add
  --transport http <name> <url>` for a remote one. Project scope writes `.mcp.json`, approved once in
  a session; under `claude -p` (a scheduled run) it loads with no prompt unless the run passes
  `--strict-mcp-config`.
- Plugins: `/plugin marketplace add owner/repo`, then `claude plugin install <p>@<marketplace>
  --scope user|project`. `claude plugin details <p>` lists the parts and their always-on cost.
  Plugins run hooks and servers with the user's rights, outside Claude Code's sandbox.
- Skills: `~/.claude/skills`, `.claude/skills`, plugins.

**OpenCode**
- Config `mcp.servers.<name>`: `type` (`local` or `remote`), `command` (a list), `environment`,
  `codemode` (default true), `disabled`. Or `opencode mcp add <name> -- <cmd>` (or `--url`), and
  `opencode mcp list`. Docker's and older guides show the V1 shape (`mcp: {name: {…, enabled}}`).
- Plugins: config `plugins` (npm, a version, git) or `opencode plugin add`.
- Skills: `~/.config/opencode/skills`, plus `~/.claude/skills` and `~/.agents/skills`, plus the
  project's `.opencode`, `.claude` and `.agents` skill folders. Workbench denies the user's personal
  skills to agents by name; a skill for agents goes in the library (skills.md).

**Both**: `docker mcp client connect claude-code` (or `opencode`) puts Docker's gateway in front of
containerised servers. Fine for converters with no window; no use for a bridge to a desktop app.
Under Docker Desktop its telemetry is on by default (off in Desktop's settings).

### Keeping them current

`wb studio` finds what is installed: apps, both drivers' connected servers, skills, commands. Pin
anything that runs with the user's rights (servers, plugins, app add-ons): a bad release otherwise
lands silently.

| Install kind | Is there a newer one? | Update |
|---|---|---|
| git clone | `git fetch`, compare to `origin` | `git pull` (a `local` branch rebases) |
| npx / npm | `npm view <pkg> version` | bump the pinned version in the config, restart the client |
| uvx / pip | `https://pypi.org/pypi/<pkg>/json` | bump the pin; `uv tool upgrade <pkg>` |
| cargo | crates.io, or the repo | `cargo install --force` (or `--git`) |
| Claude Code plugin | official marketplaces update themselves; others don't | `claude plugin update <p>@<marketplace>` |
| OpenCode plugin | `@latest`, ranges and branches are checked every 24 h | exact versions stay put |
| app add-on | the app's updater | e.g. `blender -c extension update`; keep it matched to its server |
| Flatpak app | `flatpak remote-ls --updates` | `flatpak update <id>` |
| distro package (pacman, AUR, apt, dnf, zypper), snap | `checkupdates`, `yay -Qua`, `apt list --upgradable`, `dnf check-update`, `snap refresh --list` | the user's: `sudo pacman -Syu`, `yay -Syu`, `sudo apt install --only-upgrade <pkg>`; snapd refreshes itself |
| Homebrew formula or cask | `brew outdated --json=v2` | `brew upgrade [--cask] <name>` (no going back) |
| AppImage | its `.upd_info` GitHub releases | download beside it, keep `<file>.previous` |
| official registry entry | `/v0.1/servers/<name>/versions` | as its package kind |

**A bug or an improvement** in a skill, an `<app>-lite` command or an MCP server you use: SKILL.md,
*When a skill or tool you use has a bug* (the local fix on a yes, `wb upstream track` its clone, then
the pull request through `wb upstream post pr`, which follows the user's Posting to GitHub mode;
`reference/patching.md`, *Other repos*). A skill that declares `upstream:` lines: `wb upstream drift`
before you rely on it, and follow upstream by yourself. Off GitHub (Blender Lab's server lives on
projects.blender.org), `git format-patch` and the user sends it.

**A library skill made from an outside one** (its `Source:` line): before you rely on it for a job,
compare the source's latest commit with the one it names; a change that matters gets a `wb skill
patch`.

**Projects that refuse AI-written contributions**: godotengine/* (no AI-generated code by any route,
no AI text to humans: at most a plain bug report the user files); bevyengine/* (no AI-written pull
request text or issues, humans only as commit authors); raysan5/raylib (no AI-written issue text).
Addon and MCP repos are the right targets (hi-godot/godot-ai's AGENTS.md welcomes agents).
