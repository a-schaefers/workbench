// Once-only task and run notice delivery via Stop hook, waiter liveness tracking,
// re-arm reminders, and idle background jobs for Antigravity CLI (`agy`, #1977).
import {
  closeSync, mkdirSync, openSync, readdirSync, readFileSync, readSync, realpathSync, renameSync, statSync,
  unlinkSync, writeFileSync,
} from 'node:fs'
import { dirname, join, resolve } from 'node:path'
import {
  ACTIVE, NEEDS, NO_ANSWER, WAKE_OPENING, noticePlan, noticesDue, owns, rewakePlan, runNoticePlan,
  runNoticesDue,
} from '../mod/hooks/core.ts'
import type { NoticeRow, StatusFile, TaskFile } from '../mod/types/wire.d.ts'
import { SESSION_RE } from '../opencode-plugin/consent.ts'
import { LOCAL_CHANGES, UPDATE_TOLD } from '../opencode-plugin/jobs.ts'
import { defaultPaths, type PathResolver } from '../opencode-plugin/paths.ts'
import {
  AWAY_TAIL, HEADLINE, MISSED_NOTE, NEXT, NOTIFY_TAIL, RUN_NAME, ago, headlineOf, nextOf, parseLines,
  parseRunLines, routesPath, wakeText,
} from '../opencode-plugin/notices.ts'
import {
  deliverInboundChat, finishTurnChat, isModeActive, syncHostRegistration, type ChatDeps,
} from './chat.ts'
import { isSubagent } from './commands.ts'
import { recordDriverBeat } from './driver.ts'
import { clearGatedTickets, findHostAgy, mcpWbRunner, type Ran, type RunWb } from './mcp.ts'
import { wbHome } from './wb.ts'

export const WAITER_BEAT_S = 15
export const WAITER_STALE_S = 45
export const WAITER_FUTURE_SKEW_S = 60
export const JOBS_COOLDOWN_MS = 15 * 60_000
export const ACK_MS = 15_000
export const JOB_MS = 15_000
export const AGY_AWAY_TAIL = AWAY_TAIL.replace(/\bworkbench_chat_reply\b/g, 'mcp_workbench_wb_chat_reply')

export type { Ran, RunWb }

export interface StopPayload {
  readonly conversationId?: string
  readonly conversation_id?: string
  readonly rootConversationId?: unknown
  readonly root_conversation_id?: unknown
  readonly parentConversationId?: unknown
  readonly parent_conversation_id?: unknown
  readonly cwd?: string
  readonly workspacePath?: string
  readonly workspace_path?: string
  readonly workspacePaths?: readonly string[]
  readonly workspace_paths?: readonly string[]
  readonly continuationActive?: boolean
  readonly continuation_active?: boolean
  readonly fullyIdle?: boolean
  readonly fully_idle?: boolean
  readonly terminationReason?: string
  readonly termination_reason?: string
  readonly transcriptPath?: string
  readonly transcript_path?: string
  readonly modelName?: string
  readonly model_name?: string
  readonly effort?: string
}

export type StopOutput =
  | Record<string, never>
  | { readonly decision: 'continue'; readonly reason: string }

export interface NoticesDeps {
  readonly env: Record<string, string | undefined>
  readonly cwd: () => string
  readonly home?: string
  readonly routes?: string
  readonly userHome?: string
  readonly fold?: boolean
  readonly now: () => number
  readonly read: (path: string, tail?: number) => string | undefined
  readonly size: (path: string) => number
  readonly list: (dir: string) => string[]
  readonly writeAtomic: (path: string, content: string) => void
  readonly unlink: (path: string) => void
  readonly real: (path: string) => string
  readonly run: RunWb
  readonly runJobs?: boolean
  readonly hostPid?: () => number | undefined
  /** this conversation's unconsumed `gated: true` tickets, from the live MCP server (#2021) */
  readonly clearGated?: (conversationId: string) => Promise<void>
  /** case-folding probe for `fold` when it is not given (#2020) */
  readonly paths?: PathResolver
}

type Row = Record<string, unknown>

const isObj = (v: unknown): v is Row => !!v && typeof v === 'object' && !Array.isArray(v)

const json = <T extends object = Row>(text: string | undefined): Partial<T> => {
  try {
    const v = JSON.parse(text ?? '')
    return v && typeof v === 'object' && !Array.isArray(v) ? v as Partial<T> : {}
  } catch {
    return {}
  }
}

