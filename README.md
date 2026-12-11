# Workbench

Your lead agent plans and reviews while sandboxed subagents, on your GPU or an API, write and test the code.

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

## How it works

<p align="center"><img src="docs/architecture-roles.svg" alt="The developer talks to the orchestrator agent, which plans, writes specifications and reviews. A task router sends each task to API subagents (any provider's models, a model per role) or local subagents (GPU-hosted models, hardware-aware routing). They implement, test and retry in isolated worktrees, then the work goes to review, approval and merge." width="480"></p>

You describe a change to the orchestrator agent, which splits it into steps, writes an acceptance
test for each one, and hands each step to a subagent running on your GPU or an API. Each subagent
works on its own branch in an isolated copy of the project. After each attempt the step's test runs;
if it fails, the subagent sees the error and retries without involving the orchestrator agent. When
the test passes, the orchestrator agent reviews the diff and reports back. Each step is sized to the
model that writes it ([why](ARCHITECTURE.md#why-its-built-this-way)).

Work is routed by [role](ARCHITECTURE.md#roles-which-model-a-kind-of-work-goes-to) (**Complex
coding**, **Trivial coding**, **English writing**, plus any custom or media roles you add), so you
can run all local, all API, or hybrid across GPUs and providers in parallel. You don't need to learn
the settings or set up the Studio: the orchestrator agent runs both for you, tuning settings as it
learns what you want and announcing each change. The web app at `http://localhost:8090/#token=…`,
linked from the Workbench panel, shows the same chat beside live tasks, stats and settings.

## Why

In a warm Claude Code session, handing a larger coding task off to a subagent costs the orchestrator
agent about half the tokens of writing the code itself
([measured](ARCHITECTURE.md#what-a-handoff-costs-claude-measured)).

**A real task, start to finish:** adding save and load for replay files in C, run paired on the same
Claude model (both graded by hidden tests and both passed) with a 27B local model at a 40K context
window on one 16 GB GPU. Handed off, it took 1 review round and ~48K weighted Claude tokens (9K
dispatch, 31K review wake, 8K accept) plus 0.03–0.16 kWh of GPU electricity (~1–5 cents), compared
to ~116K weighted tokens writing it directly (~25 cents of Claude tokens).

Cold-start sessions pay ~79K for base context and the skill either way (−10% to −18% on larger
tasks), a round sent back adds ~25K, and small mechanical tasks cost as much or more (+34% to +54%),
so batch small changes. The web app's Stats track your actual orchestrator agent tokens, GPU energy
and API spend, and you can set a [daily cap on API spend](ARCHITECTURE.md#spend-what-an-api-task-costs).

## What you need

- [OpenCode](https://opencode.ai) 2.3 or newer, even if you work in Claude Code or Antigravity CLI,
  because the subagents run in it.
- Git 2.34 and Python 3.11 or newer, on Linux, macOS or WSL2.
- A model for the subagents: an API provider connected in `opencode` with `/connect`, or a local
  model with tool calls and a 32K context window (at least 16K). If you have neither, the
  orchestrator agent suggests a model for your GPU and can install Ollama and pull it for you.
- To use it in [Claude Code](https://claude.com/claude-code), a Claude subscription or an API key.

## Install

Install the plugin in OpenCode, Claude Code or Antigravity CLI.

### OpenCode (CLI)

```sh
opencode plugin add 'github:a-schaefers/workbench#main'
```

Open OpenCode in your project, pick your strongest model in `/models`, and type `/workbench`.
OpenCode keeps the plugin up to date.

### Claude Code (CLI)

```sh
claude plugin marketplace add a-schaefers/workbench
claude plugin install workbench@workbench
```

Open Claude Code in your project, pick your strongest model with `/model`, and type `/workbench`.

### Antigravity CLI (`agy`)

```sh
git clone https://github.com/a-schaefers/workbench
workbench/bin/wb setup --agy
```

Open `agy` in your project and type `/workbench`. See [docs/agy.md](docs/agy.md) for `wb pane`,
`tmux`, stacking a custom `statusLine`, MCP permissions and teammate setup.

## Safety and privacy

Subagents never touch your checkout, and their work is merged only after you accept it.

Each subagent runs in a kernel [sandbox](ARCHITECTURE.md#what-the-agent-knows) (Landlock on Linux,
Seatbelt on macOS) that limits its writes to its own copy of the project and hides your API keys,
Claude token, credential files and anything you exclude with `wb hide`. A command list (which
includes `bash`, `python` and `node`) and a read-only `git` keep it on task, but the kernel sandbox
is what enforces the limits. Run `wb doctor` to confirm the sandbox is active: on a machine without
Landlock (older kernels, some WSL2 setups) or Seatbelt, subagents run unconfined.

Network access is open by default, apart from blocked local ports. API keys stay outside the sandbox
(swapped in by a local proxy), so a subagent cannot read them, but it can still send out code it can
see. Subagents on your own GPU don't send code to any model provider; API subagents send what they
read to that model's provider, and the orchestrator agent sends what it reads to its own model's
provider unless that model is local.

## What else it does

### Studio and media

Workbench also supports media work alongside code, using whatever local tools, engines or online
services you configure:

| Area | What is built and tested |
|---|---|
| [Images](ARCHITECTURE.md#images) (`wb image`) | Local CLI engines, OpenAI-compatible HTTP servers, AUTOMATIC1111/Forge/SD.Next (`/sdapi/`), ComfyUI API workflows and configured online services; GPU lease/unload coordination and sidecar metadata |
| [Audio](ARCHITECTURE.md#audio) (`wb audio`) | Speech, sound effects and music via CLI engines, OpenAI `/v1/audio/speech` servers and configured online services; automated length, clipping, silence, `ffmpeg` spectrogram and transcript checks |
| [Video](ARCHITECTURE.md#video) (`wb video`) | CLI video engines and configured online services; `ffprobe`/`ffmpeg` length, size and frame-strip inspection |
| [Studio](ARCHITECTURE.md#the-studio) (`wb studio`) | Discovers installed desktop apps, `ffmpeg`/`ffprobe`/`magick`, connected MCP servers, skills, local engines and `services.json` adapters; chooses tools in a fixed precedence order with a configurable paid spend limit |

### More features

- **Sandbox profiles:** isolate a subagent to one MCP server with no files, no shell and (on Linux)
  its own network namespace, or query it for a schema-checked JSON answer
  ([Sandbox profiles](ARCHITECTURE.md#sandbox-profiles), [The orchestrator's door](ARCHITECTURE.md#the-orchestrators-door)).
- **Connecting other apps:** other tools (such as Hermes Agent via the
  [ask-workbench skill](skill/agents/ask-workbench/SKILL.md), any MCP client, or scripts on the
  [chat API](docs/chat-api.md)) can send requests to the orchestrator agent over localhost.
  **Program tokens** run work using the models and roles you have configured, cannot approve anything
  on your behalf, and pause for your approval on actions gated by **Asking first** (by default
  posting to GitHub, merging into your branches, permanently deleting files, and using a real
  person's face or voice); **User tokens** carry your authority
  ([The web chat](ARCHITECTURE.md#the-web-chat)).
- **Headless dispatch & phone chat:** optional dispatch lets a token start terminal-free
  conversations you can take over with `wb attach`, and the web app sends push notifications to your
  phone ([The web chat](ARCHITECTURE.md#the-web-chat)).
- **Deep workflows:** add `deepcode` to run parallel subagents that audit, verify, fix and judge
  each other's work ([Deep workflows](ARCHITECTURE.md#deep-workflows)).
- **Scheduled runs:** run work on a timer even with your terminal closed
  ([Scheduled runs](ARCHITECTURE.md#scheduled-runs)).
- **Background persistence & provenance:** tasks survive host restarts and
  [keep the machine awake](ARCHITECTURE.md#kept-awake); accepted commits carry your name as author
  and a [trailer](ARCHITECTURE.md#git-commits-and-projects) naming the model that wrote the code.
- **Skill library & hand-back:** review lessons are saved as reusable
  [skills](ARCHITECTURE.md#the-skill-library); `/workbench-quit-and-hand-back` (in Claude Code,
  `/workbench-quit-and-hand-back-claude`) lets the orchestrator agent finish open tasks itself.

Every command, setting and file is described in [ARCHITECTURE.md](ARCHITECTURE.md).

## Contributing

Report bugs in the issue tracker. If you fix one yourself, Workbench keeps your fix across updates
and can send it upstream as a pull request, or as a .zip to email instead of using GitHub.
[CONTRIBUTING.md](CONTRIBUTING.md) shows how to set it up.

## License

MIT. Workbench is an independent project, not made by Anthropic or the OpenCode team.
