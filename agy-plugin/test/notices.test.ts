import { expect, test } from 'bun:test'
import { spawn } from 'node:child_process'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  AGY_AWAY_TAIL,
  defaultNoticesDeps,
  handleStopHook,
  isWaiterArmed,
  rearmNote,
  runIdleJobsIfDue,
  waiterFilePath,
  type NoticesDeps,
} from '../notices.ts'
import { McpBroker, defaultMcpDeps, startGateSocket, type McpDeps } from '../mcp.ts'
import { localMachine, machineTag, readStartToken } from '../owner.ts'
import { createPathResolver, type PathFs } from '../../opencode-plugin/paths.ts'

const PLUGIN_ROOT = fileURLToPath(new URL('..', import.meta.url)).replace(/\/$/, '')
const WAIT_BIN = join(PLUGIN_ROOT, 'bin', 'wb-agy-wait')
const PAID_LIMIT = JSON.parse(
  readFileSync(fileURLToPath(new URL('../../tests/fixtures/route_dry_run.json', import.meta.url)), 'utf8'),
) as { route_paid_limit_normal: unknown }

function makeScratch(tag: string): string {
  const base = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, `wb-agy-${tag}-`))
}

function makeNoticesDeps(
  home: string,
  opts?: {
    now?: () => number
    cwd?: string
    env?: Record<string, string | undefined>
    run?: NoticesDeps['run']
    runJobs?: boolean
    paths?: NoticesDeps['paths']
    isPidAlive?: NoticesDeps['isPidAlive']
    machine?: string
    pidns?: string
  },
): NoticesDeps {
  const cwd = opts?.cwd ?? join(home, 'repo')
  const env = {
    HOME: home,
    WB_HOME: home,
    WB_ROUTES: join(home, '.config', 'workbench', 'routes.json'),
    ...opts?.env,
  }
  const base = defaultNoticesDeps(env)
  return {
    ...base,
    env,
    cwd: () => cwd,
    home: home,
    routes: env.WB_ROUTES,
    userHome: home,
    fold: false,
    paths: opts?.paths ?? base.paths,
    now: opts?.now ?? (() => 1_700_000_000_000),
    run: opts?.run ?? (async () => ({ code: 0, out: 'acknowledged', err: '' })),
    runJobs: opts?.runJobs ?? false,
    ...(opts?.isPidAlive ? { isPidAlive: opts.isPidAlive } : {}),
    ...(opts?.machine !== undefined ? { machine: opts.machine } : {}),
    ...(opts?.pidns !== undefined ? { pidns: opts.pidns } : {}),
  }
}

function makeMcpDeps(
  home: string,
  opts?: {
    now?: () => number
    env?: Record<string, string | undefined>
    run?: McpDeps['run']
  },
): McpDeps {
  const env = { HOME: home, WB_HOME: home, ...opts?.env }
  const base = defaultMcpDeps(env)
  return {
    ...base,
    env,
    pluginRoot: PLUGIN_ROOT,
    home: () => home,
    now: opts?.now ?? (() => 1_700_000_000_000),
    run: opts?.run ?? (async () => ({ code: 0, out: 'ok', err: '' })),
    git: async () => '',
  }
}

function sleepMs(ms: number): Promise<void> {
  return new Promise((done) => setTimeout(done, ms))
}

async function waitForFile(path: string, timeoutMs = 4000): Promise<void> {
  const deadline = Date.now() + timeoutMs
  while (Date.now() < deadline) {
    if (existsSync(path)) return
    await sleepMs(20)
  }
  throw new Error(`timed out waiting for ${path}`)
}