export function readTail(path: string, tail = 0): string | undefined {
  try {
    const size = statSync(path, { throwIfNoEntry: false })?.size
    if (size === undefined) return undefined
    if (!tail || size <= tail) return readFileSync(path, 'utf8')
    const fd = openSync(path, 'r')
    try {
      const buf = Buffer.alloc(tail)
      const n = readSync(fd, buf, 0, tail, size - tail)
      const text = new TextDecoder().decode(buf.subarray(0, n))
      const nl = text.indexOf('\n')
      return nl >= 0 ? text.slice(nl + 1) : text
    } finally {
      closeSync(fd)
    }
  } catch {
    return undefined
  }
}

function writeAtomicFile(path: string, content: string): void {
  mkdirSync(dirname(path), { recursive: true })
  const tmp = `${path}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`
  writeFileSync(tmp, content, 'utf8')
  renameSync(tmp, path)
}

export function defaultNoticesDeps(env: Record<string, string | undefined> = process.env): NoticesDeps {
  return {
    env,
    cwd: () => process.cwd(),
    now: () => Date.now(),
    read: readTail,
    size: (p) => statSync(p, { throwIfNoEntry: false })?.size ?? -1,
    list: (d) => {
      try { return readdirSync(d) } catch { return [] }
    },
    writeAtomic: writeAtomicFile,
    unlink: (p) => { try { unlinkSync(p) } catch { /* absent */ } },
    real: (p) => {
      try { return realpathSync(p) } catch { return resolve(p) }
    },
    run: mcpWbRunner(env),
    runJobs: true,
    hostPid: () => findHostAgy()?.pid,
    clearGated: (cid) => clearGatedTickets(env, cid, findHostAgy()?.pid),
    paths: defaultPaths,
  }
}

export function waiterFilePath(home: string, conversationId: string): string {
  return join(home, 'agy-waiters', `${conversationId}.json`)
}

export function isWaiterArmed(
  home: string,
  conversationId: string,
  nowMs: number,
  opts?: {
    readonly read?: (path: string) => string | undefined
    readonly unlink?: (path: string) => void
  },
): boolean {
  if (!SESSION_RE.test(conversationId)) return false
  const file = waiterFilePath(home, conversationId)
  const readFn = opts?.read ?? ((p: string) => {
    try { return readFileSync(p, 'utf8') } catch { return undefined }
  })
  const raw = readFn(file)
  if (raw === undefined) return false
  let parsed: unknown
  try {
    parsed = JSON.parse(raw)
  } catch {
    return false
  }
  if (!isObj(parsed)) return false
  if (parsed.conversation !== conversationId) return false
  if (typeof parsed.token !== 'string' || !parsed.token) return false
  if (typeof parsed.beat_at !== 'number' || !Number.isFinite(parsed.beat_at)) return false
  const nowS = nowMs / 1000
  if (parsed.beat_at - nowS > WAITER_FUTURE_SKEW_S) return false
  if (nowS - parsed.beat_at > WAITER_STALE_S) {
    const unlinkFn = opts?.unlink ?? ((p: string) => { try { unlinkSync(p) } catch { /* absent */ } })
    unlinkFn(file)
    return false
  }
  return true
}

export function rearmNote(
  pluginRoot: string,
  env: Record<string, string | undefined> = process.env,
): string {
  if (env.WB_AGY_WAKE === 'off') return ''
  let root = pluginRoot
  try { root = realpathSync(pluginRoot) } catch { /* keep pluginRoot when virtual/unmounted */ }
  return `next: arm background wake waiter via run_command (WaitMsBeforeAsync: 500): ${join(root, 'bin', 'wb-agy-wait')}`
}

const batchOf = (row: NoticeRow): string[] | null =>
  Array.isArray(row.tasks) && row.tasks.length ? row.tasks.map(String) : null

function isAskOpen(home: string, task: string, id: string, d: NoticesDeps): boolean {
  const dir = join(home, 'tasks', task, 'ask')
  return d.size(join(dir, `${id}.json`)) >= 0 && d.size(join(dir, `${id}.answer`)) < 0
}

function headlessIndex(home: string, d: NoticesDeps): Record<string, unknown> {
  return json(d.read(join(home, 'chat', 'headless', 'index.json')))
}

