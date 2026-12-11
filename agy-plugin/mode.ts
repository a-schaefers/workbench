// Workbench mode persistence, first-run detection, rule tracking, and real /compact
// recovery for Antigravity CLI (agy 1.5.21, #1975).
//
// State lives in `$WB_HOME/agy-modes.json`, written atomically. On `/workbench`, if
// `freshInstall` holds, injects `AGY['firstrun.note']` word for word. On subsequent turns,
// detects `/compact` via `CHECKPOINT` rows in `transcriptPath` (and step index regressions)
// and re-injects `[workbench-mode]` naming `SKILL.md` and any open tasks (`TASKS_NOTE`).
// Ordinary turns with no compaction and no rule/task changes return `{}`.
import { execFile } from 'node:child_process'
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, statSync, writeFileSync } from 'node:fs'
import { delimiter, dirname, join } from 'node:path'
import { ACTIVE, NEEDS, freshInstall, modesPlan, tellPlan, type Said } from '../mod/hooks/core.ts'
import { soloNote, soloOf, type Solo } from '../mod/hooks/modeline.ts'
import { AGY as SAY } from '../mod/hooks/story.ts'
import type { StatusFile, TaskFile } from '../mod/types/wire.d.ts'
import { UPDATE_TOLD } from '../opencode-plugin/jobs.ts'
import { defaultPaths, type PathResolver } from '../opencode-plugin/paths.ts'
import {
  deliverInboundChat, quitHostChat, recordTurnBoundary, syncHostRegistration,
  type ChatDeps, type ChatRun,
} from './chat.ts'
import {
  HAND_BACK, HOOK_CMD_MS, MODELS, QUIT, checkHookTimeout, handleBuiltinCommand, isSubagent, isSyntheticWake,
} from './commands.ts'
import { handleDeepCommand, handleDeepKeywords } from './deep.ts'
import {
  collectEntryDriverNotes, recordDriverBeat, type DriverDeps, type DriverRun,
} from './driver.ts'
import { handleFlowCommand } from './flows.ts'
import { clearGatedTickets, findHostAgy } from './mcp.ts'
import { createOwnerChecker, type OwnerChecker } from './owner.ts'
import { DEFAULT_SKILL_DIR } from './skill.ts'
import { findWb, sessionAway, sessionRunner, wbHome, type SessionRun } from './wb.ts'

export type HookEvent = 'SessionStart' | 'PreInvocation'

export interface HookPayload {
  readonly conversationId?: string
  readonly conversation_id?: string
  readonly rootConversationId?: string
  readonly root_conversation_id?: string
  readonly parentConversationId?: string
  readonly parent_conversation_id?: string
  readonly lastUserInput?: string
  readonly last_user_input?: string
  readonly transcriptPath?: string
  readonly transcript_path?: string
  readonly stepIdx?: number
  readonly step_idx?: number
  /** which LLM invocation of the turn this is (`0, 1, 2, …`; proto3 `omitempty` omits `0`): `PreInvocation` fires before each (#2035) */
  readonly invocationNum?: number
  readonly invocation_num?: number
  /** the trajectory's step count at the turn's start: the same for every invocation of one turn (#2035) */
  readonly initialNumSteps?: number
  readonly initial_num_steps?: number
  readonly cwd?: string
  readonly workspacePath?: string
  readonly modelName?: string
  readonly model_name?: string
  readonly effort?: string
}

export interface InjectStep {
  readonly systemMessage: { readonly systemMessage: string }
}

export interface HookOutput {
  readonly injectSteps?: readonly InjectStep[]
}

export interface ModeDeps {
  readonly env: Record<string, string | undefined>
  readonly cwd: () => string
  readonly home?: string
  readonly skillDir?: string
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly writeAtomic: (path: string, content: string) => void
  readonly exists: (path: string) => boolean
  readonly list: (dir: string) => readonly string[]
  readonly size: (path: string) => number
  readonly run: SessionRun
  readonly driverRun?: DriverRun
  readonly hostPid?: () => number | undefined
  /** tmux, as `/workbench` opens `wb pane` in a split and `/workbench-quit` closes it (#2002) */
  readonly tmux?: (args: readonly string[]) => Promise<{ code: number; out: string }>
  /** this conversation's unconsumed `gated: true` tickets, from the live MCP server (#2021) */
  readonly clearGated?: (conversationId: string) => Promise<void>
  /** symlink resolution and case-folding for directory ownership (#2020) */
  readonly paths?: PathResolver
  readonly isPidAlive?: (pid: number, start?: string) => boolean
  readonly machine?: string
  readonly pidns?: string
}

export const WORKBENCH_CMD = /^\/(?:workbench:)?workbench(?:\s|$)/
export const QUIT_CMD = /^\/(?:workbench:)?workbench-quit(?:-and-hand-back)?(?:\s|$)/

const SOLO_MARK = '[solo] '

export const MODE_NOTE = (skillDir: string): string =>
  `[workbench-mode] Workbench mode is on in this conversation: delegate coding to OpenCode subagents `
  + `with wb (\`mcp_workbench_wb_*\`), then review and accept. Read \`${skillDir}/SKILL.md\` (and its `
  + `\`${skillDir}/references/*.md\` parts on demand with \`read_file\`) if the procedure is no longer in `
  + `your context.`

export const CODING_RULES: Readonly<Record<string, string>> = {
  ask: 'Your coding is "Ask me first" (the user\'s choice; `wb coding` shows it): your edits in a '
    + 'task\'s worktree ask the user first.',
  only: 'Your coding is "Only when I say" (the user\'s choice; `wb coding` shows it). Never write '
    + 'a task\'s code yourself, not a one-line fix in review nor `wb takeover`: guide the agent, '
    + 'and when it stays stuck, report the blocker to the user and keep the work with the agent. '
    + 'They say when you write code; then record their words with `wb coding allow <task> --edit '
    + '"…" --said "<their words>"`.',
}