test('real wb-agy-wait lifecycle, zero PIDs, token-matched cleanup, 45s stale threshold, and re-arm reminder', async () => {
  const home = makeScratch('notices-waiter')
  try {
    const fakeWb = join(home, 'fake-wb')
    const gateFile = join(home, 'release-wait')
    const startedFile = join(home, 'wait-started')
    const capturedFile = join(home, 'captured.json')
    writeFileSync(
      fakeWb,
      [
        '#!/bin/sh',
        'set -eu',
        `printf '%s\n' "$*" > "${capturedFile}.args"`,
        `printf '%s\n' "\${ANTIGRAVITY_AGENT:-}|\${ANTIGRAVITY_CONVERSATION_ID:-}|\${ANTIGRAVITY_SOURCE_METADATA:-}" > "${capturedFile}.env"`,
        `touch "${startedFile}"`,
        `while [ ! -f "${gateFile}" ]; do sleep 0.02; done`,
        'printf "[review] t-wait\\nTask t-wait is ready for review\\n"',
        'exit 0',
      ].join('\n') + '\n',
      'utf8',
    )
    chmodSync(fakeWb, 0o755)

    // 1. Spawn real wb-agy-wait with ANTIGRAVITY_SOURCE_METADATA rootConversationId
    const conv = 'conv-root-1'
    const child = spawn(WAIT_BIN, ['t-wait', '--timeout', '60'], {
      env: {
        ...process.env,
        HOME: home,
        WB_HOME: home,
        WB_BIN: fakeWb,
        ANTIGRAVITY_CONVERSATION_ID: 'sub-child-9',
        ANTIGRAVITY_SOURCE_METADATA: JSON.stringify({ rootConversationId: conv }),
      },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    let out = ''
    let err = ''
    child.stdout.on('data', (b) => { out += String(b) })
    child.stderr.on('data', (b) => { err += String(b) })
    const exited = new Promise<number | null>((done) => {
      child.on('close', (code) => done(code))
    })

    await waitForFile(startedFile)
    const wFile = waiterFilePath(home, conv)
    await waitForFile(wFile)

    // Waiter record exists, has zero pid field, and is armed
    const rawWaiter = JSON.parse(readFileSync(wFile, 'utf8')) as Record<string, unknown>
    expect(rawWaiter.conversation).toBe(conv)
    expect(typeof rawWaiter.token).toBe('string')
    expect((rawWaiter.token as string).length).toBeGreaterThan(0)
    expect(typeof rawWaiter.started_at).toBe('number')
    expect(typeof rawWaiter.beat_at).toBe('number')
    expect('pid' in rawWaiter).toBe(false)

    const nowMs = Date.now()
    expect(isWaiterArmed(home, conv, nowMs)).toBe(true)

    // While armed, mcp_workbench_wb_start / feedback / resume do NOT append re-arm line
    let currentNow = nowMs
    const broker = new McpBroker(makeMcpDeps(home, {
      now: () => currentNow,
      run: async (args) => ({ code: 0, out: `ran ${args.join(' ')}`, err: '' }),
    }))
    for (const [toolName, args] of [
      ['start', { name: 't1', spec: 'do x', repo: '/r' }],
      ['feedback', { task: 't1', text: 'fix y' }],
      ['resume', { task: 't1' }],
    ] as const) {
      await broker.pretool({
        op: 'pretool',
        toolName: `mcp_workbench_wb_${toolName}`,
        args,
        conversationId: conv,
        cwd: '/r',
        promptable: { ok: true },
      })
      const res = await broker.callTool(toolName, args)
      expect(res.isError).toBe(false)
      expect(res.text).not.toContain('wb-agy-wait')
    }

    // Release fake wb wait and wait for wb-agy-wait exit
    writeFileSync(gateFile, 'go\n', 'utf8')
    const rc = await exited
    expect(rc).toBe(0)
    expect(err).toBe('')
    expect(out).toContain('[review] t-wait')
    expect(readFileSync(`${capturedFile}.args`, 'utf8').trim()).toBe('wait t-wait --timeout 60')
    expect(readFileSync(`${capturedFile}.env`, 'utf8').trim()).toContain(`1|${conv}|`)

    // EXIT trap removed the waiter file -> immediately unarmed -> next start/feedback/resume emits re-arm reminder
    expect(existsSync(wFile)).toBe(false)
    expect(isWaiterArmed(home, conv, currentNow)).toBe(false)
    const expectedLine = rearmNote(PLUGIN_ROOT)
    expect(expectedLine).toContain(WAIT_BIN)

    for (const [toolName, args] of [
      ['start', { name: 't2', spec: 'do x', repo: '/r' }],
      ['feedback', { task: 't2', text: 'fix y' }],
      ['resume', { tasks: ['t2', 't3'] }],
    ] as const) {
      await broker.pretool({
        op: 'pretool',
        toolName: `mcp_workbench_wb_${toolName}`,
        args,
        conversationId: conv,
        cwd: '/r',
        promptable: { ok: true },
      })
      const res = await broker.callTool(toolName, args)
      expect(res.isError).toBe(false)
      expect(res.text).toContain(expectedLine)
    }

    // 2. Token-matched exit trap: a newer waiter's token is NEVER deleted by an older waiter exiting
    const conv2 = 'conv-overlap'
    const gate2 = join(home, 'release-2')
    const started2 = join(home, 'started-2')
    const fakeWb2 = join(home, 'fake-wb-2')
    writeFileSync(
      fakeWb2,
      [
        '#!/bin/sh',
        'set -eu',
        `touch "${started2}"`,
        `while [ ! -f "${gate2}" ]; do sleep 0.02; done`,
        'exit 0',
      ].join('\n') + '\n',
      'utf8',
    )
    chmodSync(fakeWb2, 0o755)
    const child2 = spawn(WAIT_BIN, ['--session', conv2, 't-ov'], {
      env: { ...process.env, HOME: home, WB_HOME: home, WB_BIN: fakeWb2 },
      stdio: ['ignore', 'pipe', 'pipe'],
    })
    const exited2 = new Promise<number | null>((done) => child2.on('close', (c) => done(c)))
    await waitForFile(started2)
    const wFile2 = waiterFilePath(home, conv2)
    await waitForFile(wFile2)
    // Simulate newer waiter replacing the token
    writeFileSync(
      wFile2,
      JSON.stringify({ conversation: conv2, token: 'newer-token-999', started_at: Math.floor(Date.now() / 1000), beat_at: Math.floor(Date.now() / 1000) }),
      'utf8',
    )
    writeFileSync(gate2, 'go\n', 'utf8')
    expect(await exited2).toBe(0)
    // Newer waiter's record survived!
    expect(existsSync(wFile2)).toBe(true)
    expect((JSON.parse(readFileSync(wFile2, 'utf8')) as { token: string }).token).toBe('newer-token-999')

    // 3. Stale threshold (> 45s): 44s is armed, 46s is unarmed & unlinked, re-arm reminder emitted
    const convStale = 'conv-stale'
    const wStale = waiterFilePath(home, convStale)
    const beatS = 1_700_000_000
    writeFileSync(
      wStale,
      JSON.stringify({ conversation: convStale, token: 'tok-s', started_at: beatS, beat_at: beatS }),
      'utf8',
    )
    expect(isWaiterArmed(home, convStale, (beatS + 44) * 1000)).toBe(true)
    expect(existsSync(wStale)).toBe(true)

    currentNow = (beatS + 46) * 1000
    expect(isWaiterArmed(home, convStale, currentNow)).toBe(false)
    expect(existsSync(wStale)).toBe(false)

    // 4. WB_AGY_WAKE=off suppresses re-arm reminder
    const offBroker = new McpBroker(makeMcpDeps(home, {
      env: { WB_AGY_WAKE: 'off' },
      now: () => currentNow,
    }))
    await offBroker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: { name: 't-off', spec: 's', repo: '/r' },
      conversationId: convStale,
      cwd: '/r',
      promptable: { ok: true },
    })
    const offRes = await offBroker.callTool('start', { name: 't-off', spec: 's', repo: '/r' })
    expect(offRes.text).not.toContain('wb-agy-wait')

    // 5. rearmNote resolves symlinked ~/.gemini/config/plugins/workbench to its real target path outside .gemini/config
    const realShareDir = join(home, '.local', 'share', 'workbench', 'agy-plugin', 'abc123', 'agy-plugin')
    const linkDir = join(home, '.gemini', 'config', 'plugins', 'workbench')
    mkdirSync(realShareDir, { recursive: true })
    mkdirSync(join(home, '.gemini', 'config', 'plugins'), { recursive: true })
    symlinkSync(realShareDir, linkDir)
    expect(rearmNote(linkDir, {})).toContain(join(realpathSync(realShareDir), 'bin', 'wb-agy-wait'))
    expect(rearmNote(linkDir, {})).not.toContain('.gemini/config/plugins')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('wb ack failure (exit 3 / 1 / 127) returns {} instead of continue; exit 0 delivers task & run wakes once', async () => {
  const home = makeScratch('notices-ack')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 10

    // Setup task owned by conv-1 in review phase
    const taskDir = join(home, 'tasks', 't-rev')
    mkdirSync(taskDir, { recursive: true })
    writeFileSync(join(taskDir, 'task.json'), JSON.stringify({
      name: 't-rev',
      session: 'conv-1',
      driver: { tool: 'agy' },
      repo,
      cwd: repo,
    }), 'utf8')
    writeFileSync(join(taskDir, 'status.json'), JSON.stringify({
      phase: 'review',
      updated_at: ts,
    }), 'utf8')
    writeFileSync(
      join(home, 'notify.jsonl'),
      JSON.stringify({ task: 't-rev', kind: 'review', ts, text: 'Diff summary here' }) + '\n',
      'utf8',
    )

    // 1. wb ack exits 3 (already claimed by wb wait) -> {}
    const ackCalls: string[][] = []
    for (const exitCode of [3, 1, 127]) {
      const res = await handleStopHook(
        { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
        makeNoticesDeps(home, {
          now: () => nowMs,
          run: async (args) => {
            ackCalls.push([...args])
            return { code: exitCode, out: '', err: 'not claimed' }
          },
        }),
      )
      expect(res).toEqual({})
    }
    expect(ackCalls).toEqual([
      ['ack', 't-rev', String(ts)],
      ['ack', 't-rev', String(ts)],
      ['ack', 't-rev', String(ts)],
    ])

    // 2. wb ack exits 0 -> decision: 'continue' with wake text
    const okRes = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, {
        now: () => nowMs,
        run: async (args) => {
          if (args[0] === 'ack') {
            writeFileSync(join(taskDir, 'acked'), String(args[2]), 'utf8')
            return { code: 0, out: 'acknowledged t-rev', err: '' }
          }
          return { code: 1, out: '', err: '' }
        },
      }),
    )
    expect((okRes as { decision?: string }).decision).toBe('continue')
    const reason = (okRes as { reason?: string }).reason ?? ''
    expect(reason).toContain('[workbench] Task `t-rev` is ready for review.')
    expect(reason).toContain('Diff summary here')

    // Subsequent Stop with acked updated returns {} without re-acking
    const again = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo },
      makeNoticesDeps(home, { now: () => nowMs }),
    )
    expect(again).toEqual({})

    // 3. Run notices: run_checkpoint & run_done with `wb ack <run> <ts> --run` (agy only, never opencode)
    const runAgy = join(home, 'runs', 'r-agy')
    const runOc = join(home, 'runs', 'r-oc')
    mkdirSync(runAgy, { recursive: true })
    mkdirSync(runOc, { recursive: true })
    writeFileSync(join(runAgy, 'run.json'), JSON.stringify({
      name: 'r-agy', session: 'conv-1', session_kind: 'agy', repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(runAgy, 'status.json'), JSON.stringify({ phase: 'done' }), 'utf8')
    writeFileSync(join(runOc, 'run.json'), JSON.stringify({
      name: 'r-oc', session: 'conv-1', session_kind: 'opencode', repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(runOc, 'status.json'), JSON.stringify({ phase: 'checkpoint' }), 'utf8')

    const runTs = ts + 1
    writeFileSync(
      join(home, 'notify.jsonl'),
      [
        JSON.stringify({ run: 'r-oc', kind: 'run_checkpoint', phase: 'checkpoint', ts: runTs, text: 'oc run' }),
        JSON.stringify({ run: 'r-agy', kind: 'run_done', phase: 'done', ts: runTs, text: '[workbench] run r-agy finished all items.' }),
      ].join('\n') + '\n',
      'utf8',
    )

    const runAcks: string[][] = []
    const runRes = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo },
      makeNoticesDeps(home, {
        now: () => nowMs,
        run: async (args) => {
          runAcks.push([...args])
          if (args[0] === 'ack' && args[1] === 'r-agy' && args.includes('--run')) {
            writeFileSync(join(runAgy, 'acked'), String(args[2]), 'utf8')
            return { code: 0, out: 'ok', err: '' }
          }
          return { code: 3, out: '', err: '' }
        },
      }),
    )
    expect(runAcks).toEqual([['ack', 'r-agy', String(runTs), '--run']])
    expect(runRes).toEqual({
      decision: 'continue',
      reason: '[workbench] run r-agy finished all items.',
    })

    // 4. Rewake safety net: non-zero wb ack (3, 1, 127) returns {} and wakes nothing; exit 0 wakes with away tail
    const taskMissed = join(home, 'tasks', 't-missed')
    mkdirSync(taskMissed, { recursive: true })
    writeFileSync(join(taskMissed, 'task.json'), JSON.stringify({
      name: 't-missed', session: 'conv-1', driver: { tool: 'agy' }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(taskMissed, 'status.json'), JSON.stringify({
      phase: 'stuck',
      updated_at: Math.floor(nowMs / 1000) - 120,
    }), 'utf8')
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'chat', 'away.json'), JSON.stringify({ at: Math.floor(nowMs / 1000) }), 'utf8')

    const rewakeFailCalls: string[][] = []
    for (const exitCode of [3, 1, 127]) {
      const failRes = await handleStopHook(
        { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
        makeNoticesDeps(home, {
          now: () => nowMs,
          run: async (args) => {
            rewakeFailCalls.push([...args])
            return { code: exitCode, out: '', err: 'not claimed' }
          },
        }),
      )
      expect(failRes).toEqual({})
    }
    expect(rewakeFailCalls).toEqual([
      ['ack', 't-missed', String(nowMs / 1000)],
      ['ack', 't-missed', String(nowMs / 1000)],
      ['ack', 't-missed', String(nowMs / 1000)],
    ])

    const rewakeCalls: string[][] = []
    const rewakeRes = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo },
      makeNoticesDeps(home, {
        now: () => nowMs,
        run: async (args) => {
          rewakeCalls.push([...args])
          if (args[0] === 'ack' && args[1] === 't-missed') return { code: 0, out: 'ok', err: '' }
          return { code: 1, out: '', err: '' }
        },
      }),
    )
    expect(rewakeCalls).toEqual([['ack', 't-missed', String(nowMs / 1000)]])
    expect((rewakeRes as { decision?: string }).decision).toBe('continue')
    const rwReason = (rewakeRes as { reason?: string }).reason ?? ''
    expect(rwReason).toContain('[workbench] Task `t-missed` was stopped: it got stuck')
    expect(rwReason).toContain('no notice reached you')
    expect(rwReason).toContain(AGY_AWAY_TAIL)
    expect(rwReason).toContain('mcp_workbench_wb_chat_reply')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a headless or scheduled agy -p turn and a subagent Stop ack no directory-owned notice, and the next interactive Stop still delivers it', async () => {
  // #2022: `wb schedule` and a headless conversation's Turn 1 run `agy -p` with `WB_SCHEDULE`/
  // `WB_HEADLESS` and a conversation id `chat/headless/index.json` never lists, so a directory-owned
  // task's notice was acked and eaten by nobody's turn
  const home = makeScratch('notices-headless')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5

    const taskDir = join(home, 'tasks', 't-dir')
    mkdirSync(taskDir, { recursive: true })
    writeFileSync(join(taskDir, 'task.json'), JSON.stringify({
      name: 't-dir', session: '', repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(taskDir, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
    writeFileSync(
      join(home, 'notify.jsonl'),
      JSON.stringify({ task: 't-dir', kind: 'review', ts, text: 'directory-owned diff' }) + '\n',
      'utf8',
    )
    // the headless index exists and lists another conversation, never this turn's
    mkdirSync(join(home, 'chat', 'headless'), { recursive: true })
    writeFileSync(
      join(home, 'chat', 'headless', 'index.json'),
      JSON.stringify({ 'agy:someone-else': { thread: 'agy:someone-else' } }),
      'utf8',
    )

    // each Stop returns `{}` and spawns no wb ack at all (one the guard missed would ack)
    const guarded = async (
      env: Record<string, string | undefined>,
      payload: Record<string, unknown> = {},
    ): Promise<void> => {
      const calls: string[][] = []
      const res = await handleStopHook(
        { conversationId: 'conv-9', cwd: repo, terminationReason: 'NO_TOOL_CALL', ...payload },
        makeNoticesDeps(home, {
          now: () => nowMs,
          run: async (args) => { calls.push([...args]); return { code: 0, out: 'acknowledged', err: '' } },
          env,
        }),
      )
      expect(res).toEqual({})
      expect(calls.filter((args) => args[0] === 'ack')).toEqual([])
    }

    await guarded({ WB_SCHEDULE: 'nightly' })
    await guarded({ WB_HEADLESS: 'agy:placeholder' })
    await guarded({}, { rootConversationId: 'conv-root-9' })
    await guarded({}, { parentConversationId: 'conv-parent-9' })

    expect(existsSync(join(taskDir, 'acked'))).toBe(false)

    // The next interactive Stop claims and delivers it
    const conv = 'conv-1'
    const acks: string[][] = []
    const res = await handleStopHook(
      { conversationId: conv, cwd: repo, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, {
        now: () => nowMs,
        env: { ANTIGRAVITY_CONVERSATION_ID: conv },
        run: async (args) => {
          acks.push([...args])
          writeFileSync(join(taskDir, 'acked'), String(args[2]), 'utf8')
          return { code: 0, out: 'acknowledged', err: '' }
        },
      }),
    )
    expect(acks).toEqual([['ack', 't-dir', String(ts)]])
    expect((res as { decision?: string }).decision).toBe('continue')
    expect((res as { reason?: string }).reason).toContain('directory-owned diff')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('continuationActive: true, USER_CANCELED, WB_TASK, and WB_AGY_WAKE=off return {} immediately without wb ack', async () => {
  const home = makeScratch('notices-guards')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5

    const taskDir = join(home, 'tasks', 't-guard')
    mkdirSync(taskDir, { recursive: true })
    writeFileSync(join(taskDir, 'task.json'), JSON.stringify({
      name: 't-guard', session: 'conv-1', driver: { tool: 'agy' }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(taskDir, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
    writeFileSync(
      join(home, 'notify.jsonl'),
      JSON.stringify({ task: 't-guard', kind: 'review', ts, text: 'ready' }) + '\n',
      'utf8',
    )

    let calls = 0
    const countRun = async () => { calls++; return { code: 0, out: 'ok', err: '' } }

    // 1. continuationActive: true -> strict no-loop exit
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, continuationActive: true, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, { now: () => nowMs, run: countRun }),
    )).toEqual({})

    // 2. Non-NO_TOOL_CALL terminationReason (USER_CANCELED, ERROR, MAX_INVOCATIONS)
    for (const reason of ['USER_CANCELED', 'ERROR', 'MAX_INVOCATIONS']) {
      expect(await handleStopHook(
        { conversationId: 'conv-1', cwd: repo, continuationActive: false, terminationReason: reason },
        makeNoticesDeps(home, { now: () => nowMs, run: countRun }),
      )).toEqual({})
    }

    // 3. WB_TASK set (worker agent)
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, { env: { WB_TASK: 't-guard' }, now: () => nowMs, run: countRun }),
    )).toEqual({})

    // 4. WB_AGY_WAKE=off
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, { env: { WB_AGY_WAKE: 'off' }, now: () => nowMs, run: countRun }),
    )).toEqual({})

    // 5. Missing/invalid conversationId
    expect(await handleStopHook(
      { conversationId: '../bad', cwd: repo },
      makeNoticesDeps(home, { now: () => nowMs, run: countRun }),
    )).toEqual({})

    expect(calls).toBe(0)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('Stop clears a denied force_ask ticket for the conversation over gate.sock, on a canceled turn too', async () => {
  const home = makeScratch('notices-clear-gated')
  const gate = join(home, 'agy-gate')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const env = { HOME: home, WB_HOME: home, WB_AGY_GATE_DIR: gate }
    const mcpDeps: McpDeps = {
      ...defaultMcpDeps(env),
      env,
      now: () => 1_700_000_000_000,
      asks: async () => null,
      run: async (args) => (
        args.includes('--dry-run')
          ? { code: 0, out: JSON.stringify(PAID_LIMIT.route_paid_limit_normal), err: '' }
          : { code: 0, out: 'ok', err: '' }
      ),
    }
    const broker = new McpBroker(mcpDeps)
    const server = await startGateSocket(broker, { dataDir: gate })
    try {
      const register = (conversationId: string, args: Record<string, unknown>) => broker.pretool({
        op: 'pretool', toolName: 'mcp_workbench_wb_route', args, conversationId, cwd: repo, promptable: { ok: true },
      })
      const mine = { args: ['trivial', 'm-canceled'] }
      const theirs = { args: ['trivial', 'm-running'] }

      // The user cancels the turn at the prompt: the ticket was never consumed
      expect((await register('conv-1', mine)).decision).toBe('force_ask')
      expect((await register('conv-2', theirs)).decision).toBe('force_ask')
      expect(await handleStopHook(
        { conversationId: 'conv-1', cwd: repo, terminationReason: 'USER_CANCELED' },
        makeNoticesDeps(home, { env }),
      )).toEqual({})
      expect(broker.hasTicket('route', mine)).toBe(false)
      expect(broker.hasTicket('route', theirs)).toBe(true)

      // A normal end clears it too
      expect((await register('conv-1', mine)).decision).toBe('force_ask')
      expect(await handleStopHook(
        { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
        makeNoticesDeps(home, { env }),
      )).toEqual({})
      expect(broker.hasTicket('route', mine)).toBe(false)
    } finally {
      await server.close()
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('end-to-end conversation attribution from McpBroker registration: Conv 2 ignores Conv 1 task; Conv 1 wakes once', async () => {
  const home = makeScratch('notices-e2e')
  try {
    const repo1 = join(home, 'repo1')
    const repo2 = join(home, 'repo2')
    mkdirSync(repo1, { recursive: true })
    mkdirSync(repo2, { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5

    // Shared McpBroker simulates Row D's wb start under Conv 1
    const broker = new McpBroker(makeMcpDeps(home, {
      now: () => nowMs,
      run: async (args, opts) => {
        if (args[0] === 'start') {
          const name = args[1]!
          const td = join(home, 'tasks', name)
          mkdirSync(td, { recursive: true })
          writeFileSync(join(td, 'task.json'), JSON.stringify({
            name,
            session: opts.session,
            driver: { tool: 'agy', machine: 'host-a' },
            repo: repo1,
            cwd: repo1,
          }), 'utf8')
          writeFileSync(join(td, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
          return { code: 0, out: `started ${name}`, err: '' }
        }
        return { code: 0, out: 'ok', err: '' }
      },
    }))

    const startArgs = { name: 't-c1', spec: 'implement feature', repo: repo1 }
    expect(await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: startArgs,
      conversationId: 'conv-1',
      cwd: repo1,
      promptable: { ok: true },
    })).toEqual({ decision: 'allow' })
    const startRes = await broker.callTool('start', startArgs)
    expect(startRes.isError).toBe(false)

    // Also plant an OpenCode task and a Claude Code task in the same store, plus a review notice for t-c1
    const ocDir = join(home, 'tasks', 't-oc')
    mkdirSync(ocDir, { recursive: true })
    writeFileSync(join(ocDir, 'task.json'), JSON.stringify({
      name: 't-oc', session: 'conv-2', driver: { tool: 'opencode' }, repo: repo2, cwd: repo2,
    }), 'utf8')
    writeFileSync(join(ocDir, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    const ccDir = join(home, 'tasks', 't-cc')
    mkdirSync(ccDir, { recursive: true })
    writeFileSync(join(ccDir, 'task.json'), JSON.stringify({
      name: 't-cc', session: 'conv-2', claude_pid: 9999, repo: repo2, cwd: repo2,
    }), 'utf8')
    writeFileSync(join(ccDir, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    writeFileSync(
      join(home, 'notify.jsonl'),
      [
        JSON.stringify({ task: 't-c1', kind: 'review', ts, text: 't-c1 diff ready' }),
        JSON.stringify({ task: 't-oc', kind: 'review', ts, text: 't-oc diff ready' }),
        JSON.stringify({ task: 't-cc', kind: 'review', ts, text: 't-cc diff ready' }),
      ].join('\n') + '\n',
      'utf8',
    )

    // Conv 2 Stop hook ignores t-c1 (and never steals t-oc or t-cc!)
    const conv2Acks: string[][] = []
    const conv2Res = await handleStopHook(
      { conversationId: 'conv-2', cwd: repo2, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, {
        now: () => nowMs,
        cwd: repo2,
        run: async (args) => { conv2Acks.push([...args]); return { code: 0, out: '', err: '' } },
      }),
    )
    expect(conv2Res).toEqual({})
    expect(conv2Acks).toEqual([])

    // Conv 1 Stop hook claims t-c1 via wb ack and returns decision: "continue"
    const conv1Acks: string[][] = []
    const conv1Res = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo1, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, {
        now: () => nowMs,
        cwd: repo1,
        run: async (args) => {
          conv1Acks.push([...args])
          writeFileSync(join(home, 'tasks', 't-c1', 'acked'), String(args[2]), 'utf8')
          return { code: 0, out: 'acknowledged t-c1', err: '' }
        },
      }),
    )
    expect(conv1Acks).toEqual([['ack', 't-c1', String(ts)]])
    expect((conv1Res as { decision?: string }).decision).toBe('continue')
    expect((conv1Res as { reason?: string }).reason).toContain('[workbench] Task `t-c1` is ready for review.')
    expect((conv1Res as { reason?: string }).reason).toContain('t-c1 diff ready')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 8: runIdleJobsIfDue queues pendingUpdate in agy-jobs.json without stamping update-told.json', async () => {
  const home = makeScratch('notices-jobs')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    writeFileSync(join(home, 'workflows.json'), JSON.stringify({ mode: 'on' }), 'utf8')

    const jobCalls: string[][] = []
    const nowMs = 1_700_000_000_000
    const deps = makeNoticesDeps(home, {
      now: () => nowMs,
      runJobs: true,
      run: async (args) => {
        jobCalls.push([...args])
        if (args[0] === 'update') return { code: 0, out: 'update available 2.6.6-1', err: '' }
        return { code: 0, out: '', err: '' }
      },
    })

    await runIdleJobsIfDue(home, 'conv-1', repo, deps)
    expect(jobCalls).toEqual([
      ['deepmode', '--moved'],
      ['update', '--check', '--if-due'],
      ['optimize', 'start', '--if-due'],
    ])
    expect(existsSync(join(home, 'update-told.json'))).toBe(false)
    const jobs = JSON.parse(readFileSync(join(home, 'agy-jobs.json'), 'utf8')) as { pendingUpdate?: string }
    expect(jobs.pendingUpdate).toBe('update available 2.6.6-1')

    // Within cooldown, no update/optimize re-spawn
    writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: 'off' }), 'utf8')
    const jobCalls2: string[][] = []
    await runIdleJobsIfDue(home, 'conv-1', repo, {
      ...deps,
      now: () => nowMs + 60_000,
      run: async (args) => { jobCalls2.push([...args]); return { code: 0, out: '', err: '' } },
    })
    expect(jobCalls2).toEqual([])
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

test('#2020: a Stop near a case-folding mount or through a symlinked $HOME wakes a session-less task and run once, and never claims $HOME itself', async () => {
  const scratch = makeScratch('notices-fold')
  try {
    const home = join(scratch, 'home')
    mkdirSync(home, { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5
    // agy's cwd resolves to /mnt/c/Users/Alice (the mount is its home too), while the tasks live under it
    const realHome = join(scratch, 'real', 'home', 'alice')
    mkdirSync(realHome, { recursive: true })
    const linkHome = '/home/alice-link'
    const taskDir = join(home, 'tasks', 't-wsl')
    mkdirSync(taskDir, { recursive: true })
    writeFileSync(join(taskDir, 'task.json'), JSON.stringify({
      name: 't-wsl', session: '', repo: '/mnt/c/Users/Alice/MyRepo', cwd: '/mnt/c/Users/Alice/MyRepo',
    }), 'utf8')
    writeFileSync(join(taskDir, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
    const runDir = join(home, 'runs', 'r-wsl')
    mkdirSync(runDir, { recursive: true })
    writeFileSync(join(runDir, 'run.json'), JSON.stringify({
      name: 'r-wsl', session: '', repo: '/mnt/c/Users/Alice/MyRepo', cwd: '/mnt/c/Users/Alice/MyRepo',
    }), 'utf8')
    writeFileSync(join(runDir, 'status.json'), JSON.stringify({ phase: 'done' }), 'utf8')
    const notify = [
      JSON.stringify({ task: 't-wsl', kind: 'review', ts, text: 'the case-folding diff' }),
      JSON.stringify({ run: 'r-wsl', kind: 'run_done', phase: 'done', ts, text: '[workbench] run r-wsl finished all items.' }),
    ].join('\n') + '\n'
    writeFileSync(join(home, 'notify.jsonl'), notify, 'utf8')
    // the home task: started at the mount's physical home while $HOME is the symlink linkHome
    const homeTask = join(home, 'tasks', 't-home')
    mkdirSync(homeTask, { recursive: true })
    writeFileSync(join(homeTask, 'task.json'), JSON.stringify({
      name: 't-home', session: '', repo: '', cwd: '/mnt/c/Users/Alice',
    }), 'utf8')
    writeFileSync(join(homeTask, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    const folding = foldFs({
      '/mnt/c/Users/Alice/MyRepo': 99, '/mnt/c/Users/Alice': 98, '/mnt/c/Users': 97, '/mnt/c': 96,
      '/mnt/c/Users/Alice/Home-Proj': 95,
    })
    const paths = createPathResolver({ real: (p: string) => (p === linkHome ? realpathSync(realHome) : p), stat: folding.stat })
    const deps = (extra: Partial<NoticesDeps> = {}): NoticesDeps => ({
      ...makeNoticesDeps(home, { now: () => nowMs, paths }),
      userHome: linkHome,
      fold: undefined,
      ...extra,
    })
    const stop = async (cwd: string): Promise<string> => {
      const acks: string[] = []
      const res = await handleStopHook(
        { conversationId: 'conv-1', cwd, terminationReason: 'NO_TOOL_CALL' },
        deps({ run: async (args) => { if (args[0] === 'ack') acks.push(args[1]!); return { code: 0, out: 'acknowledged', err: '' } } }),
      )
      return acks.join(',') + '\n' + ((res as { reason?: string }).reason ?? '')
    }

    // The mount folds case: `myrepo` matches the recorded `MyRepo`, the task and the run both wake
    const folded = await stop('/mnt/c/Users/Alice/myrepo')
    expect(folded).toContain('t-wsl')
    expect(folded).toContain('r-wsl')
    expect(folded).toContain('the case-folding diff')

    // ext4: each spelling is an entry of its own, with a distinct inode, so the differing case matches nothing
    const ext4 = createPathResolver({
      real: (p: string) => p,
      stat: (p: string) => {
        const ino = ({ '/mnt/c/Users/Alice/MyRepo': 99, '/mnt/c/Users/Alice/myrepo': 100,
          '/mnt/c/Users/Alice': 98, '/mnt/c/users/alice': 48,
          '/mnt/c/Users': 97, '/mnt/c/users': 47, '/mnt/c': 96 } as Record<string, number>)[p]
        return ino === undefined ? undefined : { dev: 7, ino }
      },
    })
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: '/mnt/c/Users/Alice/myrepo', terminationReason: 'NO_TOOL_CALL' },
      deps({ paths: ext4 }),
    )).toEqual({})

    // $HOME itself, seen through its symlink: resolved to the mount's home, broad: a task at $HOME is no one's
    writeFileSync(join(home, 'notify.jsonl'), JSON.stringify({ task: 't-home', kind: 'review', ts, text: 'home diff' }) + '\n', 'utf8')
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: '/mnt/c/Users/Alice', terminationReason: 'NO_TOOL_CALL' },
      deps({ paths: createPathResolver({ real: (p: string) => (p === linkHome ? '/mnt/c/Users/Alice' : p), stat: folding.stat }) }),
    )).toEqual({})
  } finally {
    rmSync(scratch, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 7: runIdleJobsIfDue holds off optimize when a recent (<12h) unparked waiting task of this session is open', async () => {
  const home = makeScratch('notices-quiet')
  try {
    const repo = join(home, 'repo')
    const other = join(home, 'other')
    mkdirSync(repo, { recursive: true })
    mkdirSync(other, { recursive: true })
    const nowMs = 1_700_000_000_000
    const nowS = Math.floor(nowMs / 1000)

    const tWait = join(home, 'tasks', 't-wait')
    mkdirSync(tWait, { recursive: true })
    writeFileSync(join(tWait, 'task.json'), JSON.stringify({
      name: 't-wait', session: 'conv-1', driver: { tool: 'agy' }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tWait, 'status.json'), JSON.stringify({
      phase: 'review', parked: false, updated_at: nowS - 3600,
    }), 'utf8')

    const calls1: string[][] = []
    await runIdleJobsIfDue(home, 'conv-1', repo, makeNoticesDeps(home, {
      now: () => nowMs,
      cwd: repo,
      runJobs: true,
      run: async (args) => {
        calls1.push([...args])
        if (args[0] === 'update') return { code: 0, out: 'update available 2.6.8-1', err: '' }
        return { code: 0, out: '', err: '' }
      },
    }))
    // update ran, optimize was held off by our recent unparked waiting task
    expect(calls1).toEqual([['update', '--check', '--if-due']])

    // Once parked (or closed/aged > 12h/other session's), optimize is NOT throttled out by update's run
    writeFileSync(join(tWait, 'status.json'), JSON.stringify({
      phase: 'review', parked: true, updated_at: nowS - 3600,
    }), 'utf8')
    const calls2: string[][] = []
    await runIdleJobsIfDue(home, 'conv-1', repo, makeNoticesDeps(home, {
      now: () => nowMs + 60_000,
      cwd: repo,
      runJobs: true,
      run: async (args) => { calls2.push([...args]); return { code: 0, out: '', err: '' } },
    }))
    expect(calls2).toEqual([['optimize', 'start', '--if-due']])

    // Another session's recent waiting task does not hold off optimize
    writeFileSync(join(tWait, 'task.json'), JSON.stringify({
      name: 't-wait', session: 'conv-other', driver: { tool: 'agy', pid: 4444 }, repo: other, cwd: other,
    }), 'utf8')
    writeFileSync(join(tWait, 'status.json'), JSON.stringify({
      phase: 'stuck', parked: false, updated_at: nowS - 60,
    }), 'utf8')
    const calls3: string[][] = []
    await runIdleJobsIfDue(home, 'conv-1', repo, makeNoticesDeps(home, {
      now: () => nowMs + 20 * 60_000,
      cwd: repo,
      runJobs: true,
      isPidAlive: () => true,
      run: async (args) => { calls3.push([...args]); return { code: 0, out: '', err: '' } },
    }))
    expect(calls3).toEqual([['update', '--check', '--if-due'], ['optimize', 'start', '--if-due']])

    // >12h old unparked waiting task of this session no longer holds off optimize
    writeFileSync(join(tWait, 'task.json'), JSON.stringify({
      name: 't-wait', session: 'conv-1', driver: { tool: 'agy' }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tWait, 'status.json'), JSON.stringify({
      phase: 'failed', parked: false, updated_at: nowS - 13 * 3600,
    }), 'utf8')
    const calls4: string[][] = []
    await runIdleJobsIfDue(home, 'conv-1', repo, makeNoticesDeps(home, {
      now: () => nowMs + 40 * 60_000,
      cwd: repo,
      runJobs: true,
      run: async (args) => { calls4.push([...args]); return { code: 0, out: '', err: '' } },
    }))
    expect(calls4).toEqual([['update', '--check', '--if-due'], ['optimize', 'start', '--if-due']])

    // bench: true recent unparked waiting task of this session does NOT hold off optimize
    writeFileSync(join(tWait, 'task.json'), JSON.stringify({
      name: 't-wait', session: 'conv-1', driver: { tool: 'agy' }, repo, cwd: repo, bench: true,
    }), 'utf8')
    writeFileSync(join(tWait, 'status.json'), JSON.stringify({
      phase: 'review', parked: false, updated_at: nowS - 10,
    }), 'utf8')
    const calls5: string[][] = []
    await runIdleJobsIfDue(home, 'conv-1', repo, makeNoticesDeps(home, {
      now: () => nowMs + 60 * 60_000,
      cwd: repo,
      runJobs: true,
      run: async (args) => { calls5.push([...args]); return { code: 0, out: '', err: '' } },
    }))
    expect(calls5).toEqual([['update', '--check', '--if-due'], ['optimize', 'start', '--if-due']])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 11: Stop adopts dead agy PID tasks in the same repo, honors live beats/fencing/cross-driver/machine/pidns isolation, and counts adopted tasks in away', async () => {
  const home = makeScratch('notices-owner')
  try {
    const repo = join(home, 'repo')
    const otherRepo = join(home, 'other-repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(otherRepo, { recursive: true })
    mkdirSync(join(home, 'drivers'), { recursive: true })
    mkdirSync(join(home, 'chat', 'headless'), { recursive: true })
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5
    const mach = localMachine()
    const tag = machineTag(mach)

    // 1. Dead agy PID task in the same repo -> adopted by Stop + counts as mine for away
    const tDead = join(home, 'tasks', 't-dead')
    mkdirSync(tDead, { recursive: true })
    writeFileSync(join(tDead, 'task.json'), JSON.stringify({
      name: 't-dead', session: 'conv-old', driver: { tool: 'agy', pid: 41001, start: '100', machine: mach }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tDead, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    // 2. Dead agy PID task in an unrelated repo -> NOT adopted
    const tFar = join(home, 'tasks', 't-far')
    mkdirSync(tFar, { recursive: true })
    writeFileSync(join(tFar, 'task.json'), JSON.stringify({
      name: 't-far', session: 'conv-far', driver: { tool: 'agy', pid: 41002, start: '100', machine: mach }, repo: otherRepo, cwd: otherRepo,
    }), 'utf8')
    writeFileSync(join(tFar, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    // 3. Dead PID but live beating agy heartbeat listing its session (agy -r resumed) -> NOT adopted
    const tResumed = join(home, 'tasks', 't-resumed')
    mkdirSync(tResumed, { recursive: true })
    writeFileSync(join(tResumed, 'task.json'), JSON.stringify({
      name: 't-resumed', session: 'conv-resumed', driver: { tool: 'agy', pid: 41003, start: '100', machine: mach }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tResumed, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
    writeFileSync(join(home, 'drivers', `agy-${tag}-42000.json`), JSON.stringify({
      tool: 'agy', pid: 42000, machine: mach, ts: ts - 10, sessions: { 'conv-resumed': { dir: repo } },
    }), 'utf8')

    // 4. Dead opencode & claude tasks in the same repo -> NEVER adopted
    const tOc = join(home, 'tasks', 't-oc')
    mkdirSync(tOc, { recursive: true })
    writeFileSync(join(tOc, 'task.json'), JSON.stringify({
      name: 't-oc', session: 'ses-oc', driver: { tool: 'opencode', pid: 41004 }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tOc, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    // 5. Another machine / another PID namespace -> "unknown", NEVER adopted
    const tOtherMach = join(home, 'tasks', 't-mach')
    mkdirSync(tOtherMach, { recursive: true })
    writeFileSync(join(tOtherMach, 'task.json'), JSON.stringify({
      name: 't-mach', session: 'conv-m', driver: { tool: 'agy', pid: 41005, machine: 'remote-box' }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tOtherMach, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    const tOtherNs = join(home, 'tasks', 't-ns')
    mkdirSync(tOtherNs, { recursive: true })
    writeFileSync(join(tOtherNs, 'task.json'), JSON.stringify({
      name: 't-ns', session: 'conv-ns', driver: { tool: 'agy', pid: 41006, machine: mach, pidns: 'pid:[999999]' }, repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tOtherNs, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    // 6. Headless thread fenced in threads.jsonl -> NEVER adopted
    const tFenced = join(home, 'tasks', 't-fenced')
    mkdirSync(tFenced, { recursive: true })
    writeFileSync(join(tFenced, 'task.json'), JSON.stringify({
      name: 't-fenced', session: 'conv-hl', driver: { tool: 'agy', pid: 41007, machine: mach },
      headless_thread: 'agy:conv-hl', repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tFenced, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
    writeFileSync(join(home, 'chat', 'threads.jsonl'), JSON.stringify({
      kind: 'dispatch', thread: 'agy:conv-hl', session: 'conv-hl', driver: 'agy', headless: true, ts,
    }) + '\n', 'utf8')

    // 7. Scheduled fire with dead fire pid -> adopted
    const tFire = join(home, 'tasks', 't-fire')
    mkdirSync(tFire, { recursive: true })
    writeFileSync(join(tFire, 'task.json'), JSON.stringify({
      name: 't-fire', session: 'conv-fire',
      driver: { tool: 'agy', pid: 42000, machine: mach, headless: { schedule: 'nightly', pid: 41008, start: '10' } },
      repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tFire, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')

    // 8. Stale beat (past HEARTBEAT_FRESH_S = 120) with dead drv.pid -> adopted!
    const tStaleBeat = join(home, 'tasks', 't-stale-beat')
    mkdirSync(tStaleBeat, { recursive: true })
    writeFileSync(join(tStaleBeat, 'task.json'), JSON.stringify({
      name: 't-stale-beat', session: 'conv-stale-hb', driver: { tool: 'agy', pid: 41009, start: '100', machine: mach },
      repo, cwd: repo,
    }), 'utf8')
    writeFileSync(join(tStaleBeat, 'status.json'), JSON.stringify({ phase: 'review', updated_at: ts }), 'utf8')
    writeFileSync(join(home, 'drivers', `agy-${tag}-42001.json`), JSON.stringify({
      tool: 'agy', pid: 42001, machine: mach, ts: ts - 200, sessions: { 'conv-stale-hb': { dir: repo } },
    }), 'utf8')

    // Active away so AGY_AWAY_TAIL triggers if adopted task counts as mine
    writeFileSync(join(home, 'chat', 'away.json'), JSON.stringify({ at: ts - 10 }), 'utf8')
    writeFileSync(
      join(home, 'notify.jsonl'),
      ['t-dead', 't-far', 't-resumed', 't-oc', 't-mach', 't-ns', 't-fenced', 't-fire', 't-stale-beat']
        .map((task) => JSON.stringify({ task, kind: 'review', ts, text: `${task} diff` }))
        .join('\n') + '\n',
      'utf8',
    )

    const acked: string[] = []
    const res = await handleStopHook(
      { conversationId: 'conv-new', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, {
        now: () => nowMs,
        cwd: repo,
        machine: mach,
        pidns: 'pid:[111111]',
        isPidAlive: (pid) => pid === 42000 || pid === 42001,
        run: async (args) => {
          if (args[0] === 'ack') acked.push(args[1]!)
          return { code: 0, out: `acknowledged ${args[1]}`, err: '' }
        },
      }),
    )
    expect(acked).toEqual(['t-dead', 't-fire', 't-stale-beat'])
    expect((res as { decision?: string }).decision).toBe('continue')
    expect((res as { reason?: string }).reason).toContain('t-dead diff')
    expect((res as { reason?: string }).reason).toContain('t-fire diff')
    expect((res as { reason?: string }).reason).toContain('t-stale-beat diff')
    expect((res as { reason?: string }).reason).toContain(AGY_AWAY_TAIL)

    // 9. Headless conversation itself (conv-hl matching taskThread 'agy:conv-hl', or in chat/headless/index.json)
    // owns nothing in owner.ts so headless.py drives its turns instead of interactive hooks
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({ modes: { 'conv-new': nowMs, 'conv-hl': nowMs }, conversations: {} }), 'utf8')
    writeFileSync(join(home, 'notify.jsonl'), JSON.stringify({ task: 't-fenced', kind: 'review', ts, text: 't-fenced diff' }) + '\n', 'utf8')
    const hlAcked: string[] = []
    const hlRes = await handleStopHook(
      { conversationId: 'conv-hl', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
      makeNoticesDeps(home, {
        now: () => nowMs,
        cwd: repo,
        machine: mach,
        run: async (args) => { if (args[0] === 'ack') hlAcked.push(args[1]!); return { code: 0, out: '', err: '' } },
      }),
    )
    expect(hlRes).toEqual({})
    expect(hlAcked).toEqual([])

    // Real OS process start-token recycling check: current process.pid with wrong start token is gone!
    const realStart = readStartToken(process.pid)
    if (realStart) {
      writeFileSync(join(tDead, 'task.json'), JSON.stringify({
        name: 't-dead', session: 'conv-old',
        driver: { tool: 'agy', pid: process.pid, start: `${realStart}-recycled`, machine: mach },
        repo, cwd: repo,
      }), 'utf8')
      writeFileSync(join(home, 'notify.jsonl'), JSON.stringify({ task: 't-dead', kind: 'review', ts: ts + 1, text: 'recycled diff' }) + '\n', 'utf8')
      const recycledAcked: string[] = []
      const recycledRes = await handleStopHook(
        { conversationId: 'conv-new', cwd: repo, terminationReason: 'NO_TOOL_CALL' },
        makeNoticesDeps(home, {
          now: () => nowMs + 1000,
          cwd: repo,
          machine: mach,
          run: async (args) => {
            if (args[0] === 'ack') recycledAcked.push(args[1]!)
            return { code: 0, out: 'ok', err: '' }
          },
        }),
      )
      expect(recycledAcked).toEqual(['t-dead'])
      expect((recycledRes as { reason?: string }).reason).toContain('recycled diff')
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
