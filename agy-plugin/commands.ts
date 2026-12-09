// Workbench slash commands for Antigravity CLI (`agy`, #1981):
// `/workbench-quit`, `/workbench-quit-and-hand-back`, `/workbench-models`, `/workbench-update`,
// `/workbench-status` (#2002).
// Handled inside `PreInvocation` for root conversations only (ignoring subagents and synthetic
// wakes, #1325). Every synchronous `wb` call stays strictly below `HOOK_BUDGET_MS` (25 s < agy's
// 30 s hook timeout): `wb stop --all` and `wb takeover --all` cap at `STOP_TAKEOVER_MS` (20 s,
// keeping Workbench mode on and saying agents are still stopping if it runs out), while
// `/workbench-update` never waits in the hook — it instructs the model to run `wb update` via
// `run_command`.
import { join } from 'node:path'
import { HOOK_BUDGET_MS, findWb, type SessionRun } from './wb.ts'

export { HOOK_BUDGET_MS }
export const QUIT = 'workbench-quit'
export const HAND_BACK = 'workbench-quit-and-hand-back'
export const MODELS = 'workbench-models'
export const UPDATE = 'workbench-update'
export const STATUS = 'workbench-status'
export const STOP_TAKEOVER_MS = 20_000
export const HOOK_CMD_MS = 5_000

export function checkHookTimeout(ms: number | undefined): number {
  if (typeof ms !== 'number' || !Number.isFinite(ms) || ms <= 0 || ms >= HOOK_BUDGET_MS) {
    throw new RangeError(`in-hook wb timeout ${String(ms)}ms must be > 0 and < HOOK_BUDGET_MS (${HOOK_BUDGET_MS}ms)`)
  }
  return ms
}

export type BuiltinCommandName = typeof QUIT | typeof HAND_BACK | typeof MODELS | typeof UPDATE | typeof STATUS

export interface SubagentMetaPayload {
  readonly rootConversationId?: unknown
  readonly root_conversation_id?: unknown
  readonly parentConversationId?: unknown
  readonly parent_conversation_id?: unknown
}

export function isSubagent(
  conversationId: string,
  payload: SubagentMetaPayload,
  env: Record<string, string | undefined>,
): boolean {
  if (env.WB_TASK) return true
  const rootField = payload.rootConversationId ?? payload.root_conversation_id
  if (typeof rootField === 'string' && rootField.trim() && rootField.trim() !== conversationId) return true
  const parentField = payload.parentConversationId ?? payload.parent_conversation_id
  if (typeof parentField === 'string' && parentField.trim() && parentField.trim() !== conversationId) return true
  const rawMeta = env.ANTIGRAVITY_SOURCE_METADATA
  if (rawMeta) {
    try {
      const meta = JSON.parse(rawMeta) as { rootConversationId?: unknown }
      if (meta && typeof meta === 'object' && typeof meta.rootConversationId === 'string') {
        const root = meta.rootConversationId.trim()
        if (root && root !== conversationId) return true
      }
    } catch { /* ignore malformed metadata */ }
  }
  return false
}

export function isSyntheticWake(text: string): boolean {
  const s = text.trimStart()
  return s.startsWith('[agent ') || s.startsWith('[workbench]') || s.startsWith('[workbench-chat]')
}

export const QUIT_NOTE = (out: string): string =>
  `[workbench] The user ran /${QUIT}: this session's delegated agents were stopped (\`wb stop --all\`):\n`
  + `${out}\nWorkbench mode is off: work directly, without delegating. Don't finish, restart or `
  + `clean up any of the stopped work unless they ask; real tasks keep their worktrees `
  + `(\`wb status --all\`). Tasks left alone belong to another session. Nothing to do now.`

export const QUIT_FAIL_NOTE = (out: string): string =>
  `[workbench] The user ran /${QUIT}, but \`wb stop --all\` failed, so its agents may still be `
  + `running (\`wb status\`) and Workbench mode is still on:\n${out}`

export const QUIT_TIMEOUT_NOTE = (out: string): string =>
  `[workbench] The user ran /${QUIT}, and \`wb stop --all\` timed out after ${Math.round(STOP_TAKEOVER_MS / 1000)} s `
  + `(agents are still stopping; check \`wb status\`), so Workbench mode is still on.`
  + (out ? `\n${out}` : '')

export const HAND_ONE =
  'To hand a parked task over, ask for it by name (`wb takeover <name>`; `wb status --all` lists them).'

export const HAND_BACK_NONE_NOTE = (out: string): string =>
  `[workbench] The user ran /${HAND_BACK}: ${out}\nWorkbench mode is off.\n${HAND_ONE}`

export const HAND_BACK_FAIL_NOTE = (out: string): string =>
  `[workbench] The user ran /${HAND_BACK}, but \`wb takeover --all\` failed (its agents may still be `
  + `running; \`wb status\`) and Workbench mode is still on:\n${out}`

export const HAND_BACK_TIMEOUT_NOTE = (out: string): string =>
  `[workbench] The user ran /${HAND_BACK}, and \`wb takeover --all\` timed out after ${Math.round(STOP_TAKEOVER_MS / 1000)} s `
  + `(agents are still stopping; check \`wb status\`), so Workbench mode is still on.`
  + (out ? `\n${out}` : '')

