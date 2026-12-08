// Flow slash commands for Antigravity CLI (`agy`, #1981):
// Imports `flowCommands`, `flowHint`, `flowDescription`, `shellWord`, `FLOW_NOTE`, `type FlowCommand`
// from `../mod/hooks/flows.ts`. Only runs `wb run flows --json` when `lastUserInput` starts with
// `/<name>` (a valid non-built-in command name) in an active root Workbench conversation.
import {
  FLOW_NOTE,
  flowCommands,
  flowDescription,
  flowHint,
  shellWord,
  type FlowCommand,
} from '../mod/hooks/flows.ts'
import { HOOK_CMD_MS, checkHookTimeout } from './commands.ts'
import type { SessionRun } from './wb.ts'

export { FLOW_NOTE, flowCommands, flowDescription, flowHint, shellWord, type FlowCommand }

const BUILTIN_COMMANDS = new Set([
  'workbench',
  'workbench-quit',
  'workbench-quit-and-hand-back',
  'workbench-models',
  'workbench-update',
  'deepmode',
  'workbench-deepmode',
])

const FLOW_CMD_RE = /^\/([a-z][a-z0-9-]{0,31})(?:\s+([\s\S]*))?$/

export function parseFlowInvocation(lastUserInput: string): { readonly name: string; readonly args: string } | null {
  const m = FLOW_CMD_RE.exec(lastUserInput.trim())
  if (!m) return null
  const name = m[1]!
  if (BUILTIN_COMMANDS.has(name)) return null
  return { name, args: (m[2] ?? '').trim() }
}

export async function handleFlowCommand(
  lastUserInput: string,
  opts: {
    readonly conversationId: string
    readonly cwd: string
    readonly inMode: boolean
    readonly isSubagent: boolean
    readonly isSyntheticWake: boolean
    readonly run: SessionRun
  },
): Promise<string | null> {
  if (!opts.inMode || opts.isSubagent || opts.isSyntheticWake) return null
  const parsed = parseFlowInvocation(lastUserInput)
  if (!parsed) return null
  const r = await opts.run(['run', 'flows', '--json'], {
    session: opts.conversationId,
    cwd: opts.cwd,
    timeout: checkHookTimeout(HOOK_CMD_MS),
  })
  if (!r.ok) return null
  const flow = flowCommands(r.out).find((c) => c.command === parsed.name)
  if (!flow) return null
  return FLOW_NOTE(flow, parsed.args)
}
