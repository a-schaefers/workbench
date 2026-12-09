<p align="center"><img src="docs/logo.jpg" alt="Workbench: a warm light directing three little robot craftsmen at a workbench" width="720"></p>

# Workbench

Workbench turns your coding agent into an orchestrated creative studio.
The lead agent plans, reviews and makes media while subagents, on your
GPU or an API, write, test and run the work.

<p align="center"><a href="https://github.com/sponsors/a-schaefers"><img alt="Sponsor me on GitHub" src="https://img.shields.io/badge/Sponsor%20me-on%20GitHub-ea4aaa?style=for-the-badge&logo=githubsponsors&logoColor=white"></a></p>

<p align="center">
<a href="https://github.com/a-schaefers/workbench/actions/workflows/check.yml"><img alt="tests" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/check.yml?branch=main&label=tests"></a>
<a href="https://github.com/a-schaefers/workbench/actions/workflows/nightly.yml"><img alt="newest Claude Code" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/nightly.yml?branch=main&label=newest%20Claude%20Code"></a>
<a href="https://github.com/a-schaefers/workbench/actions/workflows/opencode.yml"><img alt="newest OpenCode" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/opencode.yml?branch=main&label=newest%20OpenCode"></a>
<a href="https://github.com/a-schaefers/workbench/actions/workflows/agy-newest.yml"><img alt="newest Antigravity" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/agy-newest.yml?branch=main&label=newest%20Antigravity"></a>
<a href="https://github.com/a-schaefers/workbench/releases"><img alt="release" src="https://img.shields.io/github/v/release/a-schaefers/workbench?label=release&color=blue"></a>
<a href="#what-you-need"><img alt="Python, standard library only" src="https://img.shields.io/badge/Python-stdlib%20only-3776ab"></a>
<a href="#what-you-need"><img alt="Linux, macOS, WSL2" src="https://img.shields.io/badge/runs%20on-Linux%20%C2%B7%20macOS%20%C2%B7%20WSL2-555"></a>
<a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/github/license/a-schaefers/workbench"></a>
<a href="https://github.com/a-schaefers/workbench/commits/main"><img alt="last commit" src="https://img.shields.io/github/last-commit/a-schaefers/workbench"></a>
</p>

https://github.com/user-attachments/assets/30ba580b-2e35-461e-bd69-057dcde1059e

<sub>No player above? GitHub's mobile app shows only a link: [watch the video here](https://github.com/a-schaefers/workbench/raw/main/docs/workbench-video-v8.mp4).</sub>

