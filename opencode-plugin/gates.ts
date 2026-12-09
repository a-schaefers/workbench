// What the OpenCode driver may do without the user's yes, read where OpenCode asks for permission
// (#1314, 2026-11-25; the host-shape decision on #1296: `permission.hook("evaluate")` over OpenCode's
// own scan of a shell line, deny and point to the tool). The same outcomes as the Claude Code mod's
// gates (mod/hooks/register.tsx: routeRefusal, sendRefusal, routesFileRefusal, codingRefusal,
// localOnlyRefusal), OpenCode-native:
// - a shell command that changes a role on the API side, starts a task on an API model or sets a
//   role's Settings row (the kernel's gate `route`, `start`, `settings`, whose dry run says it is
//   gated, and whose topic Asking first asks about: #1720, else it runs), or sends a patch upstream
//   (`send`), is denied with the tool that asks the user in a form instead (consent.ts): OpenCode splits the line, the kernel classifies each simple
//   command (`gateOf`), never what a text mentions (#1364). A line OpenCode can't scan (a heredoc,
//   `$(…)`, `bash -c`) passes here, and wb's own refusal (store.under_model) is the guarantee;
// - an edit of routes.json or of an approval file (`route-ok*.json`, `send-ok*.json` in $WB_HOME),
//   of upstream.json, `upstream-ok*.json` or upstream-repos.json (the tracked clones), or a shell
//   command that writes one (the kernel's `writes`; upstream-repos.json's removal or move away
//   too: removedBy), is denied for every agent;
// - an edit in a task's worktree meets the coding gate (the kernel's `codingGate`): pass, start,
//   ask (the form) or refuse;
// - an edit of commands.json that drops a repo's `"local_only": true` is refused (execute.before,
//   which sees the edit's text: the permission hook sees only its path);
// - the user's web chat token (chat-token, $WB_CHAT_TOKEN) is never read, printed or sent as a
//   bearer to the web app (chatKeyUse, #1707), by any tool; nor is a delegate's token (`wbu-`) or
//   chat-agents.json beside it, the tokens' hashes (#1724).
// Pure but for the file reads the callers hand in; nothing runs at import.
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'

export type Env = Record<string, string | undefined>

// A WB_* path as store.absolute_env reads it: `~` and a relative path expanded (store.PATH_VARS)
export function expandPath(v: string, env: Env, cwd: string): string {
  const home = env.HOME ?? '~'
  const expanded = v === '~' ? home : v.startsWith('~/') ? join(home, v.slice(2)) : v
  return resolve(cwd, expanded)
}

export interface Places {
  readonly home: string      // $WB_HOME
  readonly routes: string    // routes.json (routes.path: $WB_ROUTES)
  readonly commands: string  // commands.json (context.commands_path: $WB_COMMANDS)
  readonly user: string      // $HOME
  readonly upstream?: string // upstream.json, beside routes.json (upstream.path): Posting to GitHub's mode
  readonly chatToken?: string // the web app's key (chat.token_path: $WB_CHAT_TOKEN), else ~/.config/workbench/chat-token
}

export function places(env: Env, cwd: string): Places {
  const user = env.HOME ?? '~'
  const conf = join(user, '.config', 'workbench')
  return {
    home: env.WB_HOME ? expandPath(env.WB_HOME, env, cwd) : join(user, '.local', 'state', 'workbench'),
    routes: env.WB_ROUTES ? expandPath(env.WB_ROUTES, env, cwd) : join(conf, 'routes.json'),
    commands: env.WB_COMMANDS ? expandPath(env.WB_COMMANDS, env, cwd) : join(conf, 'commands.json'),
    user,
    chatToken: env.WB_CHAT_TOKEN ? expandPath(env.WB_CHAT_TOKEN, env, cwd) : join(conf, 'chat-token'),
  }
}

