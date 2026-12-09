// Workbench's side panel for Antigravity CLI (`agy`), its own terminal program: `wb pane` (#2002).
// `agy 1.5.21` has no in-process plugin panel slot (OpenCode's TUI has one, *The OpenCode plugin*),
// so the panel runs beside it instead: a right-hand tmux split (`mode.ts` opens it on /workbench)
// or a second terminal. It shows what OpenCode's panel shows, and by the same code, never a copy:
// the opening forge splash and the apprentice are `opencode-plugin/spans.ts`'s (splash.ts's frames
// in Workbench's colours), and the Tasks view, the separator, the modeline and the apprentice's
// words are `opencode-plugin/pane-view.ts`'s and `mod/hooks/tasks.ts`'s. Only the drawing (ANSI
// truecolor on a plain terminal, this host's colours) and the keyboard are here.
//
// `renderSplashFrame` and `renderPaneFrame` are pure, so the tests hold every row without a TTY.
// Nothing runs at import: `runPane` is `wb pane`'s.
import { execFile } from 'node:child_process'
import { readFileSync } from 'node:fs'
import { join } from 'node:path'
import { PaneData, LIVE_LINES, realFiles, type Files, type Link, type Live, type PaneTask, type Tasks } from '../opencode-plugin/pane.ts'
import {
  LinkPoll, Poll, TOKEN, lineRun, modelineOf, panelRows, pixels, runOf, separator, spinAt, target, wrap,
  type Run, type Token,
} from '../opencode-plugin/pane-view.ts'
import { COLUMNS, Play, ROWS, SPLASH_MS, apprentice, splashOn, type Paint, type Span } from '../opencode-plugin/spans.ts'
import type { Run as WbRun } from '../opencode-plugin/driver.ts'
import { capRow, clip, focusOf, frameOf, printable, speechOf } from '../mod/hooks/tasks.ts'
import { FACE, MOUTH } from '../mod/hooks/apprentice.ts'
import { CLOSED, modesPlan } from '../mod/hooks/core.ts'
import { AGY as SAY, DRIVER_WHO } from '../mod/hooks/story.ts'
import { findWb, wbHome } from './wb.ts'

export const POLL_MS = 2000          // the tasks, while one is open
export const IDLE_MS = 5000          // the tasks, otherwise
export const TAIL_MS = 2000          // the followed task's transcript, read again on this timer
export const FRAME_MS = 450          // the apprentice's frame (the mod's FRAME_MS)
const HIDDEN = new Set(['activity', 'clock', 'meta', 'routed'])
// the narrowest page drawn: the width a task list's own rows are laid out at (panelRows' least)
export const MIN_COLS = 30
// The key hint on the followed task's separator: what the keyboard does on the Tasks page.
export const HINT = '↑/↓ task · d diff · j/k scroll · q quit'

// ---------------------------------------------------------------- colours

/** This host's palette: the theme tokens `pane-view.ts` styles with, as RGB. The accent is the
 * splash's bar (`splash.ts` `BAR`), so the embers land in the modeline they become. */
export const THEME: Readonly<Record<Token, number>> = {
  accent: 0xd77757, info: 0x38bdf8, success: 0x5fbf6a, warning: 0xffa630, error: 0xe5484d,
  interactive: 0x7aa2f7, base: 0xe6edf3, muted: 0x8b949e, faint: 0x545d68, added: 0x163824, removed: 0x3c191d,
}
/** The modeline's own: the accent's background, and the dark its letters take. */
export const BAR_BG = 0xd77757
export const BAR_FG = 0x11161d

const ESC = '\x1b'
const RESET = '\x1b[0m'
const BOLD = '\x1b[1m'
const DIM = '\x1b[2m'
const ITALIC = '\x1b[3m'
const UNDERLINE = '\x1b[4m'

const fg = (rgb: number) => `\x1b[38;2;${(rgb >> 16) & 255};${(rgb >> 8) & 255};${rgb & 255}m`
const bg = (rgb: number) => `\x1b[48;2;${(rgb >> 16) & 255};${(rgb >> 8) & 255};${rgb & 255}m`
// the art's own colour where it names none (`splash.ts` `DEFAULT`): the terminal's, as a user's is
const ART = THEME.base
/** A span's colour as its foreground: none is the terminal's own (`39`), never the art's (the
 * bar the embers fall into is a background, and a foreground there would ink its blank cells) */
export const fgPaint = (p: Paint): string => (p === null ? '\x1b[39m' : fg(typeof p === 'number' ? p : THEME[p.token]))
/** A span's colour as its background: none is the terminal's own (`49`). A half-block `▀` has
 * its top pixel in `fg` and its bottom in `bg`; the splash's blank bar cells are `bg` alone */
