// Unified Antigravity (`agy`) task and run ownership, host-PID liveness (`gone`),
// headless thread fencing, and `quietForJobs` evaluation (#1992 Behaviours 7 & 11).
// Used by notices.ts, mode.ts, statusline.ts, and wb.ts so all four callers share
// one implementation of `owns`, `quietForJobs`, and `store.driver_state` / `cli._owner_gone`.
import { execFileSync } from 'node:child_process'
import { existsSync, readdirSync, readFileSync, readlinkSync } from 'node:fs'
import { hostname } from 'node:os'
import { join } from 'node:path'
import { ACTIVE, owns, quietForJobs } from '../mod/hooks/core.ts'
import type { StatusFile, TaskFile } from '../mod/types/wire.d.ts'
import {
  createPathResolver, defaultPaths, type PathResolver, type PathStat, type ScopePaths,
} from '../opencode-plugin/paths.ts'

export const HEARTBEAT_FRESH_S = 120
export const STANDBY_GRACE_S = 120

const TASK_NAME_RE = /^[a-z0-9][a-z0-9-]{0,47}$/
const BEAT_FILE_RE = /^agy-([0-9a-f]{8})-([1-9][0-9]{0,9})\.json$/
const THREAD_RE = /^(?:claude|opencode|agy):[\w-]{1,128}$/
const THREAD_KINDS = new Set(['open', 'alias', 'attach', 'standby', 'close', 'dispatch'])
const THREAD_FIELDS = [
  'session', 'pid', 'start', 'pidns', 'events', 'events_start', 'machine', 'cwd', 'repo',
  'follows', 'title', 'headless', 'by', 'dispatch', 'created', 'profile', 'opened_via', 'opened_key',
] as const
const PROCESS_FIELDS = ['events', 'events_start', 'headless', 'by'] as const
const HOST_FIELDS = ['pid', 'start', 'pidns', 'events', 'events_start'] as const

type Row = Record<string, unknown>

const isObj = (v: unknown): v is Row => !!v && typeof v === 'object' && !Array.isArray(v)

const json = <T extends object = Row>(text: string | undefined): Partial<T> => {
  try {
    const v = JSON.parse(text ?? '')
    return isObj(v) ? v as Partial<T> : {}
  } catch {
    return {}
  }
}

function defaultRead(path: string): string | undefined {
  try { return readFileSync(path, 'utf8') } catch { return undefined }
}

function defaultList(dir: string): string[] {
  try { return readdirSync(dir) } catch { return [] }
}

let cachedMachine: string | undefined
export function localMachine(): string {
  if (cachedMachine !== undefined) return cachedMachine
  for (const path of ['/etc/machine-id', '/var/lib/dbus/machine-id']) {
    try {
      const id = readFileSync(path, 'utf8').trim()
      if (id) {
        cachedMachine = id
        return cachedMachine
      }
    } catch { /* absent */ }
  }
  if (process.platform === 'darwin') {
    try {
      const out = execFileSync('/usr/sbin/ioreg', ['-rd1', '-c', 'IOPlatformExpertDevice'], {
        encoding: 'utf8',
        timeout: 5000,
      })
      const m = /"IOPlatformUUID" = "([^"]+)"/.exec(out)
      if (m?.[1]) {
        cachedMachine = m[1]
        return cachedMachine
      }
    } catch { /* fallback to hostname */ }
  }
  cachedMachine = hostname()
  return cachedMachine
}

export function machineTag(machine: string = localMachine()): string {
  const bytes = Buffer.from(machine, 'utf8')
  let crc = 0xffffffff
  for (let i = 0; i < bytes.length; i++) {
    crc ^= bytes[i]!
    for (let bit = 0; bit < 8; bit++) {
      crc = (crc & 1) ? ((crc >>> 1) ^ 0xedb88320) : (crc >>> 1)
    }
  }
  return ((crc ^ 0xffffffff) >>> 0).toString(16).padStart(8, '0')
}

let cachedPidns: string | undefined
export function localPidns(): string {
  if (cachedPidns !== undefined) return cachedPidns
  try {
    cachedPidns = readlinkSync('/proc/self/ns/pid') || ''
  } catch {
    cachedPidns = ''
  }
  return cachedPidns
}

function psStart(pid: number, utc = true): string | undefined {
  try {
    const env: Record<string, string | undefined> = { ...process.env, LC_ALL: 'C' }
    if (utc) env.TZ = 'UTC0'
    const out = execFileSync('ps', ['-o', 'lstart=', '-p', String(pid)], {
      encoding: 'utf8',
      timeout: 5000,
      env,
    })
    const norm = out.trim().split(/\s+/).filter(Boolean).join(' ')
    return norm || undefined
  } catch {
    return undefined
  }
}

