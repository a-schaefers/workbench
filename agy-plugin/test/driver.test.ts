import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import {
  BEAT_MS,
  defaultDriverDeps,
  driverStatePath,
  readDriverState,
  recordDriverBeat,
  startDriverBeatLifecycle,
  type DriverDeps,
} from '../driver.ts'
import { defaultDeps as defaultModeDeps, handleHook, type ModeDeps } from '../mode.ts'
import { defaultNoticesDeps, handleStopHook, type NoticesDeps } from '../notices.ts'

function makeScratch(tag: string): string {
  const base = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, `wb-agy-${tag}-`))
}

function makeDriverDeps(home: string, opts?: {
  hostPid?: number
  now?: () => number
  env?: Record<string, string | undefined>
  run?: DriverDeps['run']
}): DriverDeps {
  const env = { HOME: home, WB_HOME: home, ...(opts?.env ?? {}) }
  const base = defaultDriverDeps(env, { home, hostPid: opts?.hostPid })
  return {
    ...base,
    now: opts?.now ?? (() => 1_700_000_000_000),
    run: opts?.run ?? (async () => ({ code: 0, out: '' })),
  }
}

test('recordDriverBeat throttles within BEAT_MS, beats on model/cwd change or elapsed BEAT_MS, and skips without hostPid or under WB_TASK', async () => {
  const home = makeScratch('driver-throttle')
  try {
    let nowMs = 1_700_000_000_000
    const calls: Array<{ args: string[]; input?: string }> = []
    const run: DriverDeps['run'] = async (args, opts) => {
      calls.push({ args: [...args], input: opts.input })
      return { code: 0, out: '' }
    }

    // 1. First call beats immediately
    const deps = makeDriverDeps(home, { hostPid: 4242, now: () => nowMs, run })
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'Synthetic Driver 1 (High)', cwd: '/repo-a' }, deps)).toBe(true)
    expect(calls.length).toBe(1)
    expect(calls[0]!.args).toEqual(['driver', 'beat', '--tool', 'agy'])
    const payload1 = JSON.parse(calls[0]!.input!) as {
      pid: number
      ts: number
      sessions: Record<string, { model?: string; used?: number; dir?: string; shown?: boolean }>
    }
    expect(payload1.pid).toBe(4242)
    expect(payload1.ts).toBe(nowMs / 1000)
    expect(payload1.sessions['conv-1']).toEqual({
      model: 'Synthetic Driver 1 (High)',
      used: Math.floor(nowMs / 1000),
      dir: '/repo-a',
      shown: true,
    })

    // 2. Second call within BEAT_MS with identical modelName & cwd is throttled
    nowMs += 10_000
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'Synthetic Driver 1 (High)', cwd: '/repo-a' }, deps)).toBe(false)
    expect(calls.length).toBe(1)

    // 3. Model change within BEAT_MS beats immediately
    nowMs += 5_000
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'acme/driver-pro', cwd: '/repo-a' }, deps)).toBe(true)
    expect(calls.length).toBe(2)

    // 4. cwd change within BEAT_MS beats immediately
    nowMs += 5_000
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'acme/driver-pro', cwd: '/repo-b' }, deps)).toBe(true)
    expect(calls.length).toBe(3)

    // 5. Same modelName & cwd beats again once >= BEAT_MS elapsed
    nowMs += BEAT_MS
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'acme/driver-pro', cwd: '/repo-b' }, deps)).toBe(true)
    expect(calls.length).toBe(4)

    // Persisted state check
    const saved = readDriverState(home, (p) => readFileSync(p, 'utf8'))
    expect(saved.entries['4242:conv-1']?.model).toBe('acme/driver-pro')
    expect(saved.entries['4242:conv-1']?.cwd).toBe('/repo-b')

    // 6. Missing hostPid (sandbox) or WB_TASK skips completely
    const noHost = makeDriverDeps(home, { hostPid: undefined, now: () => nowMs + BEAT_MS * 2, run })
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'acme/driver-pro', cwd: '/repo-b' }, noHost)).toBe(false)
    const subagent = makeDriverDeps(home, {
      hostPid: 4242,
      env: { WB_TASK: 't-1' },
      now: () => nowMs + BEAT_MS * 2,
      run,
    })
    expect(await recordDriverBeat({ conversationId: 'conv-1', modelName: 'acme/driver-pro', cwd: '/repo-b' }, subagent)).toBe(false)
    expect(calls.length).toBe(4)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('startDriverBeatLifecycle refreshes active conversations for hostPid and stops cleanly', async () => {
  const home = makeScratch('driver-lifecycle')
  try {
    let nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-active': nowMs },
      conversations: {},
    }), 'utf8')
    writeFileSync(driverStatePath(home), JSON.stringify({
      entries: {
        '7777:conv-active': { lastBeatMs: nowMs - 60_000, usedSec: Math.floor((nowMs - 60_000) / 1000), model: 'acme/driver-pro', cwd: '/repo' },
        '7777:conv-quit': { lastBeatMs: nowMs - 60_000, model: 'acme/driver-pro', cwd: '/repo' },
        '8888:conv-other': { lastBeatMs: nowMs - 60_000, model: 'acme/driver-pro', cwd: '/repo' },
      },
    }), 'utf8')

    const calls: Array<{ args: string[]; input?: string }> = []
    const lifecycle = startDriverBeatLifecycle({
      env: { HOME: home, WB_HOME: home },
      hostPid: 7777,
      now: () => nowMs,
      run: async (args, opts) => {
        calls.push({ args: [...args], input: opts.input })
        return { code: 0, out: '' }
      },
      beatMs: 60_000,
    })

    expect(await lifecycle.refreshOnce()).toBe(true)
    expect(calls.length).toBe(1)
    expect(calls[0]!.args).toEqual(['driver', 'beat', '--tool', 'agy'])
    const sent = JSON.parse(calls[0]!.input!) as {
      pid: number
      ts: number
      sessions: Record<string, { model?: string; used?: number; dir?: string; shown?: boolean }>
    }
    expect(sent.pid).toBe(7777)
    expect(sent.ts).toBe(nowMs / 1000)
    expect(Object.keys(sent.sessions)).toEqual(['conv-active'])
    expect(sent.sessions['conv-active']).toEqual({
      model: 'acme/driver-pro',
      used: Math.floor((nowMs - 60_000) / 1000),
      dir: '/repo',
      shown: true,
    })

    lifecycle.stop()
    nowMs += 30_000
    expect(await lifecycle.refreshOnce()).toBe(false)
    expect(calls.length).toBe(1)

    // Without hostPid: never calls run
    const noHost = startDriverBeatLifecycle({
      env: { HOME: home, WB_HOME: home },
      hostPid: undefined,
      run: async () => { calls.push({ args: ['unexpected'] }); return { code: 0, out: '' } },
    })
    expect(await noHost.refreshOnce()).toBe(false)
    noHost.stop()
    expect(calls.length).toBe(1)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench entry beats modelName, injects wb driver --once notes, and injects advisory pin note only when pin differs', async () => {
  const home = makeScratch('driver-entry')
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const nowMs = 1_700_000_000_000

    const runScenario = async (convId: string, modelName: string, pinDriver: string) => {
      const driverCalls: Array<{ args: string[]; input?: string }> = []
      const env = { HOME: home, WB_HOME: home }
      const base = defaultModeDeps(env)
      const deps: ModeDeps = {
        ...base,
        home,
        skillDir: '/home/u/.gemini/config/skills/workbench',
        cwd: () => '/repo',
        now: () => nowMs,
        hostPid: () => 5151,
        run: async () => ({ ok: false, out: '' }),
        driverRun: async (args, opts) => {
          driverCalls.push({ args: [...args], input: opts.input })
          if (args[0] === 'driver' && args[1] === 'beat') return { code: 0, out: '' }
          if (args[0] === 'driver' && args.includes('--once')) {
            return {
              code: 0,
              out: JSON.stringify({
                tool: 'agy',
                session: convId,
                model: modelName,
                notes: [{ key: `own:${modelName}`, text: `the driver ${modelName} is also the agents' model` }],
              }),
            }
          }
          if (args[0] === 'route' && args[1] === 'driver') {
            return { code: 0, out: JSON.stringify({ driver: pinDriver }) }
          }
          return { code: 1, out: '' }
        },
      }
      const out = await handleHook('PreInvocation', {
        conversationId: convId,
        lastUserInput: '/workbench',
        modelName,
        stepIdx: 0,
      }, deps)
      const msgs = (out.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)
      return { msgs, driverCalls }
    }

    // 1. Standing pin differs from modelName -> injects once note + advisory pin note
    const mismatch = await runScenario('conv-pin-diff', 'Synthetic Driver 1 (High)', 'acme/driver-pro')
    expect(mismatch.driverCalls.some((c) => c.args.join(' ') === 'driver beat --tool agy')).toBe(true)
    expect(mismatch.driverCalls.some((c) =>
      c.args.join(' ') === 'driver --session conv-pin-diff --model Synthetic Driver 1 (High) --once --json')).toBe(true)
    expect(mismatch.driverCalls.some((c) => c.args.join(' ') === 'route driver --json')).toBe(true)
    expect(mismatch.msgs.some((m) => m.includes("note: the driver Synthetic Driver 1 (High) is also the agents' model"))).toBe(true)
    const pinNote = mismatch.msgs.find((m) => m.startsWith('driver pin:'))
    expect(pinNote).toBeDefined()
    expect(pinNote).toContain('agy --model acme/driver-pro')
    expect(pinNote).toContain('/model')

    // 2. Pin is 'session' -> no advisory pin note
    const sessionPin = await runScenario('conv-pin-sess', 'Synthetic Driver 1 (High)', 'session')
    expect(sessionPin.msgs.some((m) => m.startsWith('driver pin:'))).toBe(false)
    expect(sessionPin.msgs.some((m) => m.includes('note: the driver Synthetic Driver 1 (High)'))).toBe(true)

    // 3. Pin matches modelName -> no advisory pin note
    const matchPin = await runScenario('conv-pin-same', 'acme/driver-pro', 'acme/driver-pro')
    expect(matchPin.msgs.some((m) => m.startsWith('driver pin:'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('Stop hook beats modelName when active and skips under WB_TASK', async () => {
  const home = makeScratch('driver-stop')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-stop': nowMs },
      conversations: {},
    }), 'utf8')

    const beatCalls: Array<{ args: string[]; input?: string }> = []
    const base = defaultNoticesDeps({ HOME: home, WB_HOME: home })
    const deps: NoticesDeps = {
      ...base,
      env: { HOME: home, WB_HOME: home },
      home,
      cwd: () => repo,
      now: () => nowMs,
      hostPid: () => 6262,
      runJobs: false,
      run: async (args, opts) => {
        if (args[0] === 'driver' && args[1] === 'beat') beatCalls.push({ args: [...args], input: opts.input })
        return { code: 0, out: '', err: '' }
      },
    }
    await handleStopHook({
      conversationId: 'conv-stop',
      cwd: repo,
      terminationReason: 'NO_TOOL_CALL',
      modelName: 'ollama/local-coder',
    }, deps)
    expect(beatCalls.length).toBe(1)
    expect(beatCalls[0]!.args).toEqual(['driver', 'beat', '--tool', 'agy'])
    const sent = JSON.parse(beatCalls[0]!.input!) as { sessions: Record<string, { model?: string }> }
    expect(sent.sessions['conv-stop']?.model).toBe('ollama/local-coder')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('recordDriverBeat forwards title & effort and preserves them across subsequent beats without title/effort', async () => {
  const home = makeScratch('driver-title-effort')
  try {
    let nowMs = 1_700_000_000_000
    const calls: Array<{ args: string[]; input?: string }> = []
    const run: DriverDeps['run'] = async (args, opts) => {
      calls.push({ args: [...args], input: opts.input })
      return { code: 0, out: '' }
    }
    const deps = makeDriverDeps(home, { hostPid: 9191, now: () => nowMs, run })

    // 1. statusLine beat provides effort + multi-whitespace title (normalized & capped to 200)
    const longTitle = '  Fix   driver\n\n  beat   title  ' + 'x'.repeat(220)
    expect(await recordDriverBeat({
      conversationId: 'conv-title',
      modelName: 'test-model-a',
      cwd: '/repo',
      effort: 'high',
      title: longTitle,
    }, deps)).toBe(true)
    expect(calls.length).toBe(1)
    const sent1 = JSON.parse(calls[0]!.input!) as {
      sessions: Record<string, { model?: string; effort?: string; title?: string }>
    }
    expect(sent1.sessions['conv-title']?.effort).toBe('high')
    const normalizedTitle = sent1.sessions['conv-title']?.title ?? ''
    expect(normalizedTitle.startsWith('Fix driver beat title ')).toBe(true)
    expect(normalizedTitle.length).toBe(200)

    // 2. Subsequent PreInvocation/Stop beat within BEAT_MS without title/effort is throttled (doesn't wipe)
    nowMs += 5_000
    expect(await recordDriverBeat({
      conversationId: 'conv-title',
      modelName: 'test-model-a',
      cwd: '/repo',
    }, deps)).toBe(false)
    expect(calls.length).toBe(1)

    // 3. After BEAT_MS, PreInvocation/Stop beat without title/effort preserves prior effort & title
    nowMs += BEAT_MS
    expect(await recordDriverBeat({
      conversationId: 'conv-title',
      modelName: 'test-model-a',
      cwd: '/repo',
    }, deps)).toBe(true)
    expect(calls.length).toBe(2)
    const sent2 = JSON.parse(calls[1]!.input!) as {
      sessions: Record<string, { effort?: string; title?: string }>
    }
    expect(sent2.sessions['conv-title']?.effort).toBe('high')
    expect(sent2.sessions['conv-title']?.title).toBe(normalizedTitle)

    // 4. Changing title within BEAT_MS beats immediately
    nowMs += 1_000
    expect(await recordDriverBeat({
      conversationId: 'conv-title',
      modelName: 'test-model-a',
      cwd: '/repo',
      title: 'Renamed conversation',
    }, deps)).toBe(true)
    expect(calls.length).toBe(3)
    const sent3 = JSON.parse(calls[2]!.input!) as {
      sessions: Record<string, { effort?: string; title?: string }>
    }
    expect(sent3.sessions['conv-title']?.effort).toBe('high')
    expect(sent3.sessions['conv-title']?.title).toBe('Renamed conversation')

    // 5. startDriverBeatLifecycle forwards saved title too
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-title': nowMs },
      conversations: {},
    }), 'utf8')
    const lifeCalls: string[] = []
    const life = startDriverBeatLifecycle({
      env: { HOME: home, WB_HOME: home },
      hostPid: 9191,
      now: () => nowMs + 10_000,
      run: async (_args, opts) => {
        if (opts.input) lifeCalls.push(opts.input)
        return { code: 0, out: '' }
      },
      beatMs: 60_000,
    })
    expect(await life.refreshOnce()).toBe(true)
    life.stop()
    const lifeSent = JSON.parse(lifeCalls[0]!) as {
      sessions: Record<string, { effort?: string; title?: string }>
    }
    expect(lifeSent.sessions['conv-title']?.title).toBe('Renamed conversation')
    expect(lifeSent.sessions['conv-title']?.effort).toBe('high')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
