// Deep workflows' slash commands (`/deepmode`, `/workbench-deepmode`) and prompt keywords
// (`deepmode on|off`, `deepcode`) for Antigravity CLI (`agy`, #1981).
// Imports `keywords` and `onlyToggles` from `../mod/hooks/keywords.ts` (one shared copy held to
// `tests/fixtures/keywords.json`). Ignores subagents and synthetic `[agent …]`/`[workbench]` wakes (#1325).
import { keywords, onlyToggles } from '../mod/hooks/keywords.ts'
import { HOOK_CMD_MS, checkHookTimeout, isSyntheticWake } from './commands.ts'
import type { SessionRun } from './wb.ts'

export { keywords, onlyToggles }

export const DEEPMODE = 'deepmode'
export const WORKBENCH_DEEPMODE = 'workbench-deepmode'

export const FALLBACK =
  "The user wrote `deepcode` (Workbench's word, not Claude's `ultracode`): run this "
  + "request as a deep workflow, as your Workbench instructions' *Deep workflows* says."

export const TOGGLED = (on: boolean, out: string, ok: boolean, only: boolean): string =>
  ok
    ? `[workbench] The user's \`deepmode ${on ? 'on' : 'off'}\` line set it (wb ran \`wb deepmode ${on ? 'on' : 'off'}\`): ${out}`
      + (only ? ' Nothing else to do for it: say so in one line.' : '')
    : `[workbench] The user's \`deepmode ${on ? 'on' : 'off'}\` line didn't take: wb deepmode failed: ${out}`

const DEEP_CMD_RE = /^\/(?:workbench:)?(deepmode|workbench-deepmode)(?:\s+([\s\S]*))?$/

export function parseDeepCommand(
  lastUserInput: string,
): { readonly name: typeof DEEPMODE | typeof WORKBENCH_DEEPMODE; readonly arg: string } | null {
  const m = DEEP_CMD_RE.exec(lastUserInput.trim())
  if (!m) return null
  return { name: m[1] as typeof DEEPMODE | typeof WORKBENCH_DEEPMODE, arg: (m[2] ?? '').trim() }
}

export async function handleDeepCommand(
  lastUserInput: string,
  opts: {
    readonly conversationId: string
    readonly cwd: string
    readonly isSubagent: boolean
    readonly isSyntheticWake: boolean
    readonly run: SessionRun
  },
): Promise<{ readonly handled: boolean; readonly notes: readonly string[] }> {
  if (opts.isSubagent || opts.isSyntheticWake) {
    return { handled: false, notes: [] }
  }
  const parsed = parseDeepCommand(lastUserInput)
  if (!parsed) {
    return { handled: false, notes: [] }
  }
  const arg = parsed.arg.trim().toLowerCase()
  if (arg && arg !== 'on' && arg !== 'off') {
    return {
      handled: true,
      notes: [`[workbench] Usage: /${parsed.name} on, /${parsed.name} off, or /${parsed.name} alone to see it.`],
    }
  }
  const r = await opts.run(['deepmode', ...(arg ? [arg] : [])], {
    session: opts.conversationId,
    cwd: opts.cwd,
    timeout: checkHookTimeout(HOOK_CMD_MS),
  })
  const suffix = arg ? ` ${arg}` : ''
  if (!r.ok) {
    return {
      handled: true,
      notes: [`[workbench] The user ran /${parsed.name}${suffix}, but \`wb deepmode\` failed: ${r.out}`],
    }
  }
  return {
    handled: true,
    notes: [`[workbench] The user ran /${parsed.name}${suffix}: ${r.out}\nNothing else to do for it: say so in one line.`],
  }
}

export async function handleDeepKeywords(
  texts: readonly string[],
  opts: {
    readonly conversationId: string
    readonly cwd: string
    readonly inMode: boolean
    readonly isSubagent: boolean
    readonly run: SessionRun
  },
): Promise<{ readonly notes: readonly string[] }> {
  if (opts.isSubagent) return { notes: [] }
  const clean = texts.filter((t) => typeof t === 'string' && t.trim() !== '' && !isSyntheticWake(t))
  if (!clean.length) return { notes: [] }
  const words = clean.join('\n')
  const kw = keywords(words)
  if (kw.deepmode === null && (!kw.deepcode || !opts.inMode)) {
    return { notes: [] }
  }

  const notes: string[] = []
  if (kw.deepmode !== null) {
    const on = kw.deepmode
    const r = await opts.run(['deepmode', on ? 'on' : 'off'], {
      session: opts.conversationId,
      cwd: opts.cwd,
      timeout: checkHookTimeout(HOOK_CMD_MS),
    })
    notes.push(TOGGLED(on, r.out, r.ok, onlyToggles(words)))
  }
  if (kw.deepcode && opts.inMode) {
    const r = await opts.run(['deepmode', '--rule'], {
      session: opts.conversationId,
      timeout: checkHookTimeout(HOOK_CMD_MS),
    })
    notes.push(r.ok && r.out ? r.out : FALLBACK)
  }
  return { notes }
}
