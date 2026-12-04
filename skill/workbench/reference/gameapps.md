# Landscape: engines, levels, animation, sound, music and dialogue

Read from `reference/landscape.md` (how to vet, install and update any of these) when the job is
in a game engine, a level editor, an audio or music app, a dialogue tool, capture or shipping.
Checked 2026-12-02;
picks change, and `wb studio` says what this machine has. Every app is "if installed".

## Godot

Godot 4.7.2 is stable, 4.8 at release candidate. Its scenes, scripts and resources are text: edit
the files first, check with the headless CLI, and reach for an MCP server only for live editor
state or a running game.

- **CLI**: `godot --headless --path P --import` (a fresh clone or worktree has no `.godot/` cache:
  run it first); `--script res://tests/run.gd` (the exit code is what the script passes to
  `quit()`); `--check-only --script X.gd`; `--quit-after 300 res://main.tscn > run.log 2>&1`, then
  grep `SCRIPT ERROR|^ERROR:`; `--export-release "<preset>" build/game.x86_64`; `--doctool <dir>`
  dumps the installed engine's exact API as XML (Godot's docs have no llms.txt). Unknown arguments
  are ignored silently.
- **Tests**: GUT 9.x (`godot -s addons/gut/gut_cmdln.gd -d --path P -gdir=res://test -gexit
  -gjunit_xml_file=res://results.xml`, exit 1 on a failure) or gdUnit4 (GDScript and C#). Godot
  itself exits 0 after a script error: a runner must count failures and `quit(1)`. Break one
  assertion on purpose to check the runner.
- **Export**: templates live in the editor's data folder under `export_templates/<4.7.2.stable>/`
  and must match the editor exactly. An agent's lane has its own `XDG_DATA_HOME`, so it won't see
  them: exports are yours, or a preset's custom template paths. `export_presets.cfg` is safe to
  commit; `.godot/export_credentials.cfg` is a secret.
- **Untrusted projects**: the editor runs `@tool` scripts and plugins with no protection, even on a
  headless import. Open only the user's own projects.

| MCP server or tool | Pick it for | Install | Open |
|---|---|---|---|
| hi-godot/godot-ai | live editor work: scenes, nodes, signals, UI, materials, animation | addon into `addons/godot_ai/` (Godot 4.7+, uv); the client runs `uvx --isolated --from godot-ai==<plugin version> godot-ai attach` | yes |
| satelliteoflove/godot-mcp | playtesting with game time frozen and stepped; answers in JSON, no pictures | `npx -y @satelliteoflove/godot-mcp@<v>`; addon by `--install-addon <project>` (Godot 4.5+) | yes |
| Erodenn/godot-mcp-runtime | no addon committed (fits worktrees): headless edits, validation, runtime checks | `npx godot-mcp-runtime@<v>` with `GODOT_PATH` (Godot 4.5+) | no |
| aigengame/godot-agent (`gda`) | CLI-first with `--json`, a skill and an MCP mode (young) | `uv tool install gda` (Godot 4.6+) | no |
| ryanmazzolini/minimal-godot-mcp | Godot's own GDScript language server as diagnostics | `npx @ryanmazzolini/minimal-godot-mcp@<v>` | yes |

- **godot-ai**: telemetry is on by default (`GODOT_AI_DISABLE_TELEMETRY=true` turns it off). Its
  dock's Configure button rewrites MCP entries in every client it knows, at user scope, removing
  its old ones first (a checked-in `.mcp.json` too): write the entry yourself. Pass
  `include_image=false` to `editor_screenshot` without vision. Vision Routing (off by default)
  sends screenshots to a cloud service. Update with the dock's signed Update button, never by
  unpacking over the addon.
- **Avoid** npm `@coding-solo/godot-mcp`: about 128k downloads a month, but its published 0.1.1 predates its
  own fix for loading arbitrary scripts. tugcantopaloglu/godot-mcp is its maintained fork (about
  158 tools; runtime control needs a committed addon). godot-mcp-pro and GDAI are paid. IvanMurzak's
  Godot-MCP is for .NET projects only and defaults to a cloud relay.
- godot-mcp-runtime adds `.mcp/` to `.gitignore` while it runs: leave that line out of a commit.
  Its screenshots carry pixel statistics with a `likelyBlank` verdict, usable without vision.
- **Skills** for the agents' library (8,000 bytes at most): EL4CTEO/godot-skills (MIT, 4–7 KB each,
  pinned to 4.7.2, very new); from gamedev-skills/awesome-gamedev-agent-skills (Apache-2.0) only
  godot-audio, -export, -gdscript, -2d-movement, -resources, -animation and -3d-essentials fit as
  they are. jame581/GodotPrompter (10–15 KB each) is for you to read.