function isTaskMine(
  spec: TaskFile,
  conversationId: string,
  here: string,
  d: NoticesDeps,
  headlessAgents: Record<string, unknown>,
): boolean {
  const sid = typeof spec.session === 'string' ? spec.session : ''
  const drv = isObj(spec.driver) ? spec.driver : null
  const driverTool = drv && typeof drv.tool === 'string' ? drv.tool : ''
  const taskThread = typeof spec.headless_thread === 'string' ? spec.headless_thread : ''
  const isHeadlessConv = !!headlessAgents[conversationId]
    || (!!taskThread && (taskThread === `opencode:${conversationId}` || taskThread === `agy:${conversationId}`))

  if (sid) {
    if (driverTool !== 'agy') return false
    return owns({
      session: sid,
      ids: [conversationId],
      driver: 'agy',
      host: 'agy',
      gone: false,
      cwd: '',
      repo: '',
      subdir: '',
      here: '',
      home: '',
      fold: false,
      taskThread,
      sessionThread: '',
      headless: isHeadlessConv,
    }).mine
  }

  const cwd = String(spec.cwd ?? '')
  const repo = String(spec.repo ?? '')
  const subdir = String(spec.subdir ?? '')
  if (!cwd && !repo) return false
  return owns({
    session: '',
    ids: [conversationId],
    driver: '',
    host: 'agy',
    gone: false,
    cwd,
    repo,
    subdir,
    here,
    home: (d.paths ? d.paths.real(d.userHome ?? d.env.HOME ?? '') : d.real(d.userHome ?? d.env.HOME ?? '')),
    // `d.fold` stays the tests' explicit override; else probe the mount (macOS APFS, WSL2's /mnt/c)
    fold: d.fold ?? (d.paths ?? defaultPaths).fold(here),
    taskThread,
    sessionThread: '',
    headless: !!headlessAgents[conversationId],
  }).mine
}

function isRunMine(
  spec: Row,
  conversationId: string,
  here: string,
  d: NoticesDeps,
  headlessAgents: Record<string, unknown>,
): boolean {
  const sid = typeof spec.session === 'string' ? spec.session : ''
  const skind = typeof spec.session_kind === 'string' ? spec.session_kind : ''
  const taskThread = typeof spec.headless_thread === 'string' ? spec.headless_thread : ''
  const isHeadlessConv = !!headlessAgents[conversationId]
    || (!!taskThread && (taskThread === `opencode:${conversationId}` || taskThread === `agy:${conversationId}`))

  if (sid) {
    if (skind !== 'agy') return false
    return owns({
      session: sid,
      ids: [conversationId],
      driver: 'agy',
      host: 'agy',
      gone: false,
      cwd: '',
      repo: '',
      subdir: '',
      here: '',
      home: '',
      fold: false,
      taskThread,
      sessionThread: '',
      headless: isHeadlessConv,
    }).mine
  }

  const cwd = String(spec.cwd ?? '')
  const repo = String(spec.repo ?? '')
  const subdir = String(spec.subdir ?? '')
  if (!cwd && !repo) return false
  return owns({
    session: '',
    ids: [conversationId],
    driver: '',
    host: 'agy',
    gone: false,
    cwd,
    repo,
    subdir,
    here,
    home: (d.paths ? d.paths.real(d.userHome ?? d.env.HOME ?? '') : d.real(d.userHome ?? d.env.HOME ?? '')),
    // `d.fold` stays the tests' explicit override; else probe the mount (macOS APFS, WSL2's /mnt/c)
    fold: d.fold ?? (d.paths ?? defaultPaths).fold(here),
    taskThread,
    sessionThread: '',
    headless: !!headlessAgents[conversationId],
  }).mine
}

function hasAnyActiveTask(home: string, d: NoticesDeps): boolean {
  for (const name of d.list(join(home, 'tasks'))) {
    if (!/^[a-z0-9][a-z0-9-]{0,47}$/.test(name)) continue
    const phase = String(json<StatusFile>(d.read(join(home, 'tasks', name, 'status.json'))).phase ?? '')
    if (ACTIVE.has(phase)) return true
  }
  return false
}