export const CODING_DECIDE =
  'Your coding is back to "Let Antigravity decide" (the default; `wb coding` shows it): follow the '
  + '/workbench skill as written.'

export const NOTES_NOTE = (notes: string): string =>
  `The user's delegation notes (\`wb notes\`):\n${notes}`

export const WORKFLOWS_RULE =
  'Dynamic workflows are on (the user\'s choice; `wb deepmode` shows it): run a substantive '
  + 'request as a deep workflow on their agents, as your /workbench skill\'s *Deep workflows* says: '
  + 'pick a flow (`mcp_workbench_wb_run` with `args: ["flows"]`), say it in at most three lines, start '
  + 'it once with `mcp_workbench_wb_run` (`wb run start …`), then wait (`wb wait <run>` via '
  + '`run_command` with `WaitMsBeforeAsync: 500`). Never fan out by starting several tasks at once '
  + 'yourself.'

export const WORKFLOWS_OFF =
  'Dynamic workflows are now off (the user\'s choice; `wb deepmode` shows it): run one task at a time '
  + 'again, as the /workbench skill says.'

export const ROUTES_NOTE = (routes: string): string =>
  `Roles (the user's, \`wb route\`):\n${routes}\n`
  + 'Pick each task\'s role (`--role`) by its "used for"; a role with "skills: only …" or "skills: none" '
  + 'gets the user\'s own skills, so pass it no `--skill`. Change a role, or start a task on an API model, '
  + 'when the user asks (their words are the yes); say wb\'s change line in one line; `wb studio asks` lists '
  + 'the topics they want asked first.'

export const AWAY_NOTE =
  'The user is away from the terminal: they last used the web chat. Tell them there '
  + '(`mcp_workbench_wb_chat_reply`) when something they asked for is done or needs them; '
  + '`wb chat log` shows the thread. Typing in the terminal, or answering a prompt there, ends this.'

export const WAKE_OFF_NOTE =
  'Wakes are off: wait for tasks with `wb wait <name>` via `run_command` (`WaitMsBeforeAsync: 500`) or '
  + '`mcp_workbench_wb_wait`.'

export const TASKS_NOTE = (status: string): string =>
  `Tasks delegated to agents with wb (your Workbench instructions) are open:\n${status}\n${SAY['tasks.pickup']}`

export const SCOUT_EVERY_MS = 7 * 86_400_000
export const SCOUT_OFFER_PREFIX = 'the weekly model check is due' // cli.SCOUT_OFFER's opening
export const SCOUT_DUE = `The weekly model check is due (/${MODELS} runs it). Mention it in one line when the ` +
  'user\'s work reaches a quiet point; run it only when they ask.'

interface ConvState {
  lastCheckpointStep: number
  lastStepIdx: number
  /** the last `initialNumSteps` seen: unchanged across a turn's invocations, so on its own it marks a mid-turn call (#2035) */
  lastInitialNumSteps?: number
  resumed?: boolean
  said: Said
  routesRaw?: string
  tasksSig: string
  away: boolean
}

interface ModesFile {
  modes: Record<string, number>
  conversations: Record<string, ConvState>
}

const emptySaid = (): Said => ({ notes: '', wakeOff: false, coding: 'decide', routes: '', workflows: 'off' })

const json = <T extends object = Record<string, unknown>>(text: string | undefined): Partial<T> => {
  try {
    const v = JSON.parse(text ?? '')
    return v && typeof v === 'object' && !Array.isArray(v) ? v as Partial<T> : {}
  } catch {
    return {}
  }
}

export function defaultDeps(env: Record<string, string | undefined> = process.env): ModeDeps {
  return {
    env,
    cwd: () => process.cwd(),
    now: () => Date.now(),
    read: (p) => {
      try { return readFileSync(p, 'utf8') } catch { return undefined }
    },
    writeAtomic: (p, content) => {
      mkdirSync(dirname(p), { recursive: true })
      const tmp = `${p}.tmp.${process.pid}.${Date.now()}`
      writeFileSync(tmp, content, 'utf8')
      renameSync(tmp, p)
    },
    exists: (p) => existsSync(p),
    list: (d) => {
      try { return readdirSync(d) } catch { return [] }
    },
    size: (p) => statSync(p, { throwIfNoEntry: false })?.size ?? 0,
    run: sessionRunner({}, env),
    hostPid: () => findHostAgy()?.pid,
    tmux: tmuxRunner(env),
    clearGated: (cid) => clearGatedTickets(env, cid, findHostAgy()?.pid),
    paths: defaultPaths,
  }
}

/** `tmux <args>`, 2 s at most: a missing or failing tmux never delays or breaks a hook (it answers
 * `{code: 1}`), and a hook that would hang on a server it can't reach doesn't. */
function tmuxRunner(env: Record<string, string | undefined>): (args: readonly string[]) => Promise<{ code: number; out: string }> {
  return args => new Promise(done => {
    const found = env.PATH?.split(delimiter).map(d => (d ? join(d, 'tmux') : '')).find(p => p && existsSync(p)) ?? 'tmux'
    execFile(found, [...args], { env: Object.fromEntries(Object.entries(env).filter((e): e is [string, string] => typeof e[1] === 'string')), timeout: TMUX_MS },
      (err, stdout) => done({ code: err ? 1 : 0, out: String(stdout ?? '') }))
  })
}