export const bgPaint = (p: Paint): string => (p === null ? '\x1b[49m' : bg(typeof p === 'number' ? p : THEME[p.token]))

/** `s`, cut to `n` columns (each code point a column, as the modeline's are). Never given styled
 * text: an escape's own characters would count as columns and be sliced as text (#2002). */
const fit = (s: string, n: number) => {
  const chars = [...s]
  return chars.length <= n ? s : n <= 0 ? '' : chars.slice(0, n).join('')
}

/** `s`, cut to `n` columns without splitting an escape sequence (a colour cut through prints as
 * text), and closed with a reset when it cut a line holding any: the colour it ended in would
 * otherwise run on into the pane's own background. The page's lines all take it; `--ascii`'s are
 * cut where they mean to be, its escapes kept. */
const clipEnd = (s: string, n: number) => {
  let shown = 0
  let closed = false
  for (let i = 0; i < s.length;) {
    if (s.startsWith(`${ESC}[`, i)) {
      const end = s.indexOf('m', i)
      if (end < 0) return closed ? s.slice(0, i) + RESET : s.slice(0, i)
      closed = true
      i = end + 1
      continue
    }
    if (shown >= n) return closed ? s.slice(0, i) + RESET : s.slice(0, i)
    const cp = s.codePointAt(i) ?? 0
    shown += 1
    i += cp > 0xffff ? 2 : 1
  }
  return s
}

/** `n` columns of `' '`, each painted `background`: the modeline's bar is the width's own */
const bar = (n: number) => `${bg(BAR_BG)}${' '.repeat(Math.max(0, n))}`

/** `text` (a run of one colour, in the ANSI it is) and, after it, that colour's spaces to `n`
 * columns: nothing of them, or none, past the width. */
function pad(text: string, colour: string, n: number): string {
  const shown = [...text.replace(/\x1b\[[0-9;]*m/g, '')].length
  return `${text}${colour}${' '.repeat(Math.max(0, n - shown))}`
}

/** One run's text in its colours and attributes: the resets only where something was set. */
function styled(r: Run): string {
  const start = `${r.fg ? fg(THEME[r.fg]) : ''}${r.bg ? bg(THEME[r.bg]) : ''}${r.bold ? BOLD : ''}`
    + `${r.dim ? DIM : ''}${r.italic ? ITALIC : ''}${r.underline ? UNDERLINE : ''}`
  return start ? `${start}${r.text}${RESET}` : r.text
}

/** A run's text broken to `width`: at its spaces in the transcript, cut in the diff, where a
 * line is a line (never folded) and the pane's own width cuts it. */
const folded = (run: Run, width: number, diff: boolean): Run[] =>
  diff ? [{ ...run, text: fit(run.text, width) }]
    : wrap(run.text || ' ', Math.max(1, width)).map(t => ({ ...run, text: t }))

// ---------------------------------------------------------------- the splash

/** `Play.frame()` (or any rows of spans) as `height` lines of 24-bit ANSI, `cols` columns each and
 * reset at the line's end: the bar the embers fall into is the pane's last row. `ascii`: nothing
 * (the flag is the page's; a splash frame is only drawn on a terminal). */
export function renderSplashFrame(rows: Span[][], cols: number, height: number, ascii = false): string[] {
  const out: string[] = []
  for (let r = 0; r < height; r++) {
    let line = ''
    let n = 0
    for (const s of rows[r] ?? []) {
      if (n >= cols) break
      const text = fit(s.text, cols - n)
      if (!text) continue
      n += [...text].length
      // a span's colours never run past it: the bar's accent is its own cells, blank ones
      line += `${fgPaint(s.fg)}${bgPaint(s.bg)}${text}${RESET}`
    }
    const full = line + fit(' ', cols - n) + RESET
    out.push(full)
  }
  return out
}

// ---------------------------------------------------------------- the page

/** Whether a conversation is in Workbench mode (`agy-modes.json` `modes`, `mode.ts`'s record and
 * `kernel`'s `modesPlan`). `session` empty (`wb pane` run in a second terminal, with no `--session`
 * from `mode.ts`): any conversation in it, else the apprentice would say it is on in a fresh
 * terminal while `/workbench-quit` long ago turned it off (#2002). */
export function agyModeOn(home: string, session: string, nowMs: number,
  read: (path: string) => string | undefined): boolean {
  let doc: unknown
  try { doc = JSON.parse(read(join(home, 'agy-modes.json')) ?? '') } catch { return false }
  const raw = doc && typeof doc === 'object' && !Array.isArray(doc) ? (doc as { modes?: unknown }).modes : undefined
  const modes: Record<string, number> = {}
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) {
    for (const [id, at] of Object.entries(raw)) if (typeof at === 'number' && Number.isFinite(at)) modes[id] = at
  }
  if (session) return modesPlan(modes, [session], nowMs, false).kept
  return Object.keys(modes).some(id => modesPlan(modes, [id], nowMs, false).kept)
}

