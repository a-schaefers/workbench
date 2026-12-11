// Shared in-process away state evaluation across hosts (#1992): parses chat/away.json and
// chat/switch.json (matching workbench/chat.py's is_on and away) and delegates the 6-hour window
// and open-task check to Kernel.Away's awayNow through ./core.
// Pure TypeScript: ZERO `node:*` imports (Claude Code's mod tsconfig has no @types/node).
import { ACTIVE, NEEDS, awayNow } from './core'
import type { StatusFile, TaskFile } from '../types/wire.js'

const parseObj = <T extends object = Record<string, unknown>>(text: string | undefined): Partial<T> | null => {
  if (text === undefined) return null
  try {
    const doc = JSON.parse(text)
    return doc && typeof doc === 'object' && !Array.isArray(doc) ? doc as Partial<T> : null
  } catch {
    return null
  }
}

/** Epoch ms of chat/away.json's `at` (seconds), or 0 when absent, invalid, or <= 0. */
export function parseAwayAtMs(awayJsonText: string | undefined): number {
  const doc = parseObj<{ at?: unknown }>(awayJsonText)
  if (!doc) return 0
  const at = Number(doc.at)
  return Number.isFinite(at) && at > 0 ? at * 1000 : 0
}

/** Whether the web chat switch is on, matching workbench/chat.py:is_on() (#1281, #1405). */
export function chatSwitchOn(switchJsonText: string | undefined, hasPortJson: () => boolean): boolean {
  const doc = parseObj<{ on?: unknown; v?: unknown }>(switchJsonText)
  if (!doc) return true
  if ('on' in doc ? Boolean(doc.on) : true) return true
  if (doc.v == null && !hasPortJson()) return true
  return false
}

export interface SessionAwayOpts {
  readonly home: string
  readonly now: number
  readonly read: (path: string) => string | undefined
  readonly list: (dir: string) => readonly string[]
  readonly hasPort?: () => boolean
  readonly isMine: (spec: Partial<TaskFile>, name: string) => boolean
}

/** Whether the user is away from the terminal for the caller's session (#1992). */
export function readSessionAway(opts: SessionAwayOpts): boolean {
  const home = opts.home.replace(/\/+$/, '')
  const webAt = parseAwayAtMs(opts.read(`${home}/chat/away.json`))
  if (!(webAt > 0)) return false
  const hasPort = opts.hasPort ?? (() => opts.read(`${home}/chat/port.json`) !== undefined)
  if (!chatSwitchOn(opts.read(`${home}/chat/switch.json`), hasPort)) return false
  if (awayNow(webAt, opts.now, [])) return true
  const tasks: { phase: string; parked: boolean; mine: boolean }[] = []
  for (const name of opts.list(`${home}/tasks`)) {
    const st = parseObj<StatusFile>(opts.read(`${home}/tasks/${name}/status.json`))
    if (!st) continue
    const phase = String(st.phase ?? '')
    if (!ACTIVE.has(phase) && !NEEDS.has(phase)) continue
    const sp = parseObj<TaskFile>(opts.read(`${home}/tasks/${name}/task.json`))
    if (!sp || !sp.name || sp.bench) continue
    tasks.push({ phase, parked: Boolean(st.parked), mine: opts.isMine(sp, name) })
  }
  return awayNow(webAt, opts.now, tasks)
}
