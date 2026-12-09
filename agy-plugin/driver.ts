// Antigravity CLI (`agy`) driver heartbeat, entry notes, and advisory pin check (#1980).
// - Host-PID-only throttled `wb driver beat --tool agy` from `PreInvocation` / `Stop` hooks,
//   persisting per-(hostPid, conversationId) state in `$WB_HOME/agy-driver.json`.
// - Periodic `BEAT_MS` (30 s) MCP stdio refresh while the host `agy` process lives so `ts` stays
//   within `store.HEARTBEAT_FRESH` (120 s) even while reading or waiting on workers.
// - On `/workbench` entry: `wb driver --session ... --once --json` one-time notes and advisory
//   `wb route driver --json` pin notice (since `agy` cannot switch models mid-session).
import { spawn } from 'node:child_process'
import { mkdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { SESSION_RE } from '../opencode-plugin/consent.ts'
import { findWb, wbEnv, wbHome } from './wb.ts'

export const BEAT_MS = 30_000
export const AGY_DRIVER_FILE = 'agy-driver.json'
export const DRIVER_RUN_MS = 4_000

export interface AgyDriverEntry {
  readonly lastBeatMs: number
  readonly usedSec?: number
  readonly model: string
  readonly cwd: string
  readonly effort?: string
  readonly title?: string
}

export interface AgyDriverState {
  readonly entries: Record<string, AgyDriverEntry>
}

export interface DriverRunOpts {
  readonly session: string
  readonly cwd?: string
  readonly input?: string
  readonly timeout?: number
}

export interface DriverRan {
  readonly code: number
  readonly out: string
}

export type DriverRun = (args: readonly string[], opts: DriverRunOpts) => Promise<DriverRan>

export interface DriverDeps {
  readonly env: Record<string, string | undefined>
  readonly home: string
  readonly hostPid?: number
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly writeAtomic: (path: string, content: string) => void
  readonly run: DriverRun
}

export interface BeatInput {
  readonly conversationId: string
  readonly modelName?: string
  readonly cwd?: string
  readonly effort?: string
  readonly title?: string
}

export interface DriverBeatLifecycleOpts {
  readonly env: Record<string, string | undefined>
  readonly hostPid?: number
  readonly run: DriverRun
  readonly read?: (path: string) => string | undefined
  readonly now?: () => number
  readonly beatMs?: number
}

const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)

const json = <T extends object = Record<string, unknown>>(text: string | undefined): Partial<T> => {
  try {
    const v = JSON.parse((text ?? '').trim())
    return isObj(v) ? v as Partial<T> : {}
  } catch {
    return {}
  }
}

function defaultRead(path: string): string | undefined {
  try { return readFileSync(path, 'utf8') } catch { return undefined }
}

function defaultWriteAtomic(path: string, content: string): void {
  mkdirSync(dirname(path), { recursive: true })
  const tmp = `${path}.tmp.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}`
  writeFileSync(tmp, content, 'utf8')
  renameSync(tmp, path)
}

export function driverWbRunner(base: Record<string, string | undefined> = process.env): DriverRun {
  return (args, opts) => new Promise((done) => {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(wbEnv({}, base))) {
      if (typeof v === 'string') env[k] = v
    }
    for (const k of [
      'CLAUDECODE',
      'CLAUDE_PID',
      'CLAUDE_CODE_SESSION_ID',
      'OPENCODE_SESSION_ID',
      'WB_TASK',
      'ANTIGRAVITY_CONVERSATION_ID',
      'ANTIGRAVITY_SOURCE_METADATA',
    ]) {
      delete env[k]
    }
    env.ANTIGRAVITY_AGENT = '1'
    if (opts.session) env.ANTIGRAVITY_CONVERSATION_ID = opts.session
    const wb = findWb({}, env).wb
    const child = spawn(wb, [...args], { env, cwd: opts.cwd || undefined, stdio: ['pipe', 'pipe', 'pipe'] })
    let out = ''
    let settled = false
    const finish = (code: number) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      done({ code, out })
    }
    const timer = setTimeout(() => {
      try { child.kill('SIGTERM') } catch { /* ignore */ }
      finish(124)
    }, opts.timeout ?? DRIVER_RUN_MS)
    child.stdout.on('data', (b) => { out += String(b) })
    child.on('error', () => finish(127))
    child.on('close', (code) => finish(code ?? 1))
    child.stdin.on?.('error', () => {})
    child.stdin.end(opts.input ?? '')
  })
}