// ---------------------------------------------------------------- wb pane in a tmux split (#2002)
// agy 1.5.21 has no panel to draw in, so /workbench opens Workbench's own panel (`wb pane`, pane.ts)
// beside the conversation: a right-hand split of the window, tagged so it is known as ours
// (`@wb_pane`, and the conversation `wb pane` runs for in `@wb_pane_session`), and never a second
// one beside the same conversation. `-d` keeps the keyboard where it was: agy's prompt.
const TMUX_MS = 2000
export const PANE_OPTION = '@wb_pane'
export const PANE_SESSION_OPTION = '@wb_pane_session'

// the marks that would make wb read the panel's `wb watch` as an agent's, or as another host's
export const HOST_MARKS = ['ANTIGRAVITY_CLI_ALIAS', 'ANTIGRAVITY_AGENT', 'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA',
  'AI_AGENT', 'AGENT', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'OPENCODE', 'OPENCODE_SESSION_ID', 'WB_DRIVER']
/** what the panel's `wb pane` keeps of agy's environment: every `WB_*` but the task's and the
 * driver's, so a custom `WB_ROUTES`, `WB_CHAT_TOKEN`, `WB_CHAT_CONFIG` and the like reach it. */
const carried = (env: Record<string, string | undefined>): string[] =>
  Object.keys(env).filter(k => k.startsWith('WB_') && k !== 'WB_TASK' && k !== 'WB_DRIVER').sort()
    .flatMap(k => [`${k}=${env[k] ?? ''}`])

/** The panes of this window as `-F` reports them: each line as its tab-separated columns (trimmed) */
const panesOf = (out: string): string[][] =>
  out.split('\n').map(l => l.trim()).filter(Boolean).map(l => l.split('\t').map(c => c.trim()))

/** wb's name for the split it opens for a conversation: what `/workbench-quit` knows it by */
export const paneTitle = (conversationId: string) => `wb pane · ${conversationId}`

/** `/workbench`: `wb pane` in a right-hand split of the `agy` window, unless one is open there
 * already. Only inside tmux (`TMUX`), which only a terminal's agy has: never from an agent's. */
export async function openTmuxPane(
  deps: ModeDeps,
  home: string,
  cwd: string,
  conversationId: string,
): Promise<void> {
  if (!deps.env.TMUX || !deps.tmux) return
  const tmux = deps.tmux
  const target = deps.env.TMUX_PANE ? ['-t', deps.env.TMUX_PANE] : []
  const split = async (): Promise<void> => {
    const listed = await tmux(['list-panes', ...target, '-F', `#{pane_id}\t#{${PANE_OPTION}}`])
    // one wb's tagged answers for the window (`-t` names the window, its own pane's a line too)
    if (listed.code === 0 && panesOf(listed.out).some(cols => cols[1] === '1')) return // ours is open here
    const wb = findWb({}, deps.env).wb
    // every mark unsaid, and agy's session's, a terminal agy's own: they would make the panel's
    // `wb watch` an agent's (or another host's), and the next `/workbench` blind to it
    const unsets = HOST_MARKS.flatMap(k => ['-u', k])
    const made = await tmux(['split-window', '-h', '-d', '-l', '45%', ...target, '-P', '-F', '#{pane_id}', '-c', cwd,
      'env', ...unsets, ...carried(deps.env), wb, 'pane', '--session', conversationId, '--cwd', cwd])
    const paneId = made.out.trim().split('\n')[0]?.trim() ?? ''
    if (made.code !== 0 || !paneId.startsWith('%')) return
    await tmux(['set-option', '-p', '-t', paneId, PANE_OPTION, '1'])
    await tmux(['set-option', '-p', '-t', paneId, PANE_SESSION_OPTION, conversationId])
    // and named for its conversation, the way wb finds it again after its options are gone
    await tmux(['select-pane', '-t', paneId, '-T', paneTitle(conversationId)]).catch(() => undefined)
  }
  try {
    await split()
  } catch { /* no pane: the status line still shows the subagents */ }
}

/** A pane as `closeTmuxPane` names it: tmux's own, whether it is shown, which conversation's split
 * it is (wb's options) and its title (`wb pane`'s: `agy 1.5.21` takes it, and it tells a pane the
 * user's from wb's once the pane's options are gone). */
const ASK = `\t#{pane_active}\t#{${PANE_OPTION}}\t#{${PANE_SESSION_OPTION}}\t#{pane_title}`

/** `/workbench-quit` (or its hand-back): the split this conversation's `/workbench` opened, never
 * one the user opened by hand (no options of wb's) nor another conversation's. `split-window -d`
 * leaves it inactive, so the first tagged for this conversation is taken (its options say whose,
 * whatever its title became). This window's panes only (`-t`): never another window's, nor the
 * pane wb runs in, which answers for the conversation too. */
export async function closeTmuxPane(deps: ModeDeps, conversationId: string): Promise<void> {
  if (!deps.env.TMUX || !deps.tmux || !conversationId) return
  const target = deps.env.TMUX_PANE ? ['-t', deps.env.TMUX_PANE] : []
  try {
    const lines = panesOf((await deps.tmux(['list-panes', ...target, '-F', `#{pane_id}${ASK}`])).out)
    // [the pane it was asked about, whether shown, wb's, its conversation, its title]
    const mine = lines.filter(([pane, , ours, session, title]) =>
      pane !== deps.env.TMUX_PANE && (ours === '1' && session === conversationId || title === paneTitle(conversationId)))
    const found = mine[0]
    if (found?.[0]?.startsWith('%')) await deps.tmux(['kill-pane', '-t', found[0]])
  } catch { /* already gone */ }
}

function makeDriverDeps(deps: ModeDeps, home: string): DriverDeps {
  const run: DriverRun = deps.driverRun ?? (async (args, opts) => {
    const r = await deps.run(args, { ...opts, timeout: checkHookTimeout(opts.timeout ?? HOOK_CMD_MS) })
    return { code: r.ok ? 0 : 1, out: r.out }
  })
  return {
    env: deps.env,
    home,
    hostPid: deps.hostPid ? deps.hostPid() : findHostAgy()?.pid,
    now: deps.now,
    read: deps.read,
    writeAtomic: deps.writeAtomic,
    run,
  }
}

