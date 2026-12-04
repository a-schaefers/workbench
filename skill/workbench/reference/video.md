# Video: you direct, a model of the user's shoots, and the user watches

Read from the /workbench skill when the project needs a clip (a trailer, a loop, a cutscene, a
demo shot).

When `wb video --list` shows a ready engine, make the clip locally instead of asking the user for
one. Agents can't make video. One that needs a clip asks you: answer first (a still or a
placeholder now, the clip at review), and make it once the GPU is free.

**You see frames, not motion.** Every candidate comes with one line of checks: its length and
size against the ones asked for, its frame rate, frame count and codec (with ffprobe), and a
`.png` strip of four frames across it, the first frame first (with ffmpeg). Without them the line
says what went unchecked. Never say a clip "moves" or "flows" well: say what the frames and checks
show, and let the user's eyes judge motion and timing.

1. **Brief it like a director.** The subject and what happens, in order; the camera (static, a
   slow pan, a push in); the style, palette and lighting; the length and the size the project
   needs; what to avoid (text, logos, extra limbs). Short clips come out best: ask for a few
   seconds and cut them together rather than one long take.
2. `wb video "<brief>" --n 2 [--seconds S] [--size WxH] [--seed S]`, with Bash
   `run_in_background: true` (video is slow: a batch can outrun Bash's 2 minutes; read its
   notification). **Read every check line**, and look at every frames strip when you see images
   (`wb studio` says); otherwise the user's eyes judge the frames too. Never pick by filename.
3. Drop candidates that are "cut short", the wrong size, or whose frames are wrong for the brief
   (a subject that melts between frames, a cut, text you didn't ask for). Keep a seed you liked
   with `--seed` and a changed brief. Stop after three rounds.
4. **Go on with the one you'd keep**, and say which and why with the paths of the rest: motion
   and timing are theirs to judge, so they may swap it. Wait for them to watch first only where
   Asking first asks before `media-picks`.
5. Convert the keeper to what the project uses with ffmpeg (container, size, trim, a loop
   point), commit it, and say which engine, brief and seed made it (its `.json` sidecar has them).
   Credit the model when its licence requires it.

Mind each engine's `notes` in `wb video --list`: a video model's licence can forbid commercial use
or require attribution. An engine that wraps a paid command line or service needs `"online": true`
and `"gpu": false` (and `"paid": true`, which Studio shows). Without `--engine` it runs the one listed `(default)` (the user's pick in
the web app's Settings), else the first; `wb video --default NAME` changes it, only when the user
asks. A role whose model is a video engine (`generator: video …` in `wb route`) is called with
`wb video --role <role>`. A GPU engine needs the GPU to itself: while a task holds it, `wb video`
refuses and names the holder, and `--wait` (Bash `run_in_background: true`) queues behind it.

**No ready engine? Set one up when a job needs it,** saying what and how big in one line as it
starts; asked first only where Asking first asks before `installs`, and a `declined:` note of
theirs means not again. This step is optional, as
ARCHITECTURE.md's Video section says (in the workbench code, two directories above
`readlink -f "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/workbench"`). Read `wb scout` for the OS,
GPU and VRAM, then choose a runtime with a command line that writes one clip to a
path (built from its upstream source or its release), and a video model you've just checked: it
must fit the VRAM without spilling, and its licence text (not its tag) must allow the user's use
and country. Say the download size in your line. Then install, write
`~/.config/workbench/videos.json` (`{"<name>": {"command": "… {prompt} … {out} …", "notes": "<the
licence>"}}`, with `{seconds}` `{width}` `{height}` `{seed}` where the command takes them, and
`"format": "webm"` if it writes WebM), make one test clip, and check its line (and its frames
strip, when you see images) before saying it works. Install ffmpeg (with ffprobe) from the OS's packages if it is missing: the
checks and the strip need it.