export async function runIdleJobsIfDue(
  home: string,
  conversationId: string,
  here: string,
  d: NoticesDeps,
): Promise<void> {
  if (hasAnyActiveTask(home, d)) return

  const now = d.now()
  const jobsPath = join(home, 'agy-jobs.json')
  const state = json<{ checkedAt?: unknown }>(d.read(jobsPath))
  const lastAt = typeof state.checkedAt === 'number' && Number.isFinite(state.checkedAt) ? state.checkedAt : 0

  const wf = json(d.read(join(home, 'workflows.json')))
  const legacyDeepmode = wf.mode === 'on' && !('deepmode' in wf)
  if (!legacyDeepmode && now - lastAt < JOBS_COOLDOWN_MS) return

  try {
    d.writeAtomic(jobsPath, JSON.stringify({ checkedAt: now }) + '\n')
  } catch { /* ignore */ }

  if (legacyDeepmode) {
    await d.run(['deepmode', '--moved'], { session: conversationId, cwd: here, timeout: JOB_MS }).catch(() => null)
  }

  if (now - lastAt >= JOBS_COOLDOWN_MS) {
    const upd = await d.run(['update', '--check', '--if-due'], {
      session: conversationId, cwd: here, timeout: JOB_MS,
    }).catch(() => null)
    if (upd && upd.code === 0 && (upd.out.startsWith('update available') || upd.out.includes(LOCAL_CHANGES))) {
      const toldPath = join(home, UPDATE_TOLD)
      const told = String(json(d.read(toldPath)).said ?? '')
      if (told !== upd.out.trim()) {
        try {
          d.writeAtomic(toldPath, JSON.stringify({ said: upd.out.trim(), at: now / 1000 }))
        } catch { /* ignore */ }
      }
    }
    await d.run(['optimize', 'start', '--if-due'], { session: conversationId, cwd: here, timeout: JOB_MS }).catch(() => null)
  }
}

