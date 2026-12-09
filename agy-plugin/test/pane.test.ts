import { expect, test } from 'bun:test'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { Play } from '../../opencode-plugin/spans.ts'
import { panelRows, target } from '../../opencode-plugin/pane-view.ts'
import { PaneData, type Files, type PaneTask } from '../../opencode-plugin/pane.ts'
import type { Run } from '../../opencode-plugin/driver.ts'
import { FACE } from '../../mod/hooks/apprentice.ts'
import { focusOf } from '../../mod/hooks/tasks.ts'
import { agyModeOn, defaultPaneDeps, ENTER, LEAVE, renderPaneFrame, renderSplashFrame, runPane, THEME, type PaneDeps } from '../pane.ts'

// `wb pane`, Workbench's own side panel for agy (#2002), under Bun: `bun test agy-plugin/test`.
// The page is drawn without a terminal, so the tests hold each frame's rows, the keyboard's moves
// and the runner's refusal; the real terminal (its alternate screen) is tests/test_agy_plugin.py's.

const ESC = String.fromCharCode(27)
// the visible characters of a line: each `\x1b[…m` gone, whatever carries it
const strip = (s: string): string => {
  let out = ''
  for (let i = 0; i < s.length;) {
    if (s.startsWith(`${ESC}[`, i)) {
      const end = s.indexOf('m', i)
      if (end < 0) break
      i = end + 1
      continue
    }
    out += s[i]!
    i += 1
  }
  return out
}
const width = (s: string) => [...strip(s)].length
// `s` cut to `n` visible columns, an escape sequence never split (pane.ts `clipEnd`)
const clipEnd = (s: string, n: number): string => {
  let shown = 0
  for (let i = 0; i < s.length;) {
    if (s.startsWith(`${ESC}[`, i)) {
      const end = s.indexOf('m', i)
      if (end < 0) return s.slice(0, i)
      i = end + 1
      continue
    }
    if (shown >= n) return s.slice(0, i)
    shown += 1
    i += 1
  }
  return s
}
const plain = (lines: readonly string[]) => lines.map(strip)
const NOW = 1_800_000_000_000
const HOME = '/state'

const task = (name: string, phase = 'running', more: Partial<PaneTask> = {}): PaneTask => ({
  name, phase, round: 1, model: 'gpu/m', label: 'm', via: 'gpu', role: 'trivial', provider: '', tests: null,
  last: 'Writing x', createdAt: NOW - 600_000, updatedAt: NOW - 60_000, recent: [], parked: false,
  group: '', cards: [], tools: 0, tokOut: 0, ctxUsed: 0, window: 0, freshAt: null, autoFixes: 0, autoFixMax: 2,
  roundFor: '', reviews: 0, steps: 0, activeS: 0, roundStartedAt: 0, typicalMin: 0, typicalN: 0, lateMin: 0, spend: null,
  session: '', driver: 'agy', cwd: '/p', repo: '/p', subdir: '', ...more,
})
const TASKS = { now: NOW, home: HOME, cap: null, tasks: [task('fix-it'), task('agy-one', 'review', { tests: 'pass' })] }
const LINES = [
  { s: 'meta', t: 'round 1 · agy' },
  { s: 'routed', t: 'acme/coder-pro' },
  { s: 'claude', t: 'A line from the driver.' },
  { s: 'agent', t: 'Working on the fix: the tests come first, then the code.' },
  { s: 'activity', t: 'Writing x' },
  { s: 'tool', t: 'edit x.py' },
  ...Array.from({ length: 40 }, (_, i) => ({ s: 'out', t: `line ${i}` })),
  { s: 'clock', t: '2m' },
]
const LINK = { state: 'up' as const, url: 'http://localhost:8090/#token=abc' }
const frame = (over: Partial<Parameters<typeof renderPaneFrame>[0]> = {}) => renderPaneFrame({
  tasks: TASKS, link: LINK, lines: LINES, followed: 'fix-it', picked: '', view: 'transcript', rows: 28, cols: 80, tick: 0,
  scrollFromBottom: 0, ...over,
})
const ACCENT_BG = `${ESC}[48;2;215;119;87m`

test('the splash forges WORKBENCH at 60x24, its embers landing on the bottom bar', () => {
  // the pane's target for that size: the stage over the bar, the bar the last row
  const play = new Play()
  expect(play.fit(60, 24, target(24, 60, LINK, false))).toBe(true)
  let inked = 0
  let last: string[] = []
  for (; ;) {
    const rows = play.frame()
    if (!rows) break
    last = renderSplashFrame(rows, 60, 24)
    expect(last).toHaveLength(24)
    for (const l of last) expect(width(l)).toBe(60)
    inked = Math.max(inked, rows.flat().filter(s => s.text.trim()).length)
    if (!play.step()) break
  }
  expect(inked).toBeGreaterThan(200) // the workshop, the words, the apprentice's walk
  // the words fell into the bar: its last row is the theme's accent as a background, its cells
  // see-through in the foreground (the bar is painted, its blanks inked by no `38;2` of its own)
  expect(last[23]).toContain(ACCENT_BG)
  expect(last[23]).not.toContain(`[38;2;215;119;87m`)
  expect(strip(last[23]!).trim()).toBe('')
  expect(strip(last[23]!)).toHaveLength(60)
})

