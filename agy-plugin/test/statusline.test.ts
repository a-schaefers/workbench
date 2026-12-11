import { expect, test } from 'bun:test'
import { spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { DRIVER_RUN_MS, readDriverState, recordDriverBeat } from '../driver.ts'
import { localMachine, machineTag } from '../owner.ts'
import { modeline } from '../../mod/hooks/modeline.ts'
import { createPathResolver, type PathFs } from '../../opencode-plugin/paths.ts'
import {
  AGY_MODELINE,
  CAP_CACHE_MS,
  LINK_CACHE_MS,
  MAX_TASK_DETAIL_LINES,
  STATUSLINE_CACHE_FILE,
  STATUSLINE_RUN_MS,
  defaultStatusLineDeps,
  findGitRoot,
  renderStatusLine,
  renderTaskDetails,
  stripAnsi,
  visibleWidth,
  type StatusLineDeps,
  type StatusLineInput,
} from '../statusline.ts'
import { scanTasks } from '../../opencode-plugin/pane.ts'

const PLUGIN_ROOT = fileURLToPath(new URL('..', import.meta.url)).replace(/\/$/, '')
const STATUSLINE_BIN = join(PLUGIN_ROOT, 'bin', 'statusline')

function makeScratch(tag: string): string {
  const base = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, `wb-agy-${tag}-`))
}

function makeDeps(home: string, opts?: {
  now?: () => number
  hostPid?: number
  env?: Record<string, string | undefined>
  cwd?: () => string
  run?: StatusLineDeps['run']
  driverRun?: StatusLineDeps['driverRun']
  paths?: StatusLineDeps['paths']
  isPidAlive?: StatusLineDeps['isPidAlive']
  machine?: string
  pidns?: string
}): StatusLineDeps {
  const env = { HOME: home, WB_HOME: home, ...(opts?.env ?? {}) }
  const base = defaultStatusLineDeps(env, { home, hostPid: opts?.hostPid })
  return {
    ...base,
    cwd: opts?.cwd ?? (() => home),
    now: opts?.now ?? (() => 1_700_000_000_000),
    paths: opts?.paths ?? base.paths,
    ...(opts?.isPidAlive ? { isPidAlive: opts.isPidAlive } : {}),
    ...(opts?.machine !== undefined ? { machine: opts.machine } : {}),
    ...(opts?.pidns !== undefined ? { pidns: opts.pidns } : {}),
    run: opts?.run ?? (async (args) => {
      if (args[0] === 'chat' && args[1] === 'url') {
        return { ok: true, out: JSON.stringify({ state: 'up', url: 'http://localhost:8090/#token=tok' }) }
      }
      if (args[0] === 'route') {
        return {
          ok: true,
          out: JSON.stringify({
            day_usd: 5,
            spend_today: { usd: 1.25, prices: 'provider' },
          }),
        }
      }
      return { ok: false, out: '' }
    }),
    driverRun: opts?.driverRun ?? (async () => ({ code: 0, out: '' })),
  }
}

function writeTask(
  home: string,
  name: string,
  spec: Record<string, unknown>,
  status?: Record<string, unknown>,
): void {
  const tdir = join(home, 'tasks', name)
  mkdirSync(tdir, { recursive: true })
  writeFileSync(join(tdir, 'task.json'), JSON.stringify({ name, created_at: 1_700_000_000, ...spec }), 'utf8')
  if (status) {
    writeFileSync(join(tdir, 'status.json'), JSON.stringify({ updated_at: 1_700_000_000, ...status }), 'utf8')
  }
}