- **Addons agents meet**: Dialogue Manager, Phantom Camera, LimboAI, godot-aseprite-wizard; version
  managers GodotEnv and gdvm; CI images godot-ci and godot-export.
- **Upstream**: never an AI-written patch or text to godotengine/* (landscape.md).

## Other engines

| Engine | Drive it | Notes |
|---|---|---|
| Defold 1.14 | Bob: `java -jar bob.jar --platform x86_64-linux resolve build bundle --bundle-output dist` (OpenJDK 25); the editor's local HTTP API (`/openapi.json`, `/ref`); defold.com/llms.txt; the official automation-bridge extension for a running game | Defold ships no MCP on purpose. Native extensions build on Defold's cloud server (source leaves the machine). Keep `.internal/editor.token` out of prompts. Fulviuus/defold-mcp: git clone and build, unaudited. Skills: indiesoftby/defold-agent-config (CC0) |
| LÖVE 11.5 | `love <dir>`; ship a `.love` zip | 12.0 is unreleased: docs mixing 12 APIs mislead. No MCP worth it |
| raylib 6.2 | write C (or a binding) and build | 6.x is recent: older tutorials use 5.x APIs. No AI-written issues upstream |
| Bevy 0.20 | `cargo build`/`test`; natepiano/bevy_brp's `bevy_brp_mcp` (0.24.0 for Bevy 0.20) for a running app with RemotePlugin | APIs break every 0.x: pin skills to the version. Never auto-post to bevyengine/* |
| TIC-80 1.4 | `tic80 --cli --fs=<dir> --cmd="load cart.tic & export html game.zip & exit"` | only PRO saves carts as text (diffable); PRO is sold on itch.io or built free with `-DBUILD_PRO=On` |

## Level editors

| App | For | How to drive it | Open | Install & update |
|---|---|---|---|---|
| Tiled 1.12 | tile maps (orthogonal, iso, hex), objects, custom types | edit TMJ JSON, then `xvfb-run tiled --export-map in.tmx out.tscn` (`--embed-tilesets --resolve-types-and-properties --detach-templates`); `--evaluate script.js` | no | Flathub, distro; no mature MCP (npm `tiled-mcp` links no source: unauditable) |
| LDtk 1.5.3 | 2D levels: IntGrid, auto-layers, entities | edit the `.ldtk` JSON (schema at ldtk.io/json); Super Simple Export writes PNGs and CSV per level; gazure/ldtk-mcp (young, Rust, `cargo install --git …`) | no | GitHub releases; no release since v1.5.3 (2024-01), only CI and build fixes since |

- After any JSON edit of an LDtk project, the user opens and saves it in LDtk so auto-layer tiles
  are baked; until then importers see none. ldtk-mcp's `render_level` returns a picture.
- Tiled: project extensions run code (Tiled asks before enabling them); gids carry flip flags in
  their high bits. Into Godot: Kiamo2/YATI or Tiled's own `.tscn` export; LDtk:
  heygleeson/godot-ldtk-importer. Bevy: bevy_ecs_tiled, bevy_ecs_ldtk.
- No LDtk or Tiled skill of substance exists: one is worth writing from the schema and CLI.

## 2D skeletal animation

| App | Drive it | Notes |
|---|---|---|
| Spine 4.3 (paid) | `Spine --update 4.3.xx -i project.spine -o export/ -e binary+pack` (pin the editor version in scripts) | every user of the runtimes needs their own editor licence; editor and runtime major.minor must match. Into Godot: spine-godot. Genielabs' Spine skill is non-commercial only |
| Skeleton2D + AnimationPlayer | Godot's own, free | the default for new skeletal work in Godot |
| rigby2d | `rigby` CLI, Python scripting, an MCP server; writes Spine-format JSON | MIT or Apache-2.0; two months old |
| DragonBones | frozen; keep the runtime a project pins | its successor LoongBones is a paid cloud service: never a default |

## Sound and music

Rendering from the command line is checkable and needs no open app; an MCP server is for an app the
user keeps open. Only Ardour ships its own.

| App | For | How to drive it (pick first) | Open | Install & update |
|---|---|---|---|---|
| ffmpeg, sox | cleanup: trim, fade, loudness, silence | the commands | no | distro |
| sfxr family | retro sound effects from parameters | `rfxgen -g coin -o out.wav` (presets coin, laser, explosion, powerup, hit, jump, blip; `-i x.rfx`); `npx -p jsfxr sfxr-to-wav <share-code> out.wav` | no | rFXGen releases; pin jsfxr's npm version |
| Audacity 3.7 | waveform edits, `.aup3` projects | xDarkzx/Audacity-MCP (`pip install audacity-mcp-server`, the name its README gives; PyPI lists no repo link, so match the pin to the repo's releases) over mod-script-pipe, enabled in Preferences › Modules | yes | Audacity 4 removed the pipe: every Audacity MCP needs 3.7.x |
| Ardour 9.3+ | recording, mixing, mastering, MIDI | its built-in MCP: enable MCPHttp in Preferences › Control Surfaces, then the remote server `http://127.0.0.1:4820/mcp`; headless `ardour9-export`, `ardour9-lua` | yes (MCP) | its releases; re-list tools after an update |
| LMMS | pattern-based songs and loops; chip sounds built in (`nes`, `papu` for Game Boy, `sid`, `opl2`, `sfxr`) | edit a `.mmp` (XML; `.mmpz` is compressed) saved from LMMS, then `lmms render song.mmp -o out.wav -l` (one gapless loop), `lmms rendertracks` for stems; ZipseLu/lmms-mcp writes projects (young) | no | stable 1.2.2 (`-f wav\|ogg\|mp3`); 1.3 is alpha |
| Furnace | chiptune across many sound chips, composed by the user | renders a song that exists: `furnace -o out.wav -l 2 --outmode perchan song.fur`; `-O` for VGM | no | 0.6.8.3 writes WAV only; `-f` formats are nightly-only |
| OpenMPT / libopenmpt | module tracker (the editor is Windows, Wine elsewhere) | `openmpt123 --render --output-type flac --repeat 0 song.it` (native on Linux and macOS) | no | keep libopenmpt updated (security releases) |
| MilkyTracker | XM/MOD tracker | `milkycli -output out.wav [-multi-track] song.xm` (from v1.06) | no | older builds lack milkycli: use openmpt123 |
| FluidSynth | MIDI to audio with a SoundFont | `fluidsynth -ni -q -F out.wav -r 48000 -g 0.5 font.sf2 in.mid` (default gain 0.2 is quiet) | no | distro |
| music21 | music as notes, checkable | a short Python script writes `.mid` or MusicXML, then FluidSynth; tskovlund/mcp-score or ghchen99/mcp-musescore for notation | no | PyPI |
| FMOD Studio | game audio middleware | `fmodstudiocl -build proj.fspro` headless; EYamanS/fmod-studio-mcp (no eval tool) or xDarkzx's (selectable tool profiles) over the Script Server, enabled in Preferences | yes (MCP) | free Indie under $200k revenue; above that, per-game fees: a consult |
| Wwise | AAA game audio middleware | WAAPI (WAMP 8080, HTTP 8090); `WwiseConsole generate-soundbank`; BilkentAudio/Wwise-MCP (source or binaries, experimental) | yes (MCP) | Windows and macOS authoring only; free Indie under a $250k budget |

- **New chiptune from text**: Furnace, OpenMPT and MilkyTracker files are binary, so composing is
  the user's in those apps. To write one yourself: an LMMS `.mmp` with its chip instruments, or
  music21 to MIDI, then FluidSynth with a chip SoundFont. Pick the chip sound (NES, Game Boy, C64),
  tempo, length and loop from How you work or the recipe, else your own sane choice, say them in
  one line, and let the user correct them. Into Godot: Ogg, loop on in the import, BPM and beat count set.
- **Loudness** targets are for the whole game during play, not each asset: console -24 LUFS ±2,
  mobile -18 (Sony) or -16 (GANG 2015): say which; true peak -1 dBTP; measured over 30 minutes of
  play. Short effects: check peak and true peak, not integrated LUFS. Godot: WAV for short effects,
  Ogg for music and speech; set BPM, beat count and bar beats on music used with
  AudioStreamInteractive. A looping Ogg never emits `finished`.
- **SoundFonts** decide timbre and licence: FluidR3_GM and MuseScore_General are safe to ship;
  GeneralUser GS is fine for rendered music; bundling the `.sf2` follows its licence text: read it,
  and ask only when it leaves the user's (commercial) use unclear. sfizz is archived.
- **Ardour**: its Mackie Control files (`libardour_mcp.so`, `share/ardour9/mcp/*.device`) are not
  Model Context Protocol; the real one is `libardour_mcp_http.so`. No token: snapshot before
  destructive edits, keep "listen on all interfaces" off.
- Tenacity's pipe is named `tenacity_script_pipe.*`, so Audacity MCPs miss it on Linux and macOS.
- Paid DAWs, if installed: REAPER (several MCP servers with commits this quarter), Ableton Live
  (ahujasid/ableton-mcp, 3.5k stars). Freesound needs an account key (yours only; each sound's licence
  differs). Online sound libraries (sfxmint and the like) are paid and online services.
- Skills worth mining, not installing: tubone24/midi-agent-skill (MIT), the rfxgen skill in
  akillness/jeo-skills, m4bwav/sfxwright (new; checks and provenance like Workbench's).

## Dialogue and writing

| Tool | For | How to drive it | Into Godot | Install |
|---|---|---|---|---|
| Ink (inkle) | prose-first branching dialogue | `inklecate -o story.json story.ink` (`-p` plays); `inkjs-compiler` where Node is | GodotInk (needs .NET Godot and a `.csproj`); no maintained GDScript runtime | inklecate from inkle/ink releases; GodotInk from its repo (main or a pinned commit) |
| Yarn Spinner 3.3 | node-based dialogue with line IDs | `ysc compile`, `ysc run`, `ysc tag` (rewrites files in place without `--output-directory`) | the C# integration (MIT), or the GDScript addon (early access, YSPL licence) | `dotnet tool install -g YarnSpinner.Console`; addons from YarnSpinnerTool's repos |
| Dialogue Manager | script-like `.dialogue` files, GDScript | edit the text; check with a headless test scene | v4 needs Godot 4.6+ (v3.10 for 4.4–4.5) | Godot Asset Library or its releases |
| Dialogic 2 | visual-novel editor | the editor (still alpha) | built for Godot | Godot Asset Library or its releases |
| Twine | prototyping and web interactive fiction | keep `.twee` in git, compile with `extwee -c -i story.twee -s format.js -o story.html` | no maintained importer: port to Ink, Yarn or Dialogue Manager | `npm install -g extwee@<v>` |

- Pick by project: look at `addons/` (one may be there), a `.csproj` (.NET Godot) and the Godot
  version. GDScript only → Dialogue Manager (or Yarn's GDScript addon); .NET Godot with writers →
  Ink or Yarn C#; a visual-novel UI → Dialogic. An addon added to the user's repo is an install:
  offer it.
- A writing role's task writes the lines; you or an agent wire them in and check with
  `godot --headless --path P --script res://tests/dialogue_test.gd` (a test you write that walks
  each branch).
- Yarn's GDScript addon licence (YSPL) requires a credit visible to players and makes "no AI
  training" a licence condition (breaking either ends the licence): prefer local models in a repo
  that vendors it.
- tweego (release 2020) and inkgd are stale; Unveil-gg/twine-mcp downloads tweego at run time.

## Capture: trailers, devlogs, bug clips

A trailer is a recording plus a cut: record here, then cut, size and title it with ffmpeg
(`reference/video.md` has the platform sizes). Pick the platform and aspect ratio, the length, the
scenes and the music from what they said, How you work or the recipe, else your own choice; say
them in one line and let the user correct them.

| App | For | How to drive it | Open | Install & update |
|---|---|---|---|---|
| Godot Movie Maker | a game renders its own frames: deterministic, no screen grab | `godot --path P --write-movie out.avi --fixed-fps 60 --quit-after <frames>` (30 s at 60 fps = 1800); then ffmpeg | no, but it needs a display (`--headless` renders nothing) | part of Godot; works in exported builds too |
| OBS Studio | scenes, replay buffer, streaming | obs-cmd (`obs-cmd recording start\|stop`, `obs-cmd replay save`, `obs-cmd replay last-replay`); MCP: Tom-R-Main/OBS-MCP (MIT, successor of royshil's, commits this week, build from source, select tool groups) or aaronckj/obs-studio-mcp (small, `dry_run` on every change, quiet since 2026-07) | yes, websocket on 4455 | distro, Flatpak `com.obsproject.Studio`; obs-cmd from releases or AUR |
| gpu-screen-recorder | CLI-first GPU recorder, X11 and Wayland | `gpu-screen-recorder -w screen -f 60 -o out.mp4`; replay: `-c mp4 -r 30 -o <dir> -ipc "$XDG_RUNTIME_DIR/gsr.sock"`, then `gsr-cli -ipc <sock> save-replay` | no | native package (no prompt); the Flatpak asks for root once |
| wf-recorder, wl-screenrec | wlroots compositors (Sway, Hyprland) | their CLIs | no | distro; wl-screenrec is now rosalyntg/wl-screenrec |
| Kooha | GNOME recorder for the user | GUI only: the user records, you post-process | yes | Flathub |
| vhs | scripted terminal demos to GIF/MP4 | a `.tape` file | no | releases |

- **Movie Maker** doesn't run in real time (faster or slower than play), so nobody can play
  through a take: drive it with a scripted demo scene or replayed input, fixed seed.
- **Wayland**: a client can't read the screen alone. The portal's picker needs a human click per
  session (restore tokens vary by compositor), so check `XDG_CURRENT_DESKTOP` before you promise to
  record. The exception is gpu-screen-recorder's KMS capture (`-w screen`), which needs root once,
  not a click. Peek is deprecated and archived: don't drive it.
- **macOS**: OBS, `screencapture -v out.mov`, or ffmpeg's `avfoundation` input. `xvfb-run`
  (Tiled, Goxel) is Linux only; on macOS the app opens a window briefly.
- The OBS websocket password is a credential: yours only. obs-cmd's default password is `secret`:
  always pass the URL. royshil/obs-mcp still gets about 2.7k npm downloads a month but is stale
  since 2025-08.
- GIFs: ffmpeg, or gifski (AGPL-3.0, fine as a command).

## Shipping and GPU debugging

| App | For | How to drive it | Open | Install & update |
|---|---|---|---|---|
| Godot export | builds per platform | `godot --headless --path P --export-release "<preset>" out` (see Godot above) | no | templates must match the editor's version exactly |
| butler | itch.io uploads per channel | `butler push-preview <dir> user/game:linux` first, then `butler push <dir> user/game:linux --userversion 1.2.0` | no | `butler upgrade`; butler's own downloads are at broth.itch.zone/butler/<os-arch> |
| steamcmd | Steam uploads (SteamPipe) | `steamcmd +login <build-account> +run_app_build app_build.vdf +quit`; a `Preview` build first | no | updates itself |
| Git LFS | big binaries out of git history | `git lfs track "*.png"`, set up before the first commit | no | distro |
| RenderDoc | GPU frame debugging (Vulkan, OpenGL, D3D) | rdc-cli (`rdc open f.rdc; rdc draws; rdc rt 142 -o rt.png`, `--json`), with its own skill (`rdc install-skill`) | to capture, yes | `uv tool install rdc-cli`, `rdc setup-renderdoc` |

- **itch.io**: ask the user's `user/game` (the page is made in the browser first), the channels and
  the version. A channel's name tags its platform (containing `windows`/`win`, `linux`, `mac`/`osx`);
  an HTML5 build is set to play in the browser on the game's Edit page after the first push. CI
  takes `BUTLER_API_KEY` from a secret.
- A push publishes: a consult. `butler login` opens a browser, so the user runs it; its credential
  file, a Steam `config.vdf` and Godot's `.godot/export_credentials.cfg` are secrets: yours only,
  never an agent's, never committed. Logging in to Steam with a password again issues a new Steam
  Guard token: keep `config.vdf`.
- CI: abarichello/godot-ci (Godot and butler in one image), firebelley/godot-export,
  game-ci/steam-deploy (needs the password plus `configVdf` or a code), the butler GitHub action.
- RenderDoc doesn't support Wayland: run the game and RenderDoc under X11 or XWayland (`godot
  --display-driver x11`). No macOS capture. Prefer rdc-cli to any RenderDoc MCP.
- LFS: GitHub's free quota is 10 GiB storage and 10 GiB transfer a month; a budget of $0 blocks use
  for the rest of the month. Ignore `.godot/`.