function makeChatDeps(deps: ModeDeps, home: string, cwd: string): ChatDeps {
  const run: ChatRun = async (args, opts) => {
    const r = await deps.run(args, { ...opts, timeout: checkHookTimeout(opts.timeout ?? HOOK_CMD_MS) })
    return { code: r.ok ? 0 : 1, out: r.out }
  }
  return {
    env: deps.env,
    home,
    cwd,
    hostPid: deps.hostPid ? deps.hostPid() : findHostAgy()?.pid,
    now: deps.now,
    read: deps.read,
    size: deps.size,
    writeAtomic: deps.writeAtomic,
    run,
  }
}

// Returns the highest `step_index` among `type === "CHECKPOINT"` rows in `transcript.jsonl`,
// or -1 when no checkpoint exists.
export function latestCheckpointStep(transcriptContent: string | undefined): number {
  if (!transcriptContent) return -1
  let max = -1
  for (const line of transcriptContent.split('\n')) {
    const trimmed = line.trim()
    if (!trimmed) continue
    try {
      const row = JSON.parse(trimmed) as { type?: unknown; step_index?: unknown }
      if (row && typeof row === 'object' && row.type === 'CHECKPOINT' && typeof row.step_index === 'number') {
        if (row.step_index > max) max = row.step_index
      }
    } catch { /* ignore torn line */ }
  }
  return max
}

function readModesFile(deps: ModeDeps, path: string): ModesFile {
  const raw = json<{ modes?: unknown; conversations?: unknown }>(deps.read(path))
  const modes: Record<string, number> = {}
  if (raw.modes && typeof raw.modes === 'object' && !Array.isArray(raw.modes)) {
    for (const [k, v] of Object.entries(raw.modes as Record<string, unknown>)) {
      if (typeof v === 'number') modes[k] = v
    }
  }
  const conversations: Record<string, ConvState> = {}
  if (raw.conversations && typeof raw.conversations === 'object' && !Array.isArray(raw.conversations)) {
    for (const [k, v] of Object.entries(raw.conversations as Record<string, unknown>)) {
      if (!v || typeof v !== 'object' || Array.isArray(v)) continue
      const c = v as Record<string, unknown>
      const s = (c.said && typeof c.said === 'object' && !Array.isArray(c.said)) ? c.said as Record<string, unknown> : {}
      conversations[k] = {
        lastCheckpointStep: typeof c.lastCheckpointStep === 'number' ? c.lastCheckpointStep : -1,
        lastStepIdx: typeof c.lastStepIdx === 'number' ? c.lastStepIdx : -1,
        ...(typeof c.lastInitialNumSteps === 'number' ? { lastInitialNumSteps: c.lastInitialNumSteps } : {}),
        resumed: c.resumed === true,
        said: {
          notes: typeof s.notes === 'string' ? s.notes : '',
          wakeOff: s.wakeOff === true,
          coding: typeof s.coding === 'string' ? s.coding : 'decide',
          routes: typeof s.routes === 'string' ? s.routes : '',
          workflows: typeof s.workflows === 'string' ? s.workflows : 'off',
        },
        tasksSig: typeof c.tasksSig === 'string' ? c.tasksSig : '',
        away: c.away === true,
        ...(typeof c.routesRaw === 'string' ? { routesRaw: c.routesRaw } : {}),
      }
    }
  }
  return { modes, conversations }
}

function writeModesFile(deps: ModeDeps, path: string, modes: Record<string, number>, convs: Record<string, ConvState>): void {
  const prunedConvs: Record<string, ConvState> = {}
  for (const id of Object.keys(modes)) {
    if (convs[id]) prunedConvs[id] = convs[id]!
  }
  deps.writeAtomic(path, JSON.stringify({ modes, conversations: prunedConvs }, null, 2) + '\n')
}

function routesPath(env: Record<string, string | undefined>): string {
  const home = env.HOME ?? '~'
  const given = env.WB_ROUTES
  if (!given) return join(home, '.config', 'workbench', 'routes.json')
  return given === '~' ? home : given.startsWith('~/') ? join(home, given.slice(2)) : given
}

function routesSaid(text: string | undefined): boolean {
  if (text === undefined) return false
  let doc: unknown
  try { doc = JSON.parse(text) } catch { return true }
  if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return true
  const d = doc as Record<string, any>
  if (d.roles !== undefined && (!d.roles || typeof d.roles !== 'object' || Array.isArray(d.roles))) return true
  const rows = Object.values((d.roles ?? {}) as Record<string, any>)
  const plain = d.day_usd == null && (d.use ?? 'both') === 'both' && (d.busy ?? 'wait') === 'wait'
    && rows.every((r) => !!r && typeof r === 'object'
      && (r.via ?? 'gpu') === 'gpu' && (r.gpu ?? 'auto') === 'auto' && !r.api
      && (r.thinking ?? 'off') === 'off' && (r.thinking_review ?? 'off') === 'off'
      && !r.fallback && r.custom !== true && !r.about && r.skills_mode !== 'mine' && !r.generator)
  return !plain
}

const openListed = (status: string): string =>
  status.startsWith('no open tasks') ? (status.match(/^(?:run |owed: )[\s\S]*/m)?.[0] ?? '') : status

function ownerForMode(deps: ModeDeps, home: string): OwnerChecker {
  return createOwnerChecker({
    env: deps.env,
    home,
    now: deps.now(),
    read: deps.read,
    list: deps.list,
    userHome: deps.env.HOME ?? '',
    paths: deps.paths,
    isPidAlive: deps.isPidAlive,
    machine: deps.machine,
    pidns: deps.pidns,
  })
}