export interface PaneFrameInput {
  readonly tasks: Tasks
  /** `wb chat url --json` as the modeline shows it (a started link asks for its URL) */
  readonly link: Link
  readonly lines: readonly { readonly s: string; readonly t: string }[]
  readonly why?: string
  readonly followed: string
  readonly picked: string
  readonly view: 'transcript' | 'diff'
  readonly rows: number
  readonly cols: number
  readonly tick: number
  /** how many rows past the newest the history is scrolled: 0 stays pinned to the tail */
  readonly scrollFromBottom: number
  /** `--ascii`: each line typed out (see `clipEnd`), never cut through an escape sequence */
  readonly ascii?: boolean
  /** a conversation is in Workbench mode (`agyModeOn`): the bubble's `more` asks for work when on,
   * how to turn it on when not (unset: on, as the panel's callers had it) */
  readonly mode?: boolean
}

export interface PaneFrame {
  readonly lines: string[]
  /** the history's rows this frame, and the most it can be scrolled: the viewer's bounds */
  readonly viewport: number
  readonly maxScroll: number
  /** the task drawn on each visible top row of the task list (`''`: a header, a blank gap or the
   * folded closed-tasks row, none of which may be followed): where a press picks (#2015) */
  readonly taskRows: readonly string[]
  /** the pane's width every line is drawn to, never more (`runPane` makes its terminal this one) */
  readonly cols: number
}

/** The Tasks page: the task list, the followed task's transcript or diff, the apprentice and
 * its bubble, the day cap, the modeline pinned to the foot; exactly `rows` lines of at most `cols`. */
