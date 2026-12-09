// The /workbench procedure on Antigravity CLI (agy, #1975): one source, skill/workbench/
// (SKILL.md and reference/*.md), rendered and split so the entry SKILL.md stays under agy's
// 20 KB / 400-line skill budget while every reference file stays under 40 KB / 700 lines.
// Claude Code's copy stays SKILL.md itself, byte for byte (`skillFor('claude-code', …)` is
// the identity). Every HOST_LINES rule must match its source files (`hostLineMatches` has no 0).
import { readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { flowDescription, flowHint, type FlowCommand } from '../mod/hooks/flows.ts'
import { AGY as STORY } from '../mod/hooks/story.ts'

export type Host = 'claude-code' | 'agy'

export interface Where {
  readonly root: string       // workbench's code: the directory holding skill/ and bin/
  readonly wb: string         // the wb command or path to run
  readonly onPath: boolean    // true when `wb` is resolved from PATH
  readonly docs: boolean      // true when root holds ARCHITECTURE.md
  readonly wakes: boolean     // whether wakes are enabled
  readonly skillDir?: string  // where rendered SKILL.md lives (default ~/.gemini/config/skills/workbench)
}

export const DEFAULT_SKILL_DIR = '~/.gemini/config/skills/workbench'
export const skillDir = (w: Where): string => (w.skillDir ?? DEFAULT_SKILL_DIR).replace(/\/+$/, '')

export interface Rule {
  readonly from: RegExp
  readonly to: string | ((w: Where) => string)
  readonly files: readonly string[] | '*'
}

const phrase = (s: string): RegExp =>
  new RegExp(s.trim().split(/\s+/).map((w) => w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('\\s+'), 'g')

export const line = (
  from: string,
  to: string | ((w: Where) => string),
  files: readonly string[] | '*' = ['SKILL.md'],
): Rule => ({ from: phrase(from), to, files })

const SKILL = ['SKILL.md']
const CC_LINK = '`readlink -f "${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills/workbench"`'

export const TERMINAL_ONLY = 'in a terminal of their own'

const cli = (w: Where): string =>
  (w.onPath
    ? '`wb` is the workbench CLI (on PATH as `wb`; `wb --help`).'
    : `\`wb\` is the workbench CLI, \`${w.wb}\` (run it by that path wherever this says \`wb\` and your shell's PATH has none; \`--help\`).`)
  + (w.docs
    ? ` Its code, ARCHITECTURE.md included, is at \`${w.root}\`.`
    : ` Its code is at \`${w.root}\`; ARCHITECTURE.md, its design, is in a clone of github.com/a-schaefers/workbench.`)

// Everyday and gated commands use agy's MCP tools; background waits run `wb wait` via run_command.
export const TOOLS_NOTE =
  'Its everyday commands are Antigravity MCP tools here, each running `wb` in this conversation: '
  + '`mcp_workbench_wb_start`, `mcp_workbench_wb_status`, `mcp_workbench_wb_diff`, '
  + '`mcp_workbench_wb_feedback` (the whole text in `text`), `mcp_workbench_wb_accept`, '
  + '`mcp_workbench_wb_discard`, and `mcp_workbench_wb_wait` (or run `wb wait` via `run_command` '
  + 'with `WaitMsBeforeAsync: 500` to wait in the background); use `run_command` for the rest of `wb`. '
  + 'Deep workflows are `mcp_workbench_wb_run` (`wb run start`, `flows`, `status`, `report`, `stop`, '
  + '`resume`, `feed`, `amend`, `close`). A role change (`mcp_workbench_wb_route`), a start on an API '
  + 'model (`mcp_workbench_wb_start`) '
  + 'and a Settings row a role needs (`mcp_workbench_wb_settings_set`) go through those tools, never the '
  + 'shell: they run on the user\'s ask (their words are the yes) and ask them in a confirmation prompt '
  + 'first only where Asking first asks (`wb studio asks`). A patch sent upstream goes through '
  + '`mcp_workbench_wb_patch_send`, as Posting to GitHub says. A `[web chat]` message is answered with '
  + '`mcp_workbench_wb_chat_reply`. When `run_command` runs in a sandbox (`--sandbox` hides `~/.config`), '
  + 'a command that reads `~/.config/workbench` directly (`wb doctor`, `wb bench self`, `wb image`, '
  + '`wb try`) must run outside the sandbox.'

const wakes = (w: Where): string =>
  w.wakes
    ? "**Don't poll.** Wait for the task with `wb wait <name>` via `run_command` in the background "
      + '(`WaitMsBeforeAsync: 500`), or `mcp_workbench_wb_wait` when you want to hold the turn until '
      + 'it needs you (review, question, stuck, failed).'
    : "**Don't poll.** Tell the user it runs, and wait (`wb wait <name>` via `run_command` with "
      + '`WaitMsBeforeAsync: 500`, or `mcp_workbench_wb_wait`) only if they ask.'

export const STORY_BLOCKS: readonly Rule[] = (Object.keys(STORY) as (keyof typeof STORY)[])
  .filter((key) => key.startsWith('skill.'))
  .map((key) => ({
    from: new RegExp(`<!-- story:${key.replace('.', '\\.')}:claude-code -->\\n[\\s\\S]*?<!-- /story -->\\n`, 'g'),
    to: STORY[key].replaceAll('$', '$$$$') + '\n',
    files: '*' as const,
  }))

export const HOST_LINES: readonly Rule[] = [
  ...STORY_BLOCKS,
  // Frontmatter: preserve name + description + disable-model-invocation, drop argument-hint
  {
    from: /^---\nname: workbench\ndescription: >\n[\s\S]*?disable-model-invocation: true\nargument-hint:[^\n]*\n---\n/,
    to: '---\nname: workbench\ndescription: >\n'
      + '  Workbench mode for the rest of the session: you hand the coding of each request to\n'
      + "  OpenCode subagents (on this machine's GPU, or an API model the user chose for the task's role)\n"
      + '  via the workbench `wb` CLI; you write the spec, review the diff, and accept or send\n'
      + '  feedback, so you spend tokens on specs and review instead of code generation. Only when\n'
      + '  the user invokes /workbench — never on your own.\n'
      + 'disable-model-invocation: true\n---\n',
    files: SKILL,
  },
  // Mode & first-task lines
  line(
    '`/workbench` turns workbench mode on for the rest of this session; the Workbench pane opening is the user\'s sign that it is on.',
    '`/workbench` turns workbench mode on for the rest of this conversation (a `[workbench-mode]` context block confirms it).',
  ),
  line(
    '`/workbench-quit-and-hand-back-claude`. Running `/workbench` again while it is on only brings the pane back (the mod answers it; with a task, the task is yours to take as usual).',
    '`/workbench-quit-and-hand-back`. Running `/workbench` again while it is on confirms the mode is still on (with a task, the task is yours to take as usual).',
  ),
  line(
    '`$ARGUMENTS`. Empty? With no `workbench-firstrun` note after this skill, reply',
    'what the user typed after `/workbench`, if anything. Empty? With no `workbench-firstrun` note after this skill, reply',
  ),
  line(
    'never from your Bash or `!`, or `/connect` in OpenCode),',
    'never from `run_command`, or `/connect` in OpenCode),',
  ),
  line('**Orchestrator coding**', '**Your coding**'),
  line('"Let Claude decide" (the default) is this skill as written.', '`decide` (the default) is this skill as written.'),
  line(
    'Under "Ask me first" your first file edit in a task\'s worktree asks the user in a dialog, and their Allow is recorded; `wb takeover` needs `wb coding allow <task>` on their yes. Under "Only when I say" the mod refuses those edits until it is recorded.',
    'Under "Ask me first" your first file edit in a task\'s worktree asks the user in a confirmation prompt, and their Allow is recorded; `wb takeover` needs `wb coding allow <task>` on their yes. Under "Only when I say" the plugin refuses those edits until it is recorded.',
  ),
  line(
    'a `workbench-mode` context block says the mode is still on and where this file is: read it again if its procedure is no longer in your context.',
    'a `workbench-mode` context block says the mode is still on and where this file is: read it again with `read_file` if its procedure is no longer in your context.',
  ),
  line('**Plans are handoff plans**, in plan mode or not:', '**Plans are handoff plans**:'),
  line(
    'That holds in plan mode, which is read-only: read the code, `wb models` and `wb status` if you can, and start nothing until the plan is approved;',
    'That holds when the user wants the plan first: read the code, `wb models` and `wb status` if you can, and start nothing until the plan is approved;',
  ),
  line(
    '`wb` is the workbench CLI (on PATH as `wb`; `wb --help`). Its code, ARCHITECTURE.md included, is two directories above ' + CC_LINK + '.',
    cli,
  ),
  line(
    "don't go digging in raw logs unless a report says to.",
    (w) => "don't go digging in raw logs unless a report says to. " + TOOLS_NOTE + ` (${skillDir(w)}/SKILL.md)`,
  ),
  // Deep workflows
  line(
    '`deepcode` (Workbench\'s word; `ultracode` is Claude Code\'s; the host adds a note when the user',
    '`deepcode` (the host adds a note when the user',
  ),
  { from: /With `ultracode` and `deepcode` in one prompt,[\s\S]*?never redoes it\.\n/, to: '', files: SKILL },
  line(
    'Without the mod, wait with `wb wait <run>` run in the background (Bash `run_in_background`), again after each.',
    '`wb run` in this section is `mcp_workbench_wb_run` (its `args` as on the command line), never `run_command`: agy\'s `--sandbox` hides `~/.config`, so a run started there would see no roles and its driver would die with the sandbox. Wait with `wb wait <run>` via `run_command` with `WaitMsBeforeAsync: 500`, again after each.',
    '*',
  ),
  // Gated role, start, settings changes
  line(
    "does the mod's dialog ask them first",
    'does `mcp_workbench_wb_route` or `mcp_workbench_wb_start` ask them first in a confirmation prompt',
  ),
  line(
    'run it as a command of its own (`wb route trivial',
    'run it through `mcp_workbench_wb_route` (`args` as `wb route` words, e.g. `wb route trivial',
  ),
  line(
    'the mod shows them the change in a dialog first',
    'it shows them the change in a confirmation prompt first',
  ),
  line(
    '`wb settings set <key> <value>` applies it as the web app does',
    '`mcp_workbench_wb_settings_set` with `key` and `value` applies it as the web app does',
  ),
  line('Their words go with it as `--said "<their words>"`:', 'Their words go with it as `said`:'),
  line(
    'A role moved to API goes as `wb route` does: a dialog only where',
    'A role moved to API goes as `mcp_workbench_wb_route` does: a confirmation prompt only where',
  ),
  line(
    'never their `~/.claude` files',
    'never their `~/.gemini` or `~/.claude` files',
  ),
  line(
    'a short measuring run also starts by itself when due: the mod says so',
    'a short measuring run also starts by itself when due',
  ),
  line(
    "It never gets the user's `~/.claude/CLAUDE.md`, its imports or `~/.claude/rules`: those are yours.",
    "It never gets your global `~/.gemini/config/AGENTS.md` (nor `~/.claude/CLAUDE.md`): those are yours.",
  ),
  // Dispatch recipes & wakes
  {
    from: /```\nwb start <kebab-name> --spec[\s\S]*?```\n`--auto-fix` defaults to 2 on the GPU and 1 on API\./,
    files: SKILL,
    to: '`mcp_workbench_wb_start`: `name` (kebab-case), `spec` (its whole text, or `spec_file`), `repo`, `role` '
      + '(significant, trivial or writing) and `test` (the acceptance command); as needed `skill`, `model`, '
      + '`auto_fix` (default 2 on the GPU, 1 on API), `setup` and `image`; any other flag below in `args`, '
      + 'as on `wb start`\'s command line (`["--copy", "node_modules"]`).',
  },
  line(
    "**Don't poll.** With the workbench mod loaded the session is woken by a `[workbench]` prompt when the task needs you (review, question, stuck, failed) — end your turn and wait for it; an agent's question can't wait, so it reaches you mid-turn too: answer it then. Without the mod, run `wb wait <name>` with Bash `run_in_background: true` and act on its notification. If the context says wakes are off (the plugin's wake setting), none will come: tell the user it runs, and wait only if they ask.",
    wakes,
  ),
  line('one whose Claude Code process has exited,', 'one whose Antigravity CLI process has exited,'),
  line(
    'a run of yours that is headless (`claude -p` or `opencode run`, nobody at the terminal).',
    'a run of yours that is headless (`agy -p` from `wb schedule`, nobody at the terminal).',
  ),
  // Quit commands & web chat in SKILL.md
  line(
    'the mod runs them, closes the pane and tells you what it did:',
    'the plugin commands stop the mode and tell you what they did:',
  ),
  line(
    '`wb takeover --all --user --repo <here> --session "$CLAUDE_CODE_SESSION_ID"`',
    '`wb takeover --all --user --repo <here>`',
  ),
  line(
    '`wb stop --all --repo <here> --session "$CLAUDE_CODE_SESSION_ID"`',
    '`wb stop --all --repo <here>`',
  ),
  { from: /\nWithout the mod, the user may ask for the same in words; run those commands then\./, to: '', files: SKILL },
  line(
    '(a turn that ends without one: the mod posts your last answer there instead, as a backstop)',
    '(reply explicitly with `mcp_workbench_wb_chat_reply`)',
  ),
  line(
    'Your dialogs (a permission, a question, a plan) are answered in the terminal (a permission on its card in the chat too, when the user turned that on in Settings; the first answer wins, and a web Reject tells you so), which shows one line that you wait there ("Run it with permissions granted to work from the chat"): the user\'s own permission mode is the one policy. While they\'re away, a question or a plan is refused: post it in the web chat (`wb chat reply`) and end your turn; a plan is approved only at the terminal.',
    'Your prompts (a permission, an `ask_question` question) are answered in the terminal, which shows one line that you wait there ("Run it with permissions granted to work from the chat"): the user\'s own `--mode` is the one policy. While they\'re away, ask nothing with `ask_question`: post it in the web chat (`mcp_workbench_wb_chat_reply`) and end your turn.',
  ),
  line("Claude Code's dialogs in that turn", "Antigravity CLI's prompts in that turn"),
  line('(a plan under ~/.claude, another repo)', '(a plan file under ~/.gemini or another repo)'),
  line(
    'run it, and `wb shot`, with `run_in_background: true`',
    'run it, and `wb shot`, via `run_command` in the background (`WaitMsBeforeAsync: 500`)',
  ),
  line('Put the checks you do run in one Bash call', 'Put the checks you do run in one `run_command` call'),
  line('in one Bash call. Each separate edit', 'in one `run_command` call. Each separate edit'),
  line(
    'Numbered, concrete changes in a file → `wb feedback <name> --message <file>` (or `--text "…"`).',
    'Numbered, concrete changes → `mcp_workbench_wb_feedback` with `task` and `text` (or `wb feedback <name> --message <file>`).',
  ),
  line(
    "When a task closes and none waits for you, the mod compacts you once you are halfway to automatic compaction, keeping the user's goals, the tasks and what each needs next (`WB_COMPACT_AT`, a percentage, 0 turns it off); any compaction keeps that state, and after a compaction or `/clear` a `workbench` context block lists the open tasks. So don't carry diffs or reports forward: `wb status` and `wb report <name>` bring them back. Between unrelated jobs, tell the user `/clear` is safe.",
    (w) =>
      `After a compaction (\`/compact\`), the \`PreInvocation\` hook detects the checkpoint in the transcript `
      + `and re-injects \`[workbench-mode]\` with \`${skillDir(w)}/SKILL.md\` and the open tasks. So don't carry diffs `
      + `or reports forward: \`wb status\` and \`wb report <name>\` bring them back. Starting a new conversation `
      + `owns none of this conversation's open tasks (they stay this conversation's, and \`agy -r <id>\` or `
      + `\`/conversations\` returns to it): tell the user a fresh conversation is safe once no task is open, `
      + `and otherwise to return here with \`agy -r <id>\` or \`/conversations\`.`,
  ),
  line(
    'Approved: `wb accept <name> -m "<conventional commit subject>"` commits',
    'Approved: `mcp_workbench_wb_accept` with `task` and `message` (a conventional commit subject) commits',
  ),
  line('`wb discard <name> --reason "…"` drops it', '`mcp_workbench_wb_discard` with `task` and `reason` drops it'),
  line(
    "with `run_in_background: true`, as `wb bench self`: their setup and tests can outrun Bash's 2 minutes",
    'via `run_command` in the background (`WaitMsBeforeAsync: 500`), as `wb bench self`: their setup and tests can outrun `run_command`\'s foreground wait',
  ),
  line(
    "once (a marketplace install can't keep one: Claude Code re-clones it)",
    'once (an installed plugin copy can\'t keep one: `wb patch init` clones a repo you own)',
  ),
  line(
    'then the one `wb patch send` it printed, as a command of its own, `--title` and `--body-file` written out.',
    'then the `wb patch send` it printed, through `mcp_workbench_wb_patch_send` (`slug`, `title`, `body_file`, `draft` if they want one), never the shell.',
  ),
  line(
    'the mod asks the user to approve that send in a dialog,',
    'the confirmation prompt asks the user to approve that send,',
  ),
  line(
    'the login is theirs (`! gh auth login`)',
    `the login is theirs, typed ${TERMINAL_ONLY} (\`gh auth login\`)`,
  ),

  // reference/driving.md
  line(
    '(`~/.claude/CLAUDE.md`, `wb notes`, the repo\'s CLAUDE.md)',
    '(`~/.gemini/config/AGENTS.md`, `wb notes`, the repo\'s CLAUDE.md)',
    ['reference/driving.md'],
  ),
  line(
    'offer to add it to `~/.claude/CLAUDE.md`, which every session reads',
    'offer to add it to `~/.gemini/config/AGENTS.md`, which every Antigravity session reads',
    ['reference/driving.md'],
  ),
  line(
    "a browser tool (Claude in Chrome, the desktop app's browser, a browser MCP server)",
    'a browser tool (a browser MCP server, say)',
    ['reference/driving.md'],
  ),
  line(
    '(or, while you\'re mid-turn, delivered into the turn by the mod, with one line saying so)',
    '(when delivered via `[web chat]`)',
    ['reference/driving.md'],
  ),
  line(
    'and ends with no reply gets its last answer posted there by the mod (the first 4,000 characters): a backstop, so reply yourself.',
    'should be answered with `mcp_workbench_wb_chat_reply` before you end your turn.',
    ['reference/driving.md'],
  ),
  line(
    "While they're away, AskUserQuestion and ExitPlanMode are refused (the mod does it):",
    "While they're away, ask nothing with `ask_question`:",
    ['reference/driving.md'],
  ),
  line(
    'a question (AskUserQuestion) or a plan (ExitPlanMode) is refused instead, so ask in the chat (`wb chat reply`) and end your turn',
    'a question (`ask_question`) is avoided instead, so ask in the chat (`mcp_workbench_wb_chat_reply`) and end your turn',
    ['reference/driving.md'],
  ),
  line(
    'headless: `claude -p` for Claude Code, `opencode run` for OpenCode, the driver you are unless `--driver claude|opencode` says',
    'headless: `agy -p` for Antigravity CLI, the driver you are unless `--driver` says',
    ['reference/driving.md'],
  ),
  line(
    '`claude -p` or `opencode run`, from `wb schedule`), nobody is at the terminal and nothing wakes you: no mod, no pane, no dialog.',
    '`agy -p`, from `wb schedule`), nobody is at the terminal and nothing wakes you: no plugin UI, no confirmation prompt.',
    ['reference/driving.md'],
  ),
  line(
    "(no Edit or Write, no git, no gh). Write a spec straight into `wb start <name> --spec - --backlog <batch> … <<'EOF'` (a heredoc), feedback with `wb feedback <name> --text \"…\"`.",
    '(no edit, no git, no gh). Start each task with `mcp_workbench_wb_start` (`name`, `spec`, `args: ["--backlog", "<batch>"]`), feedback with `mcp_workbench_wb_feedback`.',
    ['reference/driving.md'],
  ),
  line(
    "(the fire sets Bash's timeout to its whole 12 hours, so one call waits for free until a task needs you; if Bash stops it anyway, run it again)",
    '(via `run_command` with `WaitMsBeforeAsync: 500` or `mcp_workbench_wb_wait`; if a wait stops early, run it again)',
    ['reference/driving.md'],
  ),

  // reference/models.md
  line(
    "and your Bash has no terminal for the password, so the user runs this one line, with Claude Code's `!` prefix or in a terminal of their own if sudo can't ask there",
    `and \`run_command\` has no terminal for the password, so the user runs this one line ${TERMINAL_ONLY}`,
    ['reference/models.md'],
  ),
  line(
    '**Updating workbench.** The mod checks weekly and tells the user; `/workbench-update` is theirs.',
    '**Updating workbench.** Run `wb update` when asked to update.',
    ['reference/models.md'],
  ),
  line(
    'tell the user to restart Claude Code or run `/reload-plugins` after)',
    'tell the user to start a new `agy` session after)',
    ['reference/models.md'],
  ),
  line(
    'Once a week it is due (the mod says so); `/workbench-models` asks you',
    'Once a week it is due; `/workbench-models` or asking for a model check asks you',
    ['reference/models.md'],
  ),

  // reference/patching.md
  line('(claude for the mod\'s,', '(claude for the Claude Code mod\'s,', ['reference/patching.md']),
  line('(the mod\'s, the kernel\'s)', '(the Claude Code mod\'s, the kernel\'s)', ['reference/patching.md']),
  line('(each directory\'s: the mod\'s,', '(each directory\'s: the Claude Code mod\'s,', ['reference/patching.md']),
  line(
    'Then run the printed `wb patch send <slug> --title "…" --body-file <f>` (`--draft` if they want one); the mod\'s dialog shows the title and the body\'s start, and the user approves it there. Run it as a command of its own, the flags spelled out (`--title`, `--body-file`, never shortened, never a `$VAR`): the dialog refuses what it can\'t show. If wb says the dialog approved none (the mod isn\'t loaded), the user runs that command in a terminal of their own.',
    'Then send what it printed through `mcp_workbench_wb_patch_send` (`slug`, `title`, `body_file`, `draft` if they want one), never the shell; the confirmation prompt shows the title and the body\'s start, and the user approves it there. If no prompt can be shown, the user runs that command in a terminal of their own.',
    ['reference/patching.md'],
  ),
  line(
    "the login is the user's own: `! gh auth login --hostname github.com --git-protocol <ssh|https>` as wb prints it",
    `the login is the user's own, typed ${TERMINAL_ONLY}: \`gh auth login --hostname github.com --git-protocol <ssh|https>\` as wb prints it`,
    ['reference/patching.md'],
  ),
  line('Over https, `! gh auth setup-git` too,', 'Over https, `gh auth setup-git` there too,', ['reference/patching.md']),
  line(
    "needs the token's workflow scope: `! gh auth refresh -h github.com -s workflow`.",
    "needs the token's workflow scope: `gh auth refresh -h github.com -s workflow`, typed there too.",
    ['reference/patching.md'],
  ),
  line("as your Bash can't answer a password prompt.", "as `run_command` can't answer a password prompt.", ['reference/patching.md']),
  {
    from: /- \*\*The GitHub plugin for Claude Code is optional\*\*[\s\S]*?a pull request still goes through `wb patch send`\./,
    to: '- **A GitHub MCP server is optional**, never needed for a pull request. If the user wants one,\n'
      + '  add it with `agy mcp add`, using a personal access token they create on GitHub and set in their\n'
      + '  own shell profile (never from `gh auth token` unless they ask for exactly that); `agy mcp list`\n'
      + '  checks it connects. A pull request still goes through `mcp_workbench_wb_patch_send`.',
    files: ['reference/patching.md'],
  },
  line('then `/reload-plugins`.', 'then start a new `agy` session.', ['reference/patching.md']),

  // reference/creative.md
  { from: /\bClaude(?='s\s+notes|\s+can\s+use|\s+will\s+choose)/g, to: 'Antigravity', files: ['reference/creative.md'] },

  // reference/landscape.md
  line('under `claude -p` (a scheduled run)', 'under headless print mode (`agy -p`)', ['reference/landscape.md']),

  // Recurring rules across all files (must come AFTER exact rules above)
  { from: /`wb chat reply\s+--to\s+<id>\s+--text\s+"…"`/g, to: '`mcp_workbench_wb_chat_reply`, `to` its id', files: '*' },
  { from: /`wb chat reply\s+--to\s+user(?:\s+--text\s+"…")?`/g, to: '`mcp_workbench_wb_chat_reply`, `to` `user`', files: '*' },
  { from: /`wb chat reply(?:\s+--text\s+"…")?`/g, to: '`mcp_workbench_wb_chat_reply`', files: '*' },
  { from: /\b(the|a)(\s+)dialog\b/g, to: '$1$2confirmation prompt', files: '*' },
  { from: /\bdialog\b/g, to: 'confirmation prompt', files: '*' },
  {
    from: /two directories above\s+`readlink -f "\$\{CLAUDE_CONFIG_DIR:-\$HOME\/\.claude\}\/skills\/workbench"`/g,
    to: (w) => `at \`${w.root}\``,
    files: '*',
  },
  { from: /`\/workbench-quit-and-hand-back-claude`/g, to: '`/workbench-quit-and-hand-back`', files: '*' },
  { from: /Bash\s+`run_in_background: true`/g, to: '`run_command` in the background (`WaitMsBeforeAsync: 500`)', files: '*' },
  { from: /Bash's\s+(?:2|two)(?:\s+minutes|-minute\s+default)/g, to: "`run_command`'s foreground wait", files: '*' },
  {
    from: /`reference\/(\w+)\.md`\s+beside\s+this\s+file/g,
    to: (w) => `\`${skillDir(w)}/references/$1.md\``,
    files: '*',
  },
  { from: /`reference\/(\w+)\.md`/g, to: (w) => `\`${skillDir(w)}/references/$1.md\``, files: '*' },
  { from: /\breference\/(\w+)\.md\b/g, to: (w) => `\`${skillDir(w)}/references/$1.md\``, files: '*' },
  { from: /Read from the \/workbench skill/g, to: (w) => `Read from \`${skillDir(w)}/SKILL.md\``, files: '*' },
]

export const REMOVED_HOST_PATTERNS: readonly RegExp[] = [
  /run_in_background/,
  /CLAUDE_CODE_SESSION_ID|CLAUDE_CONFIG_DIR/,
  /AskUserQuestion|ExitPlanMode|plan mode|your own Workflow|\bBash call|your Bash|Bash's|hand-back-claude|\breference\/\w+\.md\b|beside this file/,
  /\b(the|The|workbench) mod\b(?!\/|'s tests)/,
  /`! /,
  /\bClaude(?!\s+Code)/,
  /wb chat reply/,
  /\bdialogs?\b/,
  /claude -p/,
]

const applies = (rule: Rule, file: string): boolean => rule.files === '*' || rule.files.includes(file)

export function skillFor(host: Host, file: string, text: string, where: Where): string {
  if (host === 'claude-code') return text
  let out = text
  for (const rule of HOST_LINES) {
    if (!applies(rule, file)) continue
    const to = rule.to
    out = out.replace(rule.from, typeof to === 'string' ? to : to(where))
  }
  return out
}

const ANY_WHERE: Where = {
  root: '/workbench',
  wb: '/workbench/bin/wb',
  onPath: true,
  docs: true,
  wakes: true,
  skillDir: DEFAULT_SKILL_DIR,
}

export function hostLineMatches(
  texts: Readonly<Record<string, string>>,
  where: Where = ANY_WHERE,
  rules: readonly Rule[] = HOST_LINES,
): number[] {
  const now: Record<string, string> = { ...texts }
  return rules.map((rule) => {
    let n = 0
    for (const file of Object.keys(now).filter((f) => applies(rule, f))) {
      n += now[file]!.match(new RegExp(rule.from.source, 'g'))?.length ?? 0
      now[file] = now[file]!.replace(rule.from, typeof rule.to === 'string' ? rule.to : rule.to(where))
    }
    return n
  })
}

export interface Section {
  readonly heading: string
  readonly body: string
}

// Split markdown cleanly at `## ` headings without dropping or modifying any bytes,
// so concatenating `splitSections(md).map(s => s.body)` equals `md` byte-for-byte.
export function splitSections(markdown: string): Section[] {
  const parts = markdown.split(/(?=^## )/m)
  return parts
    .filter((p) => p.length > 0)
    .map((body) => {
      const firstLine = body.split('\n', 1)[0] ?? ''
      const heading = firstLine.startsWith('## ') ? firstLine.slice(3).trim() : ''
      return { heading, body }
    })
}

const frontmatter = (text: string): { meta: string; body: string } => {
  const m = /^---\n([\s\S]*?)\n---\n/.exec(text)
  return m ? { meta: m[0], body: text.slice(m[0].length) } : { meta: '', body: text }
}

const SPLIT_MARKERS = [
  'Planning work you will hand off',
  '2. Spec (the most valuable thing you write)',
  '4. When woken',
] as const

const procedureIndex = (w: Where): string => {
  const base = `${skillDir(w)}/references`
  return [
    '## Procedure references (read on demand with read_file)',
    `- \`${base}/planning-and-roles.md\`: *Planning work you will hand off*, *1. Pick the role; the user's roles pick the model*`,
    `- \`${base}/spec-and-dispatch.md\`: *2. Spec*, *3. Dispatch*, *Driving a running task*`,
    `- \`${base}/review-and-finish.md\`: *4. When woken*, *5. Feedback*, *Context, on both sides*, *6. Finish*, *When workbench itself has a bug*, *When a skill or tool you use has a bug*, *Report to the user*`,
    `- Specialized guides under \`${base}/\`: \`driving.md\`, \`models.md\`, \`patching.md\`, \`creative.md\`, \`deep.md\`, \`spec.md\`, \`checks.md\`, \`skills.md\`, \`images.md\`, \`audio.md\`, \`video.md\`, \`techniques.md\`, \`landscape.md\`, \`artapps.md\`, \`gameapps.md\``,
  ].join('\n')
}

export interface Rendered {
  readonly skillMd: string
  readonly entryBodyWithoutIndex: string
  readonly fullBody: string
  readonly references: Readonly<Record<string, string>>
}

export function render(texts: Readonly<Record<string, string>>, where: Where): Rendered {
  const main = skillFor('agy', 'SKILL.md', texts['SKILL.md'] ?? '', where)
  const { meta, body } = frontmatter(main)
  const fullBody = body.replace(/^\n+/, '')
  const sections = splitSections(fullBody)

  const idx1 = sections.findIndex((s) => s.heading === SPLIT_MARKERS[0])
  const idx2 = sections.findIndex((s) => s.heading === SPLIT_MARKERS[1])
  const idx3 = sections.findIndex((s) => s.heading === SPLIT_MARKERS[2])
  if (idx1 <= 0 || idx2 <= idx1 || idx3 <= idx2) {
    throw new Error(`agy skill split markers missing or out of order: [${idx1}, ${idx2}, ${idx3}]`)
  }

  const slice0 = sections.slice(0, idx1).map((s) => s.body).join('')
  const slice1 = sections.slice(idx1, idx2).map((s) => s.body).join('')
  const slice2 = sections.slice(idx2, idx3).map((s) => s.body).join('')
  const slice3 = sections.slice(idx3).map((s) => s.body).join('')

  const references: Record<string, string> = {
    'planning-and-roles.md': slice1,
    'spec-and-dispatch.md': slice2,
    'review-and-finish.md': slice3,
  }

  for (const file of Object.keys(texts).filter((f) => f.startsWith('reference/')).sort()) {
    const name = file.slice('reference/'.length)
    references[name] = skillFor('agy', file, texts[file] ?? '', where)
  }

  const skillMd = `${meta}\n${slice0.trimEnd()}\n\n${procedureIndex(where)}\n`

  return {
    skillMd,
    entryBodyWithoutIndex: slice0,
    fullBody,
    references,
  }
}

export function readSkill(root: string): Record<string, string> | undefined {
  const dir = join(root, 'skill', 'workbench')
  const main = join(dir, 'SKILL.md')
  if (!statSync(main, { throwIfNoEntry: false })?.isFile()) return undefined
  const texts: Record<string, string> = { 'SKILL.md': readFileSync(main, 'utf8') }
  const ref = join(dir, 'reference')
  if (statSync(ref, { throwIfNoEntry: false })?.isDirectory()) {
    for (const name of readdirSync(ref).filter((n) => n.endsWith('.md')).sort()) {
      texts[`reference/${name}`] = readFileSync(join(ref, name), 'utf8')
    }
  }
  return texts
}

export interface CommandSkill {
  readonly name: string
  readonly description: string
  readonly body: string
}

// Lightweight top-level slash-command skills (#1981): `PreInvocation` executes the synchronous
// `wb` side effects (`wb stop --all --park-waiting`, `wb takeover --all --user`, `wb deepmode`,
// `wb update`, `scout.json` stamp) and injects the authoritative `[workbench]` instructions, so
// these bodies direct the driver to follow the injected message without repeating `wb` calls.
export const COMMAND_SKILLS: readonly CommandSkill[] = [
  {
    name: 'workbench-quit',
    description: "Stop this conversation's running Workbench subagents and exit Workbench mode.",
    body:
      'Follow the `[workbench]` message injected for `/workbench-quit`: `PreInvocation` has already '
      + 'run `wb stop --all --park-waiting` (or reported its failure) and updated Workbench mode '
      + 'accordingly. Do not run `wb stop --all` again; report the outcome concisely.\n',
  },
  {
    name: 'workbench-quit-and-hand-back',
    description: "Stop this conversation's running Workbench subagents, hand over their open tasks, and exit Workbench mode.",
    body:
      'Follow the `[workbench]` message injected for `/workbench-quit-and-hand-back`: `PreInvocation` '
      + 'has already run `wb takeover --all --user` (or reported its failure). Do not run `wb takeover --all` '
      + 'again; if tasks were handed over, review each with `mcp_workbench_wb_diff`, finish and test it, '
      + 'and accept (`mcp_workbench_wb_accept`) or discard (`mcp_workbench_wb_discard`) it.\n',
  },
  {
    name: 'deepmode',
    description: 'View or toggle Workbench deepmode (dynamic workflows) on or off.',
    body:
      'Follow the `[workbench]` message injected for `/deepmode`: `PreInvocation` has already run '
      + '`wb deepmode` (or reported invalid usage / failure). Do not run `wb deepmode` again; report '
      + 'the state in one line.\n',
  },
  {
    name: 'workbench-deepmode',
    description: 'View or toggle Workbench deepmode (dynamic workflows) on or off.',
    body:
      'Follow the `[workbench]` message injected for `/workbench-deepmode`: `PreInvocation` has already '
      + 'run `wb deepmode` (or reported invalid usage / failure). Do not run `wb deepmode` again; report '
      + 'the state in one line.\n',
  },
  {
    name: 'workbench-models',
    description: 'Run a Workbench model scout check for GPU and API roles.',
    body:
      'Follow the `[workbench]` instructions injected for `/workbench-models`: run `wb scout` to inspect '
      + 'hardware, installed models, API roles, and recent task results, summarize findings and watch-list '
      + 'updates concisely, and finish with `wb scout --done --notes "<summary>"`.\n',
  },
  {
    name: 'workbench-update',
    description: 'Check for or install Workbench updates.',
    body:
      'Follow the `[workbench]` instructions injected for `/workbench-update`: run `wb update` via '
      + '`run_command` (using the pinned `wb` path named in the message if `wb` is not on `PATH`), '
      + 'report the result concisely, and remind the user to start or resume a new `agy` session if '
      + 'the plugin was updated.\n',
  },
  {
    name: 'workbench-status',
    description: 'Check open Workbench tasks, subagent progress, and Workbench mode status.',
    body:
      'Follow the `[workbench]` instructions injected for `/workbench-status`: `PreInvocation` has '
      + 'already run `wb status` (or reported its failure) and named Workbench mode and deepmode '
      + 'state. Do not run `wb status` again; summarize the open tasks and their subagents concisely '
      + 'in a few lines. The web app and Settings link is on the bottom status line.\n',
  },
]

export function renderCommandSkill(skill: CommandSkill): string {
  const desc = JSON.stringify(skill.description.replace(/\s+/g, ' ').trim())
  return `---\nname: ${skill.name}\ndescription: ${desc}\ndisable-model-invocation: true\n---\n\n${skill.body.trimEnd()}\n`
}

export function renderFlowSkill(flow: FlowCommand): string {
  const hint = flowHint(flow)
  const desc = flowDescription(flow, true)
  const usage = hint ? `/${flow.command} ${hint}` : `/${flow.command}`
  const body =
    `Run Workbench flow \`${flow.flow}\` (\`${usage}\`).\n\n`
    + `Follow the \`[workbench]\` message injected for \`/${flow.command}\`: \`PreInvocation\` provides `
    + `the exact \`wb run start --flow ${flow.flow}\` command and arguments when Workbench mode is active; `
    + `run it through \`mcp_workbench_wb_run\` (its \`args\` as on the command line), never \`run_command\` `
    + `(agy's sandbox hides \`~/.config\`).\n`
  return renderCommandSkill({ name: flow.command, description: desc, body })
}