export function readStartToken(pid: number): string | undefined {
  try {
    const stat = readFileSync(`/proc/${pid}/stat`, 'utf8')
    const rp = stat.lastIndexOf(')')
    if (rp >= 0) {
      const fields = stat.slice(rp + 1).trim().split(/\s+/)
      if (fields[19]) return fields[19]
    }
  } catch { /* not readable or non-procfs */ }
  if (!existsSync('/proc/self')) return psStart(pid, true)
  return undefined
}

function sameStartToken(pid: number, cur: string, recorded: string): boolean {
  if (cur === recorded) return true
  return !/^\d+$/.test(cur) && !/^\d+$/.test(recorded) && psStart(pid, false) === recorded
}

export function defaultIsPidAlive(pid: number, start?: string): boolean {
  try {
    process.kill(pid, 0)
  } catch {
    return false
  }
  if (start) {
    const cur = readStartToken(pid)
    if (cur !== undefined && !sameStartToken(pid, cur, start)) return false
  }
  return true
}

export function taskDriverOf(spec: Partial<TaskFile>): string {
  const drv = isObj(spec.driver) ? spec.driver : null
  if (drv && (drv.tool === 'opencode' || drv.tool === 'agy')) return drv.tool
  return spec.session ? 'claude' : ''
}

export function runDriverOf(spec: Row): string {
  const drv = isObj(spec.driver) ? spec.driver : null
  if (drv && (drv.tool === 'opencode' || drv.tool === 'agy')) return drv.tool
  const skind = typeof spec.session_kind === 'string' ? spec.session_kind : ''
  if (skind === 'opencode' || skind === 'agy' || skind === 'claude') return skind
  return spec.session ? 'claude' : ''
}

function isExplicitOtherDriver(spec: Row): boolean {
  const drv = isObj(spec.driver) ? spec.driver : null
  const skind = typeof spec.session_kind === 'string' ? spec.session_kind : ''
  return (!!drv && typeof drv.tool === 'string' && drv.tool !== 'agy')
    || (skind !== '' && skind !== 'agy')
    || (spec.claude_pid !== undefined && spec.claude_pid !== null)
}

export interface OwnerDeps {
  readonly env?: Record<string, string | undefined>
  readonly home: string
  readonly now: number
  readonly read?: (path: string) => string | undefined
  readonly list?: (dir: string) => readonly string[]
  readonly userHome?: string
  readonly fold?: boolean
  readonly paths?: PathResolver
  readonly real?: (path: string) => string
  readonly stat?: (path: string) => PathStat | undefined
  readonly isPidAlive?: (pid: number, start?: string) => boolean
  readonly machine?: string
  readonly pidns?: string
}

export interface OwnerChecker {
  isTaskMine(spec: Partial<TaskFile>, conversationId: string, here: string, opts?: { readonly sessionThread?: string }): boolean
  isRunMine(spec: Row, conversationId: string, here: string, opts?: { readonly sessionThread?: string }): boolean
  isQuietForJobs(conversationId: string, here: string, opts?: { readonly sessionThread?: string }): boolean
}

interface FoldedThread {
  readonly sessions: string[]
  state: string
  ts: unknown
  attaching?: Row
  [key: string]: unknown
}

