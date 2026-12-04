# Techniques: what the user asks for, how it's done, and how you know it worked

Read from `reference/creative.md` when a media request names a result, not a tool. Each row: what
they might say, the technique (a vendor's or the trade's term once, in brackets: say the plain
words to the user), the kind of tool that does it (the simplest first, the ladder's order), and
the check that accepts it. Which tool of that kind this machine has is `wb studio`'s answer;
which one they prefer, How you work's. "Eyes" in a check means yours only when you see pictures,
else the user's on a shortlist.

## Pictures

| They say | Technique | Kind of tool | Accept it when |
|---|---|---|---|
| "the same character in every picture" | generate from a reference picture of them (character reference) | a local generator that takes a reference (`wb image --ref`), or a service's character feature | a contact sheet shows one face and outfit throughout (eyes); sizes all alike |
| "the frames jitter" / "line them up" | frames on a common anchor (registration): one canvas size, the feet or pivot at the same point | ImageMagick: trim each, then extend to one canvas with a fixed gravity | `wb studio check`: every frame the same size; `magick identify -format '%@'` gives each one's opaque box, the anchor at the same point in each |
| "only my palette's colours" | palette remap, no dithering for pixel art (quantize to a fixed palette) | `magick … +dither -remap palette.png` | `wb studio check --palette`: 0 colours off it |
| "bigger, but keep the pixels crisp" | whole-number scaling with no smoothing (nearest neighbour) | `magick … -filter point -resize 400%` | size an exact multiple; the colour count unchanged |
| "bigger and sharper" (a photo, a painting) | upscaling (super-resolution) | a local upscaler, or the user's photo app | the size asked; a before-and-after crop at 100% (eyes) |
| "put the title on it" | set the text with a real font, never generated letters | ImageMagick, a vector app or the compositor, with the font file | the words are your command's, spelled right; the font's licence allows the use |
| "cut it out" / "remove the background, hair too" | a soft-edged cut-out (matting, an alpha matte) | a local matting tool, or the user's photo app | `wb studio check`: alpha, with a share of partly clear pixels at the edges; shown on a checkerboard (eyes) |
| "take that out" / "change just this part" | repaint inside a mask (inpainting) | a local generator with a mask, or the photo app | outside the mask the pixels are unchanged; size unchanged |
| "make it wider" | extend the canvas (outpainting) | a local generator with canvas extension | the new size; the original area unchanged |
| "a tile that repeats" | seamless tiling: offset by half, mend the seam | a generator with tiling, or `magick … -roll` and a touch-up | a 3×3 sheet of the tile shows no seam (eyes) |
| "the same look on all the photos" | one colour correction for the batch (a LUT, or matched levels) | ffmpeg or ImageMagick with one LUT, or the photo app's batch | one setting on every file; before and after on 3 to 5 (eyes) |
| "a sprite that walks in 8 directions" | 8 directions from renders of one 3D model turned 45° at a time, or from key poses drawn and mirrored (only a symmetric character mirrors) | a 3D app rendered by script; the user's pixel app for key poses | 8 files of one size and anchor, a sheet in direction order (eyes) |
| "an icon set" / "40 item pictures" | a batch from one locked recipe: same style words, seed and reference | you, looping `wb image` | a contact sheet per 16 to 25 (eyes); sizes and palette by `wb studio check` |

## Sound

| They say | Technique | Kind of tool | Accept it when |
|---|---|---|---|
| "as loud as other tracks on <platform>" | master to the platform's loudness: an integrated loudness target and a true-peak ceiling (LUFS) | ffmpeg's `loudnorm`, two passes | `wb studio check`: within 1 LU of the target, true peak at or under its ceiling (often -1 dBTP) |
| "cut the silences" / "tighten the pauses" | silence removal with a threshold and a shortest gap | ffmpeg's `silenceremove`, or an audio editor | shorter, no gap over the length asked; for speech the listener's words unchanged (`wb audio`'s check) |
| "a voice that sounds like…" (a description) | a voice from a description (voice design) | a local speech engine that takes a described voice (`wb audio --kind speech`) | the check line: words right (WER), no clipping; the voice itself is the user's ears |
| "music for the menu" / "a loop" | music generation, then a loop point on a beat with a short crossfade | a local music engine (`wb audio --kind music`), ffmpeg for the cut | the length; no click at the seam (peak there); taste is the user's ears |
| "a jump sound" / "an explosion" | sound effects, generated or synthesized (a retro synth for 8-bit) | a local sfx engine (`wb audio --kind sfx`) or a synth app | the lead trimmed, no clipping, a tail that decays (`wb audio`'s check) |
| "captions" / "subtitles" | captions from speech, timed (speech to text) | a listener engine (`"kind": "listen"`), ffmpeg to burn in or attach | the text matches the script; every cue inside the clip |
| "her voice reading this" (a real person) | a cloned voice | only from a recording of the user, or of someone who said yes | their yes, once per person, remembered (creative.md, the consult) |

## Video

| They say | Technique | Kind of tool | Accept it when |
|---|---|---|---|
| "vertical versions for shorts" | reframe 16:9 to 9:16, the crop following the subject | ffmpeg's `crop` with a fixed or keyframed centre | `wb studio check`: 1080×1920, same length; a frames strip shows the subject in frame (eyes) |
| "a slideshow with music" | timed stills, crossfades, a music bed faded out | ffmpeg | the length; audio present; the music level under speech |
| "the same clip, but…" | a generated edit of a clip (video to video) | a local or online video generator | same length and rate; a frames strip (eyes); motion is the user's |
| "copy my moves onto the character" | motion from a driving video onto a character (motion transfer) | a video generator that takes a driving clip | the length matches the driving clip; motion is the user's to judge |
| "make the mouth match the words" | lip sync | a local or online lip-sync tool | the length matches the audio; the user watches |
| "the same face in every shot" | a character reference held across shots (character consistency) | a generator with a reference, or a service's character feature | a strip per shot (eyes); a real person: their yes, once per person |

## 3D and games

| They say | Technique | Kind of tool | Accept it when |
|---|---|---|---|
| "a 3D model of…" | modelling in a 3D app, or from pictures (image to 3D) | the 3D app through its connection or a script; a generator for a draft | it opens in the app; a turntable strip renders (eyes); the polygon count fits the use |
| "add it to the scene" (a 3D app) | an edit through the app's connection | the 3D app, open with its add-on started: a connection to a closed app can't answer, so ask them to open it, or render by script headless instead | the app saves it; a render of the result |
| "a level" / "a tile map" | a level in a map editor, built from a tileset | the map editor: make the map in the app first (or ask them to), as a map editor's connection often only edits a file that exists | the editor opens it; the game loads it |
| "wire it into the game" (Godot) | scenes and scripts are text (`.tscn`, `.gd`), the editor for what's visual | an agent in the repo for many text edits; the editor or its plugin's connection (the editor open) for the rest | the project opens headless without errors; the scene runs |
| "pixel-art sprites for the game" | sprites at the game's size and palette, whole-number scale, one anchor | the user's pixel app; a generator for rough drafts, then remapped | `wb studio check --palette`: 0 off it; size and anchor alike; a sheet (eyes) |
