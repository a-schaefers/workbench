// Antigravity CLI (`agy`) native multi-line ANSI statusLine renderer (#1983).
// Invoked by `./bin/statusline` -> `./bin/run statusline` only when the conversation is active
// in `$WB_HOME/agy-modes.json` or owns an open task under `$WB_HOME/tasks`.
// Reuses `mod/hooks/modeline.ts`, `mod/hooks/core.ts`, `mod/hooks/tasks.ts`, and
// `opencode-plugin/pane.ts`, and forwards `model.effort` + `conversation_title` to `driver.ts`.
import { existsSync, mkdirSync, readdirSync, readFileSync, renameSync, writeFileSync } from 'node:fs'
import { dirname, join, relative, resolve } from 'node:path'
import { ACTIVE, NEEDS, openCounts } from '../mod/hooks/core.ts'
import { DEEP_BADGE, SOLO_BADGE, linkDown, modeline, soloOf, type Link } from '../mod/hooks/modeline.ts'
import { AGY as SAY } from '../mod/hooks/story.ts'
import { MARK, apiWorking, bar, clip, placeOf, printable, stageOf } from '../mod/hooks/tasks.ts'
import type { TaskFile } from '../mod/types/wire.d.ts'
import { SESSION_RE } from '../opencode-plugin/consent.ts'
import { capOf, linkOf, scanTasks, type Cap, type Files, type PaneTask } from '../opencode-plugin/pane.ts'
import { spinAt } from '../opencode-plugin/pane-view.ts'
import { defaultPaths, type PathResolver } from '../opencode-plugin/paths.ts'
import { recordDriverBeat, type DriverDeps, type DriverRun } from './driver.ts'
import { findHostAgy } from './mcp.ts'
import { createOwnerChecker } from './owner.ts'
import { sessionRunner, wbHome, type SessionRun } from './wb.ts'

export const STATUSLINE_CACHE_FILE = 'agy-statusline.json'
// 60 s, matching `opencode-plugin/pane.ts`'s `LINK_MS`: a statusLine repaints far more often than
// the web app's link changes
export const LINK_CACHE_MS = 60_000
// 30 s, a third of the old churn: `wb route --json` discovers Ollama's models and parses
// `spend-api.jsonl`, too much CPU for a repaint
export const CAP_CACHE_MS = 30_000
// `agy` kills a `statusLine` command at ~5 s (`signal: killed`): the render's `wb` calls run
// concurrently and each waits at most this long, `recordDriverBeat`'s 4 s capped to it too
export const STATUSLINE_RUN_MS = 1_500
// The live per-task rows under the compact summary (#2002): `agy 1.5.21` draws one `statusLine`
// block and no panel, so this strip is the subagent visibility, three tasks to a line count.
export const MAX_TASK_DETAIL_LINES = 3
// Narrower than this, line 2's badges are all there is room for: never a detail row.
export const DETAIL_MIN_COLS = 48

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
  readonly list?: (path: string) => readonly string[]
  readonly writeAtomic: (path: string, content: string) => void
  readonly run: SessionRun
  readonly driverRun?: DriverRun
  /** symlink resolution and case-folding for directory ownership (#2020) */
  readonly paths?: PathResolver
  readonly isPidAlive?: (pid: number, start?: string) => boolean
  readonly machine?: string
  readonly pidns?: string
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