> "Workbench is considerably more sophisticated than a conventional AI coding plugin. It is
> effectively an orchestration and execution infrastructure that combines premium reasoning models,
> inexpensive API models and locally hosted models into a coordinated development environment."
>
> ChatGPT, asked with no other context to investigate and rate the project
> ([the full review](https://chatgpt.com/share/6b11c30f-76b8-83e9-9306-f92b4de8a2db)).

<p align="center"><img src="docs/review-rating-breakdown.png" alt="The review's rating breakdown: architectural design 9.3, security engineering 8.7, technical ambition 9.5, testing and CI 9.0, cost optimization 8.0, documentation 8.7, extensibility 8.5, maintainability 7.0, production maturity 6.5, community and adoption 4.5, each out of 10" width="560"></p>

You describe a change to the orchestrator agent, which splits it into steps, writes a test for each
one, and hands each step to a subagent running the model you chose for it, on your GPU or an API.
Each subagent works on its own branch in a separate copy of the project. After each attempt the
step's test runs; if it fails, the subagent sees the error and tries again without involving the
orchestrator agent. When the test passes, the orchestrator agent reviews the change and reports to
you. Each step is sized to the model that writes it ([why](ARCHITECTURE.md#why-its-built-this-way)).

## What's new in 2.6

[2.6](https://github.com/a-schaefers/workbench/releases/tag/v2.6), released December 3, 2026, gives
the orchestrator agent media work beside code.

| Work | What the orchestrator agent does |
|---|---|
| [Images](ARCHITECTURE.md#images) | Makes them with local generators, or paid ones within a limit you set |
| [Audio](ARCHITECTURE.md#audio) | Makes and processes speech, sound effects and music |
| [Video](ARCHITECTURE.md#video) | Makes clips and edits them with FFmpeg |
| [Creative apps](ARCHITECTURE.md#the-studio) | Works in your apps through their MCP servers and ArtCraft skills |
| Your preferences | Learns how you work |
| Your tools | Keeps the apps and tools it uses up to date |
| Other projects | Prepares fixes for bugs it finds in those tools, to send upstream |

**The Studio goes far beyond ffmpeg and ImageMagick.** It has deep support for the ArtCraft suite:
PhotoCraft, VectorCraft, FilmCraft, LightCraft, TextureCraft, MaterialCraft, and SoundCraft. Blender
with its MCP server. Aseprite for 2D game sprites. Generative work through ComfyUI. Local speech with
Kokoro and Qwen, sound effects with MOSS, music with ACE-Step, and a lot more. It knows the general
landscape of tools, can help set them up, keep your stack up to date, and make recommendations for
your flow.

It is also fully in tune with generative multimedia API providers such as VidLab and Higgsfield, and
others. These give you **more than 130 models from over twenty makers**, including Seedance, Kling,
Veo, and Wan for video, Nano Banana Pro and GPT Image for stills, and ElevenLabs for voice.

All of this Studio support begged a question, and we developed a solution. **Should we use local
tools, API tools, or both? How does it know what you want?** Once a machine has a real creative
stack, almost any request can be done by several tools. They overlap, work differently, and cost
differently. A list in the code can't know what's installed on your machine or which tool you'd reach
for. An orchestrator agent left to guess would choose differently from one session to the next, and
could spend money you didn't mean to spend.

Workbench **checks what this machine actually has, then decides in a fixed order**: what you say in
the chat, the project's recipe, the *How you work* page in the web app's Studio, its notes on your
tools, and finally the simplest tool that can do the job. The Studio page shows how it will choose.

## What you need

- [OpenCode](https://opencode.ai) 2.3 or newer, even if you work in Claude Code, because the
  subagents run in it.
- Git 2.34 and Python 3.11 or newer, on Linux, macOS or WSL2.
- A model for the subagents: an API provider connected in `opencode` with `/connect`, or a local
  model with tool calls and a 32K context window (at least 16K). If you have neither, the
  orchestrator agent suggests a model for your GPU and can install Ollama and pull it for you.
- To use it in [Claude Code](https://claude.com/claude-code), a Claude subscription or an API key.

## Install

Install the plugin in OpenCode, Claude Code or Antigravity CLI.

### OpenCode Workbench (CLI only)

```sh
opencode plugin add 'github:a-schaefers/workbench#main'
```

Open OpenCode in your project, pick the strongest model you have, local or API, for the orchestrator
agent in `/models`, and type `/workbench`. OpenCode keeps the plugin up to date.

### Claude Code Workbench (CLI only)

```sh
claude plugin marketplace add a-schaefers/workbench
claude plugin install workbench@workbench
```

Open Claude Code in your project, choose the strongest Claude model for the orchestrator agent with
`/model`, and type `/workbench`.

### Antigravity CLI Workbench (`agy`)

```sh
git clone https://github.com/a-schaefers/workbench
workbench/bin/wb setup --agy
```

`wb setup --agy` links the plugin, installs Workbench-managed skills, and configures `statusLine`
in `~/.gemini/antigravity-cli/settings.json` (`stack_with_default: true`). Open `agy` in your project
and type `/workbench` (`wb setup --agy --uninstall` removes the plugin link, Workbench-managed skills,
and Workbench's `statusLine` entry while keeping your own skills and settings untouched).

The side panel is its own terminal program, `wb pane`: the opening animation, the live task list,
the followed task's transcript or diff, and the apprentice robot. When you run `agy` inside `tmux`,
`/workbench` opens it in a right-hand split for you, without moving the keyboard from `agy`'s prompt
(`/workbench-quit` closes it again). Outside `tmux`, run `wb pane` in a second terminal.

Recommended `~/.tmux.conf` settings for `agy` and `wb pane`:

```tmux
set -g mouse on                          # click a pane to focus it, drag a border, wheel to scroll
set -g history-limit 50000               # scrollback for long conversations
set -sg escape-time 10                   # Esc reaches agy at once
set -as terminal-features ',xterm*:RGB'  # 24-bit colour for the splash and the robot
```

- `tmux source-file ~/.tmux.conf` applies it to a running server.
- With the mouse on, Shift+drag uses the terminal's own selection (copy to the clipboard as usual).
- The wheel over `agy`'s side enters `tmux`'s copy mode; `q` leaves it.
- Start `agy` in `tmux` with `tmux new -s agy 'agy …'`, then `/workbench`.

Optional: to let Workbench's non-gated MCP tool calls run without a confirmation prompt each time, add
`"mcp(workbench_wb/*)"` to `permissions.allow` in `~/.gemini/antigravity-cli/settings.json` (gated
changes still ask first).

If you already have your own `statusLine` in `~/.gemini/antigravity-cli/settings.json`, `wb setup --agy`
leaves it untouched; stack Workbench's with yours by piping stdin to both:

```json
"statusLine": { "type": "command", "command": "in=$(cat); printf '%s' \"$in\" | <your-command>; printf '%s' \"$in\" | ~/.gemini/config/plugins/workbench/bin/statusline", "stack_with_default": true }
```

Optional: to let an `agy` Workbench session talk to another Workbench driver over the local chat
API, give it a teammate token of its own (`wb server token add <name>`, kept for example at
`~/.workbench-tokens/<name>`) and add `ask-workbench` to `~/.gemini/config/mcp_config.json`.
`wb setup --agy` never writes a token path; the server's `env` is yours to fill:

```json
{
  "mcpServers": {
    "ask-workbench": {
      "command": "python3",
      "args": ["/path/to/workbench/skill/agents/ask-workbench/scripts/mcp_server.py"],
      "env": {
        "WORKBENCH_URL": "http://localhost:8090",
        "WORKBENCH_TOKEN_FILE": "~/.workbench-tokens/<name>"
      }
    }
  }
}
```

## Architecture

<p align="center"><img src="docs/architecture-roles.svg" alt="The developer talks to the orchestrator agent (Claude Code or OpenCode), which plans, writes specifications and reviews. A task router sends each task to API subagents (any provider's models, a model per role) or local subagents (GPU-hosted models, hardware-aware routing). They implement, test and retry in isolated worktrees, then the work goes to review, approval and merge." width="480"></p>

## Using it

After `/workbench`, talk to the orchestrator agent as you normally would; the first time, it asks a
few questions to set things up. You don't need to learn the settings or set up the Studio: the
orchestrator agent runs both for you, tuning the settings and adding your tools as it learns what you
want, and tells you each change. Change anything yourself whenever you like, or ask for a change in
plain words: you work on it together. It spends money, raises a limit or posts to GitHub only when you
say so. The web app at `http://localhost:8090/#token=…`, linked from the
Workbench panel, has the same chat beside the subagents' tasks, your stats and settings. Turn on
**New chat** in its Settings to start a conversation in one of your projects from the web app, with no
terminal open.

## Models and roles

The subagents run on any model OpenCode can reach: API models from any provider, local models on
your GPUs, or an OpenAI-compatible server elsewhere on your network. Workbench mixes them and runs
many subagents in parallel.

### Roles

[Roles](ARCHITECTURE.md#roles-which-model-a-kind-of-work-goes-to) let you decide which model does
which kind of work, since hard engineering, small edits, prose and media each have models that do
them best. Each kind of work the orchestrator agent hands to a subagent goes to a role, and each
role has its own model, on your GPU or from an API provider, with its own fallback.

Three roles come built in, and you can add as many of your own as you need:

- **Complex coding:** features, fixes across files, refactors, anything with tests to get right.
- **Trivial coding:** small mechanical changes, such as a rename, a one-line fix or a comment.
- **English writing:** documentation, README sections, release notes and messages.

The orchestrator agent picks a role by its **Used for** description, which you can rewrite for any
role. You can also limit a role to skills you choose.

To add a role, use **Add a role** in Settings, or ask the orchestrator agent. Give it a label and a
Used for description, then choose what it runs on and its model, as for any role.

A role can also make media instead of code: give it one of your image, audio or video engines,
local or a paid service, and that kind of work goes there. For example:

- **Sound effects** on MOSS, on your own GPU, for a game's hits, footsteps and menu clicks.
- **Voice-over** on ElevenLabs, for narration and character lines.
- **Video clips** on Veo through VidLab, for trailers and short product shots.

Setting up roles by hand is optional: the orchestrator agent also shapes them as you work. When it
keeps getting a kind of work that no role fits, it adds a role for it, media roles included. When a
role's results show that another model gets more of its work accepted, or does as well for less, it
moves the role to that model. When you tell it how you want a role set up, it keeps that in **How you
work** and follows it from then on. It never changes a role you set yourself. It never moves a setup
that runs only on your GPU onto a paid API, or any setup onto a provider you don't already use.
Whether it asks you before a change is up to the **Asking first** setting in Settings. Each change is
announced with a way to undo it, and undoing one records your choice, so it isn't made again.

### Setups

- **All local:** a strong local model as the orchestrator agent in OpenCode, and local models for
  the subagents. Nothing leaves your machines.
- **All API:** a frontier model as the orchestrator agent, such as Claude Opus in Claude Code, and
  API models for the subagents. No GPU needed.
- **Hybrid:** an API model as the orchestrator agent, with the roles split between your GPUs and API
  models: for example, Complex coding on a large local model and English writing on an API model,
  or the reverse. A role set to run on **Both** (in Settings) prefers the GPU and moves new work to
  its API model while the GPU is busy.

On a GPU, Workbench [detects your hardware](ARCHITECTURE.md#models-found-loaded-chosen) and learns
from your results which local model suits each kind of work. Once a week it checks for better ones.
Ollama has the fullest support; [other servers](ARCHITECTURE.md#running-your-own-server) and a
GitHub Copilot sign-in work too.

The web app's Stats show what each week's tasks used: GPU energy, API spend and, under Claude Code,
the orchestrator agent's tokens. You can set a daily [limit on API
spend](ARCHITECTURE.md#spend-what-an-api-task-costs) across all providers.

## Safety and privacy

The subagents never touch your checkout, and their work is merged only after you accept it. Each
subagent runs in a [sandbox](ARCHITECTURE.md#what-the-agent-knows) that confines its writes to its
copy of the project and never lets it see your API keys or your Claude subscription's token. It
can't read your credential files, your Emacs's own folder or anything you hide with `wb hide`. It
can run only listed commands, and git only to read. The sandbox uses Landlock on Linux and Seatbelt on macOS.

Subagents on your own GPU don't send your code to any provider. A subagent on an API model sends
what it reads to that model's provider. The orchestrator agent sends what it reads to its own
model's provider, unless that model is local.

## Sandboxed subagents

A [sandbox profile](ARCHITECTURE.md#sandbox-profiles) runs a subagent with one MCP server's tools and
nothing else of yours: no files, no shell, and on Linux a network of its own. Mail and a web browser,
each in an Emacs of their own, are the first two. You can talk with one from the web app
(`/sandbox mail`). The orchestrator agent can also [ask it a question](ARCHITECTURE.md#the-orchestrators-door)
and get back one JSON object, checked against a schema. When a profile holds your data, that answer
can only be IDs, counts, dates, yes or no, and fixed choices, so the orchestrator agent never reads
your mail.

A profile runs on its role's model: on your GPU, from an API provider, or [on your Claude
subscription](ARCHITECTURE.md#claude-code-as-a-sandbox-engine) through Claude Code, after you run
`wb setup --claude-code` once. This works the same with either orchestrator, OpenCode or Claude Code.
[Building on Workbench's sandbox](ARCHITECTURE.md#building-on-workbenchs-sandbox) explains how to
add your own.

## What else it does

- Add the word `deepcode` to a request and the orchestrator agent runs several subagents in parallel
  that check each other's work, then judges what they produce. Workbench ships
  [flows](ARCHITECTURE.md#deep-workflows) for building, auditing, fixing and comparing attempts, and
  you can write your own. Their roles (Finder, Verifier, Judge, Fixer, Reviewer, Builder, Chooser
  and Critic) each use a built-in role's model until you give it one.
- You can [schedule](ARCHITECTURE.md#scheduled-runs) work to run on a timer, even with OpenCode and
  Claude Code closed.
- Tasks run in the background, survive a restart of OpenCode or Claude Code, and [keep the machine
  from sleeping](ARCHITECTURE.md#kept-awake). After a reboot, ask the orchestrator agent to resume
  them.
- Accepted commits carry your name as author and a
  [trailer](ARCHITECTURE.md#git-commits-and-projects) naming the model that wrote the code.
- When a review turns up a lesson, the orchestrator agent records it as a
  [skill](ARCHITECTURE.md#the-skill-library) and gives it to later subagents.
- To have the orchestrator agent finish the subagents' open tasks itself when you quit, use
  `/workbench-quit-and-hand-back` (in Claude Code, `/workbench-quit-and-hand-back-claude`).

Every command, setting and file is described in [ARCHITECTURE.md](ARCHITECTURE.md).

## Connecting other apps

Other programs can talk to the orchestrator agent through Workbench's web app, which listens only
on this machine. Its **Connect** page shows each way in, with setup you can copy for this machine,
and makes the token each program uses.

![The Connect page: a check of a token, three programs' tokens with Revoke buttons, and setup steps to copy](docs/connect-page.png)

### Access and approval

Workbench gives two levels of access to programs that connect to it:
- **Program tokens** are for other programs and AI tools. A program with one can send
  requests and read the replies in its own conversations. The orchestrator agent handles those
  requests the way it handles yours, using the models and roles you have configured. A program token
  cannot approve anything on your behalf, change Settings, or read your other conversations. It
  works only from this machine.
- **User tokens** ("speaks as you" on the Connect page) carry your authority. Messages sent with
  one are treated as yours, and the token can approve actions and change Settings. Only you can
  create one. The orchestrator agent is never given one, so it can never approve its own requests.

You choose in Settings, under **Asking first**, which actions wait for your approval. By default they
are posting to GitHub, merging into your branches, permanently deleting files, and
using a real person's face or voice. When work started by a program token reaches one of these
actions, it pauses until you approve or decline it, in your terminal or in the web app.

You can revoke any token on the Connect page at any time.

### Conversations started by other programs

You can let a program token open work in a project where no session is running ("dispatch"). The
orchestrator agent then works without a terminal, as in a conversation started with New chat. If
it reaches an action that needs your approval, you get a card in the web app, and an action left
unanswered is declined. To take over a conversation running without a terminal, run `wb attach` in
the project. You see what the orchestrator agent is doing, and once its current step finishes, the
conversation opens in your terminal. Dispatch is off unless you turn it on, and it doesn't run when
the orchestrator agent's model is on your GPU.

Turning on dispatch for a token also makes the web app start with the machine, and a conversation
cut off by a restart continues at the program's next request. You can also let that token's
requests start new projects in a folder you choose.

The ways in:
- **AI tools such as Hermes Agent:** the [ask-workbench skill](skill/agents/ask-workbench/SKILL.md)
  gives the tool a script that sends a request and waits for the report.
- **Any MCP client** (Claude Desktop, Cursor, Gemini CLI and others): the same skill's MCP server,
  `mcp_server.py`, offers the same requests as tools.
- **Scripts:** the [chat API](docs/chat-api.md) is plain HTTP with the token in a header, so `curl`
  works. Its [OpenAPI file](docs/chat-api.yaml) describes every route.
- **Your phone:** the web app's [chat](ARCHITECTURE.md#the-web-chat) sends push notifications when
  a report or question arrives. To open it away from this machine, point a tunnel or proxy you
  trust at it.

## Contributing

Report bugs in the issue tracker. If you fix one yourself, Workbench keeps your fix across updates
and can send it upstream as a pull request, or as a .zip to email instead of using GitHub.
[CONTRIBUTING.md](CONTRIBUTING.md) shows how to set it up.

## License

MIT. Workbench is an independent project, not made by Anthropic or the OpenCode team.