# Landscape: painting, pixel art, vector, sprites, 3D and assets

Read from `reference/landscape.md` (how to vet, install and update any of these) when the job is
in one of these apps or formats. Checked 2026-12-02; picks change, and `wb studio` says what this
machine has. Every app is "if installed".

## Painting, pixel art, vector, 2D

| App | For | How to drive it (pick first) | Open | Install & update |
|---|---|---|---|---|
| Aseprite | pixel sprites and animation: frames, tags, slices, tilemaps, palettes | its CLI (`aseprite -b --script x.lua --script-param k=v`; `--sheet out.png --data out.json --format json-array --split-tags`); MCP: diivi/aseprite-mcp (headless, 123 tools, 1.1k stars) or MalloyTheDev/aseprite-mcp (headless, results as JSON, no pictures); with-pebbly/aseprite-ai-artist for the user's open window | no (yes for pebbly) | paid ($19.99+, EULA, no redistribution): never install or download it for the user; diivi and Malloy: `git pull`, `uv sync --locked` |
| LibreSprite | free fork of old Aseprite | its CLI; Snehil-Shah/LibreSprite-MCP only with its author's "brittle" warning | yes (MCP) | distro, releases |
| Pixelorama | free pixel editor (made in Godot); opens `.aseprite`, `.kra`, `.psd`, `.ora` | `Pixelorama --headless --quit -- --export -o out.png project.pxo` (`--spritesheet`, `--scale N`, `--json`) | no | releases, Steam, Flathub |
| Krita | painting, illustration, frame-by-frame animation | `krita in.kra --export --export-filename out.png` (`--export-sequence` for frames); a `.kra` is a zip holding `mergedimage.png`; MCP: SanSaSane/krita-mcp (token on its bridge; tested only on Windows with Krita 5.3) | yes (MCP) | Krita 5.3.5 (Qt5) and 6.0.5 (Qt6) are both current |
| Krita AI Diffusion | local generation inside Krita, on ComfyUI | the user drives it | yes | Krita 6 needs v1.54.0-pre (a pre-release); Krita 5 takes v1.53.0 |
| GIMP | layered photo edits, `.xcf`, GEGL filters | ImageMagick or ffmpeg first; then `gimp -i --batch-interpreter=python-fu-eval -b '<python>' --quit` (one statement per `-b`); MCP: gimp-mcp/gimp-mcp (`uvx gimp-mcp-plugin@<v>`, port 9877, no token) | yes (MCP) | reinstall its plug-in after each GIMP minor upgrade (the folder is named for 3.2, 3.4…) |
| Inkscape | vector art, icons, UI | edit the SVG as text, then `inkscape in.svg --export-type=png --export-filename=out.png --export-width=512` (`--export-id=X --export-id-only`, `--export-text-to-path`, `--actions`); MCP: aravindev/inkscape_mcp (`uvx inkscape_mcp`, headless plus a live D-Bus mode) | no | 1.4.4 stable; 1.5 changes multipage files |
| Laigter | normal, specular and occlusion maps from 2D sprites | `laigter --no-gui -d sprites/ -n -c -o -l maps/` (`-d` takes a file, a comma list or a folder; `-r preset` only if the user saved one, else its default profile; `-s` software OpenGL with no GPU context, `xvfb-run` with no display; `--check-changes` skips up-to-date maps) | no | releases, itch.io; not installed: offer it, or the user paints the maps |
| free-tex-packer | free atlas packer | `free-tex-packer-cli --project x.ftpp --output dir` (the project made in the app), or the `free-tex-packer-core` Node library | no | `npm install -g free-tex-packer-cli@<v>` |
| TexturePacker | commercial packer with a Godot format | `TexturePacker --data out.tpsheet --sheet out.png --format godot-spritesheet …`; `--exporter-list` names formats | no | the free Essential mode is non-commercial only and lacks many options: a commercial game needs a licence (ask) |
| Material Maker | procedural PBR materials (made in Godot) | `material_maker --export-material --target Godot -o out in.ptex` | no | releases |

- **No vision**: Krita `get_image`, GIMP `get_state_snapshot` and Aseprite `view_sprite` return
  pictures. Prefer Krita's `get_pixel`, Malloy's measured results and `wb studio check --palette`.