function defaultList(path: string): string[] {
  try {
    return readdirSync(path)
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
    list: defaultList,
    writeAtomic: defaultWriteAtomic,
    run: sessionRunner({}, env),
    paths: defaultPaths,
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

// Working tasks first, then the ones needing Claude, then the queued: the order the user reads
const DETAIL_RANK: Readonly<Record<string, number>> = { running: 0, testing: 0, asking: 0, review: 1, stuck: 1, failed: 1 }

function detailOrder(list: readonly PaneTask[]): PaneTask[] {
  const rank = (t: PaneTask) => DETAIL_RANK[t.phase] ?? 2
  return [...list].sort((a, b) => rank(a) - rank(b) || a.createdAt - b.createdAt)
}

// What wb's last line said, as one line: a review whose tests passed says it with the stage's `✓`,
// and the runner's "tests passed: … reviews next" / "done: … ready for review" would only repeat
// the stage (mod/hooks/tasks.ts's rule)
const detailLast = (t: PaneTask): string => {
  const said = printable(t.last).replace(/\s+/g, ' ').trim()
  if (t.phase === 'review' && (t.tests === 'pass' || /(?:reviews next|ready for review)$/.test(said))) return ''
  return said
}

function detailMeters(t: PaneTask): string[] {
  const out: string[] = []
  if (t.window > 0 && t.ctxUsed > 0) out.push(`ctx ${Math.round((t.ctxUsed / t.window) * 100)}%`)
  if (t.tools > 0) out.push(`${t.tools} tools`)
  if (typeof t.spend === 'number') out.push((t.est && t.spend ? '≈' : '') + plainUsd(t.spend))
  return out
}

const plainWidth = (s: string): number => [...s].length

// The row's parts, joined by ` · `, as text and as styled text: what the fitting measures
interface DetailParts {
  readonly glyph: string
  readonly name: string
  readonly col: string
  readonly stage: string
  readonly where: string
  readonly model: string
  readonly meters: readonly string[]
  readonly last: string
  readonly more: string
}

const partsWidth = (p: DetailParts): number => {
  const all = [p.glyph, p.name, p.stage, p.where, p.model, ...p.meters, p.last, p.more].filter((s) => s)
  return all.reduce((n, s) => n + plainWidth(s), 0) + 3 * Math.max(0, all.length - 1)
}

/** One live row a task (#2002, the Tasks view's facts in a host with no panel):
 * `✻ name round 2 · GPU · label · ctx 12% · 3 tools · $0.02 · what it last said`: the meters at the
 * right, `last` filling the middle; narrower, `last` is the first to go, then `+N more`, then the
 * meters from the right (the spend, the tools, the context), then the model and the provider's
 * name, then the stage. ``more`` is the dim `+N more (/workbench-status)` at the right's end,
 * kept only while the row still fits. */
function renderDetail(t: PaneTask, cols: number, nowMs: number, more = 0): string {
  const short = cols < 72
  const st = stageOf(t, short)
  const label = (t.label || t.model.split('/').at(-1) || '').replace(/\s+/g, ' ')
  const col = phaseAnsi(t.phase)
  // MARK has no running glyph (its spinner is the Tasks view's): this host's `spinAt`
  const glyph = t.phase === 'running' ? spinAt(nowMs) : (MARK[t.phase] || '●')
  // `placeOf` says `GPU` or `API <provider>`; the provider's room goes before the model's
  const whereFull = placeOf(t, false)
  const whereShort = placeOf(t, true)
  const moreText = more > 0 ? `+${more} more (/workbench-status)` : ''
  const base: DetailParts = {
    glyph, name: t.name, col, stage: st.text, where: whereFull, model: label,
    meters: detailMeters(t), last: detailLast(t), more: moreText,
  }
  // What goes, in order: `last` and `+N more` first, then the spend, the tools and the context
  // (from the right), then `last`'s room at all, then the model and the provider's name.
  const variants: DetailParts[] = [{ ...base }]
  const steps: ((p: DetailParts) => DetailParts)[] = [
    (p) => ({ ...p, more: '' }),
    (p) => ({ ...p, last: '' }),
    (p) => ({ ...p, meters: p.meters.slice(0, -1) }),
    (p) => ({ ...p, meters: p.meters.slice(0, -1) }),
    (p) => ({ ...p, meters: [] }),
    (p) => ({ ...p, model: '' }),
    (p) => ({ ...p, where: whereShort }),
    (p) => ({ ...p, where: '' }),
    (p) => ({ ...p, stage: '' }),
  ]
  for (const step of steps) {
    const next = step(variants.at(-1)!)
    if (partsWidth(next) < partsWidth(variants.at(-1)!)) variants.push(next)
  }
  // a task whose name alone outgrows the row (beyond `DETAIL_MIN_COLS` only with a long name):
  // its one part, as fitLine cuts it
  const pick = variants.find((v) => partsWidth(v) <= cols) ?? {
    ...base, last: '', meters: [], model: '', where: '', stage: '', more: '',
    name: clip(t.name, Math.max(1, cols - plainWidth(glyph) - 3)),
  }
  const seg = (text: string, ansi: string): Segment => ({ plain: text, ansi: text ? ansi : '' })
  const segs = [
    seg(pick.glyph, `${pick.col}${pick.glyph}${RESET}`),
    seg(pick.name, `${BOLD}${pick.name}${RESET}`),
    seg(pick.stage, `${pick.col}${pick.stage}${RESET}`),
    seg(pick.where, `${DIM}${pick.where}${RESET}`),
    seg(pick.model, `${DIM}${pick.model}${RESET}`),
    ...pick.meters.map((m) => seg(m, `${DIM}${m}${RESET}`)),
    seg(pick.last, `${DIM}${pick.last}${RESET}`),
    seg(pick.more, `${DIM}${pick.more}${RESET}`),
  ].filter((s) => s.plain)
  return segs.map((s) => s.ansi).join(`${DIM} · ${RESET}`)
}

/** The live rows under line 2: at most MAX_TASK_DETAIL_LINES tasks (#2002), none on a narrow
 * terminal, the rest summed as `+N more` on the last. */
export function renderTaskDetails(openTasks: readonly PaneTask[], cols: number, nowMs: number): string[] {
  if (openTasks.length === 0 || cols < DETAIL_MIN_COLS) return []
  const shown = detailOrder(openTasks).slice(0, MAX_TASK_DETAIL_LINES)
  const more = openTasks.length - shown.length
  return shown.map((t, i) => renderDetail(t, cols, nowMs, i === shown.length - 1 ? more : 0))
}

/** One line as `agy` draws it: its cells at most ``cols``, never a newline inside. */
function fitLine(line: string, cols: number): string {
  const one = line.replace(/[\r\n]+/g, ' ')
  if (visibleWidth(one) <= cols) return one
  return `${DIM}${clip(stripAnsi(one), cols)}${RESET}`
}

export async function renderStatusLine(
  input: StatusLineInput,
  deps: StatusLineDeps = defaultStatusLineDeps(),
): Promise<string> {
  if (deps.env.WB_TASK || deps.env.WB_HEADLESS || deps.env.WB_SCHEDULE) return ''
  const cid = String(input.conversation_id ?? input.conversationId ?? '').trim()
  if (!cid || !SESSION_RE.test(cid)) return ''

  const { inMode, away } = readModesState(deps.home, cid, deps.read)
  const nowMs = deps.now()
  const taskJsonCache = new Map<string, string | undefined>()
  const readCached = (p: string): string | undefined => {
    if (p.endsWith('/task.json')) {
      if (taskJsonCache.has(p)) return taskJsonCache.get(p)
      const v = deps.read(p)
      taskJsonCache.set(p, v)
      return v
    }
    return deps.read(p)
  }
  const files: Files = { dirs: deps.dirs, read: readCached }
  const tasks = scanTasks(deps.home, nowMs, new Set(), files)
  const cwd = String(input.cwd ?? '').trim() || deps.cwd()
  const needsDirCheck = inMode && tasks.some((t) => t.session !== cid && (!t.session || t.driver === 'agy'))
  // `wb start` records realpath'd `cwd`/`repo` (#2020): resolve agy's logical `cwd` and probe the
  // mount's case-folding only when a session-less or dead-agy task needs the check, never on an ordinary render
  const paths = deps.paths ?? defaultPaths
  const realCwd = needsDirCheck ? paths.real(cwd) : cwd
  const gitRoot = needsDirCheck ? findGitRoot(realCwd, deps.exists) : { repo: '', subdir: '' }
  const here = realCwd || gitRoot.repo
  const owner = createOwnerChecker({
    env: deps.env,
    home: deps.home,
    now: nowMs,
    read: readCached,
    list: deps.list ?? defaultList,
    userHome: deps.env.HOME ?? '',
    paths,
    isPidAlive: deps.isPidAlive,
    machine: deps.machine,
    pidns: deps.pidns,
  })

  const owned = tasks.filter((t) => {
    if (!inMode && t.session !== cid) return false
    const rawSpec = readCached(join(deps.home, 'tasks', t.name, 'task.json'))
    const spec = rawSpec !== undefined
      ? json<TaskFile>(rawSpec)
      : {
          name: t.name,
          session: t.session,
          driver: t.driver ? { tool: t.driver } : null,
          cwd: t.cwd,
          repo: t.repo,
          subdir: t.subdir,
        }
    return owner.isTaskMine(spec, cid, inMode ? here : '')
  })
  const openTasks = owned.filter((t) => ACTIVE.has(t.phase) || NEEDS.has(t.phase))
  if (!inMode && openTasks.length === 0) return ''

  // Disk-cached link (`wb chat url --json`) and cap (`wb route --json`)
  const cache = readStatusCache(deps.home, deps.read)
  const prevCap = cache.cap?.value ?? null
  const wantCap = apiWorking(openTasks) || ((prevCap?.spent ?? 0) > 0 && prevCap?.cap !== null)
  const staleLink = !cache.link || nowMs - cache.link.at >= LINK_CACHE_MS
  const staleCap = wantCap && (!cache.cap || nowMs - cache.cap.at >= CAP_CACHE_MS)
  // The three independent refreshes run concurrently: `agy` kills a `statusLine` command at ~5 s
  // (`signal: killed`), which three sequential waits of 4 s, 1.5 s and 1.5 s tripped. Each waits at
  // most STATUSLINE_RUN_MS, so one render is bounded by a single timeout, however many are stale.
  const beat = (async (): Promise<void> => {
    if (!inMode || !deps.hostPid || !Number.isInteger(deps.hostPid) || deps.hostPid <= 1) return
    const run = deps.driverRun ?? (async (args, opts) => {
      const r = await deps.run(args, opts)
      return { code: r.ok ? 0 : 1, out: r.out }
    })
    const driverDeps: DriverDeps = {
      env: deps.env,
      home: deps.home,
      hostPid: deps.hostPid,
      now: deps.now,
      read: deps.read,
      writeAtomic: deps.writeAtomic,
      // `recordDriverBeat` asks for `DRIVER_RUN_MS` (4 s), sized for the hooks, not a repaint
      run: (args, opts) => run(args, { ...opts, timeout: Math.min(opts?.timeout ?? STATUSLINE_RUN_MS, STATUSLINE_RUN_MS) }),
    }
    const modelName = String(input.model?.id || input.model?.display_name || '').trim() || undefined
    await recordDriverBeat({
      conversationId: cid,
      modelName,
      cwd,
      effort: input.model?.effort,
      title: input.conversation_title,
    }, driverDeps).catch(() => false)
  })()
  // best-effort: a beat that throws before its own catch is left settled, never an unhandled rejection
  beat.catch(() => {})

  const linkFetch = staleLink
    ? deps.run(['chat', 'url', '--json'], {
      session: cid,
      cwd: cwd || undefined,
      timeout: STATUSLINE_RUN_MS,
    }).then((ran) => {
      const value = ran.ok
        ? linkOf({ code: 0, stdout: ran.out, stderr: '' })
        : linkDown(ran.out.trim().split('\n').at(-1) || 'wb chat url failed')
      return { at: nowMs, value } as NonNullable<StatusLineCache['link']>
    }, () => ({ at: nowMs, value: linkDown('wb chat url failed') }))
    : undefined

  const capFetch = staleCap
    ? deps.run(['route', '--json'], {
      session: cid,
      cwd: cwd || undefined,
      timeout: STATUSLINE_RUN_MS,
    }).then((ran) => {
      const value = ran.ok ? capOf(ran.out) : prevCap
      return { at: nowMs, value } as NonNullable<StatusLineCache['cap']>
    }, () => ({ at: nowMs, value: prevCap }))
    : undefined

  const [, nextLink, nextCap] = await Promise.all([beat, linkFetch, capFetch])
  const nextLinkEntry = nextLink ?? cache.link
  const nextCapEntry = nextCap ?? cache.cap
  // the beat's own state is written by `recordDriverBeat`: only a refreshed link or cap lands here
  if (nextLink || nextCap) {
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

  const lines = [
    renderLine1(link, cols, deep, solo, away),
    renderLine2(openTasks, cap, cols),
    ...renderTaskDetails(openTasks, cols, nowMs),
  ]
  // `agy` counts a row's cells: nothing here wraps, and never one line becomes two
  return lines.filter((l) => l !== '').map((l) => fitLine(l, cols)).join('\n')
}