export const DONE_NOTE = (out: string): string =>
  `[workbench] The user ran /${HAND_BACK}: this session's agents were stopped and their tasks `
  + `handed to you (\`wb takeover --all\`):\n${out}\n\nWorkbench mode is off: work directly, `
  + `without delegating, and finish the work yourself without pausing to ask. For each task taken over: `
  + `read what the agent left (\`mcp_workbench_wb_diff\` / \`wb diff <name>\`), complete it in its `
  + `worktree to your own standard, run its acceptance command, then \`mcp_workbench_wb_accept\` `
  + `(\`wb accept <name> -m "…"\`; add --merge only if the user asked for merging). `
  + `A run's attempts named as alternatives for one change get one accept, the best one's, and `
  + `\`mcp_workbench_wb_discard\` (\`wb discard\`) each for the rest; a report item has nothing to commit. `
  + `Tasks left alone belong to another session: don't touch them unless the user asks. Then carry on `
  + `with the rest of the user's request directly, without delegating, and report briefly at the end.`

export const SCOUT_NOTE =
  '[workbench] The weekly model check is due. As the driver, keep the agents on the best '
  + 'models for each role, GPU and API alike:\n'
  + '1. `wb scout`: this machine\'s hardware, what is installed, and how each model has done '
  + '(real tasks), and its watch list: models set aside and what each needs '
  + 'before it is tried again. Act on what it flags, its Studio section too when it has one.\n'
  + '2. Look up what is newest: open-weight coding models with tool calling, their sizes and '
  + 'quantizations, which fit this GPU\'s VRAM (with room for the context) and this RAM, and '
  + 'recent releases of the model server this machine runs (whichever it is: `wb scout` lists '
  + 'them). For roles on API, `wb scout`\'s API section: each role\'s model, its record and spend; '
  + 'look up newer or cheaper models from the same connected providers on their own pages, and '
  + 'whether thinking would pay for significant (its record). '
  + 'Prefer primary sources (model cards, the server\'s own model library, '
  + 'release notes) and recent reports; name nothing you could not verify.\n'
  + '3. Recommend in a few lines: keep, add (the model and quantization, why it should beat what '
  + 'is installed, its size and how it fits), retire (what it replaces, the disk it frees). '
  + 'Aim for the best results first, then efficiency. For each watch-list item, say whether '
  + 'its conditions are met yet; `wb scout --unwatch N` once one is settled. Ask before '
  + 'downloading or deleting (the `workbench-models` skill says how).\n'
  + '4. `wb scout --done --notes "<what you recommended or changed>"`.\n'
  + 'Keep it short; if nothing is worth changing, say so in one line.'

export const UPDATE_PROMPT_NOTE = (wbCmd: string): string =>
  `[workbench] The user ran /${UPDATE}: run \`${wbCmd} update\` now via \`run_command\` `
  + `(WaitMsBeforeAsync: 10000), report what changed in a couple of lines, and tell the user to `
  + `start or resume a new \`agy\` session if the plugin was updated.`

// A task's name exactly as store.NAME_RE takes one: never an option, a path or a second word.
const TASK_NAME_RE = /^[a-z0-9][a-z0-9-]{0,47}$/

const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)

const json = <T extends object = Record<string, unknown>>(text: string | undefined): Partial<T> => {
  try {
    const v = JSON.parse((text ?? '').trim())
    return isObj(v) ? v as Partial<T> : {}
  } catch {
    return {}
  }
}

// The web app's URL has its token in it (`#token=…`): never fetched or quoted here, as the note
// is a transcript row the web chat and `wb logs` read (#2002).
export const STATUS_LINK_NOTE =
  'Web app & Settings: see the link on the bottom status line (or run `wb server url` in your own terminal).'

export const STATUS_NOTE = (opts: {
  readonly mode: 'on' | 'off'
  readonly deep: 'on' | 'off'
  readonly task?: string
  readonly failed: boolean
  readonly why?: 'failed' | 'timeout'
  readonly out: string
}): string => {
  const shown = opts.task ? ` for \`${opts.task}\`` : ''
  const lines = [
    `[workbench] The user ran /${STATUS}: Workbench mode is ${opts.mode}, deepmode is ${opts.deep}.`,
  ]
  if (opts.failed) {
    lines.push(
      opts.why === 'timeout'
        ? `\`wb status\`${shown} timed out after ${Math.round(HOOK_CMD_MS / 1000)} s, so the open tasks may be out of date:`
        : `\`wb status\`${shown} failed, so the open tasks may be out of date:`,
      opts.out || '(no output)',
    )
  } else {
    lines.push(`\`wb status${opts.task ? ` ${opts.task}` : ''}\`:`, opts.out || 'no open tasks')
  }
  lines.push(
    'Display a concise status summary to the user: the open tasks, what each subagent is doing, '
    + 'and what needs them. Do not run `wb status` again; the output above is current.',
    STATUS_LINK_NOTE,
  )
  return lines.join('\n')
}