// --- the web app's key (#1707, 2026-12-03)
// The user's web chat token speaks for them in the web app: Settings without the forms, and soon
// the answers to asks. No orchestrator reads it (a tool on its path, a command naming it or
// $WB_CHAT_TOKEN), prints it (`wb server url`, or the old `wb chat url`: the plugin's own runs are no
// tool call; `wb server on` prints a model's shell no token, cli.py) or sends a bearer to the web
// app's port with it. This stops a mistake and casual misuse, never a
// determined process: the file is the user's, and their own shell, or a command spelled to slip
// past these words, still reads it. The Claude Code mod's register.tsx (chatKeyUse), the same rule:
// this file imports nothing of the mod's.
export const CHAT_KEY_OWN = "workbench: not run: the web app's key (chat-token) and ~/.workbench-tokens are the user's: no " +
  'orchestrator reads them, prints the key (wb server url) or sends it as a bearer from its shell. Tell ' +
  'the user what you wanted done there; they do it in the web app or their own terminal. Another agent ' +
  'gets a token of its own (wb server token add); to reach the chat API from a session that drives ' +
  "Workbench, run scripts/mcp_server.py as an MCP server in the host's own MCP config (such as agy's " +
  "~/.gemini/config/mcp_config.json) with WORKBENCH_TOKEN_FILE in that server's env."
export interface ChatKey { readonly file: string; readonly home: string; readonly cwd: string; readonly port: number }
export const AGENTS_FILE = 'chat-agents.json' // the tokens' hashes, beside the key (chat.agents_path)
export const TOKENS_DIR = '.workbench-tokens' // in the home: where the Connect page keeps clients' tokens
const WRAPPERS = ['env', 'command', 'exec', 'nohup', 'sudo', 'time']

export const chatKeyFile = (p: Places): string => p.chatToken ?? join(p.user, '.config', 'workbench', 'chat-token')

// The web app's port as chat.port reads it: chat/port.json's, else switch.json's, else 8090
export function chatPort(home: string, read: (path: string) => string | undefined): number {
  for (const f of ['port.json', 'switch.json']) {
    try {
      const port = JSON.parse(read(join(home, 'chat', f)) ?? '').port
      if (Number.isInteger(port) && port > 0) return port
    } catch { /* the next */ }
  }
  return 8090
}