- **Run-code tools and open ports**: GIMP's 9877, nanayax3's Krita 5678, pebbly's 9931/9932,
  LibreSprite-MCP's 64823 and Pixelorama-MCP's 7373 take any local caller; of these bridges only
  SanSaSane's Krita one needs a token. Pixelorama-MCP adds a wildcard CORS header: use Pixelorama's
  CLI instead. KritaPilot updates itself from GitHub and bundles cloud gateways: not by default.
- **Aseprite**: Workbench keeps it to you, never an agent (it loads the user's extensions). Its CLI
  is order-sensitive (`--tag`, `--layer`, `--split-layers` apply to the files after them). Malloy's
  edit tools save into the source `.aseprite` in place: work on a copy. pebbly's `submit` opens a
  public pull request to its gallery: a GitHub post, never without a yes.
- **Name collisions**: PyPI `gimp-mcp` isn't gimp-mcp/gimp-mcp (that ships as `gimp-mcp-plugin`);
  PyPI `aseprite-mcp` isn't diivi's; PyPI `krita-mcp` is thuanlm215's, not SanSaSane's.
- **Krita 6** is Qt6: plugins written for PyQt5 break. Close Krita before installing a plugin (it
  rewrites `kritarc` on exit). HKUDS/CLI-Anything's GIMP, Inkscape and Krita harnesses edit their
  own JSON project, not the user's real file.
- **Normal maps without vision**: check each map has the sprite's size and alpha and a dominant
  blue channel (`wb studio check`). Into Godot: a CanvasTexture's normal slot, lit by a PointLight2D.
- **Into Godot**: godot-aseprite-wizard (`.aseprite` to SpriteFrames or AnimationPlayer);
  Importality (Aseprite, LibreSprite, Krita, Pixelorama files); TexturePacker Importer makes
  AtlasTextures on Godot 4 (no TileSets there). free-tex-packer's GodotAtlas needs that importer
  and loses trim offsets (keep trimming off); its GodotTileset is Godot 3 only.

## 3D, voxels, rigging

| App | For | How to drive it (pick first) | Open | Install & update |
|---|---|---|---|---|
| Blender | modelling, UVs, baking, rigging, animation, rendering sprites, glTF export | headless bpy: `blender -b file.blend --factory-startup --python-exit-code 1 -P x.py -- args`, export with `bpy.ops.export_scene.gltf(filepath=…, export_format='GLB')`; for the user's open scene, Blender Lab's official MCP (projects.blender.org/lab/blender_mcp) | no (yes for the live MCP tools) | Blender: the user's source; add-ons `blender -c extension sync` then `update` |
| Blender Lab MCP | inspect, debug and script an open scene; bundled API and manual search; Blender 5.1+ | stdio server `uv tool run --from git+https://projects.blender.org/lab/blender_mcp.git@v1.0.3#subdirectory=mcp blender-mcp --transport stdio`; add-on `blender -c extension install-file -r user_default -e mcp-1.0.3.zip` | Blender with `--online-mode` (or `--background --online-mode --command blender_mcp`) | pin a tag; updates on its Gitea releases; fixes go to projects.blender.org (not GitHub) |
| ahujasid/mcp-for-blender | community, 36.9k stars: scene building, asset search, paid generators | `uvx mcp-for-blender` with `DISABLE_TELEMETRY=true`; its setup asks which clients to edit | yes | GPL from 2.4.0; `uvx mcp-for-blender@<v>`; `… update` refreshes add-ons |
| Blockbench | blocky low-poly models, box UVs, Minecraft formats, glTF | headless `.bbmodel` server: `npx -y github:jasonjgardner/blockbench-mcp-plugin#<tag> --root ./models` (sandboxed to `--root`, safe for parallel use); the desktop plugin for live edits and glTF export | no (yes for the plugin) | pin a tag; the desktop plugin loads from GitHub Pages and updates itself |
| glTF Transform | inspect, validate, clean and shrink glTF | first `npx @gltf-transform/cli@4.5.1 inspect in.glb` (its texture and mesh tables say what is big; usually textures). For Godot: single commands (`prune`, `dedup`, `weld`, `resize --width 1024`), or `optimize in.glb out.glb --compress false --texture-compress false --flatten false --join false --simplify false --palette false --instance false`; for a web engine the default `optimize` (meshopt, webp). Then `validate`; write `<name>-v2.glb` and report the sizes before and after | no | pin the version |
| Goxel | open voxel editor, `.vox` to glTF | `xvfb-run goxel in.vox -e out.gltf` (it opens a window even to export); `--script x.js` | no | distro (Flathub's is old) |
| MagicaVoxel | voxel art and renders | GUI only (Windows, macOS): write `.vox` files and let the user open them; exports obj, slices, ply, iso sprites, no glTF | yes | by hand; never bundle it (its licence) |
| Mixamo | auto-rig a humanoid, stock animations | by hand in the browser: you prepare the mesh, then handle the FBX | yes | Adobe ID; its terms ban use for AI training: never automate it |

- **Blender**: two servers called "Blender MCP" both use port 9876 with no token; only one can
  listen. `uvx blender-mcp` installs the community one, not Blender Lab's. Both run arbitrary
  Python with the user's rights (Blender Lab says: use a VM): yours only. Pass `--online-mode` for
  the session, never flip the user's preference. Sculpt and paint strokes fail headless. Save to a
  new file (`bpy.ops.wm.save_as_mainfile(filepath=…, copy=True)`). djeada/blender-mcp-server is the
  one bridge with a token and a policy file (small).
- **Skills**: EL4CTEO/blender-skills (MIT; 26 of 28 under 8,000 bytes; headless-first, a Godot
  export skill) fits the agents' library as it is. scenario-labs/skills (12–22 KB, steers to a paid
  platform), Hermes Agent's Blender skill (15 KB) and elithril/blender-kiln are for you to read.
  arjun988/blender-skills needs ahujasid's server in an open Blender.
- **Godot import**: glTF 2.0 is Godot's recommended format. Godot refuses a glTF whose
  `extensionsRequired` lists Draco, meshopt or KHR_mesh_quantization, which gltf-transform's
  default `optimize` writes. Flatten, join and palette destroy name hints. Name suffixes set node
  types: `-col`, `-colonly`, `-convcol`, `-navmesh`, `-occ`, `-rigid`, `-noimp`, `-loop`/`-cycle`.
  Direct `.blend` import runs Blender on every import, needs it on every machine, and wants an
  official blender.org build (not a distro or Flatpak one). With blend shapes, export deformation
  bones only.
- **Blockbench**: the headless server has no glTF export; turn off `risky_eval` (any JavaScript) in
  the desktop plugin's settings. Its plugin is outside Blockbench's store, which bans AI features.
- **Mixamo into Godot**: set the Skeleton3D's BoneMap to SkeletonProfileHumanoid, Rest Fixer on;
  rests must match, not just names. Open alternatives: Quaternius' Universal Animation Library (CC0),
  Rigify.
- **Voxels into Godot**: Zylann/godot_voxel's `.vox` importer, or Blender's `.vox` extension, then
  `.glb`. MagicaVoxel keeps 256 colours per model: check with `wb studio check --palette`.
- New "AI-native" 3D tools (forma, crucible, SculptForge) are days or weeks old: don't recommend
  them yet.

## Free asset libraries

| Source | What | How to get it | Licence |
|---|---|---|---|
| Poly Haven | HDRIs, PBR textures, models | `https://api.polyhaven.com/assets?type=models`, `/files/<id>`; Blender's "Poly Haven Lite" extension | CC0; the API asks for a User-Agent naming Workbench (never the user) and a visible credit when an app shows live results |
| ambientCG | PBR materials, HDRIs | `https://ambientcg.com/api/v2/full_json?type=Material` | CC0 1.0; one person runs it, the API changes |
| Kenney | 2D, 3D, UI and audio kits | by hand from kenney.nl or itch.io (no API: don't scrape) | CC0 |
| Quaternius | low-poly packs, a humanoid animation library | by hand from quaternius.com | CC0 or QAL (no reselling): check each pack's `.txt` |

Pick 1k or 2k files for games. The small "CC0 asset" MCP servers are too young to recommend:
the APIs are simpler.