function openTasks(
  owner: OwnerChecker,
  deps: ModeDeps,
  home: string,
  conversationId: string,
  dir: string,
): { name: string; phase: string; parked: boolean }[] {
  const tasksDir = join(home, 'tasks')
  const out: { name: string; phase: string; parked: boolean }[] = []
  for (const name of deps.list(tasksDir)) {
    const st = json<StatusFile>(deps.read(join(tasksDir, name, 'status.json')))
    const phase = String(st.phase ?? '')
    if (!ACTIVE.has(phase) && !NEEDS.has(phase)) continue
    const sp = json<TaskFile>(deps.read(join(tasksDir, name, 'task.json')))
    if (!sp.name || sp.bench) continue
    if (!owner.isTaskMine(sp, conversationId, dir)) continue
    out.push({ name, phase, parked: !!st.parked })
  }
  return out.sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))
}

function openRuns(
  owner: OwnerChecker,
  deps: ModeDeps,
  home: string,
  conversationId: string,
  dir: string,
): string[] {
  const runsDir = join(home, 'runs')
  const out: string[] = []
  for (const name of deps.list(runsDir)) {
    const phase = String(json<StatusFile>(deps.read(join(runsDir, name, 'status.json'))).phase ?? '')
    if (!phase || phase === 'closed') continue
    const rawSpec = deps.read(join(runsDir, name, 'run.json'))
    if (rawSpec !== undefined) {
      const spec = json(rawSpec)
      if (!owner.isRunMine(spec, conversationId, dir)) continue
    }
    out.push(`${name}:${phase}`)
  }
  return out.sort()
}

async function scoutIfDue(
  owner: OwnerChecker,
  deps: ModeDeps,
  home: string,
  conversationId: string,
  dir: string,
  now: number,
): Promise<string | null> {
  if (!owner.isQuietForJobs(conversationId, dir)) return null
  const st = json<{ done_at?: unknown; offered_at?: unknown }>(deps.read(join(home, 'scout.json')))
  const done = Number(st.done_at ?? 0) * 1000
  const offered = Number(st.offered_at ?? 0) * 1000
  if (now - Math.max(done, offered) < SCOUT_EVERY_MS) return null
  const r = await deps.run(['scout', '--if-due'], {
    session: conversationId,
    cwd: dir,
    timeout: checkHookTimeout(HOOK_CMD_MS),
  })
  return r.ok && r.out.trim().startsWith(SCOUT_OFFER_PREFIX) ? SCOUT_DUE : null
}

function consumePendingUpdate(deps: ModeDeps, home: string, now: number): string | null {
  const jobsPath = join(home, 'agy-jobs.json')
  const jobs = json(deps.read(jobsPath))
  const pending = typeof jobs.pendingUpdate === 'string' ? jobs.pendingUpdate.trim() : ''
  if (!pending) return null

  const { pendingUpdate: _drop, ...rest } = jobs
  try {
    deps.writeAtomic(jobsPath, JSON.stringify(rest) + '\n')
  } catch { /* ignore */ }

  const toldPath = join(home, UPDATE_TOLD)
  const told = String(json(deps.read(toldPath)).said ?? '')
  if (told === pending) return null

  try {
    deps.writeAtomic(toldPath, JSON.stringify({ said: pending, at: now / 1000 }))
  } catch { /* ignore */ }
  return pending
}

// The roles' summary, from `wb route` only when `routes.json` changed on disk (or a fresh start
// or /compact asks): a spawn every turn was ~1s of wb per message (#2003). `raw` is what was read
// then, kept so the next turn can tell an unchanged file without running wb. A transient failure
// keeps what was said before: the fallback once told (`routes.json exists…`) differs from a
// succeeded `wb route` and made tellPlan emit routesChanged on each flip (#2003).
async function readRoutesText(
  deps: ModeDeps,
  prev: { readonly routesRaw?: string; readonly prevRoutesSaid: string; readonly forceFresh: boolean },
): Promise<{ readonly text: string; readonly raw: string | undefined }> {
  const raw = deps.read(routesPath(deps.env))
  if (!routesSaid(raw)) return { text: '', raw: raw ?? '' }
  const prior = prev.prevRoutesSaid && !prev.prevRoutesSaid.startsWith(SOLO_MARK) ? prev.prevRoutesSaid : ''
  if (!prev.forceFresh && prev.routesRaw !== undefined && raw === prev.routesRaw && prior) {
    return { text: prior, raw }
  }
  const r = await deps.run(['route'], { timeout: checkHookTimeout(HOOK_CMD_MS) })
  if (r.ok && r.out) return { text: r.out, raw }
  return prior
    ? { text: prior, raw: prev.routesRaw }
    : { text: 'routes.json exists (run `wb route` to inspect)', raw: undefined }
}

function checkAway(deps: ModeDeps, home: string, conversationId: string, dir: string): boolean {
  return sessionAway({
    home,
    now: deps.now(),
    session: conversationId,
    dir,
    userHome: deps.env.HOME ?? '',
    read: deps.read,
    list: deps.list,
    paths: deps.paths,
    isPidAlive: deps.isPidAlive,
    machine: deps.machine,
    pidns: deps.pidns,
  })
}

async function readTasksText(
  deps: ModeDeps,
  conversationId: string,
  dir: string,
  tasks: readonly { name: string; phase: string }[],
  runs: readonly string[],
): Promise<string> {
  if (!tasks.length && !runs.length) return ''
  const r = await deps.run(['status'], { session: conversationId, cwd: dir, timeout: checkHookTimeout(HOOK_CMD_MS) })
  const listed = r.ok && r.out ? openListed(r.out) : ''
  if (listed) return listed
  return [...tasks.map((t) => `${t.name}: ${t.phase}`), ...runs.map((run) => `run ${run}`)].join('\n')
}