test('bin/statusline fast sh path exits 0 silently under < 25ms when inactive, WB_TASK, or closed after quit', () => {
  const home = makeScratch('sl-fast')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const env = {
      PATH: process.env.PATH ?? '',
      HOME: home,
      WB_HOME: home,
    }
    const payload = JSON.stringify({
      conversation_id: 'conv-inactive',
      cwd: repo,
      terminal_width: 100,
    })

    // 1. Inactive (no agy-modes.json, no tasks) -> empty stdout, exit 0, median < 25 ms
    const times: number[] = []
    for (let i = 0; i < 20; i++) {
      const t0 = performance.now()
      const res = spawnSync(STATUSLINE_BIN, [], { input: payload, encoding: 'utf8', env })
      times.push(performance.now() - t0)
      expect(res.status).toBe(0)
      expect(res.stdout).toBe('')
    }
    times.sort((a, b) => a - b)
    const medianMs = times[Math.floor(times.length / 2)]!
    expect(medianMs).toBeLessThan(25)

    // 2. Closed tasks only (accepted / discarded) after /workbench-quit -> empty stdout, exit 0
    writeTask(home, 'done-1', { session: 'conv-inactive', driver: { tool: 'agy' } }, { phase: 'accepted' })
    writeTask(home, 'done-2', { session: 'conv-inactive', driver: { tool: 'agy' } }, { phase: 'discarded' })
    const resClosed = spawnSync(STATUSLINE_BIN, [], { input: payload, encoding: 'utf8', env })
    expect(resClosed.status).toBe(0)
    expect(resClosed.stdout).toBe('')

    // 3. WB_TASK set -> empty stdout even when active in agy-modes.json
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-active': 1_700_000_000_000 },
      conversations: {},
    }), 'utf8')
    const activePayload = JSON.stringify({
      conversation_id: 'conv-active',
      cwd: repo,
      terminal_width: 100,
    })
    const resAgent = spawnSync(STATUSLINE_BIN, [], {
      input: activePayload,
      encoding: 'utf8',
      env: { ...env, WB_TASK: 't1' },
    })
    expect(resAgent.status).toBe(0)
    expect(resAgent.stdout).toBe('')

    // 4. Active in agy-modes.json (with cached link so zero wb calls needed) -> prints modeline
    writeFileSync(join(home, STATUSLINE_CACHE_FILE), JSON.stringify({
      link: { at: Date.now(), value: { state: 'off' } },
    }), 'utf8')
    const resActive = spawnSync(STATUSLINE_BIN, [], {
      input: activePayload,
      encoding: 'utf8',
      env: { ...env, BUN_BE_BUN: '1' },
    })
    expect(resActive.status).toBe(0)
    const plainActive = stripAnsi(resActive.stdout)
    expect(AGY_MODELINE).toBe('Workbench')
    expect(plainActive).toContain(AGY_MODELINE)
    expect(plainActive).not.toContain("Claude's")

    // 5. Not in agy-modes.json (after /workbench-quit) BUT open running/review task -> forwards & prints!
    writeTask(home, 'open-1', { session: 'conv-open', driver: { tool: 'agy' } }, { phase: 'review', tests: { ok: true } })
    const resOpen = spawnSync(STATUSLINE_BIN, [], {
      input: JSON.stringify({ conversation_id: 'conv-open', cwd: repo, terminal_width: 100 }),
      encoding: 'utf8',
      env: { ...env, BUN_BE_BUN: '1' },
    })
    expect(resOpen.status).toBe(0)
    const plainOpen = stripAnsi(resOpen.stdout)
    expect(plainOpen).toContain(AGY_MODELINE)
    expect(plainOpen).not.toContain("Claude's")
    expect(plainOpen).toContain('1 review')
    expect(plainOpen).toContain('open-1')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('renderStatusLine renders 1-line modeline with deepcode/solo/away badges fitted to terminal_width', async () => {
  const home = makeScratch('sl-line1')
  try {
    const nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: { 'conv-1': { away: false } },
    }), 'utf8')

    // Idle mode -> 1 line across widths
    expect(await renderStatusLine({ conversation_id: 'conv-1', cwd: home, terminal_width: 100 }, makeDeps(home, {
      now: () => nowMs,
      env: { WB_TASK: 't1' },
    }))).toBe('')
    expect(await renderStatusLine({ conversation_id: 'conv-inactive', cwd: home, terminal_width: 100 }, makeDeps(home, {
      now: () => nowMs,
    }))).toBe('')
    for (const width of [120, 80, 48, 28]) {
      const out = await renderStatusLine({ conversation_id: 'conv-1', cwd: home, terminal_width: width }, makeDeps(home, { now: () => nowMs }))
      const lines = out.split('\n')
      expect(lines.length).toBe(1)
      expect(visibleWidth(lines[0]!)).toBeLessThanOrEqual(width)
      expect(stripAnsi(lines[0]!)).toContain('[•_•]')
      // agy says the story's Workbench, never Claude Code's Claude's Workbench (#2001); a narrow
      // bar keeps only the link (modeline.ts's rule), so the name is where it fits
      expect(stripAnsi(lines[0]!)).not.toContain("Claude's")
      if (modeline({ state: 'up', url: 'http://localhost:8090/#token=tok' }, width, AGY_MODELINE).bar.includes(AGY_MODELINE))
        expect(stripAnsi(lines[0]!)).toContain(AGY_MODELINE)
    }
    expect(AGY_MODELINE).toBe('Workbench')

    // deepmode: on -> [deepcode]
    writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: 'on' }), 'utf8')
    const deepOut = await renderStatusLine({ conversation_id: 'conv-1', cwd: home, terminal_width: 120 }, makeDeps(home, { now: () => nowMs }))
    expect(stripAnsi(deepOut)).toContain('[deepcode]')
    expect(stripAnsi(deepOut)).not.toContain('[solo]')

    // subagents.json active solo pause -> [solo] overrides [deepcode]
    writeFileSync(join(home, 'subagents.json'), JSON.stringify({
      paused: true,
      until: nowMs / 1000 + 600,
      said: 'until resumed',
    }), 'utf8')
    const soloOut = await renderStatusLine({ conversation_id: 'conv-1', cwd: home, terminal_width: 120 }, makeDeps(home, { now: () => nowMs }))
    expect(stripAnsi(soloOut)).toContain('[solo]')
    expect(stripAnsi(soloOut)).not.toContain('[deepcode]')

    // away: true -> [web chat]
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: { 'conv-1': { away: true } },
    }), 'utf8')
    const awayOut = await renderStatusLine({ conversation_id: 'conv-1', cwd: home, terminal_width: 120 }, makeDeps(home, { now: () => nowMs }))
    expect(stripAnsi(awayOut)).toContain('[web chat]')
    expect(visibleWidth(awayOut)).toBeLessThanOrEqual(120)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('renderStatusLine stacks live subagent rows under the 2-line strip, fitted to width, owning tasks only', async () => {
  const home = makeScratch('sl-tasks')
  try {
    const nowMs = 1_700_000_000_000
    const repo = join(home, 'repo')
    const sub = join(repo, 'pkg')
    mkdirSync(join(repo, '.git'), { recursive: true })
    mkdirSync(sub, { recursive: true })

    expect(findGitRoot(sub)).toEqual({ repo, subdir: 'pkg' })

    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')

    // Owned tasks: running (API) + review, asking, stuck + another session's task (excluded) + no-session repo task (included)
    writeTask(home, 'feat-api', {
      session: 'conv-1', via: 'api', provider_name: 'Acme', model: 'acme/coder-pro',
      driver: { tool: 'agy' }, created_at: 100,
    }, {
      session: 'sess-a', phase: 'running', round: 2, live_used: { session: 'sess-a', used: 120_000 }, window: 1_000_000,
      tools: 14, api: { usd: 0.04, prices: 'provider' }, last: 'editing\nstore.py: the lock order',
    })
    writeTask(home, 'fix-ui', { session: 'conv-1', via: 'gpu', driver: { tool: 'agy' }, created_at: 200 },
      { phase: 'review', tests: { ok: true }, last: 'Antigravity reviews next' })
    writeTask(home, 'ask-q', { session: 'conv-1', via: 'gpu', driver: { tool: 'agy' }, created_at: 300 }, { phase: 'asking' })
    writeTask(home, 'bad-s', { session: 'conv-1', via: 'gpu', driver: { tool: 'agy' }, created_at: 400 }, { phase: 'stuck' })
    writeTask(home, 'near-dir', { session: '', repo, cwd: repo, subdir: '', created_at: 500 }, { phase: 'running', round: 1 })
    writeTask(home, 'other-conv', { session: 'conv-other', driver: { tool: 'agy' }, created_at: 600 }, { phase: 'running', round: 1 })

    const wide = await renderStatusLine({ conversation_id: 'conv-1', cwd: sub, terminal_width: 140 }, makeDeps(home, { now: () => nowMs }))
    const wideLines = wide.split('\n')
    // line 1, line 2, and MAX_TASK_DETAIL_LINES rows (5 open tasks: 3 shown, 2 counted)
    expect(wideLines.length).toBe(2 + MAX_TASK_DETAIL_LINES)
    for (const ln of wideLines) {
      expect(visibleWidth(ln)).toBeLessThanOrEqual(140)
      expect(ln).not.toContain('\r')
    }
    const plain2 = stripAnsi(wideLines[1]!)
    expect(plain2).toContain('2 running')
    expect(plain2).toContain('1 asking')
    expect(plain2).toContain('1 review')
    expect(plain2).toContain('1 stuck')
    expect(plain2).toContain('feat-api')
    expect(plain2).not.toContain('other-conv')
    expect(plain2).toContain('day $1.25/$5')

    // working tasks first: the API one with its meters and what the subagent is doing now
    const details = wideLines.slice(2).map(stripAnsi)
    expect(details[0]).toContain('feat-api')
    expect(details[0]).toContain('round 2')
    expect(details[0]).toContain('API Acme')
    expect(details[0]).toContain('coder-pro')
    expect(details[0]).toContain('ctx 12%')
    expect(details[0]).toContain('14 tools')
    expect(details[0]).toContain('$0.04')
    // wb's own line break in `last` is one line here, never two
    expect(details[0]).toContain('editing store.py: the lock order')
    for (const d of details) expect(d).not.toMatch(/[\r\n]/)
    expect(details.some((d) => d.includes('ask-q'))).toBe(true)
    expect(details.some((d) => d.includes('near-dir'))).toBe(true)
    // a passing review's redundant last line is dropped, and two tasks more than the strip: the rest is counted
    expect(details.some((d) => d.includes('Antigravity reviews next'))).toBe(false)
    expect(details.join('\n')).not.toContain('other-conv')
    expect(details.at(-1)).toContain('+2 more (/workbench-status)')

    for (const w of [80, 60, 48]) {
      const out = await renderStatusLine({ conversation_id: 'conv-1', cwd: sub, terminal_width: w }, makeDeps(home, { now: () => nowMs }))
      const lines = out.split('\n')
      expect(lines.length).toBe(2 + MAX_TASK_DETAIL_LINES)
      for (const ln of lines) {
        expect(visibleWidth(ln)).toBeLessThanOrEqual(w)
        expect(ln).not.toMatch(/[\r\n]/)
      }
    }
    // a narrow terminal keeps the compact 2-line summary
    for (const w of [47, 28]) {
      const out = await renderStatusLine({ conversation_id: 'conv-1', cwd: sub, terminal_width: w }, makeDeps(home, { now: () => nowMs }))
      const lines = out.split('\n')
      expect(lines.length).toBe(2)
      for (const ln of lines) {
        expect(visibleWidth(ln)).toBeLessThanOrEqual(w)
      }
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('renderTaskDetails ranks working tasks first, counts the overflow on the last row, and drops fields from the right as cols narrow', async () => {
  const home = makeScratch('sl-detail')
  try {
    const nowMs = 1_700_000_125_000
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    // written out of order: a queued task first, then a review, then two working ones
    writeTask(home, 'queued-a', { session: 'conv-1', via: 'gpu', driver: { tool: 'agy' }, created_at: 1_000 },
      { phase: 'queued', last: 'waiting for the GPU' })
    // the runner's real review line says `… reviews next`, which only repeats the stage
    writeTask(home, 'review-a', { session: 'conv-1', via: 'gpu', driver: { tool: 'agy' }, created_at: 2_000 },
      { phase: 'review', last: 'tests passed: Antigravity reviews next' })
    writeTask(home, 'test-a', { session: 'conv-1', via: 'gpu', model: 'acme/coder-small', driver: { tool: 'agy' }, created_at: 3_000 },
      { phase: 'testing', round: 1 })
    writeTask(home, 'run-a', {
      session: 'conv-1', via: 'api', provider_name: 'Acme', model: 'acme/coder-pro',
      driver: { tool: 'agy' }, created_at: 4_000,
    }, {
      session: 's1', phase: 'running', round: 3, live_used: { session: 's1', used: 500_000 }, window: 1_000_000,
      tools: 7, api: { usd: 0.02, prices: 'provider' }, last: 'running the acceptance command',
    })

    const base = defaultStatusLineDeps({ HOME: home, WB_HOME: home }, { home })
    const read = base.read
    const dirs = base.dirs
    const tasks = scanTasks(home, nowMs, new Set(), { dirs, read }).filter((t) => t.phase !== 'queued')
    expect(tasks.map((t) => t.name).sort()).toEqual(['review-a', 'run-a', 'test-a'])

    const wide = renderTaskDetails(tasks, 140, nowMs)
    expect(wide.length).toBe(MAX_TASK_DETAIL_LINES)
    // working first (testing, then running), then the review, each row `glyph · name · stage`
    const names = wide.map((l) => stripAnsi(l).split(' · '))
    expect(names.map((p) => p[1])).toEqual(['test-a', 'run-a', 'review-a'])
    expect(names[1]![2]).toBe('round 3')
    expect(stripAnsi(wide[2]!)).not.toContain('reviews next')
    expect(stripAnsi(wide[2]!)).toContain('review')
    expect(stripAnsi(wide[1]!)).toContain('ctx 50%')
    expect(stripAnsi(wide[1]!)).toContain('7 tools')
    expect(stripAnsi(wide[1]!)).toContain('$0.02')
    expect(stripAnsi(wide[1]!)).toContain('running the acceptance command')
    for (const l of wide) expect(visibleWidth(l)).toBeLessThanOrEqual(140)

    // four open tasks: three rows, and the third says how many more
    const all = scanTasks(home, nowMs, new Set(), { dirs, read })
    const more = renderTaskDetails(all, 140, nowMs)
    expect(more.length).toBe(3)
    expect(stripAnsi(more.at(-1)!)).toContain('+1 more (/workbench-status)')
    expect(stripAnsi(more.at(-1)!)).toContain('review-a')

    // narrower, `last` is the first to go and the spend, the tools and the context hold the
    // right; then the model's last segment before the provider's name does
    const only = [tasks.find((t) => t.name === 'run-a')!] as const
    const narrow = stripAnsi(renderTaskDetails(only, 70, nowMs)[0]!)
    expect(narrow).toContain('API Acme')
    expect(narrow).toContain('ctx 50%')
    expect(narrow).toContain('7 tools')
    expect(narrow).not.toContain('running the acceptance command')
    for (const w of [70, 50, 48]) {
      expect(visibleWidth(renderTaskDetails(only, w, nowMs)[0]!)).toBeLessThanOrEqual(w)
    }
    // below DETAIL_MIN_COLS there is no strip at all, at 47 as at 20
    expect(renderTaskDetails(only, 47, nowMs)).toEqual([])
    expect(renderTaskDetails(only, 20, nowMs)).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('renderStatusLine caches link/cap in agy-statusline.json and forwards effort & conversation_title to driver beat', async () => {
  const home = makeScratch('sl-cache-beat')
  try {
    let nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')
    writeTask(home, 'api-run', { session: 'conv-1', via: 'api', driver: { tool: 'agy' } }, { phase: 'running', round: 1 })

    const wbCalls: string[][] = []
    const driverCalls: Array<{ args: string[]; input?: string }> = []
    const deps = makeDeps(home, {
      now: () => nowMs,
      hostPid: 8080,
      run: async (args) => {
        wbCalls.push([...args])
        if (args[0] === 'chat' && args[1] === 'url') {
          return { ok: true, out: JSON.stringify({ state: 'up', url: 'http://localhost:8090/#token=tok' }) }
        }
        if (args[0] === 'route') {
          return { ok: true, out: JSON.stringify({ day_usd: 10, spend_today: { usd: 2.5, prices: 'catalog' } }) }
        }
        return { ok: false, out: '' }
      },
      driverRun: async (args, opts) => {
        driverCalls.push({ args: [...args], input: opts.input })
        return { code: 0, out: '' }
      },
    })

    const input: StatusLineInput = {
      conversation_id: 'conv-1',
      conversation_title: 'Refactor auth flow',
      cwd: home,
      model: { id: 'test-model-a', display_name: 'Test Model A', effort: 'high' },
      terminal_width: 120,
    }

    // 1. First render populates agy-statusline.json and records beat with effort & title
    const out1 = await renderStatusLine(input, deps)
    expect(stripAnsi(out1)).toContain('day ≈$2.50/$10')
    expect(wbCalls.length).toBe(2) // chat url + route
    expect(driverCalls.length).toBe(1)
    const sentBeat = JSON.parse(driverCalls[0]!.input!) as {
      sessions: Record<string, { model?: string; effort?: string; title?: string }>
    }
    expect(sentBeat.sessions['conv-1']?.model).toBe('test-model-a')
    expect(sentBeat.sessions['conv-1']?.effort).toBe('high')
    expect(sentBeat.sessions['conv-1']?.title).toBe('Refactor auth flow')

    // 2. Second render 2s later uses disk cache (0 wb link/route spawns, 0 driver beats)
    nowMs += 2_000
    await renderStatusLine(input, deps)
    expect(wbCalls.length).toBe(2)
    expect(driverCalls.length).toBe(1)

    // 3. After CAP_CACHE_MS (30s, total 32s >= LINK_CACHE_MS 60s), route refreshes while link stays cached
    nowMs += CAP_CACHE_MS
    await renderStatusLine(input, deps)
    expect(wbCalls.filter((c) => c[0] === 'route').length).toBe(2)
    expect(wbCalls.filter((c) => c[0] === 'chat').length).toBe(1)

    // 4. After LINK_CACHE_MS (total 62s >= 60s), chat url refreshes too
    nowMs += LINK_CACHE_MS - CAP_CACHE_MS
    await renderStatusLine(input, deps)
    expect(wbCalls.filter((c) => c[0] === 'chat').length).toBe(2)

    // 5. Subsequent PreInvocation/Stop beat without title preserves recorded title in agy-driver.json
    nowMs += 35_000
    expect(await recordDriverBeat({
      conversationId: 'conv-1',
      modelName: 'test-model-a',
      cwd: home,
    }, {
      env: deps.env,
      home,
      hostPid: 8080,
      now: () => nowMs,
      read: deps.read,
      writeAtomic: deps.writeAtomic,
      run: deps.driverRun!,
    })).toBe(true)
    const saved = readDriverState(home, deps.read)
    expect(saved.entries['8080:conv-1']?.title).toBe('Refactor auth flow')
    expect(saved.entries['8080:conv-1']?.effort).toBe('high')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// `agy` kills a `statusLine` command at ~5 s (`signal: killed`): three sequential refreshes at
// DRIVER_RUN_MS (4 s) then two STATUSLINE_RUN_MS (1.5 s) waits tripped it. They run together, and
// the driver beat's 4 s wait is capped to STATUSLINE_RUN_MS like the other two.
test('renderStatusLine runs driver beat, chat url, and route refreshes in parallel and caps driver timeout to STATUSLINE_RUN_MS', async () => {
  const home = makeScratch('sl-parallel')
  try {
    const nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')
    writeTask(home, 'api-run', { session: 'conv-1', via: 'api', driver: { tool: 'agy' } }, { phase: 'running', round: 1 })

    let inFlight = 0
    let maxConcurrent = 0
    const timeouts: Record<string, number | undefined> = {}
    const settled = (ms: number): Promise<void> => new Promise((done) => setTimeout(done, ms))
    const track = async (name: string) => {
      inFlight += 1
      maxConcurrent = Math.max(maxConcurrent, inFlight)
      // the others must have started before this one finishes: sequential waits never reach 2
      await settled(name === 'driver' ? 60 : 20)
      inFlight -= 1
    }
    const deps = makeDeps(home, {
      now: () => nowMs,
      hostPid: 8080,
      run: async (args, opts) => {
        const name = args[0] === 'chat' ? 'chat' : args[0] === 'route' ? 'route' : 'other'
        timeouts[name] = opts?.timeout
        await track(name)
        if (name === 'chat') {
          return { ok: true, out: JSON.stringify({ state: 'up', url: 'http://localhost:8090/#token=tok' }) }
        }
        if (name === 'route') {
          return { ok: true, out: JSON.stringify({ day_usd: 10, spend_today: { usd: 2.5, prices: 'catalog' } }) }
        }
        return { ok: false, out: '' }
      },
      driverRun: async (_args, opts) => {
        timeouts.driver = opts.timeout
        await track('driver')
        return { code: 0, out: '' }
      },
    })

    const out = stripAnsi(await renderStatusLine({
      conversation_id: 'conv-1',
      cwd: home,
      model: { id: 'test-model-a', effort: 'high' },
      terminal_width: 120,
    }, deps))
    expect(out).toContain('day ≈$2.50/$10')
    expect(maxConcurrent).toBe(3)
    expect(timeouts.driver).toBeLessThanOrEqual(STATUSLINE_RUN_MS)
    expect(timeouts.driver).toBeLessThan(DRIVER_RUN_MS)
    expect(timeouts.chat).toBe(STATUSLINE_RUN_MS)
    expect(timeouts.route).toBe(STATUSLINE_RUN_MS)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// A case-folding mount as WSL2's /mnt/c drvfs or macOS APFS: a path's ASCII letters' case swapped
// stats to the same inode (one inode each here, or distinct `inos` for ext4)
function foldFs(inos: Readonly<Record<string, number>>): PathFs {
  return {
    real: (p: string) => p,
    stat: (p: string) => {
      const ino = inos[p.toLowerCase()]
      return ino === undefined ? undefined : { dev: 7, ino }
    },
  }
}

test('#2020: renderStatusLine owns a session-less task started in a real symlinked folder, from agy\'s logical cwd', async () => {
  const scratch = makeScratch('sl-symlink')
  try {
    const home = join(scratch, 'home')
    mkdirSync(home, { recursive: true })
    const realRepo = join(scratch, 'real-repo')
    mkdirSync(join(realRepo, '.git'), { recursive: true })
    const linkRepo = join(scratch, 'link-repo')
    symlinkSync(realRepo, linkRepo)
    const nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')
    // as `wb start` records it: the physical paths
    writeTask(home, 'sym-task', { session: '', cwd: realRepo, repo: realRepo }, { phase: 'review', tests: { ok: true } })

    const input = { conversation_id: 'conv-1', cwd: linkRepo, terminal_width: 120 }
    const plain = stripAnsi(await renderStatusLine(input, makeDeps(home, { now: () => nowMs })))
    expect(plain).toContain('sym-task')

    // agy's cwd is the symlink, `$HOME` a symlink too: both resolved before `owns`, then one broad
    // home is no match and only the directory is compared
    const linkHome = join(scratch, 'home-link')
    symlinkSync(home, linkHome)
    const env = { HOME: linkHome, WB_HOME: home }
    const linked = await renderStatusLine(input, makeDeps(home, { now: () => nowMs, env }))
    expect(stripAnsi(linked)).toContain('sym-task')
  } finally {
    rmSync(scratch, { recursive: true, force: true })
  }
})

test('#2020: renderStatusLine folds case on a case-folding mount, not on a distinct-inode one, and never claims a session at the symlinked $HOME', async () => {
  const scratch = makeScratch('sl-fold')
  try {
    const home = join(scratch, 'home')
    mkdirSync(home, { recursive: true })
    const nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')
    writeTask(home, 'wsl-task', { session: '', cwd: '/mnt/c/Users/Alice/MyRepo', repo: '/mnt/c/Users/Alice/MyRepo' },
      { phase: 'review', tests: { ok: true } })
    // the user's home is a real directory whose link resolves to /real/home/alice, on the same mount
    const realHome = join(scratch, 'real', 'home', 'alice')
    mkdirSync(realHome, { recursive: true })
    const linkHome = '/home/alice-link'
    const input = { conversation_id: 'conv-1', cwd: '/mnt/c/Users/Alice/myrepo', terminal_width: 120 }

    const folding = foldFs({
      '/mnt/c/Users/Alice/MyRepo': 99, '/mnt/c/Users/Alice': 98, '/mnt/c/Users': 97, '/mnt/c': 96,
      '/mnt/c/Users/Alice/Home-Proj': 95,
    })
    const paths = createPathResolver({
      real: (p: string) => (p === linkHome ? realpathSync(realHome) : p),
      stat: folding.stat,
    })
    expect(paths.fold('/mnt/c/Users/Alice/myrepo')).toBe(true)
    const env = { HOME: linkHome, WB_HOME: home }

    const folded = await renderStatusLine(input, makeDeps(home, { now: () => nowMs, env, paths }))
    expect(stripAnsi(folded)).toContain('wsl-task')

    // ext4: each spelling is an entry of its own, with a distinct inode, so case never folds
    const ext4 = createPathResolver({
      real: (p: string) => p,
      stat: (p: string) => {
        const ino = ({ '/mnt/c/Users/Alice/MyRepo': 99, '/mnt/c/Users/Alice/myrepo': 100,
          '/mnt/c/Users/Alice': 98, '/mnt/c/users/alice': 48,
          '/mnt/c/Users': 97, '/mnt/c/users': 47, '/mnt/c': 96 } as Record<string, number>)[p]
        return ino === undefined ? undefined : { dev: 7, ino }
      },
    })
    expect(ext4.fold('/mnt/c/Users/Alice/myrepo')).toBe(false)
    const distinct = await renderStatusLine(input, makeDeps(home, { now: () => nowMs, env, paths: ext4 }))
    expect(stripAnsi(distinct)).not.toContain('wsl-task')
    // the recorded spelling itself is still the task's
    const exact = await renderStatusLine(
      { ...input, cwd: '/mnt/c/Users/Alice/MyRepo' }, makeDeps(home, { now: () => nowMs, env, paths: ext4 }))
    expect(stripAnsi(exact)).toContain('wsl-task')

    // cwd is the symlinked `$HOME` itself: resolved, `here === home`, broad: a task under it is no one's
    writeTask(home, 'under-home', { session: '', cwd: '/mnt/c/Users/Alice/Home-Proj', repo: '/mnt/c/Users/Alice/Home-Proj' },
      { phase: 'review', tests: { ok: true } })
    const homePaths = createPathResolver({
      real: (p: string) => (p === linkHome ? '/mnt/c/Users/Alice' : p),
      stat: folding.stat,
    })
    const atHome = await renderStatusLine({ ...input, cwd: linkHome },
      makeDeps(home, { now: () => nowMs, env, paths: homePaths }))
    expect(stripAnsi(atHome)).not.toContain('under-home')
    expect(stripAnsi(atHome)).not.toContain('wsl-task')
    // from the project inside it, the task is this session's
    const inProject = await renderStatusLine({ ...input, cwd: '/mnt/c/Users/Alice/home-proj' },
      makeDeps(home, { now: () => nowMs, env, paths: homePaths }))
    expect(stripAnsi(inProject)).toContain('under-home')
  } finally {
    rmSync(scratch, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 11: renderStatusLine adopts dead agy PID tasks in the same repo when inMode, honoring heartbeats and cross-driver isolation', async () => {
  const home = makeScratch('sl-owner')
  try {
    const repo = join(home, 'repo')
    const other = join(home, 'other')
    mkdirSync(repo, { recursive: true })
    mkdirSync(other, { recursive: true })
    mkdirSync(join(home, 'drivers'), { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5
    const mach = localMachine()
    const tag = machineTag(mach)

    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')

    writeTask(home, 'dead-agy', {
      session: 'conv-dead', driver: { tool: 'agy', pid: 41001, machine: mach }, repo, cwd: repo, created_at: 100,
    }, { phase: 'review', tests: { ok: true }, updated_at: ts })
    writeTask(home, 'live-agy', {
      session: 'conv-live', driver: { tool: 'agy', pid: 42000, machine: mach }, repo, cwd: repo, created_at: 200,
    }, { phase: 'review', tests: { ok: true }, updated_at: ts })
    writeTask(home, 'beat-agy', {
      session: 'conv-beat', driver: { tool: 'agy', pid: 41002, machine: mach }, repo, cwd: repo, created_at: 300,
    }, { phase: 'review', tests: { ok: true }, updated_at: ts })
    writeTask(home, 'dead-oc', {
      session: 'ses-oc', driver: { tool: 'opencode', pid: 41003 }, repo, cwd: repo, created_at: 400,
    }, { phase: 'review', tests: { ok: true }, updated_at: ts })
    writeTask(home, 'far-agy', {
      session: 'conv-far', driver: { tool: 'agy', pid: 41004, machine: mach }, repo: other, cwd: other, created_at: 500,
    }, { phase: 'review', tests: { ok: true }, updated_at: ts })

    writeFileSync(join(home, 'drivers', `agy-${tag}-42000.json`), JSON.stringify({
      tool: 'agy', pid: 42000, machine: mach, ts: ts - 5, sessions: { 'conv-beat': { dir: repo } },
    }), 'utf8')

    const plain = stripAnsi(await renderStatusLine(
      { conversation_id: 'conv-1', cwd: repo, terminal_width: 120 },
      makeDeps(home, {
        now: () => nowMs,
        machine: mach,
        isPidAlive: (pid) => pid === 42000,
      }),
    ))
    expect(plain).toContain('dead-agy')
    expect(plain).not.toContain('live-agy')
    expect(plain).not.toContain('beat-agy')
    expect(plain).not.toContain('dead-oc')
    expect(plain).not.toContain('far-agy')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