// Whether a shell line (``commands``: its simple commands' words) reads, prints or sends the key
export function chatKeyUse(line: string, commands: ReadonlyArray<ReadonlyArray<string>>, k: ChatKey): boolean {
  const name = basename(k.file)
  const dir = dirname(k.file)
  const rel = k.home && dir.startsWith(`${k.home}/`) ? dir.slice(k.home.length + 1) : dir // ~, $HOME or the path
  if (/\$\{?WB_CHAT_TOKEN\b/.test(line) || line.includes(`${rel}/${name}`)) return true
  const esc = name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  if (new RegExp(`(?:^|[\\s'"=<>(:/])${esc}(?![\\w.-])`).test(line) && (line.includes(rel) || k.cwd === dir)) return true
  // a delegate's token (`wbu-…`, #1724) speaks as the user, and chat-agents.json beside the key
  // holds every token's hash, so a write there would make one: neither is an orchestrator's
  if (/\bwbu-[A-Za-z0-9_-]{8}/.test(line) || line.includes(`${rel}/${AGENTS_FILE}`)) return true
  if (/(?:^|[\s'"=<>(:/])chat-agents\.json(?![\w.-])/.test(line) && (line.includes(rel) || k.cwd === dir)) return true
  // where the Connect page has the user keep a client's token (TOKENS_DIR, chat.TOKEN_FILE_HINT), and
  // the clients' own variables: a token read there is used without its `wbu-` ever in a line (#1724)
  if (line.includes(TOKENS_DIR) || /\$\{?(?:WORKBENCH|CLAUDE_WB)_TOKEN(?:_FILE)?\b/.test(line)) return true
  for (const w of commands) {
    const i = w.findIndex(x => !/^[A-Za-z_]\w*=/.test(x) && !WRAPPERS.includes(x))
    // `wb server url`, and the old `wb chat url` it still runs (the rename, 2026-12-04): both print the key,
    // and `url` past a flag too (`wb server --json url`, `--port 8090 url`): any bare `url` word after
    // chat or server, as only the third word slipped those past (the review, 2026-12-04)
    if (i >= 0 && w[i]!.split('/').pop() === 'wb' && (w[i + 1] === 'chat' || w[i + 1] === 'server') && w.slice(i + 2).includes('url')) return true
  }
  // a bearer to the web app (its port, or $WORKBENCH_URL), but an agent's own token (wba-…)
  const bearers = line.match(/authorization["']?\s*[:=,]\s*["']?\s*bearer\b|--oauth2-bearer\b/gi)?.length ?? 0
  const agents = line.match(/(?:bearer\s+|--oauth2-bearer[=\s]+)["']?wba-/gi)?.length ?? 0
  return bearers > agents && (new RegExp(`:${k.port}(?!\\d)`).test(line) || /\bWORKBENCH_URL\b/.test(line))
}

// upstream.json: beside routes.json (upstream.path)
export const upstreamFile = (p: Places): string => p.upstream ?? join(dirname(p.routes), 'upstream.json')

// Posting to GitHub's mode (upstream.mode, the owner, 2026-11-27): auto, daily (the default:
// missing or unreadable too, never auto), never; `ask`, the form per send as before, no Settings stop
export function upstreamMode(text: string | undefined): string {
  try {
    const m = JSON.parse(text ?? '').mode
    return ['auto', 'daily', 'never', 'ask'].includes(m) ? m : 'daily'
  } catch {
    return 'daily'
  }
}

// Posting to GitHub's mode as wb reads it (upstream.effective_mode, the mod's upstreamMode): never
// as set; else `auto` where Asking first's `github` verdict doesn't ask (Never: "not even before
// GitHub posts", #1720, 2026-12-04), and Automatic is `ask` where it does: an "always ask: github"
// line written past `wb studio ask` left the file at auto, and posts went out unasked (#1763,
// 2026-12-04). ``ask`` null (wb unable to say): the file's. Every plugin reader of the mode takes it
// here: the post gate (upstream.ts), the send tool and the shell's `wb patch send` (consent.ts)
export function postingMode(file: string, ask: boolean | null | undefined): string {
  if (file === 'never' || ask === null || ask === undefined) return file
  if (!ask) return 'auto'
  return file === 'auto' ? 'ask' : file
}
export const UPSTREAM_QUEUE = 'workbench: not sent: Posting to GitHub is once a day (the user\'s Settings), so ' +
  'nothing waits on them mid-work. Put it in the outbox and keep working: wb upstream post issue --title "…" ' +
  '--body-file <file>, or wb upstream post comment <number> --body-file <file> (a pull request: the ' +
  'workbench_patch_send tool queues it; a pull request to another repo: wb upstream post pr --dir <clone> --branch ' +
  '<branch> --title "…" --body-file <file>). The user is asked once, at their first turn of the day.'
export const UPSTREAM_NEVER = 'workbench: not sent: Posting to GitHub is Never (the user\'s Settings): nothing ' +
  'goes to GitHub for them. Keep the fix a local patch (wb patch) and tell the user; a draft can wait in the ' +
  'outbox (wb upstream post …).'
// while the user is away a per-send ask opens no form, and nothing waits on it (#1720): the
// outbox's way, which the user sends once back (upstream.ts's sends and consent.ts's patch send)
export const UPSTREAM_AWAY = 'workbench: not sent: the user is away, and Posting to GitHub asks them before each ' +
  'send, so nothing waits on it (#1720). Put it in the outbox and keep working: wb upstream post issue --title "…" ' +
  '--body-file <file> (or post comment, post pr); they send it from there when back (wb upstream send).'
// a per-send ask's way to stop it (#1720): "never ask: github", Posting to GitHub's Automatic
export const SEND_ALWAYS = "Send it, and don't ask again"
export const UPSTREAM_OWN = 'workbench: not run: upstream.json, the daily yes (upstream-ok*.json) and ' +
  "upstream-repos.json are the user's (Settings › Posting to GitHub, wb upstream mode in their own terminal, the " +
  "daily form; the tracked clones: wb upstream track DIR adds one, only the user's own terminal untracks one); no " +
  'other command and no edit writes them.'
export const TRACKED_FILE = 'upstream-repos.json' // wb's record of the tracked clones (shell.ts's TRACKED), in $WB_HOME

// The host's one-shot yes in $WB_HOME: Claude Code's mod writes route-ok.json and send-ok.json, this
// plugin `<stem>.<session>.json` (store.approval_name, #1363); none is any model's to write
export const APPROVAL = /^(?:route|send|upstream)-ok(?:\.[\w-]{1,128})?\.json$/

// Which protected file ``abs`` is, by its path or by real path (``real``: a link to one is it)
export function guarded(abs: string, p: Places, real: (path: string) => string = x => x): '' | 'routes' | 'approval' | 'upstream' {
  const up = upstreamFile(p)
  for (const path of new Set([abs, real(abs)])) {
    if (path === p.routes || path === real(p.routes)) return 'routes'
    if (path === up || path === real(up)) return 'upstream'
    if (/^upstream-ok/.test(basename(path)) && APPROVAL.test(basename(path)) &&
      (dirname(path) === p.home || dirname(path) === real(p.home))) return 'upstream'
    // the tracked clones' record: no model untracks a clone, and with it the gate, by editing it
    if (basename(path) === TRACKED_FILE && (dirname(path) === p.home || dirname(path) === real(p.home))) return 'upstream'
    if (APPROVAL.test(basename(path)) && (dirname(path) === p.home || dirname(path) === real(p.home))) return 'approval'
  }
  return ''
}

// A word a command writes, as a path: `~`, $HOME and $WB_HOME spelled out; '' for one only the
// shell knows (another variable, a glob) or a relative one where the directory is unknown
export function wordPath(w: string, at: string, p: Places): string {
  const v = w.replace(/^\$(?:\{WB_HOME\}|WB_HOME\b)/, p.home).replace(/^\$(?:\{HOME\}|HOME\b)/, p.user)
    .replace(/^~(?=\/|$)/, p.user)
  if (/[$`*?[]/.test(v) || (!isAbsolute(v) && !at)) return ''
  return resolve(at || '/', v)
}

// The task whose worktree holds ``path``, else '': tasks/<t>/worktree, or tasks/<t>/tree/…/worktree
// for a sibling further up (#261); register.tsx's taskOfPath, the same rule
export function taskOfPath(path: string, root: string): string {
  if (!root || !path.startsWith(`${root}/tasks/`)) return ''
  return /^([^/]+)\/(?:tree\/(?:[^/]+\/)+)?worktree\//.exec(path.slice(root.length + 7))?.[1] ?? ''
}

// --- the refusals' words (the model reads them: each says what to do instead)
export const TOOL = {
  route: 'workbench_route', start: 'workbench_start', settings: 'workbench_settings_set', send: 'workbench_patch_send',
} as const
// only while the change's topic is asked (Asking first, #1720): otherwise the shell's call runs
export const VIA_TOOL = (tool: string) =>
  `workbench: not run: the user asks to see this change first (Asking first), and the ${tool} tool asks ` +
  `them in a form; nothing changed. Call ${tool} with the same arguments instead.`
export const SEND_VIA_TOOL = `workbench: not sent: wb patch send goes through the ${TOOL.send} tool, which shows ` +
  'the user what it sends and asks; nothing was sent.'
export const APPROVAL_OWN = (file: string) => `workbench: not run: ${file} is the workbench plugin's form's to ` +
  "write, on the user's yes; no command and no edit writes it."
export const ROUTES_EDIT = `workbench: not edited: roles change through wb route (the ${TOOL.route} tool; wb route ` +
  'shows them).'
// a form's no, and no form at all (consent.ts's forms and upstream.ts's)
export const NOT_SENT = 'workbench: not sent: the user did not approve it in the form. Tell them it was not ' +
  'sent; try again only if they ask for it.'
export const NO_FORM = (what: string, command: string) => `workbench: ${what}: no OpenCode window is open on ` +
  'this session to ask the user in (the form shows in the terminal UI), so nothing was asked and nothing ' +
  `changed. Tell them; once one is open, ask again. Or the user runs it in a terminal of their own: ${command}`
export const SEND_ASK = { yes: 'Send it', no: "Don't send" }
export const NOT_EDITED = (task: string) => `workbench: not edited: the user said no to editing ${task}'s code. ` +
  'Keep the work with the agent; ask again only if they ask for it.'
export const ONLY = (task: string) => `workbench: not edited: ${task} is the agent's. Coding is "Only when I say" ` +
  "(the user's choice; `wb coding` shows it). Never write a task's code yourself, not a one-line fix in review " +
  'nor `wb takeover`: guide the agent, and when it stays stuck, report the blocker to the user and keep the ' +
  'work with the agent. They say when you write code; then record their words with `wb coding allow <task> ' +
  '--edit "…" --said "<their words>"`.'

// --- the shell gate

export interface Gate {
  readonly word?: string  // the command's own word, lowercased (popd's: the directory unknown after it)
  readonly gate: string
  readonly args: ReadonlyArray<string>
  readonly writes: ReadonlyArray<{ readonly to: string }>
}
export type Classify = (words: ReadonlyArray<string>, writes: ReadonlyArray<string>) => Gate
// a dry run's verdict: whether this call is a gated change (wb route's `--dry-run --json`) the user
// asks to see first (Asking first, #1720)
export type Dry = (args: ReadonlyArray<string>, cwd: string) => Promise<boolean>

export interface Command {
  readonly words: string[]
  readonly writes: string[]
}

// A shell call's simple commands as the permission hook should walk them: OpenCode's scan
// (core/src/shell/parse.ts) leaves a plain `cd`, `pushd` or `popd` out of the resources it hands
// the hook (a directory change is its external_directory check's, never a command's), so a cd in
// the line was never seen and a write after it was read from the wrong directory (#1314, the
// kernel-gates lane notes, 2026-11-26). Each resource is the raw text of its command in the line:
// the stretch between two holds the commands the scan dropped, and a directory change there is put
// back in its place. A resource is found where a command starts (the line's start, after a list
// operator, a group or a keyword), never inside another's words (`cd ls && ls`); one not found
// in order leaves the scan's list as it is.
const CWD_WORDS = new Set(['cd', 'pushd', 'popd', 'chdir'])
const STARTS = /(?:^|[;&|(){}\n]|(?:^|\s)(?:then|do|else|elif|if|while|until|!|time))\s*$/
export function lineCommands(line: string, resources: ReadonlyArray<string>): string[] {
  const out: string[] = []
  let at = 0
  for (const r of resources) {
    let i = r ? line.indexOf(r, at) : -1
    while (i >= 0 && !STARTS.test(line.slice(at, i))) i = line.indexOf(r, i + 1)
    if (i < 0) return [...resources]
    out.push(...dropped(line.slice(at, i)))
    out.push(r)
    at = i + r.length
  }
  return out
}

// the directory changes in a stretch of a line no resource covers, in order. A `${…}` is one word,
// never a group's braces: split there, `cd ${WB_HOME}` came back as `cd $` (#1782's second review,
// 2026-12-04)
function dropped(gap: string): string[] {
  const held: string[] = []
  const masked = gap.replace(/\$\{[^{}\n]*\}/g, m => `\0${held.push(m) - 1}\0`)
  return masked.split(/&&|\|\||[;|&\n(){}]/).map(x => x.replace(/\0(\d+)\0/g, (_, i) => held[Number(i)]!).trim()
    .replace(/^(?:(?:then|do|else|elif|if|while|until|!|time)\s+)+/, ''))
    .filter(x => CWD_WORDS.has((x.split(/\s/, 1)[0] ?? '').toLowerCase()))
}

// Why a shell call is denied, or '': its simple commands in order (OpenCode's scan, each one's
// words and redirect targets, the directory changes put back: lineCommands), run from ``dir``. A
// cd or pushd moves the next commands' directory, as the mod follows it (#1125), a bare one to
// $HOME, `~`, $HOME and $WB_HOME spelled out (wordPath); after one only the shell can resolve (`cd "$X"`,
// `cd -`, a popd), a relative path is unknown.
export async function shellRefusal(commands: ReadonlyArray<Command>, dir: string, p: Places, classify: Classify,
                                   dry: Dry, real: (path: string) => string = x => x,
                                   sendMode: string | (() => Promise<string>) = 'ask'): Promise<string> {
  let here = dir
  for (const c of commands) {
    const g = classify(c.words, c.writes)
    for (const w of g.writes) {
      const to = wordPath(w.to, here, p)
      const kind = to ? guarded(to, p, real) : ''
      if (kind === 'approval') return APPROVAL_OWN(basename(to))
      if (kind === 'routes') return ROUTES_EDIT
      if (kind === 'upstream') return UPSTREAM_OWN
    }
    // the tracked clones' record: removing it, or moving it away, untracks them all, the gate with them
    for (const w of removedBy(c.words)) {
      const to = wordPath(w, here, p)
      if (to && basename(to) === TRACKED_FILE && guarded(to, p, real) === 'upstream') return UPSTREAM_OWN
    }
    if (g.gate === 'cd') {
      const to = g.args[0]
      // wordPath spells out ~, $HOME and $WB_HOME first, as the mod's writesTo does: `cd "$WB_HOME" && rm
      // upstream-repos.json` passed while the literal path was denied (#1782's second review, 2026-12-04);
      // only a word it can't resolve (another variable, a backtick, a glob) leaves the directory unknown
      here = !to ? p.user : to === '-' ? '' : wordPath(to, here, p)
      continue
    }
    if (g.word === 'popd' || g.word === 'chdir') {
      here = ''
      continue
    }
    // wb patch send decides by Posting to GitHub's mode itself (patches.send): only `ask` needs the
    // tool's form. The mode as wb reads it (postingMode), read only when a send is in the line
    if (g.gate === 'send') {
      if ((typeof sendMode === 'string' ? sendMode : await sendMode()) === 'ask') return SEND_VIA_TOOL
      continue
    }
    if (g.gate !== 'route' && g.gate !== 'start' && g.gate !== 'settings') continue
    // a show (`wb route`, `--json`) and a dry run change nothing
    const live = !g.args.includes('--dry-run') && (g.args[0] === '--start' || g.args[0] === '--settings'
      || g.args.some(a => a !== '--json'))
    if (live && await dry(g.args, here || dir)) return VIA_TOOL(TOOL[g.gate as 'route' | 'start' | 'settings'])
  }
  return ''
}

// The words a simple command removes or moves away, as written: rm's, unlink's, shred's and
// truncate's operands, mv's sources (every operand but the last; all of them with -t); a word that
// is no path matches no file. The kernel's `writes` sees only a write's target, so `rm
// "$WB_HOME/upstream-repos.json"` passed and untracked every clone, the gate with them (the review of
// PR 2, 2026-12-02). shell.ts's removedBy, the same rule: this file imports nothing of the mod's, so
// a copy without it keeps these gates
export function removedBy(words: ReadonlyArray<string>): string[] {
  const cmd = (words[0] ?? '').split('/').pop()!.toLowerCase()
  if (!['rm', 'unlink', 'shred', 'truncate', 'mv'].includes(cmd)) return []
  const ops: string[] = []
  let flags = true
  for (const w of words.slice(1)) {
    if (flags && w === '--') { flags = false; continue }
    if (flags && w.startsWith('-')) continue
    ops.push(w)
  }
  if (cmd !== 'mv' || words.some(w => w === '-t' || w.startsWith('--target-directory'))) return ops
  return ops.slice(0, -1)
}

// --- the coding gate

export type CodingVerdict = 'pass' | 'start' | 'ask' | 'refuse'
export type Coding = (facts: { mode: string; allowed: ReadonlyArray<{ used: boolean; when: boolean; started: boolean }> }) =>
  { readonly verdict: CodingVerdict | string; readonly open: number }

// The user's coding mode (coding.json `mode`, cli.coding_mode): `ask`, `only`, else `decide`; with
// ``chosen``, '' for none chosen (Asking first's verdict decides then, #1720)
export function codingMode(text: string | undefined, chosen = false): string {
  try {
    const mode = JSON.parse(text ?? '').mode
    if (mode === 'ask' || mode === 'only' || mode === 'decide') return mode
  } catch { /* none */ }
  return chosen ? '' : 'decide'
}

// A task's allowances (tasks/<t>/coding.json `allowed`), the rows as they are
export function allowances(text: string | undefined): Record<string, unknown>[] {
  try {
    const rows = JSON.parse(text ?? '').allowed
    return Array.isArray(rows) ? rows.filter(x => x && typeof x === 'object') : []
  } catch {
    return []
  }
}

// --- local_only (#1021): only the user lifts a repo's

const marks = (text: string, value: string) => (text.match(new RegExp(`"local_only"\\s*:\\s*${value}\\b`, 'g')) ?? []).length

function localOnly(text: string): Map<string, unknown> | null {
  try {
    const repos = JSON.parse(text)?.repos
    if (!repos || typeof repos !== 'object') return new Map()
    return new Map(Object.entries(repos).filter(([, v]) => v && typeof v === 'object' && 'local_only' in (v as object))
      .map(([k, v]) => [k, (v as Record<string, unknown>).local_only]))
  } catch {
    return null
  }
}

// Why an edit of commands.json from ``now`` to ``next`` is refused, or '' (register.tsx's
// localOnlyRefusal, the same rule): one that drops a `"local_only": true`, or writes a value other
// than true the text didn't have; by the marks' count when either text isn't JSON
export function localOnlyRefusal(now: string, next: string): string {
  const before = localOnly(now), after = localOnly(next)
  let dropped: string[], lifted: string[]
  if (before && after) {
    dropped = [...before].filter(([k, v]) => v === true && after.get(k) !== true).map(([k]) => k)
    lifted = [...after].filter(([k, v]) => v !== true && before.get(k) !== v && !dropped.includes(k)).map(([k]) => k)
  } else {
    const named = before ? [...before].filter(([, v]) => v === true).map(([k]) => k) : ['a repo']
    dropped = marks(next, 'true') < marks(now, 'true') ? named : []
    lifted = marks(next, 'false') > marks(now, 'false') ? ['a repo'] : []
  }
  return localOnlyWords(dropped, lifted)
}

// A patch's lines for commands.json (patchLines): by the marks it removes and adds, as the mod
// counts them in a text that isn't JSON
export function localOnlyPatchRefusal(removed: string, added: string): string {
  return localOnlyWords(marks(removed, 'true') > marks(added, 'true') ? ['a repo'] : [],
    marks(added, 'false') > marks(removed, 'false') ? ['a repo'] : [])
}

function localOnlyWords(dropped: string[], lifted: string[]): string {
  const why = [...(dropped.length ? [`drops "local_only": true for ${dropped.join(', ')}`] : []),
    ...(lifted.length ? [`sets "local_only" to something other than true for ${lifted.join(', ')}`] : [])]
  if (!why.length) return ''
  return `workbench: not changed: this edit ${why.join(' and ')} in commands.json. ` +
    "Only the user lifts a repo's local_only (it keeps API models off that repo); tell them, and leave it as it is."
}

// The text an OpenCode edit or write leaves in a file whose text is ``now`` (edit: `oldString` →
// `newString`, every one with `replaceAll`); undefined for another tool
export function editedText(tool: string, input: Record<string, unknown>, now: string): string | undefined {
  if (tool === 'write') return String(input.content ?? '')
  if (tool !== 'edit') return undefined
  const from = String(input.oldString ?? ''), to = String(input.newString ?? '')
  if (!from) return now
  return input.replaceAll ? now.split(from).join(to) : now.replace(from, () => to)
}

// The files a patch tool's text names (`*** Add File:`, `*** Update File:`, `*** Delete File:`,
// `*** Move to:`), as written
export function patchFiles(text: string): string[] {
  const out: string[] = []
  for (const m of text.matchAll(/^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$/gm)) out.push(m[1]!)
  return out
}

// A patch's lines for one file: what it removes and what it adds (for the local_only marks)
export function patchLines(text: string, file: string, resolveFile: (f: string) => string): { removed: string; added: string } {
  const removed: string[] = [], added: string[] = []
  let on = false
  for (const line of text.split('\n')) {
    const head = /^\*\*\* (?:(?:Add|Update|Delete) File|Move to): (.+?)\s*$/.exec(line)
    if (head) { on = resolveFile(head[1]!) === file; continue }
    if (!on || line.startsWith('***')) continue
    if (line.startsWith('-')) removed.push(line.slice(1))
    else if (line.startsWith('+')) added.push(line.slice(1))
  }
  return { removed: removed.join('\n'), added: added.join('\n') }
}