const BUILTIN_CMD_RE = /^\/(?:workbench:)?(workbench-quit|workbench-quit-and-hand-back|workbench-models|workbench-update|workbench-status)(?:\s+([\s\S]*))?$/

export function parseBuiltinCommand(lastUserInput: string): { readonly name: BuiltinCommandName; readonly args: string } | null {
  const m = BUILTIN_CMD_RE.exec(lastUserInput.trim())
  if (!m) return null
  return { name: m[1] as BuiltinCommandName, args: (m[2] ?? '').trim() }
}

export interface CommandDeps {
  readonly home: string
  readonly cwd: string
  readonly conversationId: string
  readonly env?: Record<string, string | undefined>
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly writeAtomic: (path: string, content: string) => void
  readonly run: SessionRun
}

export interface CommandOutcome {
  readonly handled: boolean
  readonly command?: BuiltinCommandName
  readonly leaveMode: boolean
  readonly notes: readonly string[]
}

export async function handleBuiltinCommand(
  lastUserInput: string,
  opts: { readonly isSubagent: boolean; readonly isSyntheticWake: boolean },
  deps: CommandDeps,
): Promise<CommandOutcome> {
  if (opts.isSubagent || opts.isSyntheticWake) {
    return { handled: false, leaveMode: false, notes: [] }
  }
  const parsed = parseBuiltinCommand(lastUserInput)
  if (!parsed) {
    return { handled: false, leaveMode: false, notes: [] }
  }

  const { name } = parsed
  if (name === QUIT) {
    const { ok, out, timedOut } = await deps.run(['stop', '--all', '--park-waiting'], {
      session: deps.conversationId,
      cwd: deps.cwd,
      timeout: checkHookTimeout(STOP_TAKEOVER_MS),
    })
    if (!ok) {
      return {
        handled: true,
        command: name,
        leaveMode: false,
        notes: [timedOut ? QUIT_TIMEOUT_NOTE(out) : QUIT_FAIL_NOTE(out)],
      }
    }
    return { handled: true, command: name, leaveMode: true, notes: [QUIT_NOTE(out)] }
  }

  if (name === HAND_BACK) {
    const { ok, out, timedOut } = await deps.run(['takeover', '--all', '--user'], {
      session: deps.conversationId,
      cwd: deps.cwd,
      timeout: checkHookTimeout(STOP_TAKEOVER_MS),
    })
    const tookOver = /^took over /m.test(out)
    if (!ok && !tookOver) {
      return {
        handled: true,
        command: name,
        leaveMode: false,
        notes: [timedOut ? HAND_BACK_TIMEOUT_NOTE(out) : HAND_BACK_FAIL_NOTE(out)],
      }
    }
    if (!tookOver) {
      return { handled: true, command: name, leaveMode: true, notes: [HAND_BACK_NONE_NOTE(out)] }
    }
    return { handled: true, command: name, leaveMode: true, notes: [DONE_NOTE(out)] }
  }

  if (name === MODELS) {
    const path = join(deps.home, 'scout.json')
    let st: Record<string, unknown> = {}
    try {
      const doc = JSON.parse(deps.read(path) ?? '{}')
      if (doc && typeof doc === 'object' && !Array.isArray(doc)) {
        st = doc as Record<string, unknown>
      }
    } catch { /* unreadable: written anew */ }
    try {
      deps.writeAtomic(path, JSON.stringify({ ...st, offered_at: deps.now() / 1000 }))
    } catch { /* scout still runs */ }
    return { handled: true, command: name, leaveMode: false, notes: [SCOUT_NOTE] }
  }

  if (name === STATUS) {
    // The mode read here is the note's alone: this command never activates or leaves mode.
    const modes = json<{ modes?: unknown }>(deps.read(join(deps.home, 'agy-modes.json')))
    const mode = isObj(modes.modes) && typeof modes.modes[deps.conversationId] === 'number' ? 'on' : 'off'
    const deep = json<{ deepmode?: string }>(deps.read(join(deps.home, 'workflows.json'))).deepmode === 'on' ? 'on' : 'off'
    // Anything but a task's own name (an option such as `--all`, a path, two words) runs bare.
    const task = TASK_NAME_RE.test(parsed.args) ? parsed.args : undefined
    const { ok, out, timedOut } = await deps.run(task ? ['status', task] : ['status'], {
      session: deps.conversationId,
      cwd: deps.cwd,
      timeout: checkHookTimeout(HOOK_CMD_MS),
    })
    const said = out.trim()
    return {
      handled: true,
      command: name,
      leaveMode: false,
      notes: [STATUS_NOTE({
        mode,
        deep,
        ...(task ? { task } : {}),
        failed: !ok,
        ...(!ok ? { why: timedOut ? 'timeout' as const : 'failed' as const } : {}),
        out: said,
      })],
    }
  }

  const found = findWb({}, deps.env ?? process.env)
  const wbCmd = found.from === 'PATH' ? 'wb' : found.wb
  return {
    handled: true,
    command: name,
    leaveMode: false,
    notes: [UPDATE_PROMPT_NOTE(wbCmd)],
  }
}
