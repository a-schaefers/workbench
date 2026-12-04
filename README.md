<p align="center"><img src="docs/logo.jpg" alt="Workbench: a warm light directing three little robot craftsmen at a workbench" width="720"></p>

# Workbench

Workbench is a harness and creative studio for OpenCode and Claude Code. An orchestrator agent
plans and reviews the work and makes media; OpenCode subagents via API or GPU write the code.

<p align="center"><a href="https://github.com/sponsors/a-schaefers"><img alt="Sponsor me on GitHub" src="https://img.shields.io/badge/Sponsor%20me-on%20GitHub-ea4aaa?style=for-the-badge&logo=githubsponsors&logoColor=white"></a></p>

<p align="center">
<a href="https://github.com/a-schaefers/workbench/actions/workflows/check.yml"><img alt="tests" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/check.yml?branch=main&label=tests"></a>
<a href="https://github.com/a-schaefers/workbench/actions/workflows/nightly.yml"><img alt="newest Claude Code" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/nightly.yml?branch=main&label=newest%20Claude%20Code"></a>
<a href="https://github.com/a-schaefers/workbench/actions/workflows/opencode.yml"><img alt="newest OpenCode" src="https://img.shields.io/github/actions/workflow/status/a-schaefers/workbench/opencode.yml?branch=main&label=newest%20OpenCode"></a>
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

