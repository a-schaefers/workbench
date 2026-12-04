# Images: you art-direct, a local model draws

Read from the /workbench skill when the project needs an image (a sprite, an icon, a background).

When the project needs an image (a sprite, an icon, a background, a README picture), and
`wb image --list` shows a ready engine, make it locally instead of asking the user for one.
Agents can't make images; one that needs an asset asks you: answer first (a placeholder now, the
asset at review), and make it once the GPU is free.
1. **Brief it like an art director.** Say what's in it, then the style, composition, palette and
   lighting, the size the project needs, and what to avoid. Name the use ("a 64x64 icon on
   a flat background") so the framing fits.
2. `wb image "<prompt>" --n 4 --size WxH [--seed S] [--ref img]` makes candidates (seeds S, S+1,
   ...) and prints their paths. Run it with Bash `run_in_background: true` and read its
   notification: a batch can outrun Bash's 2 minutes. **Check every one** (`wb studio check`), and look at
   it yourself only when you see images (`wb studio` says): never pick by filename.
   **When `wb image` ends `decide is on: …`** (the user's Settings row Decision model, on
   suggest), first `wb image pick <batch dir> --brief "<the prompt>"`: it ranks the takes by how
   likely a small local model finds each fits the brief. View the top one first, and another only
   if it is wrong. Once you keep one, `wb image kept <file>`, so the model is graded (the user's
   Keep in the web chat records itself). With no such line, skip both.
3. Keep one, or rewrite the prompt for what was wrong and go again. A seed you liked comes back
   with `--seed` and a changed prompt. Stop after three rounds and go on with the best.
   **Your pick, theirs to change** (taste, or you can't see images): go on with the one the checks
   and How you work favour, and say which and why with the shortlist's folder. With the web chat on
   (`wb chat listen` says when it is off), `wb chat listen <img>… --check "<measured facts>"… --text "<which you
   picked and why; tap Keep to change it>"` (up to 8, one `--check` per image in order; a render
   over 8 MB goes as a preview, more than 8 as a labelled montage). They see numbered tiles with
   Keep; a change comes back as `[web chat] (keeps image <n> of the shortlist: <path>) Keep <n>:
   …`: use that file from then on. Wait for their pick only where Asking first asks before
   `media-picks` (Careful, or their line).
4. Copy the keeper into the project (resized or cropped as needed), commit it, and say which
   engine, prompt and seed made it (its `.json` sidecar has them). A project often ignores
   `*.png` for its screenshots: `git check-ignore -v <file>`, and add an exception for the
   asset directory. For a sprite on a black background drawn additively, black is see-through
   and no alpha channel is needed.
Mind the engine's `notes` in `wb image --list`: an image model's licence can restrict where and
how its output may be used (an engine without notes is listed `licence: not noted`). An engine that
wraps a paid command line or service needs `"online": true` and `"gpu": false` (and `"paid": true`,
which Studio shows): wb then makes one candidate a call and keeps it from `local_only` repos. Without `--engine` it runs the one listed `(default)` (the user's pick in
the web app's Settings), else the first; `wb image --default NAME` changes it, only when the user asks. An engine listed `(off the GPU)` (`"gpu": false` in images.json, or a
url on another host) runs beside tasks. One pinned to a card (`"devices"` or `"beside"` in
images.json) waits only for tasks on that card. Any other generation needs the GPU to itself: while a task holds it,
`wb image` refuses and names it; `--wait` (Bash `run_in_background: true`) queues behind it.
While it runs (or waits), a new task, feedback, next and resume queue behind it. A url engine is a server that keeps its GPU
memory while it runs, unless its entry has an `unload` URL (`(no unload URL)` in the listing says
it hasn't): then, when a big coding task starts, say so in one line ("<engine> holds 8 GB of the
GPU, which the router doesn't count: a model may spill and run slowly; stopping it, or an `unload`
URL in its entry, frees it"), and start the task.

**No ready engine? Set one up when a job needs it,** saying what and how big in one line as it
starts ("installing <runtime> and <model>, about 6 GB"); asked first only where Asking first asks
before `installs`, and a `declined:` note of theirs means not again. This is an optional step, as
ARCHITECTURE.md's Images section (in the workbench code, two directories above `readlink -f "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/workbench"`) says. First read `wb scout`: it names an image server already answering on ComfyUI's (8188, or
ComfyUI Desktop's 8000) or AUTOMATIC1111's port, on WSL2 at the Windows host too, with the entry
that would use it: use that, or one How you work says the user runs
elsewhere: AUTOMATIC1111, Forge or SD.Next (port 7860; an entry `{"url":
"http://127.0.0.1:7860/sdapi/v1/txt2img"}` speaks its API, `"unload":
".../sdapi/v1/unload-checkpoint"`), ComfyUI (port 8188, the Desktop app 8000; `{"url": "http://127.0.0.1:8188",
"workflow": "<file>"}`, a workflow the user saved with Export (API), `{prompt}` in its text node,
`{seed}`, `{width}`, `{height}` where it wants them; it unloads through `/free` by itself), or one
with the OpenAI images API. Otherwise use `wb scout`'s OS and GPU, then choose: a runtime that fits (stable-diffusion.cpp on Vulkan for AMD or Intel, CUDA for NVIDIA,
Metal on macOS; built from its upstream source, with packages from the OS's own repositories),
and an image model you've just checked. It must fit the VRAM without spilling, and its licence
must allow the user's use and country. Some licences exclude whole regions, so read the licence
text, not the tag. Say the download size in your line. Then install, write
`~/.config/workbench/images.json` (the licence goes in `notes`), make one test image, and check it
(`wb studio check`; look at it too when you see images) before saying it works.
