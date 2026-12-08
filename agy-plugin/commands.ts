// Workbench slash commands for Antigravity CLI (`agy`, #1981):
// `/workbench-quit`, `/workbench-quit-and-hand-back`, `/workbench-models`, `/workbench-update`.
// Executed synchronously inside `PreInvocation` for root conversations only (ignoring subagents
// and synthetic wakes, #1325). Mode retention is fail-safe: when `wb stop --all` or
// `wb takeover --all` fails (non-zero exit and nothing taken over), Workbench mode and
// `chat/listener.json` stay active and the injected `[workbench]` diagnostic says so clearly.
import { join } from 'node:path'
import type { SessionRun } from './wb.ts'

export const QUIT = 'workbench-quit'
export const HAND_BACK = 'workbench-quit-and-hand-back'
export const MODELS = 'workbench-models'
export const UPDATE = 'workbench-update'
export const RUN_MS = 120_000
export const UPDATE_MS = 600_000

export type BuiltinCommandName = typeof QUIT | typeof HAND_BACK | typeof MODELS | typeof UPDATE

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

export const HAND_ONE =
  'To hand a parked task over, ask for it by name (`wb takeover <name>`; `wb status --all` lists them).'

export const HAND_BACK_NONE_NOTE = (out: string): string =>
  `[workbench] The user ran /${HAND_BACK}: ${out}\nWorkbench mode is off.\n${HAND_ONE}`

export const HAND_BACK_FAIL_NOTE = (out: string): string =>
  `[workbench] The user ran /${HAND_BACK}, but \`wb takeover --all\` failed (its agents may still be `
  + `running; \`wb status\`) and Workbench mode is still on:\n${out}`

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

export const UPDATE_NOTE = (out: string): string =>
  `[workbench] The user ran /${UPDATE}: ${out}\nStart or resume a new \`agy\` session if the plugin was updated. Nothing else to do now.`

export const UPDATE_FAIL_NOTE = (out: string): string =>
  `[workbench] The user ran /${UPDATE}, but \`wb update\` failed:\n${out}`

const BUILTIN_CMD_RE = /^\/(?:workbench:)?(workbench-quit|workbench-quit-and-hand-back|workbench-models|workbench-update)(?:\s+([\s\S]*))?$/

export function parseBuiltinCommand(lastUserInput: string): { readonly name: BuiltinCommandName; readonly args: string } | null {
  const m = BUILTIN_CMD_RE.exec(lastUserInput.trim())
  if (!m) return null
  return { name: m[1] as BuiltinCommandName, args: (m[2] ?? '').trim() }
}

export interface CommandDeps {
  readonly home: string
  readonly cwd: string
  readonly conversationId: string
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
    const { ok, out } = await deps.run(['stop', '--all', '--park-waiting'], {
      session: deps.conversationId,
      cwd: deps.cwd,
      timeout: RUN_MS,
    })
    if (!ok) {
      return { handled: true, command: name, leaveMode: false, notes: [QUIT_FAIL_NOTE(out)] }
    }
    return { handled: true, command: name, leaveMode: true, notes: [QUIT_NOTE(out)] }
  }

  if (name === HAND_BACK) {
    const { ok, out } = await deps.run(['takeover', '--all', '--user'], {
      session: deps.conversationId,
      cwd: deps.cwd,
      timeout: RUN_MS,
    })
    const tookOver = /^took over /m.test(out)
    if (!ok && !tookOver) {
      return { handled: true, command: name, leaveMode: false, notes: [HAND_BACK_FAIL_NOTE(out)] }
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

  const { ok, out } = await deps.run(['update'], {
    session: deps.conversationId,
    cwd: deps.cwd,
    timeout: UPDATE_MS,
  })
  return {
    handled: true,
    command: name,
    leaveMode: false,
    notes: [ok ? UPDATE_NOTE(out) : UPDATE_FAIL_NOTE(out)],
  }
}