export function createOwnerChecker(deps: OwnerDeps): OwnerChecker {
  const read = deps.read ?? defaultRead
  const list = deps.list ?? defaultList
  const machine = deps.machine ?? localMachine()
  const tag = machineTag(machine)
  const pidns = deps.pidns !== undefined ? deps.pidns : localPidns()
  const pidAlive = deps.isPidAlive ?? defaultIsPidAlive
  const userHome = deps.userHome ?? deps.env?.HOME ?? ''
  const resolver: PathResolver = deps.paths ?? (
    deps.real || deps.stat
      ? createPathResolver({ real: deps.real ?? ((p) => p), stat: deps.stat ?? (() => undefined) })
      : defaultPaths
  )

  let cachedHeadless: Record<string, unknown> | undefined
  const getHeadlessIndex = (): Record<string, unknown> => {
    if (cachedHeadless !== undefined) return cachedHeadless
    cachedHeadless = json(read(join(deps.home, 'chat', 'headless', 'index.json')))
    return cachedHeadless
  }

  const pidGoneCache = new Map<string, boolean>()
  const isPidGone = (pid: unknown, start: unknown): boolean => {
    if (typeof pid !== 'number' || !Number.isInteger(pid) || pid <= 0) return false
    const startStr = typeof start === 'string' && start ? start : undefined
    const key = `${pid}@${startStr ?? ''}`
    const hit = pidGoneCache.get(key)
    if (hit !== undefined) return hit
    const gone = !pidAlive(pid, startStr)
    pidGoneCache.set(key, gone)
    return gone
  }

  let cachedThreads: Map<string, FoldedThread> | undefined
  const getThreads = (): Map<string, FoldedThread> => {
    if (cachedThreads !== undefined) return cachedThreads
    const recs = new Map<string, FoldedThread>()
    const raw = read(join(deps.home, 'chat', 'threads.jsonl'))
    if (raw) {
      for (const line of raw.split('\n')) {
        if (!line.trim()) continue
        let row: unknown
        try { row = JSON.parse(line) } catch { continue }
        if (!isObj(row)) continue
        const kind = row.kind
        const thread = row.thread
        const session = row.session
        if (typeof kind !== 'string' || !THREAD_KINDS.has(kind)) continue
        if (typeof thread !== 'string' || !THREAD_RE.test(thread)) continue
        if (typeof session !== 'string') continue
        let t = recs.get(thread)
        if (!t) {
          const initial = thread.slice(thread.indexOf(':') + 1)
          t = { sessions: [initial], state: 'on', ts: undefined }
          recs.set(thread, t)
        }
        if (!t.sessions.includes(session)) t.sessions.push(session)
        if (kind === 'open' || kind === 'attach' || kind === 'dispatch') {
          for (const k of PROCESS_FIELDS) delete t[k]
          if (kind === 'dispatch') {
            for (const k of HOST_FIELDS) delete t[k]
          }
        }
        for (const k of THREAD_FIELDS) {
          if (k in row) t[k] = row[k]
        }
        if (kind === 'standby' && isObj(row.attaching)) {
          t.attaching = row.attaching
        } else {
          delete t.attaching
        }
        t.state = kind === 'standby' ? 'standby' : kind === 'close' ? 'closed' : 'on'
        t.ts = row.ts
      }
    }
    cachedThreads = recs
    return recs
  }

  let cachedThreadsJson: Row | undefined
  const getThreadsJson = (): Row => {
    if (cachedThreadsJson !== undefined) return cachedThreadsJson
    cachedThreadsJson = json(read(join(deps.home, 'chat', 'threads.json')))
    return cachedThreadsJson
  }

  const isLiveThreadHost = (t: FoldedThread): boolean => {
    if (t.pid) {
      if (typeof t.machine === 'string' && t.machine && t.machine !== machine) return true
      if (typeof t.pidns === 'string' && t.pidns && pidns && t.pidns !== pidns) return true
      return !isPidGone(t.pid, t.start)
    }
    if (t.state === 'standby') {
      const age = deps.now / 1000 - (Number(t.ts) || 0)
      if (age < STANDBY_GRACE_S) return true
      const att = t.attaching
      return isObj(att) && !isPidGone(att.pid, att.start)
    }
    return false
  }

  const isThreadFenced = (taskThread: string, conversationId: string): boolean => {
    if (!taskThread) return false
    const t = getThreads().get(taskThread)
    if (t) {
      if (conversationId && t.sessions.includes(conversationId)) return false
      const isDispatched = t.state !== 'closed' && (Boolean(t.dispatch) || (Boolean(t.headless) && !t.pid))
      return isDispatched && !isLiveThreadHost(t)
    }
    // Synthetic fallback when threads.jsonl is absent in a unit test
    const tj = getThreadsJson()
    const tjEntry = isObj(tj[taskThread]) ? tj[taskThread] : (isObj(tj.threads) && isObj(tj.threads[taskThread]) ? tj.threads[taskThread] : null)
    if (tjEntry && Boolean(tjEntry.dispatched)) return true
    const idx = getHeadlessIndex()
    for (const [sid, entry] of Object.entries(idx)) {
      if (sid !== conversationId && isObj(entry) && entry.thread === taskThread) return true
    }
    return false
  }

  let cachedLiveBeatSessions: Set<string> | undefined
  const hasLiveBeat = (sid: string): boolean => {
    if (cachedLiveBeatSessions === undefined) {
      const live = new Set<string>()
      const nowSec = deps.now / 1000
      const driversDir = join(deps.home, 'drivers')
      for (const file of list(driversDir)) {
        const m = BEAT_FILE_RE.exec(file)
        if (!m || m[1] !== tag) continue
        const hbPid = Number(m[2])
        const hb = json(read(join(driversDir, file)))
        if (hb.tool !== 'agy' || hb.pid !== hbPid) continue
        if (typeof hb.ts !== 'number' || !Number.isFinite(hb.ts)) continue
        if (nowSec - hb.ts > HEARTBEAT_FRESH_S) continue
        if (typeof hb.machine === 'string' && hb.machine && hb.machine !== machine) continue
        const hbOtherPidns = typeof hb.pidns === 'string' && !!hb.pidns && !!pidns && hb.pidns !== pidns
        if (!hbOtherPidns && isPidGone(hbPid, undefined)) continue
        if (isObj(hb.sessions)) {
          for (const key of Object.keys(hb.sessions)) live.add(key)
        } else if (Array.isArray(hb.sessions)) {
          for (const key of hb.sessions) {
            if (typeof key === 'string') live.add(key)
          }
        }
      }
      cachedLiveBeatSessions = live
    }
    return cachedLiveBeatSessions.has(sid)
  }

  const isOwnerGone = (spec: Row, driver: string, conversationId: string): boolean => {
    const sid = typeof spec.session === 'string' ? spec.session : ''
    if (!sid || (conversationId && sid === conversationId)) return false
    if (driver !== 'agy') return false
    const taskThread = typeof spec.headless_thread === 'string' ? spec.headless_thread : ''
    if (taskThread && isThreadFenced(taskThread, conversationId)) return false
    const drv = isObj(spec.driver) ? spec.driver : null
    if (!drv) return false
    if (typeof drv.machine === 'string' && drv.machine && drv.machine !== machine) return false
    if (typeof drv.pidns === 'string' && drv.pidns && pidns && drv.pidns !== pidns) return false
    if (isObj(drv.headless) && isPidGone(drv.headless.pid, drv.headless.start)) return true
    if (hasLiveBeat(sid)) return false
    return isPidGone(drv.pid, drv.start)
  }

  const scopeCache = new Map<string, ScopePaths>()
  const scopeFor = (here: string): ScopePaths | null => {
    if (!here) return null
    let sc = scopeCache.get(here)
    if (!sc) {
      sc = resolver.scope(here, userHome)
      scopeCache.set(here, sc)
    }
    return sc
  }

  const judge = (
    spec: Row,
    isRun: boolean,
    conversationId: string,
    here: string,
    sessionThread = '',
  ): boolean => {
    const sid = typeof spec.session === 'string' ? spec.session : ''
    if (sid && isExplicitOtherDriver(spec)) return false
    const cwd = String(spec.cwd ?? '')
    const repo = String(spec.repo ?? '')
    const subdir = String(spec.subdir ?? '')
    if (!sid && !cwd && !repo) return false
    const driver = isRun ? runDriverOf(spec) : taskDriverOf(spec as Partial<TaskFile>)
    const taskThread = typeof spec.headless_thread === 'string' ? spec.headless_thread : ''
    const headlessAgents = getHeadlessIndex()
    const headless = Boolean(
      conversationId && (headlessAgents[conversationId] || (taskThread && taskThread === `agy:${conversationId}`)),
    )
    const sc = scopeFor(here)
    const gone = isOwnerGone(spec, driver, conversationId)
    return owns({
      session: sid,
      ids: conversationId ? [conversationId] : [],
      driver,
      host: 'agy',
      gone,
      cwd,
      repo,
      subdir,
      here: sc ? sc.dir : '',
      home: sc ? sc.home : '',
      fold: deps.fold ?? (sc ? sc.fold : false),
      taskThread,
      sessionThread,
      headless,
    }).mine
  }

  return {
    isTaskMine(spec, conversationId, here, opts) {
      return judge(spec as Row, false, conversationId, here, opts?.sessionThread ?? '')
    },
    isRunMine(spec, conversationId, here, opts) {
      return judge(spec, true, conversationId, here, opts?.sessionThread ?? '')
    },
    isQuietForJobs(conversationId, here, opts) {
      const tasksDir = join(deps.home, 'tasks')
      const items: { phase: string; parked: boolean; mine: boolean; updatedAt: number }[] = []
      for (const name of list(tasksDir)) {
        if (!TASK_NAME_RE.test(name)) continue
        const st = json<StatusFile>(read(join(tasksDir, name, 'status.json')))
        const phase = String(st.phase ?? '')
        if (!phase) continue
        const sp = json<TaskFile>(read(join(tasksDir, name, 'task.json')))
        if (sp.bench) continue
        // Only compute ownership for non-active tasks that could hold off as waiting on us;
        // active tasks already return false from quietForJobs regardless of `mine`.
        const mine = !ACTIVE.has(phase) && !!sp.name
          ? judge(sp as Row, false, conversationId, here, opts?.sessionThread ?? '')
          : false
        items.push({
          phase,
          parked: !!st.parked,
          mine,
          updatedAt: (Number(st.updated_at) || 0) * 1000,
        })
      }
      return quietForJobs(deps.now, items)
    },
  }
}