export async function handleStopHook(
  payload: StopPayload,
  d: NoticesDeps = defaultNoticesDeps(),
): Promise<StopOutput> {
  // Never in a delegated agent's (`WB_TASK`), nor in a headless `agy -p` turn (`wb schedule`'s or
  // a headless conversation's): there `chat/headless/index.json` has no entry for the placeholder
  // `conversationId`, so a directory-owned notice would be acked and eaten by nobody's turn (#2022)
  if (d.env.WB_TASK || d.env.WB_HEADLESS || d.env.WB_SCHEDULE) return {}
  const isContinuation = payload.continuationActive === true || payload.continuation_active === true
  const reason = payload.terminationReason ?? payload.termination_reason
  const normalEnd = !(typeof reason === 'string' && reason.length > 0 && reason !== 'NO_TOOL_CALL')

  const conversationId = String(
    payload.conversationId ?? payload.conversation_id ?? d.env.ANTIGRAVITY_CONVERSATION_ID ?? '',
  ).trim()
  if (!SESSION_RE.test(conversationId)) return {}
  // A subagent's Stop wakes nobody: its parent conversation's Stop delivers the notice (#2022)
  if (isSubagent(conversationId, payload, d.env)) return {}

  // agy skips PostToolUse on a Deny, so a denied `force_ask` ticket stays unconsumed; the turn's end
  // clears it, a normal end and a canceled one alike (#2021)
  await (d.clearGated ?? ((cid: string) => clearGatedTickets(d.env, cid, d.hostPid ? d.hostPid() : undefined)))(
    conversationId,
  ).catch(() => {})

  const wsPaths = Array.isArray(payload.workspacePaths) ? payload.workspacePaths.map(String)
    : Array.isArray(payload.workspace_paths) ? payload.workspace_paths.map(String) : []
  const cwdRaw = String(
    payload.cwd ?? payload.workspacePath ?? payload.workspace_path ?? wsPaths[0] ?? d.env.PWD ?? d.cwd(),
  )
  const here = cwdRaw ? (d.paths ? d.paths.real(cwdRaw) : d.real(cwdRaw)) : ''
  const home = d.home ?? wbHome(d.env, cwdRaw || d.cwd())
  const now = d.now()

  const headlessAgents = headlessIndex(home, d)
  if (headlessAgents[conversationId]) return {}

  const modeActive = isModeActive(home, conversationId, (p) => d.read(p))
  if (modeActive) {
    const modelName = String(payload.modelName ?? payload.model_name ?? '').trim()
    const effort = String(payload.effort ?? '').trim()
    await recordDriverBeat(
      { conversationId, modelName, cwd: here || cwdRaw, effort },
      {
        env: d.env,
        home,
        hostPid: d.hostPid ? d.hostPid() : findHostAgy()?.pid,
        now: () => d.now(),
        read: (p) => d.read(p),
        writeAtomic: d.writeAtomic,
        run: d.run,
      },
    ).catch(() => false)
  }
  const tPath = String(payload.transcriptPath ?? payload.transcript_path ?? '') || undefined
  const chatDeps: ChatDeps | null = modeActive ? {
    env: d.env,
    home,
    cwd: here || cwdRaw,
    hostPid: d.hostPid ? d.hostPid() : findHostAgy()?.pid,
    now: () => d.now(),
    read: (p) => d.read(p),
    size: (p) => Math.max(0, d.size(p)),
    writeAtomic: d.writeAtomic,
    run: d.run,
  } : null

  if (chatDeps) {
    await finishTurnChat(conversationId, tPath, chatDeps, { normalEnd, terminationReason: reason })
  }

  if (!normalEnd || isContinuation || d.env.WB_AGY_WAKE === 'off') {
    if (chatDeps) await syncHostRegistration(conversationId, false, chatDeps)
    return {}
  }

  const chatPrompts: string[] = []
  if (chatDeps) {
    const inbound = await deliverInboundChat(
      conversationId,
      { howDefault: 'now', transcriptPath: tPath },
      chatDeps,
    )
    chatPrompts.push(...inbound.prompts)
  }

  const num = (path: string): number => Number((d.read(path) ?? '').trim()) || 0
  let cachedCapped: boolean | undefined
  const isCapped = (row: NoticeRow | null): boolean => {
    if (row?.cause !== 'spend') return false
    if (cachedCapped === undefined) {
      const rPath = d.routes ?? routesPath(d.env, cwdRaw || d.cwd())
      cachedCapped = typeof json(d.read(rPath)).day_usd === 'number'
    }
    return cachedCapped
  }

  const notifyText = d.read(join(home, 'notify.jsonl'), NOTIFY_TAIL)
  const taskRows = notifyText !== undefined ? parseLines(notifyText) : []
  const runRows = notifyText !== undefined ? parseRunLines(notifyText) : []

  const { due, noticed } = noticesDue(taskRows, now, now)
  const seenMap = new Map<string, number>()
  for (const n of noticed) {
    seenMap.set(n.task, Math.max(seenMap.get(n.task) ?? 0, n.ts))
  }

  const wakes: string[] = []
  const claimedTasks = new Set<string>()

  // 1. Task notices from notify.jsonl
  for (const item of due) {
    const name = item.task
    if (!/^[a-z0-9][a-z0-9-]{0,47}$/.test(name)) continue
    const picks = item.picks.map((i) => taskRows[i]!).filter(Boolean)
    let acked = num(join(home, 'tasks', name, 'acked'))
    if (picks.every((r) => r.ts <= acked)) continue

    const spec = json<TaskFile>(d.read(join(home, 'tasks', name, 'task.json')))
    if (!spec.name || spec.bench) continue
    if (!isTaskMine(spec, conversationId, here, d, headlessAgents)) continue

    const status = json<StatusFile>(d.read(join(home, 'tasks', name, 'status.json')))
    for (const row of picks) {
      const kind = String(row.kind ?? '')
      const id = row.id ? String(row.id) : ''
      const asks = row.ts > acked && kind === 'question' && !!id
      const plan = noticePlan({
        kind,
        hasId: !!id,
        phase: String(status.phase ?? ''),
        questionOpen: asks && isAskOpen(home, name, id, d),
        ts: Number(row.ts),
        acked,
        own: true,
        wake: true,
        busy: false,
        toasted: true,
        heldAsk: false,
      })
      if (plan.act === 'skip' || plan.act === 'none') continue

      const ackRes = await d.run(['ack', name, String(row.ts)], {
        session: conversationId,
        cwd: here || undefined,
        timeout: ACK_MS,
      })
      if (ackRes.code !== 0) {
        if (ackRes.code === 3) acked = row.ts
        continue
      }
      acked = row.ts

      if (plan.act === 'ack') continue
      if (plan.act === 'missed') {
        if ((d.read(join(home, 'tasks', name, 'ask', `${id}.answer`)) ?? '').startsWith(NO_ANSWER)) {
          claimedTasks.add(name)
          wakes.push(
            `${WAKE_OPENING} \`${name}\` asked a question while you were busy.\n\n`
            + `${String(row.text ?? '')}\n\n${MISSED_NOTE(name)}`,
          )
        }
        continue
      }

      // plan.act === 'wake' or 'steer'
      claimedTasks.add(name)
      wakes.push(wakeText(row, name, isCapped(row)))
    }
  }

  // 2. Run notices from notify.jsonl
  for (const item of runNoticesDue(runRows, now, now)) {
    const name = item.task
    if (!RUN_NAME.test(name)) continue
    const picks = item.picks.map((i) => runRows[i]!).filter(Boolean)
    let acked = num(join(home, 'runs', name, 'acked'))
    if (picks.every((r) => r.ts <= acked)) continue

    const spec = json(d.read(join(home, 'runs', name, 'run.json')))
    if (!isRunMine(spec, conversationId, here, d, headlessAgents)) continue

    const status = json(d.read(join(home, 'runs', name, 'status.json')))
    for (const row of picks) {
      const kind = String(row.kind ?? '')
      const plan = runNoticePlan({
        phase: String(status.phase ?? ''),
        raisedIn: String(row.phase ?? ''),
        ts: Number(row.ts),
        acked,
        own: true,
        wake: true,
        busy: false,
        toasted: true,
      })
      if (plan.act === 'skip' || plan.act === 'none') continue

      const ackRes = await d.run(['ack', name, String(row.ts), '--run'], {
        session: conversationId,
        cwd: here || undefined,
        timeout: ACK_MS,
      })
      if (ackRes.code !== 0) {
        if (ackRes.code === 3) acked = row.ts
        continue
      }
      acked = row.ts

      if (plan.act !== 'wake') continue
      const text = String(row.text ?? '').trim()
      wakes.push(text || `[workbench] run ${name} ${kind}`)
    }
  }

  // 3. Rewake safety net for open NEEDS tasks whose notice never arrived
  for (const name of d.list(join(home, 'tasks'))) {
    if (!/^[a-z0-9][a-z0-9-]{0,47}$/.test(name)) continue
    if (claimedTasks.has(name)) continue
    const st = json<StatusFile>(d.read(join(home, 'tasks', name, 'status.json')))
    const phase = String(st.phase ?? '')
    if (!NEEDS.has(phase)) continue
    const spec = json<TaskFile>(d.read(join(home, 'tasks', name, 'task.json')))
    if (!spec.name || spec.bench) continue
    if (!isTaskMine(spec, conversationId, here, d, headlessAgents)) continue

    const updatedAt = (Number(st.updated_at) || 0) * 1000
    const pre = rewakePlan({
      phase,
      parked: !!st.parked,
      mine: true,
      updatedAt,
      now,
      busy: false,
      wake: true,
      dropped: 0,
      acked: 0,
      seen: -1,
      marked: 0,
    })
    if (!pre.candidate) continue

    const acked = num(join(home, 'tasks', name, 'acked'))
    const marked = num(join(home, 'tasks', name, 'noticed'))
    const plan = rewakePlan({
      phase,
      parked: !!st.parked,
      mine: true,
      updatedAt,
      now,
      busy: false,
      wake: true,
      dropped: 0,
      acked,
      seen: seenMap.get(name) ?? -1,
      marked,
    })
    if (!plan.due) continue

    const ts = now / 1000
    const ackRes = await d.run(['ack', name, String(ts)], {
      session: conversationId,
      cwd: here || undefined,
      timeout: ACK_MS,
    })
    if (ackRes.code !== 0) continue

    const found = taskRows.filter((r) => r.task === name || batchOf(r)?.includes(name)).at(-1)
    const row = found?.kind === plan.kind ? (batchOf(found) ? { ...found, tasks: [name] } : found) : null
    const said = `${WAKE_OPENING} \`${name}\` ${row ? headlineOf(row) : HEADLINE[plan.kind] ?? plan.kind}, `
      + `${ago(now - updatedAt)} ago, and no notice reached you. \`wb report ${name}\` shows where it is.\n\n`
      + (row ? nextOf(row, name, isCapped(row)) : (NEXT[plan.kind] ?? NEXT.failed!)(name))
    wakes.push(said)
  }

  if (chatPrompts.length === 0 && wakes.length === 0) {
    if (chatDeps) await syncHostRegistration(conversationId, false, chatDeps)
    if (d.runJobs) {
      await runIdleJobsIfDue(home, conversationId, here, d).catch(() => {})
    }
    return {}
  }

  if (chatDeps) await syncHostRegistration(conversationId, true, chatDeps)

  let away = false
  if (wakes.length > 0 && Number(json(d.read(join(home, 'chat', 'away.json'))).at) > 0) {
    const r = await d.run(['chat', 'away'], {
      session: conversationId,
      cwd: here || undefined,
      timeout: ACK_MS,
    }).catch(() => ({ code: 1, out: '', err: '' }))
    away = r.code === 0 && r.out.trim() === 'away'
  }

  return {
    decision: 'continue',
    reason: [...chatPrompts, ...wakes].join('\n\n---\n\n') + (away ? `\n\n${AGY_AWAY_TAIL}` : ''),
  }
}