export async function handleHook(
  event: HookEvent,
  payload: HookPayload,
  deps: ModeDeps = defaultDeps(),
): Promise<HookOutput> {
  // Never run inside a delegated wb subagent (`WB_TASK`), nor a headless `agy -p` turn
  // (`WB_HEADLESS`, `WB_SCHEDULE`): its placeholder `conversationId` is nobody's conversation, and
  // the hooks' `wb` calls and `agy-modes.json` writes belong to the user's interactive session (#2022)
  if (deps.env.WB_TASK || deps.env.WB_HEADLESS || deps.env.WB_SCHEDULE) return {}

  const cwd = payload.cwd || payload.workspacePath || deps.env.PWD || deps.cwd()
  const home = deps.home ?? wbHome(deps.env, cwd)
  const skillDir = (deps.skillDir ?? deps.env.WB_AGY_SKILL_DIR ?? DEFAULT_SKILL_DIR).replace(/\/+$/, '')
  const modesPath = join(home, 'agy-modes.json')
  const now = deps.now()

  const conversationId = String(
    payload.conversationId ?? payload.conversation_id ?? deps.env.ANTIGRAVITY_CONVERSATION_ID ?? '',
  ).trim()
  if (!conversationId) return {}

  const subagent = isSubagent(conversationId, payload, deps.env)
  if (event === 'PreInvocation' && !subagent) {
    // agy skips PostToolUse on a Deny: a `force_ask` ticket the user said No to is unconsumed, and
    // the next step clears it (a Yes is consumed by its tools/call before the prompt closes) (#2021)
    await (deps.clearGated ?? ((cid: string) => clearGatedTickets(deps.env, cid, deps.hostPid?.())))(conversationId)
      .catch(() => {})
  }
  const file = readModesFile(deps, modesPath)
  const wasInMode = modesPlan(file.modes, [conversationId], now, false).kept
  const prev: ConvState = file.conversations[conversationId] ?? {
    lastCheckpointStep: -1,
    lastStepIdx: -1,
    said: emptySaid(),
    tasksSig: '',
    away: false,
  }

  if (event === 'SessionStart') {
    if (!wasInMode || subagent) return {}
    const nextModes = modesPlan(file.modes, [conversationId], now, true).modes
    file.conversations[conversationId] = { ...prev, resumed: true }
    writeModesFile(deps, modesPath, nextModes, file.conversations)
    return {}
  }

  const lastUserInput = String(payload.lastUserInput ?? payload.last_user_input ?? '').trim()
  const synthetic = isSyntheticWake(lastUserInput)
  const transcriptPath = String(payload.transcriptPath ?? payload.transcript_path ?? '')
  const rawStepIdx = payload.stepIdx ?? payload.step_idx
  const stepIdx = typeof rawStepIdx === 'number' ? rawStepIdx : undefined
  const rawInvocationNum = payload.invocationNum ?? payload.invocation_num
  const invocationNum = typeof rawInvocationNum === 'number' ? rawInvocationNum : undefined
  const rawInitialNumSteps = payload.initialNumSteps ?? payload.initial_num_steps
  const initialNumSteps = typeof rawInitialNumSteps === 'number' ? rawInitialNumSteps : undefined
  // `lastUserInput` stays the same for every invocation of a turn, so what acts on it once (a slash
  // command, `/workbench` entry, its keywords, the chat turn's start) asks whether this call opens
  // the turn: `invocationNum > 0` is a later one, and so is an unchanged `initialNumSteps` with no
  // `/compact` or step regression between them (#2035). A payload carrying neither (older agy, the
  // tests) opens a turn on every call, as before.
  const checkpointStep = latestCheckpointStep(transcriptPath ? deps.read(transcriptPath) : undefined)
  const regression = checkpointStep > prev.lastCheckpointStep
    || (stepIdx !== undefined && prev.lastStepIdx >= 0 && stepIdx < prev.lastStepIdx)
  const newTurn = (invocationNum === undefined || invocationNum === 0)
    && (initialNumSteps === undefined || prev.lastInitialNumSteps === undefined
      || initialNumSteps !== prev.lastInitialNumSteps || regression)

  const cmdOut = newTurn
    ? await handleBuiltinCommand(
        lastUserInput,
        { isSubagent: subagent, isSyntheticWake: synthetic },
        { home, cwd, conversationId, env: deps.env, now: deps.now, read: deps.read, writeAtomic: deps.writeAtomic, run: deps.run },
      )
    : { handled: false, leaveMode: false, notes: [] as readonly string[] }
  if (cmdOut.handled) {
    if (cmdOut.command === QUIT || cmdOut.command === HAND_BACK) {
      if (cmdOut.leaveMode) {
        if (wasInMode || conversationId in file.modes || conversationId in file.conversations) {
          const nextModes = modesPlan(file.modes, [conversationId], now, false).modes
          delete file.conversations[conversationId]
          writeModesFile(deps, modesPath, nextModes, file.conversations)
        }
        await quitHostChat(conversationId, makeChatDeps(deps, home, cwd))
        // the side panel this conversation's /workbench opened beside agy, never one the user's
        await closeTmuxPane(deps, conversationId)
      }
      return cmdOut.notes.length > 0
        ? { injectSteps: cmdOut.notes.map((text) => ({ systemMessage: { systemMessage: text } })) }
        : {}
    }
    if (!wasInMode) {
      return cmdOut.notes.length > 0
        ? { injectSteps: cmdOut.notes.map((text) => ({ systemMessage: { systemMessage: text } })) }
        : {}
    }
  }

  const deepCmdOut = newTurn && !cmdOut.handled
    ? await handleDeepCommand(lastUserInput, {
        conversationId,
        cwd,
        isSubagent: subagent,
        isSyntheticWake: synthetic,
        run: deps.run,
      })
    : { handled: false, notes: [] as readonly string[] }
  if (deepCmdOut.handled && !wasInMode) {
    return deepCmdOut.notes.length > 0
      ? { injectSteps: deepCmdOut.notes.map((text) => ({ systemMessage: { systemMessage: text } })) }
      : {}
  }

  const activatedNow = newTurn && !subagent && !synthetic && !cmdOut.handled && !deepCmdOut.handled && WORKBENCH_CMD.test(lastUserInput)
  const promptUserWords = !newTurn || subagent || synthetic || cmdOut.handled || deepCmdOut.handled
    ? ''
    : activatedNow
      ? lastUserInput.replace(/^\/(?:workbench:)?workbench(?:\s+|$)/, '')
      : lastUserInput.startsWith('/')
        ? ''
        : lastUserInput

  if (!wasInMode && !activatedNow) {
    const kwOut = await handleDeepKeywords(promptUserWords ? [promptUserWords] : [], {
      conversationId,
      cwd,
      inMode: false,
      isSubagent: subagent,
      run: deps.run,
    })
    return kwOut.notes.length > 0
      ? { injectSteps: kwOut.notes.map((text) => ({ systemMessage: { systemMessage: text } })) }
      : {}
  }

  const modelName = String(payload.modelName ?? payload.model_name ?? '').trim()
  const effort = String(payload.effort ?? '').trim()
  const driverDeps = makeDriverDeps(deps, home)
  await recordDriverBeat({ conversationId, modelName, cwd, effort }, driverDeps).catch(() => false)

  const isFirstActivation = activatedNow && !wasInMode
  const isPostCompact = !isFirstActivation && regression
  const isResumed = !isFirstActivation && !!prev.resumed

  // Deliver inbound web chat and evaluate deepmode/deepcode keywords BEFORE reading workflows.json
  // so tellPlan observes any `deepmode on|off` change in the same turn without conflicting.
  const chatDeps = makeChatDeps(deps, home, cwd)
  await syncHostRegistration(conversationId, true, chatDeps)
  // a turn's start, never a later invocation's: a mid-turn `[workbench]` row a step replied from is
  // not past `messagesSize`, so `Stop`'s mirror never posts that reply again (#2035)
  if (newTurn) recordTurnBoundary(conversationId, transcriptPath || undefined, chatDeps)
  const inbound = await deliverInboundChat(
    conversationId,
    { howDefault: 'into', hasUserInput: !!lastUserInput && !activatedNow, transcriptPath: transcriptPath || undefined },
    chatDeps,
  )
  // a later invocation of a `/compact` turn in mode re-sends the context it just showed (#2035)
  const deepKwOut = await handleDeepKeywords(
    [promptUserWords, ...(subagent ? [] : inbound.userTexts)],
    { conversationId, cwd, inMode: true, isSubagent: subagent, run: deps.run },
  )
  const flowNote = newTurn && wasInMode && !cmdOut.handled && !deepCmdOut.handled && !activatedNow
    ? await handleFlowCommand(lastUserInput, {
        conversationId,
        cwd,
        inMode: wasInMode,
        isSubagent: subagent,
        isSyntheticWake: synthetic,
        run: deps.run,
      })
    : null

  // Gather current facts
  const solo: Solo | null = soloOf(deps.read(join(home, 'subagents.json')), now / 1000)
  const notes = (deps.read(join(home, 'notes.md')) ?? '').trim()
  const wakeOff = deps.env.WB_AGY_WAKE === 'off'
  const codingRaw = !solo ? String(json(deps.read(join(home, 'coding.json'))).mode ?? '') : ''
  const coding = codingRaw in CODING_RULES ? codingRaw : 'decide'
  const workflows = !solo && json(deps.read(join(home, 'workflows.json'))).deepmode === 'on' ? 'on' : 'off'
  const forceFreshRoutes = isFirstActivation || isPostCompact || isResumed || activatedNow
    || prev.said.routes.startsWith(SOLO_MARK)
  const routesRead: { text: string; raw: string | undefined } = solo
    ? { text: SOLO_MARK + solo.said, raw: prev.routesRaw }
    : await readRoutesText(deps, { routesRaw: prev.routesRaw, prevRoutesSaid: prev.said.routes, forceFresh: forceFreshRoutes })
  const routesVal = routesRead.text
  const want: Said = { notes, wakeOff, coding, routes: routesVal, workflows }

  const owner = ownerForMode(deps, home)
  const tasks = openTasks(owner, deps, home, conversationId, cwd)
  const runs = openRuns(owner, deps, home, conversationId, cwd)
  const tasksSig = [...tasks.map((t) => `${t.name}:${t.phase}`), ...runs].join(' ')
  const away = checkAway(deps, home, conversationId, cwd)

  const blocks: string[] = []
  let nextSaid: Said

  if (isFirstActivation || isPostCompact || isResumed || (activatedNow && newTurn)) {
    const plan = tellPlan({ first: true, want, was: want, known: false, any: true, delegating: true, away })
    nextSaid = plan.said
    for (const say of plan.say) {
      if (say === 'mode') {
        blocks.push(
          solo
            ? `[workbench-mode] ${soloNote(solo, SAY['solo.rule'])} (${skillDir}/SKILL.md)`
            : MODE_NOTE(skillDir),
        )
      } else if (say === 'coding' && CODING_RULES[want.coding]) {
        blocks.push(CODING_RULES[want.coding]!)
      } else if (say === 'notes') {
        blocks.push(NOTES_NOTE(want.notes))
      } else if (say === 'workflows') {
        blocks.push(WORKFLOWS_RULE)
      } else if (say === 'away') {
        blocks.push(AWAY_NOTE)
      } else if (say === 'wakeOff') {
        blocks.push(WAKE_OFF_NOTE)
      } else if (say === 'routes' && !solo && want.routes) {
        blocks.push(ROUTES_NOTE(want.routes))
      }
    }
    const statusText = await readTasksText(deps, conversationId, cwd, tasks, runs)
    if (statusText) blocks.push(TASKS_NOTE(statusText))
  } else {
    const plan = tellPlan({ first: false, want, was: prev.said, known: true, any: true, delegating: true, away })
    nextSaid = { ...plan.said }
    const sayList = [...plan.say]
    // Detect updates to non-empty notes.md (tellPlan only fires on empty -> non-empty)
    if (want.notes !== prev.said.notes && want.notes !== '' && !sayList.includes('notes')) {
      sayList.unshift('notes')
      nextSaid = { ...nextSaid, notes: want.notes }
    }
    for (const say of sayList) {
      if (solo && (say === 'coding' || say === 'workflows')) continue
      if (say === 'notes') {
        blocks.push(NOTES_NOTE(want.notes))
      } else if (say === 'wakeOff') {
        blocks.push(WAKE_OFF_NOTE)
      } else if (say === 'coding') {
        blocks.push(want.coding === 'decide' ? CODING_DECIDE : CODING_RULES[want.coding]!)
      } else if (say === 'workflows') {
        blocks.push(want.workflows === 'on' ? WORKFLOWS_RULE : WORKFLOWS_OFF)
      } else if (say === 'routes' || say === 'routesChanged') {
        if (solo) {
          blocks.push(soloNote(solo, SAY['solo.rule']))
        } else if (prev.said.routes.startsWith(SOLO_MARK)) {
          blocks.push(SAY['solo.back'] + (want.routes ? ` ${ROUTES_NOTE(want.routes)}` : ''))
        } else if (want.routes) {
          blocks.push(ROUTES_NOTE(want.routes))
        }
      }
    }
    if (away && !prev.away) blocks.push(AWAY_NOTE)
    if (tasksSig !== prev.tasksSig) {
      const statusText = await readTasksText(deps, conversationId, cwd, tasks, runs)
      if (statusText) blocks.push(TASKS_NOTE(statusText))
    }
  }

  blocks.push(...inbound.prompts, ...cmdOut.notes, ...deepCmdOut.notes, ...deepKwOut.notes)
  if (flowNote) blocks.push(flowNote)
  if (wasInMode && newTurn && !subagent && !synthetic && !cmdOut.handled && !deepCmdOut.handled) {
    const scoutNote = await scoutIfDue(owner, deps, home, conversationId, cwd, now)
    if (scoutNote) blocks.push(scoutNote)
  }
  if ((wasInMode || activatedNow) && newTurn && !subagent && !synthetic && !cmdOut.handled && !deepCmdOut.handled) {
    const pendingUpdate = consumePendingUpdate(deps, home, now)
    if (pendingUpdate) blocks.push(`[workbench] ${pendingUpdate}`)
  }

  if (activatedNow) {
    const driverNotes = await collectEntryDriverNotes({ conversationId, modelName, cwd }, driverDeps).catch(() => [])
    blocks.push(...driverNotes)
    // the panel beside the conversation, in a tmux split (#2002): outside tmux the README says
    // to run `wb pane` in a second terminal. `openTmuxPane` checks `list-panes` for `@wb_pane=1`,
    // so a second `/workbench` re-opens it if the user closed it with `q` and skips it while live.
    await openTmuxPane(deps, home, cwd, conversationId)
  }

  const injectSteps: InjectStep[] = blocks.map((text) => ({ systemMessage: { systemMessage: text } }))

  if (activatedNow) {
    const isFresh = await freshInstall({
      done: async () => deps.exists(join(home, 'setup.json')),
      tasks: async () => deps.list(join(home, 'tasks')).length,
      results: async () => deps.size(join(home, 'results.jsonl')),
    })
    if (isFresh) injectSteps.push({ systemMessage: { systemMessage: SAY['firstrun.note'] } })
  }

  const nextCheckpoint = Math.max(prev.lastCheckpointStep, checkpointStep)
  const nextStepIdx = stepIdx ?? prev.lastStepIdx
  // a turn's budget is kept on every invocation that carries it, so a payload without
  // `invocationNum` can tell a turn's next call (the same budget) from a new turn's (another)
  const nextInitialNumSteps = initialNumSteps ?? prev.lastInitialNumSteps
  const nextRoutesRaw = routesRead.raw
  // a conversation never in mode keeps its state from opening a turn on, never from a later step
  // (#2035); the routes' raw text changes only when `wb route` answered and it differs
  const routesChanged = nextRoutesRaw !== undefined && nextRoutesRaw !== prev.routesRaw
  const stateChanged =
    (newTurn && !wasInMode)
    || injectSteps.length > 0
    || nextCheckpoint !== prev.lastCheckpointStep
    || nextStepIdx !== prev.lastStepIdx
    || nextInitialNumSteps !== prev.lastInitialNumSteps
    || !!prev.resumed
    || away !== prev.away
    || tasksSig !== prev.tasksSig
    || routesChanged

  if (stateChanged) {
    const nextModes = modesPlan(file.modes, [conversationId], now, true).modes
    file.conversations[conversationId] = {
      lastCheckpointStep: nextCheckpoint,
      lastStepIdx: nextStepIdx,
      ...(nextInitialNumSteps !== undefined ? { lastInitialNumSteps: nextInitialNumSteps } : {}),
      said: nextSaid,
      tasksSig,
      away,
      ...(nextRoutesRaw !== undefined ? { routesRaw: nextRoutesRaw } : {}),
    }
    writeModesFile(deps, modesPath, nextModes, file.conversations)
  }

  return injectSteps.length > 0 ? { injectSteps } : {}
}