export function renderPaneFrame(input: PaneFrameInput): PaneFrame {
  const { tasks: state, link, lines, followed, picked, view, rows, cols, tick, ascii } = input
  // `wb watch --json` keeps the transcript's raw escapes and `wb diff` its raw bytes, so every piece
  // of task text passes tasks.ts's `printable` before the pane's own styling: an agent's OSC 52 or
  // `ESC[2J` never reaches the user's terminal (#2012, #2013)
  const list = state.tasks.map(t => ({
    ...t, last: printable(t.last), label: printable(t.label), model: printable(t.model), provider: printable(t.provider),
  }))
  const said = (s: string) => printable(lines.find(l => l.s === s)?.t ?? '')

  const out: string[] = []
  // exactly `cols`: a row cut at this pane's width is closed with its reset (`clipEnd`), so no
  // colour it ended in runs on into the line under it (80 columns of one `bg` tipped the TUI,
  // 2026-12-08)
  const push = (s: string) => out.push(clipEnd(s, cols))

  // 1. the task list, capped so the stage below it keeps its rows: the panel's own, each colour
  // run no wider than the pane, with the row's text then out to its right edge as a TUI's is
  const head = panelRows(list, Math.max(MIN_COLS, cols), rows, state.now, followed)
  const capRows = Math.max(3, Math.floor(rows / 2))
  const listed = head.slice(0, capRows)
  for (const r of listed) {
    const last = r.runs[r.runs.length - 1]
    // a row whose last run is coloured ends a plain space over the pane's edge, the terminal's own
    push(r.runs.map(run => styled({ ...run, text: fit(run.text, cols) })).join('') + (last?.fg || last?.bg ? ' ' : ''))
  }

  // the foot's own rows, known before the middle takes what is left
  const speech = speechOf(focusOf(list, followed, picked), said('activity'), list, input.mode ?? true, DRIVER_WHO.agy, 'agy')
  const pix = pixels(rows, cols)
  const stage = pix ? ROWS : 1
  const cap = state.cap ? capRow(list, state.cap.spent, state.cap.cap, cols, undefined, state.cap.est) : null
  const ml = modelineOf(link, cols, state.deep === true, state.solo === true)
  const foot = stage + (cap ? 1 : 0) + 1 + ml.rows.length
  const body = Math.max(0, rows - listed.length - foot)

  // 2. the followed task: the separator, its own rows, then the history, sticky at its end
  const middle: string[] = []
  let history: string[] = []
  const focus = focusOf(list, followed, picked)
  if (focus) {
    const sep = separator(focus.name, view, cols)
    middle.push(HINT.length + 3 <= cols
      ? sep.slice(0, cols - HINT.length - 2).padEnd(Math.max(0, cols - HINT.length - 1)) + fit(`${DIM}${HINT}${RESET}`, HINT.length)
      : sep)
    for (const said1 of [said('meta'), said('routed')].filter(Boolean)) middle.push(`${DIM}${fit(said1, cols)}${RESET}`)
    if (input.why) middle.push(`${fg(THEME.error)}${fit(printable(input.why).replace(/\s+/g, ' '), cols)}${RESET}`)
    history = lines.filter(l => !HIDDEN.has(l.s))
      .flatMap(l => folded(lineRun({ s: l.s, t: printable(l.t) }), cols, view === 'diff').map(styled))
  }
  const room = Math.max(0, body - middle.length)
  const maxScroll = Math.max(0, history.length - room)
  const at = Math.min(input.scrollFromBottom, maxScroll)
  for (const s of middle.slice(0, room)) out.push(s)
  for (let i = 0; i < room; i++) push(history[history.length - room - at + i] ?? ' ')

  // 3. the apprentice beside its bubble, or its face on the line
  if (pix) {
    // a cell is two pixels, its top over its bottom, as `splash.ts` draws it: the `▀` block's top
    // in the foreground and its bottom in the background, and a space, a cell of two gaps, the
    // bottom pixel's alone, the terminal's own when it has none. Every span closes with its reset,
    // so a row's last colours are not the next row's. The bubble starts beside the jaw
    // (apprentice.ts MOUTH), its tail's usual place
    const grid = apprentice(frameOf(speech.pose, tick)).map(row => pad(row
      .map(({ text, fg: top, bg: bottom }) => `${fgPaint(top)}${bgPaint(bottom)}${text}`)
      .join('') + RESET, '', COLUMNS))
    // the text between the bubble's edges: the pane, less the apprentice, its two breath columns and
    // the box's four (its edges, its spaces), so the box is `cols` wide exactly
    const inner = Math.max(1, cols - COLUMNS - 6)
    const busy = (speech.pose === 'work' || speech.pose === 'think') && !!said('activity')
    const say = wrap(`${busy ? `${spinAt(state.now)} ` : ''}${speech.say}`, inner, Math.max(1, ROWS - 2))
    const more = wrap([speech.more, focus?.name === followed ? said('clock') : ''].filter(Boolean).join(' · '),
      inner, Math.max(0, ROWS - 2 - say.length))
    const colour = TOKEN[speech.color] ? THEME[TOKEN[speech.color]!] : THEME.base
    // the bubble in its colour, its corner cells too (`frameCells` over the terminal's own
    // `DEFAULT`), so its edge meets the jaw and the art keeps its colours. Two columns are the
    // apprentice's own breath: a bubble that began at its tail would cover the hand. The text is
    // cut and padded while still plain (`fit` counts a code point as a column: an escape in it
    // would be sliced as text), then wrapped in its colours (#2002)
    const edge = fg(colour)
    const border = (l: string, r: string) => `${edge}${l}${'─'.repeat(inner + 2)}${r}${RESET}`
    const inside = (plainText: string, textStyle: string) => {
      const cell = fit(plainText, inner)
      const padded = cell + ' '.repeat(Math.max(0, inner - [...cell].length))
      return `${edge}│ ${RESET}${textStyle}${padded}${RESET}${edge} │${RESET}`
    }
    const box: string[] = [border('╭', '╮'), ...say.map(t => inside(t, `${BOLD}${edge}`)), ...more.map(t => inside(t, DIM)), border('╰', '╯')]
    // a 1–2 line bubble sits at the jaw; a taller one rises so its bottom (its `╰`) still lands on
    // the apprentice's last row: rows past it were never drawn (#2002)
    const boxTop = Math.max(0, Math.min(MOUTH - 1, ROWS - box.length))
    // a cell is a column: the apprentice's, then its two, each later line from its own left edge.
    // Neither is ever cut: `runPane` draws 30 columns and more.
    // the bubble's `cols` start at the apprentice's breath and end at the pane's edge, every line
    for (let i = 0; i < ROWS; i++) {
      const left = pad(grid[i] ?? '', fg(ART), COLUMNS)
      const at = i - boxTop
      out.push(at >= 0 && at < box.length ? `${left}  ${box[at]}` : `${left}  `)
    }
  } else {
    const face = FACE[speech.pose]
    push(`${fg(TOKEN[speech.color] ? THEME[TOKEN[speech.color]!] : THEME.base)}${face} ${BOLD}${clip(speech.say, Math.max(0, cols - [...face].length - 1))}${RESET}`)
  }

  // 4. the API day cap, only while an API task works
  if (cap) push(cap.map(styled).join(''))

  // 5. the modeline at the foot: the accent's bar across the whole width, bold dark letters, each
  // row padded out in its own background: a background is only as wide as the cells it paints
  const barText = fit(` ${ml.bar}`, cols)
  out.push(`${bg(BAR_BG)}${BOLD}${fg(BAR_FG)}${barText}${bar(cols - [...barText].length)}${RESET}`)
  for (const r of ml.rows) {
    const text = fit(r, cols)
    out.push(`${bg(BAR_BG)}${fg(BAR_FG)}${text}${bar(cols - [...text].length)}${RESET}`)
  }

  // exactly `rows`: a frame taller than the pane keeps its foot (the modeline); a shorter one is
  // filled with blank rows — under the middle while it has room, the rest above the foot, pushing
  // the apprentice and the modeline to the bottom
  const kept = out.length > rows ? [...out.slice(0, Math.max(0, rows - foot)), ...out.slice(out.length - foot)] : out
  while (kept.length < rows) kept.splice(Math.min(listed.length + middle.length, kept.length - foot), 0, ' ')
  // the pane's own rows and width: its lines never wider, and closed with a reset where cut
  const shown = kept.slice(0, rows).map(l => clipEnd(l, cols))
  const taskRows = listed.slice(0, Math.max(0, rows - foot)).map(r => r.task)
  return { lines: shown, viewport: room, maxScroll, cols, taskRows }
}

