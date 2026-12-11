# Antigravity CLI (`agy`) setup

Install and wire up Workbench in Antigravity CLI:

```sh
git clone https://github.com/a-schaefers/workbench
workbench/bin/wb setup --agy
```

`wb setup --agy` links the plugin, installs Workbench-managed skills, and configures `statusLine`
in `~/.gemini/antigravity-cli/settings.json` (`stack_with_default: true`). Open `agy` in your
project and type `/workbench`.

To uninstall, run `wb setup --agy --uninstall`. It removes the plugin link, Workbench-managed
skills, and Workbench's `statusLine` entry while leaving your own skills and settings untouched.

## Side panel (`wb pane`) and `tmux`

The side panel is its own terminal program, `wb pane`: the opening animation, the live task list,
the followed task's transcript or diff, and the apprentice robot. When you run `agy` inside `tmux`,
`/workbench` opens `wb pane` in a right-hand split automatically without moving focus from `agy`'s
prompt, and `/workbench-quit` closes it again. Outside `tmux`, run `wb pane` in a second terminal.

Recommended `~/.tmux.conf` settings for `agy` and `wb pane`:

```tmux
set -g mouse on                          # click a pane to focus it, drag a border, wheel to scroll
set -g history-limit 50000               # scrollback for long conversations
set -sg escape-time 10                   # Esc reaches agy at once
set -as terminal-features ',xterm*:RGB'  # 24-bit colour for the splash and the robot
```

- `tmux source-file ~/.tmux.conf` applies changes to a running server.
- With the mouse on, Shift+drag uses your terminal's own selection (copy to the clipboard as usual).
- The scroll wheel over `agy`'s pane enters `tmux` copy mode; press `q` to leave it.
- Start `agy` in `tmux` with `tmux new -s agy 'agy …'`, then run `/workbench`.

## Stacking with an existing `statusLine`

If you already have your own `statusLine` in `~/.gemini/antigravity-cli/settings.json`,
`wb setup --agy` leaves it untouched. You can stack Workbench's status line with yours by piping
stdin to both:

```json
"statusLine": {
  "type": "command",
  "command": "in=$(cat); printf '%s' \"$in\" | <your-command>; printf '%s' \"$in\" | ~/.gemini/config/plugins/workbench/bin/statusline",
  "stack_with_default": true
}
```

## Optional: allow non-gated MCP tool calls

To let Workbench's non-gated MCP tool calls run without a confirmation prompt each time, add
`"mcp(workbench_wb/*)"` to `permissions.allow` in `~/.gemini/antigravity-cli/settings.json`. Gated
changes still ask first according to your **Asking first** setting.

## Optional: connect to another Workbench driver (`ask-workbench`)

To let an `agy` Workbench session talk to another Workbench driver over the local chat API, create
a teammate token (`wb server token add <name>`, stored for example at `~/.workbench-tokens/<name>`)
and add `ask-workbench` to `~/.gemini/config/mcp_config.json`. `wb setup --agy` never writes a
token path; fill in `env` yourself:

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