export function defaultDriverDeps(
  env: Record<string, string | undefined> = process.env,
  opts?: { readonly home?: string; readonly hostPid?: number; readonly run?: DriverRun },
): DriverDeps {
  return {
    env,
    home: opts?.home ?? wbHome(env),
    hostPid: opts?.hostPid,
    now: () => Date.now(),
    read: defaultRead,
    writeAtomic: defaultWriteAtomic,
    run: opts?.run ?? driverWbRunner(env),
  }
}

export function driverStatePath(home: string): string {
  return join(home, AGY_DRIVER_FILE)
}

export function readDriverState(home: string, read: (p: string) => string | undefined = defaultRead): AgyDriverState {
  const raw = json<{ entries?: unknown }>(read(driverStatePath(home)))
  const entries: Record<string, AgyDriverEntry> = {}
  if (isObj(raw.entries)) {
    for (const [k, v] of Object.entries(raw.entries)) {
      if (!isObj(v)) continue
      if (typeof v.lastBeatMs !== 'number' || !Number.isFinite(v.lastBeatMs)) continue
      entries[k] = {
        lastBeatMs: v.lastBeatMs,
        ...(typeof v.usedSec === 'number' && Number.isFinite(v.usedSec) ? { usedSec: v.usedSec } : {}),
        model: typeof v.model === 'string' ? v.model : '',
        cwd: typeof v.cwd === 'string' ? v.cwd : '',
        ...(typeof v.effort === 'string' && v.effort ? { effort: v.effort } : {}),
        ...(typeof v.title === 'string' && v.title ? { title: v.title } : {}),
      }
    }
  }
  return { entries }
}

export function writeDriverState(
  home: string,
  state: AgyDriverState,
  writeAtomic: (p: string, content: string) => void = defaultWriteAtomic,
): void {
  writeAtomic(driverStatePath(home), JSON.stringify(state, null, 2) + '\n')
}

export function entryKey(hostPid: number, conversationId: string): string {
  return `${hostPid}:${conversationId}`
}

export async function recordDriverBeat(input: BeatInput, deps: DriverDeps): Promise<boolean> {
  if (deps.env.WB_TASK || deps.env.WB_HEADLESS || deps.env.WB_SCHEDULE) return false
  if (!SESSION_RE.test(input.conversationId)) return false
  if (!deps.hostPid || !Number.isInteger(deps.hostPid) || deps.hostPid <= 1) return false

  const modelName = String(input.modelName ?? '').trim()
  const cwd = String(input.cwd ?? '').trim()
  const nowMs = deps.now()
  const key = entryKey(deps.hostPid, input.conversationId)
  const state = readDriverState(deps.home, deps.read)
  const prev = state.entries[key]
  const effort = input.effort !== undefined
    ? String(input.effort ?? '').trim()
    : (prev?.effort ?? '')
  const title = input.title !== undefined
    ? String(input.title ?? '').replace(/\s+/g, ' ').trim().slice(0, 200)
    : (prev?.title ?? '')

  if (
    prev
    && nowMs - prev.lastBeatMs < BEAT_MS
    && prev.model === modelName
    && prev.cwd === cwd
    && (prev.effort ?? '') === effort
    && (prev.title ?? '') === title
  ) {
    return false
  }

  const usedSec = modelName ? Math.floor(nowMs / 1000) : undefined
  const row: Record<string, unknown> = { shown: true }
  if (modelName) {
    row.model = modelName
    row.used = usedSec
  }
  if (effort) row.effort = effort
  if (title) row.title = title
  if (cwd) row.dir = cwd

  const beat = {
    pid: deps.hostPid,
    ts: nowMs / 1000,
    sessions: { [input.conversationId]: row },
  }

  const res = await deps.run(['driver', 'beat', '--tool', 'agy'], {
    session: input.conversationId,
    cwd: cwd || undefined,
    input: JSON.stringify(beat),
    timeout: DRIVER_RUN_MS,
  })
  if (res.code !== 0) return false

  const nextEntries: Record<string, AgyDriverEntry> = {
    ...state.entries,
    [key]: {
      lastBeatMs: nowMs,
      ...(usedSec !== undefined ? { usedSec } : {}),
      model: modelName,
      cwd,
      ...(effort ? { effort } : {}),
      ...(title ? { title } : {}),
    },
  }
  writeDriverState(deps.home, { entries: nextEntries }, deps.writeAtomic)
  return true
}

