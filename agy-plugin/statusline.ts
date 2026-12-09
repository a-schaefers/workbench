// Antigravity CLI (`agy`) native multi-line ANSI statusLine renderer (#1983).
// Invoked by `./bin/statusline` -> `./bin/run statusline` only when the conversation is active
// in `$WB_HOME/agy-modes.json` or owns an open task under `$WB_HOME/tasks`.
// Reuses `mod/hooks/modeline.ts`, `mod/hooks/core.ts`, `mod/hooks/tasks.ts`, and
// `opencode-plugin/pane.ts`, and forwards `model.effort` + `conversation_title` to `driver.ts`.
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import { ACTIVE, NEEDS, openCounts, owns } from '../mod/hooks/core.ts'
import { DEEP_BADGE, SOLO_BADGE, linkDown, modeline, soloOf, type Link } from '../mod/hooks/modeline.ts'
import { AGY as SAY } from '../mod/hooks/story.ts'
import { MARK, apiWorking, bar, clip, stageOf } from '../mod/hooks/tasks.ts'
import { SESSION_RE } from '../opencode-plugin/consent.ts'
import { capOf, linkOf, scanTasks, type Cap, type Files, type PaneTask } from '../opencode-plugin/pane.ts'
import { recordDriverBeat, type DriverDeps, type DriverRun } from './driver.ts'
import { findHostAgy } from './mcp.ts'
import { sessionRunner, wbHome, type SessionRun } from './wb.ts'

export const STATUSLINE_CACHE_FILE = 'agy-statusline.json'
export const LINK_CACHE_MS = 15_000
export const CAP_CACHE_MS = 10_000
export const STATUSLINE_RUN_MS = 1_500

/** The pane's name in agy: the story's `Workbench`, never Claude Code's `Claude's Workbench` (#2001). */
export const AGY_MODELINE: string = SAY['modeline']

export interface StatusLineInput {
  readonly conversation_id?: string
  readonly conversationId?: string
  readonly conversation_title?: string
  readonly cwd?: string
  readonly session_id?: string
  readonly model?: {
    readonly id?: string
    readonly display_name?: string
    readonly effort?: string
  } | null
  readonly terminal_width?: number
}

export interface StatusLineDeps {
  readonly env: Record<string, string | undefined>
  readonly home: string
  readonly cwd: () => string
  readonly hostPid?: number
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly exists: (path: string) => boolean
  readonly dirs: (path: string) => string[]
  readonly writeAtomic: (path: string, content: string) => void
  readonly run: SessionRun
  readonly driverRun?: DriverRun
}

interface StatusLineCache {
  readonly link?: { readonly at: number; readonly value: Link }
  readonly cap?: { readonly at: number; readonly value: Cap | null }
}

interface Segment {
  readonly plain: string
  readonly ansi: string
}