test('the page: the tasks, the followed task\'s separator and transcript, the apprentice beside its bubble, the modeline', () => {
  const f = frame()
  expect(f.lines).toHaveLength(28)
  for (const l of f.lines) expect(width(l)).toBeLessThanOrEqual(80 + 2) // the modeline's last row
  const text = plain(f.lines)
  // 1. the task list: the panel's own rows first, as its runs draw them, cut to the pane's width
  // (`cols`; the rows know 30 columns at least)
  const rows = panelRows([...TASKS.tasks], 80, 28, NOW, 'fix-it').slice(0, 14)
  const cut = (s: string) => clipEnd(s, 80)
  expect(text.slice(0, rows.length).map(l => l.trimEnd()))
    .toEqual(rows.map(r => cut(r.runs.map(run => run.text).join('')).trimEnd()))
  expect(text[0]).toContain('✻ fix-it')
  expect(text[0]).toContain('fix-it')
  // 2. then the followed task: its separator and the keys, its meta and routed rows, its history
  const at = text.findIndex(l => l.startsWith('── fix-it · transcript'))
  expect(at).toBe(rows.length)
  expect(text[at]).toContain('↑/↓ task · d diff · j/k scroll · q')
  expect(text[at + 1]).toBe('round 1 · agy')
  expect(text[at + 2]).toBe('acme/coder-pro')
  expect(text[at + 3]).toBe('line 25') // the history's tail under the meta, its top of 52 rows
  // sticky at its end: the newest line last, the activity and the clock kept for the bubble
  expect(text).toContain('line 39')
  expect(text.some(l => l === 'Writing x')).toBe(false)
  expect(text.filter(l => l.includes('2m'))).toHaveLength(1) // the bubble's more, not the history
  // 3. the apprentice's pixels, its bubble from the jaw: the story's words, never Claude Code's
  const box = f.lines.findIndex(l => l.includes('╭') && l.includes('─'))
  expect(box).toBe(23) // a bubble of two rows sits at MOUTH - 1 (2): its top, then its bottom at 25
  expect(text[box + 1]).toContain('│ ✻ Writing x')
  expect(text[box + 2]).toContain('│ 2m')
  expect(f.lines[box]).toContain('╭') // its top, and its bottom on the last row of the
  expect(f.lines[box]).toContain('─'.repeat(20))
  expect(text[box + 3]).toContain('╰') // apprentice's grid, never cut (#2002)
  expect(text.join('\n')).not.toContain("Claude's")
  // 4. no API task works: no cap row
  expect(text.some(l => l.startsWith('API today'))).toBe(false)
  // 5. the modeline, the accent's bar across the whole foot
  expect(text[27]!.trim()).toBe('[•_•] Workbench - http://localhost:8090/#token=abc')
  expect(f.lines[27]!.startsWith(ACCENT_BG)).toBe(true)
  expect(text[27]).toHaveLength(80)
  expect(f.lines[27]!.endsWith(`${ESC}[0m`)).toBe(true) // its bar to the last column, then the reset
  expect(f.lines[27]).toMatch(/abc\x1b\[48;2;215;119;87m +\x1b\[0m$/) // padded out in its own background
  // every line is within the pane: none of the slack a terminal was widened by before the fact
  expect(f.cols).toBe(80)
  for (const l of f.lines) expect(width(l)).toBeLessThanOrEqual(80)
  // the halves: a `▀` has its top pixel in the foreground and its bottom in the background, and the
  // apprentice's rows reset before the next one (see the test under, for the bar of the splash)
  const ink = f.lines.find(l => l.includes('▀')) ?? f.lines.find(l => l.includes('█'))
  if (ink) expect(ink).toMatch(/\x1b\[38;2;\d+;\d+;\d+m\x1b\[48;2;\d+;\d+;\d+m(?:▀|█)/)
})

test('the apprentice\'s half blocks say each pixel in its own half and reset transparent space backgrounds (no bleed)', () => {
  const f = frame({ rows: 28, cols: 80 })
  // Apprentice occupies rows 21..26 (6 rows above the modeline at 27). Walk ANSI runs on those
  // rows across the first 16 columns and verify every transparent `' '` cell inside the sprite
  // runs with default background (`49m`), never bleeding a prior `48;2;...` pixel background.
  for (const row of f.lines.slice(21, 27)) {
    let col = 0
    let bg = '49'
    for (let i = 0; i < row.length && col < 16;) {
      if (row.startsWith(`${ESC}[`, i)) {
        const end = row.indexOf('m', i)
        const code = row.slice(i + 2, end)
        if (code === '0' || code === '49') bg = '49'
        else if (code.startsWith('48;2;')) bg = code
        i = end + 1
        continue
      }
      if (row[i] === ' ') expect(bg).toBe('49')
      col += 1
      i += 1
    }
  }
})

test('scrolled up the history holds its offset, clamped to the rows there are', () => {
  const at = (lines: string[], line: string) => plain(lines).findIndex(l => l.trimEnd() === line)
  // a history longer than the pane, so there is somewhere to scroll: kept lines 0-59
  const many = frame({ lines: Array.from({ length: 60 }, (_, i) => ({ s: 'out', t: `n${i}` })) })
  expect(many.viewport).toBeGreaterThan(4)
  expect(many.maxScroll).toBe(60 - many.viewport)
  expect(at(many.lines, 'n59')).toBeGreaterThan(-1)
  expect(at(many.lines, 'n59') - 2).toBe(at(many.lines, 'n57'))
  // four rows up the rows below go, the rows above come in: the pane's foot is fixed
  expect(many.maxScroll).toBeGreaterThan(4)
  const from = Array.from({ length: 60 }, (_, i) => ({ s: 'out', t: `n${i}` }))
  const up = frame({ lines: from, scrollFromBottom: 4 })
  expect(at(up.lines, 'n55')).toBe(at(up.lines, 'n59') === -1 ? at(up.lines, 'n51') + 4 : -1) // four rows up
  expect(at(up.lines, 'n59')).toBe(-1)
  expect(at(up.lines, 'n43')).toBeGreaterThan(0) // and the rows above came in
  // past the top scrolls to it: n0, never past it
  const top = frame({ lines: from, scrollFromBottom: 1000 })
  expect(at(top.lines, 'n0')).toBeGreaterThan(-1)
  expect(at(top.lines, 'n0')).toBeLessThan(at(top.lines, 'n1'))
  expect(at(top.lines, 'n59')).toBe(-1)
  // this history fits: nothing scrolls
  expect(frame({ lines: [{ s: 'out', t: 'one' }] }).maxScroll).toBe(0)
})

test('the diff clips each line to the pane, and keeps wb diff\'s own styles', () => {
  const diff = [
    { s: 'head', t: 'diff --git a/x b/x' },
    { s: 'add', t: `+${'y'.repeat(200)}` },
    { s: 'del', t: '-gone' },
    { s: 'out', t: ' context' },
  ]
  const f = frame({ view: 'diff', lines: diff })
  const text = plain(f.lines)
  expect(text.some(l => l.startsWith('── fix-it · diff'))).toBe(true)
  expect(text.some(l => l === 'diff --git a/x b/x')).toBe(true)
  // a line is a line: cut at the pane's edge, never folded onto rows of its own
  const added = text.filter(l => l.startsWith('+yyyy'))
  expect(added).toHaveLength(1)
  expect([...added[0]!].length).toBeLessThanOrEqual(80)
  expect(text.some(l => l.startsWith('-gone'))).toBe(true)
  // an added line is the theme's green ink to its own text's end
  const row = f.lines.find(l => l.includes('+yyyy'))!
  expect(row).toContain(`${ESC}[48;2;22;56;36m+y`)
  for (const l of f.lines) expect(width(l)).toBeLessThanOrEqual(80 + 2) // the modeline's last row
})

test('every piece of task text is printable: an agent\'s escapes never reach the terminal, in the transcript or the diff (#2013)', () => {
  const evil = [
    { s: 'meta', t: 'meta \x1b]0;spoof\x07 spoofed' },
    { s: 'routed', t: 'routed \x1b]2;spoof\x07 spoofed' },
    { s: 'agent', t: 'hi \x1b]52;c;cGF5bG9hZA==\x07 there' },
    { s: 'tool', t: 'see \x1b]8;;https://example.test\x1b\\link\x1b]8;;\x1b\\ now' },
    { s: 'out', t: 'before \x1b[2J after' },
    { s: 'claude', t: 'c1 \x9b2J end' },
    { s: 'activity', t: 'Writing \x1b[2Jx' },
    { s: 'clock', t: '2m\x1b]0;t\x07' },
  ]
  const tasks = {
    ...TASKS,
    tasks: [task('fix-it', 'running', { last: 'Writing \x9b2Jx', label: 'm\x1b[2J', model: 'gpu/\x1b[2Jm', provider: '\x9b2Jp' })],
  }
  for (const view of ['transcript', 'diff'] as const) {
    const f = frame({ lines: evil, tasks, view, why: 'why \x1b]0;t\x07 \x9b2J still' })
    const drawn = f.lines.join('\n')
    for (const bad of ['\x1b]', '\x1b[2J', '\x9b', '\x07']) expect(drawn).not.toContain(bad)
    const text = plain(f.lines).join('\n')
    for (const word of ['hi', 'there', 'see', 'link', 'now', 'before', 'after', 'c1', 'end']) expect(text).toContain(word)
    // the pane's own SGR styling is untouched: the modeline's accent bar is still drawn
    expect(f.lines[f.lines.length - 1]!.startsWith(ACCENT_BG)).toBe(true)
  }
})

test('a compact pane draws the apprentice\'s face on one line, with the tasks, the separator and the modeline', () => {
  const f = frame({ rows: 14, cols: 36, link: { state: 'off' } })
  expect(f.lines).toHaveLength(14)
  for (const l of f.lines) expect(width(l)).toBeLessThanOrEqual(36 + 2) // the modeline's last row
  const text = plain(f.lines)
  expect(text.some(l => l.includes('╭'))).toBe(false) // no pixels under 40x20
  expect(text.some(l => l.startsWith(`${FACE.work} `))).toBe(true)
  expect(text.some(l => l.startsWith('── fix-it · transcript'))).toBe(true)
  // the modeline at the foot, one row cut to the pane: what the link says
  expect(f.lines[13]!.startsWith(ACCENT_BG)).toBe(true)
  expect(text[13]!.trim()).toBe('[•_•] Workbench - web app off (wb…')
})

test('a working API task puts the day cap\'s row under the apprentice, over the modeline', () => {
  const tasks = { ...TASKS, cap: { spent: 0.42, cap: 5, est: false }, tasks: [task('api-one', 'running', { via: 'api' }), ...TASKS.tasks] }
  const f = frame({ tasks })
  const text = plain(f.lines)
  const cap = text.findIndex(l => l.startsWith('API today $0.42 of the $5 day cap'))
  expect(cap).toBe(26)
  expect(f.lines[cap]).toContain(`${ESC}[2m`) // muted, the panel's
  expect(text[27]).toContain('[•_•] Workbench')
})

test('with no task to follow the middle is blank, the apprentice and the modeline at the foot', () => {
  const f = frame({ tasks: { ...TASKS, tasks: [] }, followed: '', lines: [] })
  expect(f.lines).toHaveLength(28)
  const text = plain(f.lines)
  expect(text.slice(0, 21)).toEqual(Array.from({ length: 21 }, () => ' '))
  expect(text[27]).toContain('[•_•] Workbench')
  const box = text.findIndex(l => l.includes('╭'))
  expect(box).toBe(23) // the same foot: the blank rows go above it, MOUTH - 1 for a small bubble
})

const files = (tasks: Record<string, [object, object]>): Files => ({
  dirs: path => (path === `${HOME}/tasks` ? Object.keys(tasks) : []),
  read: path => {
    const m = path.match(/^\/state\/tasks\/([^/]+)\/(task|status)\.json$/)
    const t = m ? tasks[m[1]!] : undefined
    return t ? JSON.stringify(m![2] === 'task' ? t[0] : t[1]) : undefined
  },
})

test('wb pane --once prints one frame of the tasks and exits 0', async () => {
  const spec = { name: 'fix-it', session: 'conv-1', cwd: '/p', created_at: NOW / 1000 - 60 }
  const status = { phase: 'running', updated_at: NOW / 1000, last: 'Writing x' }
  const run: Run = async args => args[0] === 'watch'
    ? { code: 0, stdout: '{"s":"agent","t":"hello"}\n', stderr: '' }
    : { code: 1, stdout: '', stderr: 'web app off' }
  let out = ''
  const code = await runPane(['--once', '--cols', '72', '--rows', '24'], {
    env: { HOME: HOME, WB_HOME: HOME }, home: HOME, now: () => NOW, run,
    files: files({ 'fix-it': [spec, status] }), write: s => { out += s }, isTTY: () => false, stderr: () => {},
  })
  expect(code).toBe(0)
  const lines = out.replace(/\n$/, '').split('\n')
  expect(lines).toHaveLength(24)
  for (const l of lines) expect(width(l)).toBeLessThanOrEqual(72 + 2) // the modeline's last row
  // the first number is the pane's own width all the same
  expect(width(lines[0]!)).toBeLessThanOrEqual(72)
  // the same reading, drawn by hand: the panel's page at that size
  const data = new PaneData(HOME, run, () => NOW, files({ 'fix-it': [spec, status] }))
  const f = renderPaneFrame({
    tasks: await data.tasks(), link: await data.chatLink(), lines: (await data.transcript('fix-it')).lines,
    followed: 'fix-it', picked: 'fix-it', view: 'transcript', rows: 24, cols: 72, tick: 0, scrollFromBottom: 0,
  })
  expect(lines).toEqual(f.lines)
  const text = plain(lines).join('\n')
  expect(text).toContain('hello')
  expect(text).toContain('[•_•] Workbench')
})

test('without a terminal, and not --once, wb pane refuses in a line and exits 2', async () => {
  let err = ''
  const code = await runPane([], {
    env: {}, home: HOME, isTTY: () => false, stderr: s => { err += s }, write: () => {},
    run: async () => ({ code: 1, stdout: '', stderr: '' }),
  })
  expect(code).toBe(2)
  expect(err).toContain('needs a terminal')
})

test('a flag wb pane doesn\'t take is refused, before any read', async () => {
  let err = ''
  let ran = false
  const code = await runPane(['--wd', '/p'], {
    env: {}, home: HOME, isTTY: () => false, stderr: s => { err += s }, write: () => {},
    run: async () => { ran = true; return { code: 1, stdout: '', stderr: '' } },
  })
  expect(code).toBe(2)
  expect(err).toContain('--task')
  expect(ran).toBe(false)
})

test('the palette is splash.ts\'s bar for the accent, and the lamp\'s colours for the poses', () => {
  expect(THEME.accent).toBe(0xd77757)
  expect(THEME.error).toBe(0xe5484d)
})

test('defaultPaneDeps strips every host\'s mark from wb\'s calls, and adds no variable of wb\'s own', () => {
  const env = {
    HOME: '/h', WB_HOME: '/h/wb', WB_TASK: 't1', CLAUDECODE: '1', CLAUDE_CODE_SESSION_ID: 's-1', CLAUDE_PID: '42',
    ANTIGRAVITY_CLI_ALIAS: 'agy', ANTIGRAVITY_AGENT: '1', ANTIGRAVITY_CONVERSATION_ID: 'conv-9',
    ANTIGRAVITY_SOURCE_METADATA: '{}', AI_AGENT: 'agy', AGENT: '1', OPENCODE: '1', OPENCODE_SESSION_ID: 'oc-1',
    WB_PANE: '1', CLIENT: '/tmp/x',
  }
  const deps = defaultPaneDeps(['--session', 'conv-9', '--cwd', '/p'], env)
  expect(deps.home).toBe('/h/wb')
  expect(deps.env.CLIENT).toBe('/tmp/x') // the deps' own reader: the shell wb pane was opened in
  expect(typeof deps.run).toBe('function')
  // wb's child is the user's terminal's: none of the host's marks, agy's session's, nor WB_PANE,
  // which any model could set to pass each gate of wb's (store.caller_kind) — the lines that build
  // it (`child`, in pane.ts) name each of those, and nothing of wb's own is put back in its place
  const MARKS = ['WB_TASK', 'CLAUDE_PID', 'CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'ANTIGRAVITY_CLI_ALIAS',
    'ANTIGRAVITY_AGENT', 'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA', 'AI_AGENT', 'AGENT', 'OPENCODE',
    'OPENCODE_SESSION_ID']
  // WB_PANE set here, as only a model's shell could: the user's terminal has none (a `wb` reading it
  // as the user would let that model pass each gate of wb's, store.caller_kind)
  const child = Object.fromEntries(Object.entries(env).filter(([k]) => k !== 'WB_PANE' && !MARKS.includes(k)))
  for (const k of MARKS) expect(Object.hasOwn(child, k)).toBe(false)
  expect(Object.hasOwn(child, 'WB_PANE')).toBe(false)
  expect(child.CLIENT).toBe('/tmp/x')
  expect(child.WB_HOME).toBe('/h/wb')
  const source = readFileSync(fileURLToPath(new URL('../pane.ts', import.meta.url)), 'utf8')
  const built = source.slice(source.indexOf('const child: Record<string, string>'), source.indexOf('const run: WbRun'))
  for (const k of MARKS) expect(built).toContain(`'${k}'`)
  expect(built).not.toContain('WB_PANE')
  expect(built).not.toMatch(/child\[\w+\] *=/)
})

test('focusOf follows the named task, as the panel does', () => {
  expect(TASKS.tasks.length).toBe(2)
  expect(focusOf([...TASKS.tasks], 'fix-it')?.name).toBe('fix-it')
})

test('the apprentice names Antigravity, never Claude, idle or on a handoff (#2001, #2002)', () => {
  // the bubble's own rows: the apprentice's last ROWS, above the modeline (the task list's own
  // rows may name Claude, the agent tasks ask, which is not the apprentice's words)
  const bubble = (f: ReturnType<typeof frame>) => strip(f.lines.slice(-8).join('\n'))
  const idle = bubble(frame({ tasks: { ...TASKS, tasks: [] }, followed: '', picked: '', lines: [], mode: true }))
  expect(idle).toContain('Ask Antigravity for anything: the coding comes to me.')
  expect(idle).not.toContain('Claude')
  for (const phase of ['review', 'asking'] as const) {
    const one = { ...TASKS, tasks: [task('agy-one', phase, { driver: 'agy' })] }
    const text = bubble(frame({ tasks: one, followed: 'agy-one', picked: 'agy-one', lines: [{ s: 'activity', t: 'Writing x' }] }))
    expect(text).toContain(phase === 'review' ? 'Antigravity reviews next.' : 'I asked Antigravity about agy-one.')
    expect(text).not.toContain('Claude')
  }
})

test('the bubble is the pane\'s width exactly at 50, 70 and 100 columns, its bottom and every word drawn (#2002)', () => {
  // idle: three rows of words wrapping across rows, the bottom border at the apprentice's last
  const idle = { ...TASKS, tasks: [] }
  const sentence = 'Workbench mode is on. Ask Antigravity for anything: the coding comes to me.'
  for (const cols of [50, 70, 100]) {
    const f = frame({ cols, tasks: idle, followed: '', picked: '', lines: [] })
    const text = plain(f.lines)
    const top = text.findIndex(l => l.includes('╭'))
    const bot = text.findIndex(l => l.includes('╰'))
    expect(top).toBeGreaterThan(-1)
    expect(bot).toBeGreaterThan(top)
    // the box's own rows are the pane's width exactly: its top, its text and its bottom, never cut
    for (const l of text.slice(top, bot + 1)) expect(width(l)).toBe(cols)
    expect(text[top]!.endsWith('╮')).toBe(true)
    expect(text[bot]!.endsWith('╯')).toBe(true)
    for (const l of text.slice(top + 1, bot)) expect(l.endsWith('│')).toBe(true)
    // every word whole: `wrap` breaks at the spaces, never mid-word
    const said = text.slice(top + 1, bot).map(l => l.split('│')[1]!.trim()).join(' ')
    expect(said).toBe(sentence)
    // no SGR fragment cut through and printed as text: none of the bubble is styled through `fit`
    for (const l of text) expect(l).not.toContain('38;')
  }
})

test('agyModeOn reads agy-modes.json: the session when named, any conversation otherwise (#2002)', () => {
  const modes = JSON.stringify({ modes: { 'conv-1': NOW - 1000 }, conversations: {} })
  const read = (t: string | undefined) => (_: string) => t
  expect(agyModeOn(HOME, 'conv-1', NOW, read(modes))).toBe(true)
  expect(agyModeOn(HOME, 'conv-2', NOW, read(modes))).toBe(false)
  expect(agyModeOn(HOME, '', NOW, read(modes))).toBe(true)
  expect(agyModeOn(HOME, '', NOW, read(undefined))).toBe(false)
  expect(agyModeOn(HOME, '', NOW, read('{'))).toBe(false)
  // none in it: another conversation's is not this one's
  expect(agyModeOn(HOME, '', NOW, read(JSON.stringify({ modes: {} })))).toBe(false)
})

// `agy-modes.json` as injected: no filesystem, and nothing else read (the task list is empty)
const filesWithMode = (modesJson?: string): Files => ({
  dirs: () => [],
  read: path => (path === `${HOME}/agy-modes.json` ? modesJson : undefined),
})

test('wb pane --once says Workbench mode only while agy-modes.json keeps a conversation in it (#2002)', async () => {
  const once = async (modesJson: string | undefined): Promise<string> => {
    let out = ''
    const code = await runPane(['--once', '--session', 'c1', '--cols', '70', '--rows', '30'], {
      env: { HOME: HOME, WB_HOME: HOME }, home: HOME, now: () => NOW,
      run: async (args: readonly string[]) => args[0] === 'watch' ? { code: 0, stdout: '', stderr: '' } : { code: 1, stdout: '', stderr: '' },
      files: filesWithMode(modesJson),
      write: s => { out += s }, isTTY: () => false, stderr: () => {},
    })
    expect(code).toBe(0)
    return plain(out.replace(/\n$/, '').split('\n')).join('\n')
  }
  // a conversation turned it on: the second terminal says so
  const on = await once(JSON.stringify({ modes: { c1: NOW } }))
  expect(on).toContain('Ask Antigravity')
  expect(on).toContain('Workbench mode is on.')
  // no agy-modes.json, as after /workbench-quit: the sleeping apprentice asks for work
  const off = await once(undefined)
  expect(off).toContain('/workbench turns workbench mode on.')
  expect(off).toContain('No delegated tasks.')
  expect(off).not.toContain('Workbench mode is on.')
  expect(off).not.toContain('Ask Antigravity')
})

test('wb pane\'s interactive page says Workbench mode as --once does, drawn by draw() with agy-modes.json (#2002)', async () => {
  // one interactive run: send `q` as soon as the first frame (`\x1b[H`) is written (event-driven, no timer race)
  const pane = async (modesJson: string | undefined): Promise<string> => {
    let out = ''
    let send: ((chunk: string) => void) | undefined
    const code = await runPane(['--no-splash', '--session', 'c1', '--cols', '70', '--rows', '30'], {
      env: { HOME: HOME, WB_HOME: HOME }, home: HOME, now: () => NOW,
      run: async (args: readonly string[]) => args[0] === 'watch' ? { code: 0, stdout: '', stderr: '' } : { code: 1, stdout: '', stderr: '' },
      files: filesWithMode(modesJson),
      write: s => { out += s; if (s.includes('\x1b[H')) send?.('q') }, isTTY: () => true, stderr: () => {},
      rawMode: () => {}, onResize: () => {}, onSignal: () => {}, splash: () => false,
      input: listener => { send = listener },
    })
    expect(code).toBe(0)
    return strip(out)
  }
  const on = await pane(JSON.stringify({ modes: { c1: NOW } }))
  expect(on).toContain('Ask Antigravity')
  expect(on).toContain('Workbench mode is on.')
  const off = await pane(undefined)
  expect(off).toContain('/workbench turns workbench mode on.')
  expect(off).toContain('No delegated tasks.')
  expect(off).not.toContain('Workbench mode is on.')
  expect(off).not.toContain('Ask Antigravity')
})

// an interactive `wb pane`, driven by chunks as a terminal sends them (#2015): `send` feeds stdin,
// `out` holds everything written, `alive` is false once runPane returned, and `frame()` the last
// Tasks page drawn, its visible lines (`\x1b[H` starts each)
const drive = async (opts: { files?: Files, lines?: readonly { s: string; t: string }[], rows?: number, cols?: number } = {}) => {
  let out = ''
  let send: ((chunk: string) => void) | undefined
  let alive = true
  const waiters = new Set<() => void>()
  // the last frame drawn, as its visible rows: each line's clear-to-the-right gone, its cursor
  // home split (a frame of `\x1b[K`-ended lines)
  const frame = () => {
    const parts = out.split('\x1b[?2026h\x1b[H')
    if (parts.length < 2) return []
    const rows = (parts[parts.length - 1] ?? '').replace(/\x1b\[\?2026l[\s\S]*$/, '').split('\r\n').map(r => r.replace(/\x1b\[K$/, ''))
    return plain(rows)
  }
  const notify = () => { for (const w of [...waiters]) w() }
  const waitFor = (pred: (rows: string[]) => boolean) => new Promise<void>((resolve, reject) => {
    if (pred(frame())) return resolve()
    const timer = setTimeout(() => { waiters.delete(check); reject(new Error('timed out waiting for pane frame')) }, 2000)
    const check = () => {
      if (pred(frame())) { clearTimeout(timer); waiters.delete(check); resolve() }
    }
    waiters.add(check)
  })
  const code = runPane(['--no-splash', '--session', 'c1', '--cols', String(opts.cols ?? 80), '--rows', String(opts.rows ?? 28)], {
    env: { HOME: HOME, WB_HOME: HOME }, home: HOME, now: () => NOW,
    run: async (args: readonly string[]) => args[0] === 'watch'
      ? { code: 0, stdout: (opts.lines ?? [{ s: 'agent', t: `${args[1]} line` }]).map(l => JSON.stringify(l)).join('\n') + '\n', stderr: '' }
      : { code: 1, stdout: '', stderr: '' },
    files: opts.files ?? files({ 'fix-it': [SPEC, STATUS], 'agy-one': [{ ...SPEC, name: 'agy-one' }, STATUS] }),
    write: s => { out += s; notify() }, isTTY: () => true, stderr: () => {},
    rawMode: () => {}, onResize: () => {}, onSignal: () => {}, splash: () => false,
    input: listener => { send = listener },
  }).then(c => { alive = false; notify(); return c })
  const firstLine = opts.lines?.[opts.lines.length - 1]?.t ?? 'fix-it line'
  await waitFor(rows => rows.some(r => r.includes(firstLine)))
  return { code, send: (s: string) => send?.(s), frame, waitFor, alive: () => alive, out: () => out }
}
const SPEC = { name: 'fix-it', session: 'conv-1', cwd: '/p', created_at: NOW / 1000 - 60 }
const STATUS = { phase: 'running', updated_at: NOW / 1000, last: 'Writing x' }

test('the pane takes mouse reporting on entry and turns it off before it leaves (#2015)', async () => {
  expect(ENTER).toContain('\x1b[?1000h')
  expect(ENTER).toContain('\x1b[?1006h')
  expect(LEAVE).toContain('\x1b[?1006l')
  expect(LEAVE).toContain('\x1b[?1000l')
  // off before the alternate screen goes: the terminal never reports a mouse outside the pane
  expect(LEAVE.indexOf('\x1b[?1006l')).toBeLessThan(LEAVE.indexOf('\x1b[?1049l'))
  expect(LEAVE.indexOf('\x1b[?1000l')).toBeLessThan(LEAVE.indexOf('\x1b[?1049l'))
  const p = await drive()
  expect(p.out().startsWith(ENTER)).toBe(true)
  expect(p.out()).toContain(ENTER)
  p.send('q')
  expect(await p.code).toBe(0)
  expect(p.out().endsWith(LEAVE)).toBe(true)
})

// a transcript long enough for several pages at the driven size, sticky at its end
const LONG = Array.from({ length: 80 }, (_, i) => ({ s: 'out', t: `n${i}` }))
const longFiles = (): Files => ({
  dirs: path => (path === `${HOME}/tasks` ? ['fix-it'] : []),
  read: path => {
    if (path === `${HOME}/tasks/fix-it/task.json`) return JSON.stringify(SPEC)
    if (path === `${HOME}/tasks/fix-it/status.json`) return JSON.stringify(STATUS)
    return undefined
  },
})

test('the wheel scrolls the history 3 rows a notch and back, clamped, its release never (#2015)', async () => {
  const p = await drive({ files: longFiles(), lines: LONG, rows: 30, cols: 70 })
  const bounds = renderPaneFrame({
    tasks: await new PaneData(HOME, async () => ({ code: 1, stdout: '', stderr: '' }), () => NOW, longFiles()).tasks(),
    link: LINK, lines: LONG, followed: 'fix-it', picked: 'fix-it', view: 'transcript', rows: 30, cols: 70, tick: 0,
    scrollFromBottom: 0,
  })
  // a page or more of 80 lines: the wheel has somewhere to go, and the end to come back to
  expect(bounds.viewport).toBeGreaterThan(6)
  expect(bounds.maxScroll).toBe(80 - bounds.viewport)
  // the history's rows, top to bottom: `n<k>` the first, `n<l>` the last
  const shown = (): { top: number; bottom: number; count: number } => {
    const ns = p.frame().map(l => /^n(\d+)\s*$/.exec(l.trimEnd())?.[1]).filter((n): n is string => n !== undefined).map(Number)
    return { top: ns[0] ?? -1, bottom: ns[ns.length - 1] ?? -1, count: ns.length }
  }
  const end = shown()
  expect(end).toEqual({ top: 79 - bounds.viewport + 1, bottom: 79, count: bounds.viewport })
  // a release is no notch: the end stays where it was
  p.send('\x1b[<64;10;10m')
  expect(shown()).toEqual(end)
  // each notch up is three rows: the newest three go, the rows above come in
  p.send('\x1b[<64;10;10M')
  expect(shown()).toEqual({ top: end.top - 3, bottom: end.bottom - 3, count: end.count })
  p.send('\x1b[<64;10;10M')
  expect(shown()).toEqual({ top: end.top - 6, bottom: end.bottom - 6, count: end.count })
  // a wheel report with modifiers is still a notch up
  p.send('\x1b[<68;10;10M')
  expect(shown()).toEqual({ top: end.top - 9, bottom: end.bottom - 9, count: end.count })
  // more notches than there are rows stop at the top, never past it
  for (let i = 0; i < 100; i++) p.send('\x1b[<64;10;10M')
  expect(shown()).toEqual({ top: 0, bottom: bounds.viewport - 1, count: bounds.viewport })
  // and down three rows a notch, from the top, back to the end and no further
  p.send('\x1b[<65;10;10M')
  expect(shown()).toEqual({ top: 3, bottom: bounds.viewport + 2, count: bounds.viewport })
  p.send('\x1b[<69;10;10M') // the down wheel with a modifier too
  expect(shown()).toEqual({ top: 6, bottom: bounds.viewport + 5, count: bounds.viewport })
  for (let i = 0; i < 100; i++) p.send('\x1b[<65;10;10M')
  expect(shown()).toEqual(end)
  p.send('q')
  expect(await p.code).toBe(0)
})

test('a left press on a task\'s row follows that task; its release and a row without one do not (#2015)', async () => {
  const p = await drive({ rows: 30, cols: 70 })
  const rows = p.frame()
  // the task list's top row: its first name starts that task's own row
  const rowOf = (name: string) => rows.findIndex(l => l.includes(name)) + 1 // y is 1-based
  const fix = rowOf('fix-it')
  const agy = rowOf('agy-one')
  expect(fix).toBeGreaterThan(0)
  expect(agy).toBeGreaterThan(fix)
  const sep = (name: string) => p.frame().findIndex(l => l.startsWith(`── ${name} · transcript`))
  expect(sep('fix-it')).toBeGreaterThan(-1)
  // a release, a drag/motion report, or an extra side-button press over agy-one's row is no left press
  p.send(`\x1b[<0;10;${agy}m`)
  p.send(`\x1b[<32;10;${agy}M`)
  p.send(`\x1b[<128;10;${agy}M`)
  expect(sep('fix-it')).toBeGreaterThan(-1)
  expect(sep('agy-one')).toBe(-1)
  // a press on a row without a task (the transcript's own rows) leaves the task as it was
  p.send(`\x1b[<0;10;${sep('fix-it') + 1}M`)
  p.send(`\x1b[<0;10;27M`)
  expect(sep('fix-it')).toBeGreaterThan(-1)
  expect(sep('agy-one')).toBe(-1)
  // a left press on agy-one's second row (the last row of the task list, y = agy + 1) follows agy-one
  // at once (off-by-one `y` would miss the end of `taskRows`), and its transcript is read after
  p.send(`\x1b[<0;10;${agy + 1}M`)
  expect(sep('agy-one')).toBeGreaterThan(-1)
  expect(sep('fix-it')).toBe(-1)
  await p.waitFor(r => r.join('\n').includes('agy-one line'))
  expect(p.frame().join('\n')).toContain('agy-one line')
  // and back to fix-it's first row (y = 1, where `y - 2` would underflow): modifier still counts
  p.send(`\x1b[<4;10;${fix}M`)
  expect(sep('fix-it')).toBeGreaterThan(-1)
  expect(sep('agy-one')).toBe(-1)
  await p.waitFor(r => r.join('\n').includes('fix-it line'))
  expect(p.frame().join('\n')).toContain('fix-it line')
  p.send('q')
  expect(await p.code).toBe(0)
})

test('a mouse report is never a key: one holding \'q\' neither quits nor is read as one (#2015)', async () => {
  const p = await drive({ files: longFiles(), lines: LONG, rows: 30, cols: 70 })
  const at = (line: string) => p.frame().findIndex(l => l.trimEnd() === line)
  expect(at('n79')).toBeGreaterThan(-1)
  // X10's three bytes after `ESC [ M` (or one cut short): a column's own byte is `32` over it, so
  // 81 is `'q'`, and each of these reports the places `'q'` can land in
  for (const report of ['\x1b[M q!', '\x1b[M !q', '\x1b[Mq!!', '\x1b[M q']) p.send(report)
  // a malformed or cut-short SGR report, its column or its button `'q'`
  for (const report of ['\x1b[<0;q;1M', '\x1b[<0;81;1q', '\x1b[<0;81']) p.send(report)
  expect(p.alive()).toBe(true) // none of them quit it
  // a report beside a scroll in one chunk: the report is consumed whole, the scroll counted
  const before = p.frame()
  p.send('\x1b[<0;q;1M\x1b[<64;10;10M\x1b[M !q')
  expect(p.frame().find(l => /^n\d+$/.test(l.trimEnd()))).toBe(`n${Number(before.find(l => /^n\d+$/.test(l.trimEnd()))!.slice(1)) - 3}`)
  expect(p.alive()).toBe(true)
  // a real key beside a report reaches the page: `j` down a row, the report ignored
  const scrolled = p.frame()
  p.send('\x1b[Mq!!j')
  const after = p.frame()
  expect(after.findIndex(l => l.trimEnd() === `n${79 - 3}`)).toBe(scrolled.findIndex(l => l.trimEnd() === `n${79 - 3}`) - 1)
  expect(p.alive()).toBe(true)
  // and a real `q`, alone, ends it
  p.send('q')
  expect(await p.code).toBe(0)
  expect(p.alive()).toBe(false)
})