export async function collectEntryDriverNotes(
  input: { readonly conversationId: string; readonly modelName?: string; readonly cwd?: string },
  deps: Pick<DriverDeps, 'env' | 'run'>,
): Promise<string[]> {
  if (deps.env.WB_TASK || deps.env.WB_HEADLESS || deps.env.WB_SCHEDULE || !SESSION_RE.test(input.conversationId)) return []
  const modelName = String(input.modelName ?? '').trim()
  const cwd = String(input.cwd ?? '').trim() || undefined
  const out: string[] = []

  const drvArgs = [
    'driver',
    '--session', input.conversationId,
    ...(modelName ? ['--model', modelName] : []),
    '--once',
    '--json',
  ]
  const drvRes = await deps.run(drvArgs, { session: input.conversationId, cwd, timeout: DRIVER_RUN_MS }).catch(() => null)
  if (drvRes && drvRes.code === 0 && drvRes.out.trim()) {
    const doc = json<{ notes?: unknown }>(drvRes.out)
    if (Array.isArray(doc.notes)) {
      for (const n of doc.notes) {
        if (isObj(n)) {
          const text = typeof n.text === 'string' ? n.text.trim() : ''
          if (text) out.push(`note: ${text}`)
        }
      }
    }
  }

  const pinRes = await deps.run(['route', 'driver', '--json'], {
    session: input.conversationId,
    cwd,
    timeout: DRIVER_RUN_MS,
  }).catch(() => null)
  if (pinRes && pinRes.code === 0 && pinRes.out.trim()) {
    const doc = json<{ driver?: unknown }>(pinRes.out)
    const pin = typeof doc.driver === 'string' ? doc.driver.trim() : ''
    if (pin && pin !== 'session' && pin !== modelName) {
      out.push(
        `driver pin: Workbench's standing driver pin is \`${pin}\``
        + (modelName ? ` (this session runs \`${modelName}\`)` : '')
        + `; Antigravity cannot switch models mid-session — use \`/model\` or restart with \`agy --model ${pin}\`.`,
      )
    }
  }

  return out
}

export function startDriverBeatLifecycle(opts: DriverBeatLifecycleOpts): {
  readonly refreshOnce: () => Promise<boolean>
  readonly stop: () => void
} {
  const hostPid = opts.hostPid
  if (opts.env.WB_TASK || opts.env.WB_HEADLESS || opts.env.WB_SCHEDULE || !hostPid || !Number.isInteger(hostPid) || hostPid <= 1) {
    return { refreshOnce: async () => false, stop: () => {} }
  }
  const read = opts.read ?? defaultRead
  const now = opts.now ?? (() => Date.now())
  const home = wbHome(opts.env)
  const prefix = `${hostPid}:`
  let stopped = false

  const refreshOnce = async (): Promise<boolean> => {
    if (stopped) return false
    const modesDoc = json<{ modes?: unknown }>(read(join(home, 'agy-modes.json')))
    const modes = isObj(modesDoc.modes) ? modesDoc.modes : {}
    const state = readDriverState(home, read)
    const nowMs = now()
    const sessions: Record<string, Record<string, unknown>> = {}
    let firstCid: string | undefined
    let firstCwd: string | undefined

    for (const [k, entry] of Object.entries(state.entries)) {
      if (!k.startsWith(prefix)) continue
      const cid = k.slice(prefix.length)
      if (!SESSION_RE.test(cid)) continue
      const activeAt = modes[cid]
      if (typeof activeAt !== 'number' || !Number.isFinite(activeAt)) continue
      const row: Record<string, unknown> = { shown: true }
      if (entry.model) {
        row.model = entry.model
        row.used = entry.usedSec ?? Math.floor(entry.lastBeatMs / 1000)
      }
      if (entry.effort) row.effort = entry.effort
      if (entry.title) row.title = entry.title
      if (entry.cwd) row.dir = entry.cwd
      sessions[cid] = row
      if (!firstCid) {
        firstCid = cid
        firstCwd = entry.cwd || undefined
      }
    }

    if (!firstCid) return false
    const res = await opts.run(['driver', 'beat', '--tool', 'agy'], {
      session: firstCid,
      cwd: firstCwd,
      input: JSON.stringify({ pid: hostPid, ts: nowMs / 1000, sessions }),
      timeout: DRIVER_RUN_MS,
    }).catch(() => ({ code: 1, out: '' }))
    return res.code === 0
  }

  const timer = setInterval(() => { void refreshOnce() }, opts.beatMs ?? BEAT_MS)
  ;(timer as { unref?: () => void } | null | undefined)?.unref?.()

  const stop = () => {
    if (stopped) return
    stopped = true
    clearInterval(timer)
  }

  return { refreshOnce, stop }
}