// ---------------------------------------------------------------- the runner

export interface PaneDeps {
  readonly env: Record<string, string | undefined>
  readonly home: string
  readonly now: () => number
  readonly run: WbRun
  /** the task files (the real ones; the tests' own, as `PaneData` takes them) */
  readonly files?: Files
  readonly write: (s: string) => void
  readonly stderr: (s: string) => void
  /** stdin's bytes as they come (one listener) */
  readonly input: (listener: (chunk: string) => void) => void
  readonly isTTY: () => boolean
  readonly size: () => { readonly cols: number; readonly rows: number }
  readonly rawMode: (on: boolean) => void
  readonly onResize: (listener: () => void) => void
  readonly onSignal: (listener: () => void) => void
  /** splash.json (the web app's Settings' switch, `wb splash on|off`) */
  readonly splash: () => boolean
}

function argOf(argv: readonly string[], flag: string): string {
  const i = argv.indexOf(flag)
  return i >= 0 ? String(argv[i + 1] ?? '') : ''
}

/** The real terminal and wb. wb is the package's own (else `PATH`'s), its calls run with every
 * host's mark stripped (`sessionRunner`'s rule, `wb.ts`), as the user's own terminal: `wb route`,
 * `wb watch`, `wb diff` and `wb chat url` run cleanly so, and nothing in the environment can say
 * otherwise (a mark of wb's own would let any model masquerade as the user, store.caller_kind). */
export function defaultPaneDeps(argv: readonly string[], env: Record<string, string | undefined> = process.env,
  over: Partial<PaneDeps> = {}): PaneDeps {
  const cwd = argOf(argv, '--cwd') || process.cwd()
  const child: Record<string, string> = Object.fromEntries(
    Object.entries(env).filter((e): e is [string, string] => typeof e[1] === 'string'))
  for (const k of ['CLAUDECODE', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID', 'OPENCODE', 'OPENCODE_SESSION_ID', 'WB_TASK',
    'ANTIGRAVITY_CLI_ALIAS', 'ANTIGRAVITY_AGENT', 'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA', 'AI_AGENT', 'AGENT']) {
    delete child[k]
  }
  const run: WbRun = (args) => new Promise(done => {
    const wb = findWb({}, child).wb
    try {
      execFile(wb, [...args], { env: child, cwd, timeout: TAIL_MS * 10, maxBuffer: 1 << 22 },
        (err, stdout, stderr) => done({ code: err ? 1 : 0, stdout: String(stdout ?? ''), stderr: String(stderr ?? '') }))
    } catch (e) { // a wb that can't be started is a read that failed, as the panel's readers take it
      done({ code: 1, stdout: '', stderr: String(e) })
    }
  })
  return {
    env,
    home: wbHome(env, cwd),
    now: Date.now,
    run,
    write: s => { process.stdout.write(s) },
    stderr: s => { process.stderr.write(s) },
    input: listener => {
      process.stdin.setEncoding?.('utf8')
      process.stdin.on('data', chunk => { if (typeof chunk === 'string') listener(chunk) })
      process.stdin.resume()
    },
    isTTY: () => process.stdout.isTTY === true,
    size: () => ({ cols: process.stdout.columns ?? 80, rows: process.stdout.rows ?? 24 }),
    rawMode: on => { process.stdin.setRawMode?.(on) },
    onResize: listener => {
      process.on('SIGWINCH', listener)
      process.stdout.on?.('resize', listener)
    },
    onSignal: listener => {
      for (const sig of ['SIGINT', 'SIGTERM', 'SIGHUP'] as const) process.on(sig, listener)
    },
    splash: () => splashOn(() => readFileSync(join(wbHome(env, cwd), 'splash.json'), 'utf8')),
    ...over,
  }
}