[2.6](https://github.com/a-schaefers/workbench/releases/tag/v2.6), released December 3, 2026, takes
Workbench well beyond code.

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
the chat, the project's recipe, your *How you work* page, what it has learned about you, and finally a
default ladder. It shows how it will choose on the Studio page. As it learns your habits it updates
*How you work* and tells you each change, so nothing it does is hidden.

## What you need

- [OpenCode](https://opencode.ai) 2.3 or newer, even if you work in Claude Code, because the
  subagents run in it.
- Git 2.34 and Python 3.11 or newer, on Linux, macOS or WSL2.
- A model for the subagents: an API provider connected in `opencode` with `/connect`, or a local
  model with tool calls and a 32K context window (at least 16K). If you have neither, the
  orchestrator agent suggests a model for your GPU and can install Ollama and pull it for you.
- To use it in [Claude Code](https://claude.com/claude-code), a Claude subscription or an API key.
- Optional: [tmux](https://github.com/tmux/tmux). With it, you can join a Claude Code conversation
  that Workbench runs in the background while it is still working (`wb chat live on`), not only after
  it stops.

## Install

Install the plugin in one of:

### OpenCode Workbench: (CLI only)

```sh
opencode plugin add 'github:a-schaefers/workbench#main'
```

Open OpenCode in your project, pick the strongest model you have, local or API, for the orchestrator
agent in `/models`, and type `/workbench`. OpenCode keeps the plugin up to date.

### Claude Code Workbench: (CLI only)

```sh
claude plugin marketplace add a-schaefers/workbench
claude plugin install workbench@workbench
```

Open Claude Code in your project, choose the strongest Claude model for the orchestrator agent with
`/model`, and type `/workbench`.

## Architecture

<p align="center"><img src="docs/architecture.svg" alt="The developer talks to the orchestrator agent (Claude Code or OpenCode), which plans, writes specifications and reviews. A task router sends each task to API subagents (low-cost cloud models, spending limits) or local subagents (GPU-hosted models, hardware-aware routing). They implement, test and retry in isolated worktrees, then the work goes to review, approval and merge." width="480"></p>

## Using it

After `/workbench`, talk to the orchestrator agent as you normally would; the first time, it asks a
few questions to set things up. The web app at `http://localhost:8090/#token=…`, linked from the
Workbench panel, has the same chat beside the subagents' tasks, your stats and settings. Turn on
New chat in its Settings and it can also start a conversation in one of your projects with no
terminal open; you can open that conversation in a terminal later.

## Models and cost

Workbench is free and open source. A task on your GPU uses its electricity, and your provider
bills the subagents' API use. The web app's Stats show what the week's tasks spent: the GPU's
energy, the API dollars and, when Claude Code is the orchestrator agent, its tokens (OpenCode's
aren't measured).

Workbench sorts the subagents' work into large steps, small steps and writing such as docs, and lets
you give each of these [roles](ARCHITECTURE.md#roles-which-model-a-kind-of-work-goes-to) its own
model. The three most common setups:

- **All local:** OpenCode with a strong local thinking model as the orchestrator agent, and local
  models for the subagents. Nothing leaves your machine and nothing is billed per token, but the
  GPU must hold both models at once.
- **All API:** a premium model as the orchestrator agent, such as Claude Opus in Claude Code, and a
  low-cost API model for the subagents. No GPU needed.
- **Hybrid:** a premium orchestrator agent, with the subagents' work split between your GPU and an
  API model. Users split two ways:
  - **The GPU takes the large steps,** where most of the API spend would otherwise go. A strong
    local model such as Qwen 3.8 27B or larger suits it.
  - **A fast API model takes the large steps,** such as DeepSeek V4.1 Flash or better, and the GPU
    keeps the small steps and writing.

  Either way, if you allow it (Settings, *When the GPU is busy*; off by default), the API model takes
  the GPU's steps while it's busy instead of making them wait.

On a GPU, Workbench [detects your hardware](ARCHITECTURE.md#models-found-loaded-chosen) and learns
from your results which local model suits each kind of work. Once a week it checks for better ones.
Ollama has the fullest support. Any OpenAI-compatible server [works
too](ARCHITECTURE.md#running-your-own-server), even one on another machine.

A GitHub Copilot sign-in works for the subagents too. Paid API usage counts against one daily
[spending cap](ARCHITECTURE.md#spend-what-an-api-task-costs) in dollars, across all providers.

## Safety and privacy

The subagents never touch your checkout, and their work is merged only after you accept it. Each
subagent runs in a [sandbox](ARCHITECTURE.md#what-the-agent-knows) that confines its writes to its
copy of the project and never lets it see your API key. It can run only listed commands, and git
only to read. The sandbox uses Landlock on Linux and Seatbelt on macOS.

Subagents on your own GPU don't send your code to any provider. A subagent on an API model sends
what it reads to that model's provider. The orchestrator agent sends what it reads to its own
model's provider, unless that model is local.

## What else it does

- Add the word `deepcode` to a request and the orchestrator agent runs several subagents in parallel
  that check each other's work, then judges what they produce. Workbench ships
  [flows](ARCHITECTURE.md#deep-workflows) for building, auditing, fixing and comparing attempts, and
  you can write your own.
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

Each program gets a token of its own, made on the page or with `wb chat token add <name>`, and you
can revoke it there at any time. A token is one of two kinds:
- **A program's token:** the program can send requests and read the orchestrator agent's replies,
  but its requests never count as your yes: work on the roles you set up runs, but what Workbench
  asks you first (by default, posting to GitHub, merging, erasing your files for good and using a
  real person's face or voice) waits for you.
- **A token that speaks as you** (`--as-user`, or "speaks as you" on the page): its messages count
  as yours, and it can change Settings. Only you can make one, never the orchestrator agent.

With `--dispatch`, a token's request to a project with no session open starts a conversation
there with no terminal: the orchestrator agent works on it, refuses anything that needs your yes,
and replies to the program, with a sentence for it to pass on: what is happening and the command
that opens the conversation at your computer. To take it over, run `wb attach` in that project:
it shows what the orchestrator agent is doing, waits for it to finish (or `--stop` ends it), then
opens the conversation in your terminal. Once you close it, the program's next request carries
it on. Only you can
allow this, and it never starts when the orchestrator agent runs on your GPU.

`wb chat token add <name> --dispatch --new-under ~/repos` sets this up in one step: the web app
starts with the machine from then on, a program's request can start a new project under
`~/repos`, and a conversation a restart cut off says so and goes on at the next request.

The ways in:
- **AI tools such as Hermes Agent:** the [ask-workbench skill](skill/agents/ask-workbench/SKILL.md)
  gives the tool a script that sends a request and waits for the report.
- **Any MCP client** (Claude Desktop, Cursor, Gemini CLI and others): the same skill's MCP server,
  `mcp_server.py`, offers the same requests as tools.
- **Scripts:** the [chat API](docs/chat-api.md) is plain HTTP with the token in a header, so `curl`
  works. Its [OpenAPI file](docs/chat-api.yaml) describes every route. For work on a timer, use
  [`wb schedule`](ARCHITECTURE.md#scheduled-runs) instead.
- **Your phone:** the web app's [chat](ARCHITECTURE.md#the-web-chat) sends push notifications when
  a report or question arrives. To open
  it away from this machine, point a tunnel or proxy you trust at it, or ask the orchestrator agent.

## Contributing

Report bugs in the issue tracker. If you fix one yourself, Workbench keeps your fix across updates
and can send it upstream as a pull request, or as a .zip to email instead of using GitHub.
[CONTRIBUTING.md](CONTRIBUTING.md) shows how to set it up.

## License

MIT. Workbench is an independent project, not made by Anthropic or the OpenCode team.