const ANSI_RE = /\x1b\[[0-9;]*m/g
const RESET = '\x1b[0m'
const BOLD = '\x1b[1m'
const DIM = '\x1b[2m'
const RED = '\x1b[31m'
const GREEN = '\x1b[32m'
const YELLOW = '\x1b[33m'
const CYAN = '\x1b[36m'
const BOLD_CYAN = '\x1b[1;36m'

export const stripAnsi = (s: string): string => s.replace(ANSI_RE, '')
export const visibleWidth = (s: string): number => [...stripAnsi(s)].length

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

function defaultDirs(path: string): string[] {
  try {
    return readdirSync(path, { withFileTypes: true }).filter((e) => e.isDirectory()).map((e) => e.name)
  } catch {
    return []
  }
}

function defaultWriteAtomic(path: string, content: string): void {
  mkdirSync(dirname(path), { recursive: true })
  const tmp = `${path}.tmp.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}`
  writeFileSync(tmp, content, 'utf8')
  renameSync(tmp, path)
}

export function defaultStatusLineDeps(
  env: Record<string, string | undefined> = process.env,
  opts?: { readonly home?: string; readonly hostPid?: number },
): StatusLineDeps {
  return {
    env,
    home: opts?.home ?? wbHome(env),
    cwd: () => process.cwd(),
    hostPid: opts?.hostPid ?? findHostAgy()?.pid,
    now: () => Date.now(),
    read: defaultRead,
    exists: (p) => existsSync(p),
    dirs: defaultDirs,
    writeAtomic: defaultWriteAtomic,
    run: sessionRunner({}, env),
  }
}

export function findGitRoot(
  startDir: string,
  exists: (path: string) => boolean = existsSync,
): { readonly repo: string; readonly subdir: string } {
  if (!startDir) return { repo: '', subdir: '' }
  const abs = resolve(startDir)
  let cur = abs
  while (true) {
    if (exists(join(cur, '.git'))) {
      const rel = relative(cur, abs).replace(/\\/g, '/')
      return { repo: cur, subdir: rel === '.' ? '' : rel }
    }
    const parent = dirname(cur)
    if (parent === cur) break
    cur = parent
  }
  return { repo: '', subdir: '' }
}

function phaseAnsi(phase: string): string {
  switch (phase) {
    case 'review': return GREEN
    case 'asking':
    case 'testing': return YELLOW
    case 'stuck':
    case 'failed': return RED
    case 'running': return CYAN
    default: return DIM
  }
}

function plainUsd(x: number): string {
  return x === 0 ? '$0' : Math.abs(x) < 0.01 ? '<$0.01' : `$${x.toFixed(2)}`
}

function readModesState(home: string, cid: string, read: (p: string) => string | undefined): { inMode: boolean; away: boolean } {
  const doc = json<{ modes?: unknown; conversations?: unknown }>(read(join(home, 'agy-modes.json')))
  const modes = isObj(doc.modes) ? doc.modes : {}
  const inMode = typeof modes[cid] === 'number' && Number.isFinite(modes[cid] as number)
  const convs = isObj(doc.conversations) ? doc.conversations : {}
  const conv = isObj(convs[cid]) ? convs[cid] as Record<string, unknown> : {}
  return { inMode, away: conv.away === true }
}

function readStatusCache(home: string, read: (p: string) => string | undefined): StatusLineCache {
  const raw = json<{ link?: unknown; cap?: unknown }>(read(join(home, STATUSLINE_CACHE_FILE)))
  let link: StatusLineCache['link']
  if (isObj(raw.link) && typeof raw.link.at === 'number' && Number.isFinite(raw.link.at) && isObj(raw.link.value)) {
    const val = raw.link.value as Record<string, unknown>
    const state = typeof val.state === 'string' ? val.state : ''
    if (state === 'up' || state === 'started' || state === 'off' || state === 'blocked' || state === 'failed' || state === 'checking') {
      link = {
        at: raw.link.at,
        value: {
          state,
          ...(typeof val.url === 'string' && val.url ? { url: val.url } : {}),
          ...(typeof val.why === 'string' && val.why ? { why: val.why } : {}),
        },
      }
    }
  }
  let cap: StatusLineCache['cap']
  if (isObj(raw.cap) && typeof raw.cap.at === 'number' && Number.isFinite(raw.cap.at)) {
    const v = raw.cap.value
    if (v === null) {
      cap = { at: raw.cap.at, value: null }
    } else if (isObj(v) && typeof v.spent === 'number' && Number.isFinite(v.spent)) {
      cap = {
        at: raw.cap.at,
        value: {
          spent: v.spent,
          cap: typeof v.cap === 'number' && Number.isFinite(v.cap) ? v.cap : null,
          est: v.est === true,
        },
      }
    }
  }
  return { ...(link ? { link } : {}), ...(cap ? { cap } : {}) }
}

function styleHead(head: string): string {
  let out = head
  if (out.startsWith('[•_•] ')) {
    out = `${BOLD_CYAN}[•_•]${RESET} ${out.slice(6)}`
  }
  if (out.includes(AGY_MODELINE)) {
    out = out.replace(AGY_MODELINE, `${BOLD}${AGY_MODELINE}${RESET}`)
  }
  if (out.includes(SOLO_BADGE)) {
    out = out.replace(SOLO_BADGE, `${YELLOW}${SOLO_BADGE}${RESET}`)
  } else if (out.includes(DEEP_BADGE)) {
    out = out.replace(DEEP_BADGE, `${CYAN}${DEEP_BADGE}${RESET}`)
  }
  return out
}

function renderLine1(link: Link, cols: number, deep: boolean, solo: boolean, away: boolean): string {
  const ml = modeline(link, cols, AGY_MODELINE, deep, solo)
  const rawBar = ml.bar
  const sepIdx = rawBar.indexOf(' - ')
  let styled: string
  if (sepIdx >= 0) {
    const head = rawBar.slice(0, sepIdx)
    const tail = rawBar.slice(sepIdx + 3)
    const tailColor = (link.state === 'blocked' || link.state === 'failed')
      ? RED
      : (link.state === 'up' || link.state === 'started')
        ? CYAN
        : DIM
    styled = `${styleHead(head)}${DIM} - ${RESET}${tailColor}${tail}${RESET}`
  } else {
    styled = styleHead(rawBar)
  }

  if (away && visibleWidth(styled) + ' [web chat]'.length <= cols) {
    styled += ` ${CYAN}[web chat]${RESET}`
  }
  if (visibleWidth(styled) > cols) {
    const plain = clip(stripAnsi(styled), cols)
    return `${BOLD}${plain}${RESET}`
  }
  return styled
}

function renderLine2(openTasks: readonly PaneTask[], cap: Cap | null, cols: number): string {
  const mutableTasks = [...openTasks]
  const showCap = !!cap && (apiWorking(mutableTasks) || (cap.spent > 0 && cap.cap !== null))
  if (openTasks.length === 0 && !showCap) return ''

  let countsSeg: Segment | undefined
  if (openTasks.length > 0) {
    const { counts } = openCounts(openTasks)
    if (counts.length > 0) {
      const plain = counts.map((c) => `${c.n} ${c.phase}`).join(' · ')
      const ansi = counts.map((c) => {
        const col = c.stopped ? RED : phaseAnsi(c.phase)
        return `${col}${c.n} ${c.phase}${RESET}`
      }).join(`${DIM} · ${RESET}`)
      countsSeg = { plain, ansi }
    }
  }

  let capSeg: Segment | undefined
  if (showCap && cap) {
    const today = (cap.est && cap.spent ? '≈' : '') + plainUsd(cap.spent)
    if (cap.cap !== null && cap.cap > 0) {
      const capText = Number.isInteger(cap.cap) ? `$${cap.cap}` : plainUsd(cap.cap)
      const share = cap.spent / cap.cap
      const col = share >= 1 ? RED : share >= 0.5 ? YELLOW : GREEN
      const b = bar(share, 6)
      capSeg = {
        plain: `day ${today}/${capText} ${b}`,
        ansi: `${DIM}day ${today}/${capText}${RESET} ${col}${b}${RESET}`,
      }
    } else {
      capSeg = {
        plain: `day ${today}`,
        ansi: `${DIM}day ${today}${RESET}`,
      }
    }
  }

  const taskSegs: Segment[] = openTasks.map((t) => {
    const glyph = MARK[t.phase] ?? '●'
    const st = stageOf(t, true).text
    const col = phaseAnsi(t.phase)
    return {
      plain: `${glyph} ${t.name} ${st}`,
      ansi: `${col}${glyph}${RESET} ${t.name} ${col}${st}${RESET}`,
    }
  })

  const totalWidth = (list: readonly Segment[]): number =>
    list.reduce((acc, seg, idx) => acc + (idx > 0 ? 3 : 0) + [...seg.plain].length, 0)

  const parts: Segment[] = []
  if (countsSeg) {
    if ([...countsSeg.plain].length > cols) {
      return `${DIM}${clip(countsSeg.plain, cols)}${RESET}`
    }
    parts.push(countsSeg)
  }

  const includeCap = !!capSeg && totalWidth([...parts, capSeg]) <= cols
  for (const ts of taskSegs) {
    const candidate = includeCap ? [...parts, ts, capSeg!] : [...parts, ts]
    if (totalWidth(candidate) <= cols) {
      parts.push(ts)
    } else {
      break
    }
  }
  if (includeCap && capSeg) {
    parts.push(capSeg)
  }

  if (parts.length === 0 && capSeg) {
    return `${DIM}${clip(capSeg.plain, cols)}${RESET}`
  }
  return parts.map((p) => p.ansi).join(`${DIM} · ${RESET}`)
}

export async function renderStatusLine(
  input: StatusLineInput,
  deps: StatusLineDeps = defaultStatusLineDeps(),
): Promise<string> {
  if (deps.env.WB_TASK) return ''
  const cid = String(input.conversation_id ?? input.conversationId ?? '').trim()
  if (!cid || !SESSION_RE.test(cid)) return ''

  const { inMode, away } = readModesState(deps.home, cid, deps.read)
  const nowMs = deps.now()
  const files: Files = { dirs: deps.dirs, read: deps.read }
  const tasks = scanTasks(deps.home, nowMs, new Set(), files)
  const cwd = String(input.cwd ?? '').trim() || deps.cwd()
  const needsDirCheck = inMode && tasks.some((t) => !t.session)
  const gitRoot = needsDirCheck ? findGitRoot(cwd, deps.exists) : { repo: '', subdir: '' }
  const here = cwd || gitRoot.repo

  const owned = tasks.filter((t) => {
    if (t.session === cid) return true
    if (!inMode) return false
    return owns({
      session: t.session,
      ids: [cid],
      driver: t.driver,
      host: 'agy',
      gone: false,
      cwd: t.cwd,
      repo: t.repo,
      subdir: t.subdir,
      here,
      home: deps.env.HOME ?? '',
      fold: false,
      taskThread: '',
      sessionThread: '',
      headless: false,
    }).mine
  })
  const openTasks = owned.filter((t) => ACTIVE.has(t.phase) || NEEDS.has(t.phase))
  if (!inMode && openTasks.length === 0) return ''

  // Best-effort driver beat update carrying effort and conversation_title
  if (inMode && deps.hostPid && Number.isInteger(deps.hostPid) && deps.hostPid > 1) {
    const driverDeps: DriverDeps = {
      env: deps.env,
      home: deps.home,
      hostPid: deps.hostPid,
      now: deps.now,
      read: deps.read,
      writeAtomic: deps.writeAtomic,
      run: deps.driverRun ?? (async (args, opts) => {
        const r = await deps.run(args, opts)
        return { code: r.ok ? 0 : 1, out: r.out }
      }),
    }
    const modelName = String(input.model?.id || input.model?.display_name || '').trim() || undefined
    await recordDriverBeat({
      conversationId: cid,
      modelName,
      cwd,
      effort: input.model?.effort,
      title: input.conversation_title,
    }, driverDeps).catch(() => false)
  }

  // Disk-cached link (`wb chat url --json`) and cap (`wb route --json`)
  const cache = readStatusCache(deps.home, deps.read)
  let nextLinkEntry = cache.link
  let nextCapEntry = cache.cap
  let cacheDirty = false

  if (!cache.link || nowMs - cache.link.at >= LINK_CACHE_MS) {
    const ran = await deps.run(['chat', 'url', '--json'], {
      session: cid,
      cwd: cwd || undefined,
      timeout: STATUSLINE_RUN_MS,
    }).catch(() => ({ ok: false, out: 'wb chat url failed' }))
    const value = ran.ok
      ? linkOf({ code: 0, stdout: ran.out, stderr: '' })
      : linkDown(ran.out.trim().split('\n').at(-1) || 'wb chat url failed')
    nextLinkEntry = { at: nowMs, value }
    cacheDirty = true
  }

  const prevCap = cache.cap?.value ?? null
  const wantCap = apiWorking(openTasks) || ((prevCap?.spent ?? 0) > 0 && prevCap?.cap !== null)
  if (wantCap && (!cache.cap || nowMs - cache.cap.at >= CAP_CACHE_MS)) {
    const ran = await deps.run(['route', '--json'], {
      session: cid,
      cwd: cwd || undefined,
      timeout: STATUSLINE_RUN_MS,
    }).catch(() => ({ ok: false, out: '' }))
    const value = ran.ok ? capOf(ran.out) : prevCap
    nextCapEntry = { at: nowMs, value }
    cacheDirty = true
  }

  if (cacheDirty) {
    try {
      const nextCache: StatusLineCache = {
        ...(nextLinkEntry ? { link: nextLinkEntry } : {}),
        ...(nextCapEntry ? { cap: nextCapEntry } : {}),
      }
      deps.writeAtomic(join(deps.home, STATUSLINE_CACHE_FILE), JSON.stringify(nextCache, null, 2) + '\n')
    } catch { /* never fail statusline on cache write error */ }
  }

  const link = nextLinkEntry?.value ?? linkDown('status unavailable')
  const cap = wantCap ? (nextCapEntry?.value ?? null) : null
  const cols = Math.max(20, Math.floor(Number(input.terminal_width) || 80))
  const deep = json<{ deepmode?: string }>(deps.read(join(deps.home, 'workflows.json'))).deepmode === 'on'
  const solo = soloOf(deps.read(join(deps.home, 'subagents.json')), nowMs / 1000) !== null

  const line1 = renderLine1(link, cols, deep, solo, away)
  const line2 = renderLine2(openTasks, cap, cols)
  return line2 ? `${line1}\n${line2}` : line1
}