/** `wb pane`'s flags; null for one it doesn't take (the caller names them). */
function flagsOf(argv: readonly string[]) {
  const out = { task: '', session: '', cwd: '', noSplash: false, once: false, ascii: false, cols: 0, rows: 0 }
  for (let i = 0; i < argv.length; i++) {
    const next = () => String(argv[++i] ?? '')
    switch (argv[i]!) {
      case '--task': out.task = next(); break
      case '--session': out.session = next(); break
      case '--cwd': out.cwd = next(); break
      case '--no-splash': out.noSplash = true; break
      case '--once': out.once = true; break
      case '--ascii': out.ascii = true; break
      case '--cols': out.cols = Number(next()) || 0; break
      case '--rows': out.rows = Number(next()) || 0; break
      default: return null
    }
  }
  return out
}

/** The two sequences every exit writes: the alternate screen taken with the cursor hidden, and
 * given back with its colours reset (an error draws nothing outside the alternate screen). Each
 * also turns SGR mouse reporting on (`?1000h` the presses, `?1006h` their SGR form) and off
 * (`?1006l`, `?1000l`, before its colours and the alternate screen): the wheel scrolls and a
 * click follows a task (#2015). */
export const ENTER = '\x1b[?1049h\x1b[?25l\x1b[?1000h\x1b[?1006h'
export const LEAVE = '\x1b[?1006l\x1b[?1000l\x1b[0m\x1b[?25h\x1b[?1049l'
/** How many history rows one wheel notch scrolls (#2015). */
export const WHEEL_ROWS = 3

const anyOpen = (t: Tasks | null) => !!t && t.tasks.some(x => !CLOSED.has(x.phase))

/** `--once`: the Tasks page read once, printed, the terminal never taken: one screen for a test,
 * or a look at what the panel says without watching it. */
async function once(data: PaneData, task: string, session: string, size: { cols: number; rows: number }, deps: PaneDeps,
  ascii = false): Promise<number> {
  const state = await data.tasks()
  const link = await data.chatLink()
  const focus = focusOf(state.tasks, task, '')
  const read = focus ? await data.transcript(focus.name) : null
  const frame = renderPaneFrame({
    tasks: state, link, lines: read?.lines ?? [], ...(read?.why ? { why: read.why } : {}),
    followed: focus?.name ?? task, picked: task, view: 'transcript', rows: size.rows, cols: size.cols, tick: 0,
    scrollFromBottom: 0, ascii,
    mode: agyModeOn(deps.home, session, deps.now(), p => (deps.files ?? realFiles).read(p)),
  })
  deps.write(frame.lines.join('\n') + '\n')
  return 0
}

/** `wb pane`: the splash, then the Tasks page, live, until `q`. 0 when it ended, 2 without a
 * terminal (`--once` needs none) or for a flag wb pane doesn't take. `--once`: one frame,
 * printed, the terminal never taken. */
export async function runPane(argv: readonly string[], over: Partial<PaneDeps> = {}): Promise<number> {
  const flags = flagsOf(argv)
  if (!flags) {
    ;(over.stderr ?? (s => { process.stderr.write(s) }))('wb pane: flags: --task <name>, --no-splash, --once\n')
    return 2
  }
  const deps = defaultPaneDeps(argv, over.env ?? process.env, over)
  if (!deps.isTTY() && !flags.once) {
    deps.stderr('wb pane: needs a terminal (run `wb pane` in a second terminal, or run agy inside tmux)\n')
    return 2
  }
  // --cols/--rows stand in for a terminal's, so --once (and a pty-less test) draws a known size
  // the page's least size is the TUI panel's (30 columns, a few rows): under it a line cut in a
  // colour breaks, the escape it cut through wrapping as text
  const given = flags.cols > 0 || flags.rows > 0
  const size = () => ({
    cols: Math.max(MIN_COLS, flags.cols > 0 ? flags.cols : given ? 80 : deps.size().cols),
    rows: Math.max(1, flags.rows > 0 ? flags.rows : given ? 24 : deps.size().rows),
  })
  const data = new PaneData(deps.home, deps.run, deps.now, deps.files)
  if (flags.once) return once(data, flags.task, flags.session, size(), deps, flags.ascii)

  // the page's state, read by the polls and the keys, drawn on every tick or change
  let state: Tasks | null = null
  let capOpen = false // the day cap's row may show, so the splash lands above it (target)
  let link: Link = { state: 'checking' }
  let live: Live | null = null
  let followed = flags.task
  let picked = flags.task
  let view: 'transcript' | 'diff' = 'transcript'
  let scroll = 0
  let viewport = 0
  let maxScroll = 0
  let taskRows: readonly string[] = [] // the task list's top rows, as last drawn (#2015)
  let tick = 0
  let playing = false
  let done = false
  let wrote = ''

  // The whole screen, from the cursor home, every line ending with a reset and a clear to its
  // right (so nothing of a longer line before it stays); no scroll, the frame is the pane's rows
  // exactly. `?2026` holds the terminal's update until the last line: one frame drawn, not `rows`.
  const DRAW = '\x1b[?2026h\x1b[H'
  const END = '\x1b[?2026l'
  const draw = () => {
    if (done) return
    const { cols, rows } = size()
    if (playing) {
      // the splash is the pane's width exactly (every cell painted, its line reset): no codes cut
      const frame = play.frame()
      if (frame) deps.write(DRAW + renderSplashFrame(frame, cols, rows).map(l => l + RESET + '\x1b[K').join('\r\n') + END)
      return
    }
    if (!state) return
    const frame = renderPaneFrame({
      tasks: state, link, lines: live?.lines ?? [], ...(live?.why ? { why: live.why } : {}),
      followed, picked, view, rows, cols, tick, scrollFromBottom: scroll,
      mode: agyModeOn(deps.home, flags.session, deps.now(), p => (deps.files ?? realFiles).read(p)),
    })
    viewport = frame.viewport
    maxScroll = frame.maxScroll
    taskRows = frame.taskRows
    scroll = Math.min(scroll, maxScroll)
    const next = frame.lines.join('\n')
    if (next === wrote) return // an unchanged tick writes nothing
    wrote = next
    deps.write(DRAW + frame.lines.map(l => l + RESET + '\x1b[K').join('\r\n') + END)
  }

  // the transcript or diff of the followed task: a read on a timer, generation-guarded, so an
  // answer to a task the user left, or a diff asked for after a transcript, never covers another
  let gen = 0
  let tailTimer: unknown
  const tail = async () => {
    const mine = ++gen
    const focus = focusOf(state?.tasks ?? [], followed, picked)
    if (focus) {
      try {
        const got = view === 'diff' ? await data.diff(focus.name) : await data.transcript(focus.name)
        if (mine === gen && !done) {
          live = got
          if (!followed) { followed = focus.name; picked = focus.name }
          draw()
        }
      } catch { /* the read failed: the last one stands, and the next tick asks again */ }
    } else if (live) { live = null; draw() }
    if (!done && mine === gen) tailTimer = setTimeout(() => void tail(), TAIL_MS)
  }
  const readNow = () => {
    if (tailTimer !== undefined) clearTimeout(tailTimer as ReturnType<typeof setTimeout>)
    tailTimer = undefined
    void tail()
  }

  const loop = new Poll(() => data.tasks(), t => {
    state = t
    capOpen = !!t.cap
    if (anyOpen(t)) void readNow()
    draw()
  }, () => (anyOpen(state) ? POLL_MS : IDLE_MS))
  const links = new LinkPoll(() => data.chatLink(), l => { link = l; draw() }, () => !done)

  const resize = () => {
    if (playing) play.fit(size().cols, size().rows, target(size().rows, size().cols, link, capOpen))
    else wrote = ''
    draw()
  }

  const play = new Play()
  let splashTimer: ReturnType<typeof setInterval> | undefined
  const frames = setInterval(() => { tick += 1; draw() }, FRAME_MS)
  const quit = (code: number) => {
    if (done) return
    done = true
    loop.stop()
    links.stop()
    if (tailTimer !== undefined) clearTimeout(tailTimer as ReturnType<typeof setTimeout>)
    gen++
    clearInterval(frames)
    if (splashTimer !== undefined) clearInterval(splashTimer)
    try { deps.write(LEAVE) } catch { /* the terminal went */ }
    deps.rawMode(false)
    process.exitCode = code
  }
  // the terminal given back however this ends, a signal or a throw too
  deps.onSignal(() => quit(0))
  deps.onResize(resize)

  const pick = (next: number) => {
    const list = state?.tasks ?? []
    const t = list[(next + list.length) % list.length]
    if (list.length && t) { picked = t.name; followed = t.name }
    view = 'transcript'; scroll = 0; live = null; wrote = ''
    readNow()
    draw()
  }
  const key = (k: string) => {
    if (playing) {
      if (k === 'q' || k === '\x03') return quit(0)
      // any other key skips the splash, to the Tasks page
      playing = false
      play.end()
      if (splashTimer !== undefined) { clearInterval(splashTimer); splashTimer = undefined }
      wrote = ''
      return draw()
    }
    const list = state?.tasks ?? []
    const at = Math.max(0, list.findIndex(t => t.name === picked))
    const half = Math.max(1, Math.floor(viewport / 2))
    const to = (n: number) => { scroll = n; wrote = ''; draw() }
    switch (k) {
      case 'q': case '\x03': return quit(0)
      case '\x1b[A': case 'p': case '[': return pick(at - 1)
      case '\x1b[B': case 'n': case ']': case '\t': return pick(list.length ? at + 1 : 0)
      case 'd':
        view = view === 'diff' ? 'transcript' : 'diff'; scroll = 0; live = null; wrote = ''
        return readNow()
      case 'k': return to(Math.min(scroll + 1, maxScroll))
      case 'j': return to(Math.max(0, scroll - 1))
      case '\x1b[5~': case 'u': case '\x15': return to(Math.min(scroll + half, maxScroll))
      case '\x1b[6~': case '\x04': case ' ': return to(Math.max(0, scroll - half))
      case 'g': case '\x1b[H': return to(maxScroll)
      case 'G': case '\x1b[F': return to(0)
    }
  }

  deps.write(ENTER)
  deps.rawMode(true)
  // stdin's chunks, read left to right: a mouse report (SGR or X10) is the pane's own — the wheel
  // scrolls, a press on a task row follows it — and never a key (a report holding `'q'` quit the
  // pane before, #2015); every other key goes to `key` as it comes
  deps.input(chunk => {
    for (let i = 0; i < chunk.length;) {
      const mouse = /^\x1b\[<(\d+);(\d+);(\d+)([Mm])/.exec(chunk.slice(i))
      if (mouse) {
        const b = Number(mouse[1])
        const y = Number(mouse[3]) // 1-based screen row
        const kind = mouse[4]
        i += mouse[0].length
        // a release, the splash (never quit or acted on) and motion or drag (a held click) are
        // no press of the user's
        if (kind === 'm' || playing || (b & 32) !== 0) continue
        if (kind === 'M' && (b & 64) !== 0) {
          // the wheel: notch up is button 0, notch down 1, modifiers in the higher bits
          if ((b & 3) === 0) scroll = Math.min(scroll + WHEEL_ROWS, maxScroll)
          else if ((b & 3) === 1) scroll = Math.max(0, scroll - WHEEL_ROWS)
          else continue
          wrote = ''
          draw()
          continue
        }
        // a left press: the row it lands on, while that row lists a task, is followed
        const name = kind === 'M' && (b & 195) === 0 && y >= 1 ? (taskRows[y - 1] ?? '') : ''
        if (name) {
          const idx = (state?.tasks ?? []).findIndex(t => t.name === name)
          if (idx >= 0) pick(idx)
        }
        continue
      }
      // any other report, X10's three bytes (`ESC [ M`, then column, row and button, each `32`
      // over the byte: `'q'` is one at column 81, or one cut short) or a malformed/cut-short SGR
      // one (`ESC [ < …`), is consumed whole, never read as a key
      const x10 = /^\x1b\[M[\s\S]{0,3}/.exec(chunk.slice(i))
      if (x10) { i += x10[0].length; continue }
      const other = /^\x1b\[<[^\x1b]*?(?:[A-Za-z~]|$)/.exec(chunk.slice(i))
      if (other) { i += other[0].length; continue }
      const esc = /^\x1b\[[0-9;]*[A-Za-z~]/.exec(chunk.slice(i))
      if (esc) { i += esc[0].length; key(esc[0]); continue }
      if (/^\x1bO[A-Za-z]/.test(chunk.slice(i))) { i += 3; key(chunk.slice(i - 3, i)); continue }
      if (chunk[i] === '\x1b') { i += 1; key('\x1b'); continue }
      const cp = chunk.codePointAt(i) ?? 0
      const ch = String.fromCodePoint(cp)
      i += ch.length
      key(ch)
    }
  })
  await loop.now()
  void links.want()
  if (!flags.noSplash && deps.splash() && play.fit(size().cols, size().rows, target(size().rows, size().cols, link, capOpen))) {
    playing = true
    splashTimer = setInterval(() => {
      if (!play.step()) {
        playing = false
        if (splashTimer !== undefined) { clearInterval(splashTimer); splashTimer = undefined }
        wrote = ''
      }
      draw()
    }, SPLASH_MS)
  }
  // until q (or a signal), there being no other way out
  await new Promise<void>(resolve => { const wait = () => { if (done) resolve(); else setTimeout(wait, 500) }; wait() })
  return process.exitCode ?? 0
}

export type { PaneTask, Tasks, Live, Link }
export { LIVE_LINES }
