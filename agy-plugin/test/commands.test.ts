import { expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { readChatState } from '../chat.ts'
import {
  DONE_NOTE,
  HAND_BACK,
  HAND_ONE,
  HOOK_BUDGET_MS,
  HOOK_CMD_MS,
  QUIT,
  SCOUT_NOTE,
  STATUS,
  STATUS_LINK_NOTE,
  STOP_TAKEOVER_MS,
  UPDATE,
  checkHookTimeout,
} from '../commands.ts'
import { flowNote, type FlowCommand } from '../flows.ts'
import { defaultDeps, handleHook, type ModeDeps } from '../mode.ts'
import type { Ran } from '../wb.ts'

function makeScratch(prefix = 'wb-agy-cmd-'): string {
  const base = process.env.TMPDIR || '/tmp'
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, prefix))
}

function makeDeps(home: string, opts?: {
  cwd?: string
  now?: () => number
  hostPid?: number
  env?: Record<string, string | undefined>
  run?: (args: readonly string[], runOpts: { readonly session?: string; readonly cwd?: string; readonly timeout?: number }) => Promise<Ran>
}): ModeDeps {
  const env = { HOME: home, WB_HOME: home, ...(opts?.env ?? {}) }
  const base = defaultDeps(env)
  return {
    ...base,
    home,
    skillDir: '/home/u/.gemini/config/skills/workbench',
    cwd: () => opts?.cwd ?? join(home, 'repo'),
    now: opts?.now ?? (() => 1_700_000_000_000),
    hostPid: () => opts?.hostPid,
    run: opts?.run ?? (async () => ({ ok: true, out: 'ok' })),
  }
}

const textsOf = (out: { injectSteps?: readonly { systemMessage: { systemMessage: string } }[] }): string[] =>
  (out.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)

function seedActiveMode(home: string, convId: string, repo: string, hostPid = 9191) {
  const nowMs = 1_700_000_000_000
  mkdirSync(repo, { recursive: true })
  mkdirSync(join(home, 'chat'), { recursive: true })
  writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
  writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
    modes: { [convId]: nowMs },
    conversations: {
      [convId]: {
        lastCheckpointStep: -1,
        lastStepIdx: 1,
        said: { notes: '', wakeOff: false, coding: 'decide', routes: '', workflows: 'off' },
        tasksSig: '',
        away: false,
      },
    },
  }), 'utf8')
  writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
    active: { conversationId: convId, cwd: repo, hostPid, updatedAt: nowMs },
    conversations: { [convId]: { thread: `agy:${convId}`, cwd: repo, hostPid } },
  }), 'utf8')
  writeFileSync(join(home, 'chat', 'listener.json'), JSON.stringify({
    session: convId, tool: 'agy', pid: hostPid, cwd: repo, busy: true,
  }), 'utf8')
}

test('/workbench-quit succeeds: removes mode, drops listener & marks standby, and injects QUIT_NOTE', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    seedActiveMode(home, 'conv-q1', repo, 4001)
    const calls: Array<{ args: string[]; session?: string; cwd?: string }> = []
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 4001,
      run: async (args, opts) => {
        calls.push({ args: [...args], session: opts.session, cwd: opts.cwd })
        if (args[0] === 'stop') return { ok: true, out: 'stopped t1; parked t2' }
        return { ok: true, out: 'ok' }
      },
    })

    const out = await handleHook('PreInvocation', {
      conversationId: 'conv-q1',
      lastUserInput: `/${QUIT}`,
      cwd: repo,
      stepIdx: 2,
    }, deps)

    expect(calls[0]).toEqual({ args: ['stop', '--all', '--park-waiting'], session: 'conv-q1', cwd: repo })
    expect(calls.some((c) => c.args[0] === 'chat' && c.args[1] === 'thread' && c.args.includes('--standby'))).toBe(true)
    expect(calls.some((c) => c.args[0] === 'chat' && c.args[1] === 'listener' && c.args.includes('--drop'))).toBe(true)

    const modes = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(modes.modes['conv-q1']).toBeUndefined()
    expect(readChatState(home).conversations['conv-q1']).toBeUndefined()

    const msg = textsOf(out)[0] ?? ''
    expect(msg).toContain(`[workbench] The user ran /${QUIT}:`)
    expect(msg).toContain('stopped t1; parked t2')
    expect(msg).toContain('Workbench mode is off: work directly, without delegating')
    expect(msg).not.toContain('on the build agent now')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench-quit failure or timeout retains mode and listener and never says Workbench mode is off', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    seedActiveMode(home, 'conv-qfail', repo, 4002)
    const calls: string[][] = []
    let timedOut = false
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 4002,
      run: async (args) => {
        calls.push([...args])
        if (args[0] === 'stop') {
          return timedOut
            ? { ok: false, out: '', timedOut: true }
            : { ok: false, out: 'lock busy on t1' }
        }
        return { ok: true, out: 'ok' }
      },
    })

    const out = await handleHook('PreInvocation', {
      conversationId: 'conv-qfail',
      lastUserInput: `/${QUIT}`,
      cwd: repo,
      stepIdx: 2,
    }, deps)

    // Mode and chat listener must remain intact
    const modes = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(typeof modes.modes['conv-qfail']).toBe('number')
    expect(readChatState(home).conversations['conv-qfail']).toBeDefined()
    expect(existsSync(join(home, 'chat', 'listener.json'))).toBe(true)
    expect(calls.some((a) => a[0] === 'chat' && a[1] === 'listener' && a.includes('--drop'))).toBe(false)

    const msg = textsOf(out)[0] ?? ''
    expect(msg).toContain(`[workbench] The user ran /${QUIT}, but \`wb stop --all\` failed`)
    expect(msg).toContain('Workbench mode is still on')
    expect(msg).toContain('lock busy on t1')
    expect(msg).not.toContain('Workbench mode is off')

    timedOut = true
    const tOut = await handleHook('PreInvocation', {
      conversationId: 'conv-qfail',
      lastUserInput: `/${QUIT}`,
      cwd: repo,
      stepIdx: 3,
    }, deps)
    const tMsg = textsOf(tOut)[0] ?? ''
    expect(tMsg).toContain('still stopping')
    expect(tMsg).toContain('wb status')
    expect(tMsg).toContain('Workbench mode is still on')
    expect(tMsg).not.toContain('Workbench mode is off')
    const modesAfterTimeout = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(typeof modesAfterTimeout.modes['conv-qfail']).toBe('number')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench-quit-and-hand-back covers tasks taken over, #1550 zero taken over, and non-zero failure retaining mode', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')

    // 1. Tasks taken over (even with partial refusal ok: false + ^took over) -> leaves mode & injects DONE_NOTE
    seedActiveMode(home, 'conv-hb1', repo, 5001)
    const hb1Calls: string[][] = []
    const deps1 = makeDeps(home, {
      cwd: repo,
      hostPid: 5001,
      run: async (args) => {
        hb1Calls.push([...args])
        if (args[0] === 'takeover') return { ok: false, out: 'took over t1\nrefused t2: Only when I say' }
        return { ok: true, out: 'ok' }
      },
    })
    const res1 = await handleHook('PreInvocation', {
      conversationId: 'conv-hb1',
      lastUserInput: `/${HAND_BACK}`,
      cwd: repo,
      stepIdx: 2,
    }, deps1)
    const msg1 = textsOf(res1)[0] ?? ''
    expect(msg1).toContain('took over t1')
    expect(msg1).toContain('Workbench mode is off: work directly, without delegating')
    expect(msg1).toContain('mcp_workbench_wb_diff')
    expect(msg1).toContain('mcp_workbench_wb_accept')
    expect(msg1).toContain('mcp_workbench_wb_discard')
    expect(hb1Calls.some((a) => a[0] === 'chat' && a[1] === 'listener' && a.includes('--drop'))).toBe(true)
    const modes1 = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(modes1.modes['conv-hb1']).toBeUndefined()

    // 2. #1550: ok: true with zero tasks taken over -> leaves mode, injects HAND_ONE (NOT DONE_NOTE)
    seedActiveMode(home, 'conv-hb2', repo, 5002)
    const deps2 = makeDeps(home, {
      cwd: repo,
      hostPid: 5002,
      run: async (args) => (args[0] === 'takeover'
        ? { ok: true, out: 'left parked by an earlier quit: t1' }
        : { ok: true, out: 'ok' }),
    })
    const res2 = await handleHook('PreInvocation', {
      conversationId: 'conv-hb2',
      lastUserInput: `/${HAND_BACK}`,
      cwd: repo,
      stepIdx: 2,
    }, deps2)
    const msg2 = textsOf(res2)[0] ?? ''
    expect(msg2).toContain('Workbench mode is off.')
    expect(msg2).toContain(HAND_ONE)
    expect(msg2).not.toContain('finish the work yourself without pausing to ask')
    const modes2 = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(modes2.modes['conv-hb2']).toBeUndefined()

    // 3. Non-zero exit with nothing taken over -> retains mode & listener, never says Workbench mode is off
    seedActiveMode(home, 'conv-hbfail', repo, 5003)
    const failCalls: string[][] = []
    const depsFail = makeDeps(home, {
      cwd: repo,
      hostPid: 5003,
      run: async (args) => {
        failCalls.push([...args])
        if (args[0] === 'takeover') return { ok: false, out: 'database locked' }
        return { ok: true, out: 'ok' }
      },
    })
    const resFail = await handleHook('PreInvocation', {
      conversationId: 'conv-hbfail',
      lastUserInput: `/${HAND_BACK}`,
      cwd: repo,
      stepIdx: 2,
    }, depsFail)
    const msgFail = textsOf(resFail)[0] ?? ''
    expect(msgFail).toContain(`[workbench] The user ran /${HAND_BACK}, but \`wb takeover --all\` failed`)
    expect(msgFail).toContain('Workbench mode is still on')
    expect(msgFail).toContain('database locked')
    expect(msgFail).not.toContain('Workbench mode is off')
    const modesFail = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(typeof modesFail.modes['conv-hbfail']).toBe('number')
    expect(readChatState(home).conversations['conv-hbfail']).toBeDefined()
    expect(failCalls.some((a) => a[0] === 'chat' && a[1] === 'listener' && a.includes('--drop'))).toBe(false)
    // 4. Timeout with nothing taken over -> retains mode & listener, says still stopping + wb status
    const depsTimeout = makeDeps(home, {
      cwd: repo,
      hostPid: 5003,
      run: async (args) => (args[0] === 'takeover'
        ? { ok: false, out: '', timedOut: true }
        : { ok: true, out: 'ok' }),
    })
    const resTimeout = await handleHook('PreInvocation', {
      conversationId: 'conv-hbfail',
      lastUserInput: `/${HAND_BACK}`,
      cwd: repo,
      stepIdx: 3,
    }, depsTimeout)
    const msgTimeout = textsOf(resTimeout)[0] ?? ''
    expect(msgTimeout).toContain('still stopping')
    expect(msgTimeout).toContain('wb status')
    expect(msgTimeout).toContain('Workbench mode is still on')
    expect(msgTimeout).not.toContain('Workbench mode is off')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench-models stamps scout.json and /workbench-update delegates wb update to run_command without waiting in hook', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    writeFileSync(join(home, 'scout.json'), JSON.stringify({ done_at: 42 }), 'utf8')
    const calls: Array<{ args: string[]; timeout?: number }> = []
    const deps = makeDeps(home, {
      cwd: repo,
      now: () => 1_700_000_000_000,
      run: async (args, opts) => {
        calls.push({ args: [...args], timeout: opts.timeout })
        return { ok: true, out: 'ok' }
      },
    })

    const mRes = await handleHook('PreInvocation', {
      conversationId: 'conv-util',
      lastUserInput: '/workbench-models',
      cwd: repo,
      stepIdx: 0,
    }, deps)
    expect(textsOf(mRes)).toEqual([SCOUT_NOTE])
    expect(JSON.parse(readFileSync(join(home, 'scout.json'), 'utf8'))).toEqual({
      done_at: 42,
      offered_at: 1_700_000_000,
    })
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)

    const uRes = await handleHook('PreInvocation', {
      conversationId: 'conv-util',
      lastUserInput: `/${UPDATE}`,
      cwd: repo,
      stepIdx: 1,
    }, deps)
    expect(calls).toEqual([])
    expect(textsOf(uRes)[0]).toContain(`[workbench] The user ran /${UPDATE}: run `)
    expect(textsOf(uRes)[0]).toContain('update` now via `run_command`')
    expect(textsOf(uRes)[0]).toContain('start or resume a new `agy` session')
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench-status runs wb status in or out of mode without activating or leaving mode, takes a safe task name only, and never leaks the chat token', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const calls: Array<{ args: string[]; session?: string; cwd?: string; timeout?: number }> = []
    const deps = makeDeps(home, {
      cwd: repo,
      now: () => 1_700_000_000_000,
      run: async (args, opts) => {
        // a chat url answer carries a token in its fragment: it must never reach the note
        if (args[0] === 'chat' || args[0] === 'server') {
          return { ok: true, out: '{"url":"http://localhost:8090/#token=SECRET"}' }
        }
        calls.push({ args: [...args], session: opts.session, cwd: opts.cwd, timeout: opts.timeout })
        if (args[1] === '--all') return { ok: false, out: 'wb status: unrecognized option --all' }
        return { ok: true, out: 'no open tasks\n' }
      },
    })

    // 1. Outside mode: works, never activates mode
    const outMode = await handleHook('PreInvocation', {
      conversationId: 'conv-status-1',
      lastUserInput: `/${STATUS}`,
      cwd: repo,
      stepIdx: 0,
    }, deps)
    const msg = textsOf(outMode)[0] ?? ''
    expect(msg.startsWith(`[workbench] The user ran /${STATUS}`)).toBe(true)
    expect(msg).toContain('Workbench mode is off, deepmode is off')
    expect(msg).toContain('no open tasks')
    expect(msg).toContain(STATUS_LINK_NOTE)
    expect(msg).toContain('Do not run `wb status` again')
    expect(msg).not.toContain('#token=')
    expect(msg).not.toContain('SECRET')
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)
    expect(calls).toEqual([{ args: ['status'], session: 'conv-status-1', cwd: repo, timeout: HOOK_CMD_MS }])

    // 2. In mode with deepmode on: mode is told on and stays on
    seedActiveMode(home, 'conv-status-2', repo, 8101)
    writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: 'on' }), 'utf8')
    calls.length = 0
    const inMode = await handleHook('PreInvocation', {
      conversationId: 'conv-status-2',
      lastUserInput: `/workbench:${STATUS}`,
      cwd: repo,
      stepIdx: 2,
    }, deps)
    // the status note is among the blocks a turn in mode injects (deepmode's change too)
    const inMsg = textsOf(inMode).find((m) => m.startsWith(`[workbench] The user ran /${STATUS}`)) ?? ''
    expect(inMsg).toContain('Workbench mode is on, deepmode is on')
    const modes = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(typeof modes.modes['conv-status-2']).toBe('number')
    expect(calls).toEqual([{ args: ['status'], session: 'conv-status-2', cwd: repo, timeout: HOOK_CMD_MS }])

    // 3. A task's own name is passed through
    calls.length = 0
    const named = await handleHook('PreInvocation', {
      conversationId: 'conv-status-2',
      lastUserInput: `/${STATUS} foo-1`,
      cwd: repo,
      stepIdx: 3,
    }, deps)
    expect(textsOf(named).find((m) => m.startsWith(`[workbench] The user ran /${STATUS}`))).toContain('`wb status foo-1`')
    expect(calls.map((c) => c.args)).toEqual([['status', 'foo-1']])

    // 4. Anything else in the args (an option, a path, two words) runs bare: never passed to wb
    for (const args of ['--all', 'foo/bar', 'one two', 'Foo']) {
      calls.length = 0
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-status-2',
        lastUserInput: `/${STATUS} ${args}`,
        cwd: repo,
        stepIdx: 4,
      }, deps)
      expect(calls.map((c) => c.args)).toEqual([['status']])
      expect(textsOf(r).join('\n')).not.toContain(args)
    }
    expect(calls.every((c) => c.args[0] === 'status' && c.args.length === 1)).toBe(true)
    expect(calls.every((c) => typeof c.timeout === 'number' && c.timeout < HOOK_BUDGET_MS)).toBe(true)

    // 5. A zero-exit wb status with nothing to print is no failure: it says there are no open tasks
    const emptyDeps = makeDeps(home, {
      cwd: repo,
      run: async (args) => (args[0] === 'status' ? { ok: true, out: '\n' } : { ok: true, out: '' }),
    })
    const empty = await handleHook('PreInvocation', {
      conversationId: 'conv-status-2',
      lastUserInput: `/${STATUS}`,
      cwd: repo,
      stepIdx: 5,
    }, emptyDeps)
    const emptyMsg = textsOf(empty).find((m) => m.startsWith(`[workbench] The user ran /${STATUS}`)) ?? ''
    expect(emptyMsg).toContain('no open tasks')
    expect(emptyMsg).not.toContain('`wb status` failed')

    // 6. A failing wb status says so and keeps what it printed as evidence
    const failDeps = makeDeps(home, {
      cwd: repo,
      run: async (args) => (args[0] === 'status' ? { ok: false, out: 'lock busy' } : { ok: true, out: '' }),
    })
    const failed = await handleHook('PreInvocation', {
      conversationId: 'conv-status-2',
      lastUserInput: `/${STATUS}`,
      cwd: repo,
      stepIdx: 5,
    }, failDeps)
    const failedMsg = textsOf(failed).find((m) => m.startsWith(`[workbench] The user ran /${STATUS}`)) ?? ''
    expect(failedMsg).toContain('`wb status` failed')
    expect(failedMsg).toContain('lock busy')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('every in-hook PreInvocation run stays strictly below pinned HOOK_BUDGET_MS and checkHookTimeout rejects >= HOOK_BUDGET_MS', async () => {
  expect(HOOK_BUDGET_MS).toBe(25_000)
  expect(HOOK_BUDGET_MS).toBeLessThan(30_000)
  expect(STOP_TAKEOVER_MS).toBeLessThan(HOOK_BUDGET_MS)
  expect(HOOK_CMD_MS).toBeLessThan(HOOK_BUDGET_MS)
  expect(() => checkHookTimeout(0)).toThrow(RangeError)
  expect(() => checkHookTimeout(undefined)).toThrow(RangeError)
  expect(() => checkHookTimeout(HOOK_BUDGET_MS)).toThrow(RangeError)
  expect(() => checkHookTimeout(30_000)).toThrow(RangeError)
  expect(checkHookTimeout(STOP_TAKEOVER_MS)).toBe(STOP_TAKEOVER_MS)

  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    mkdirSync(join(home, 'tasks', 't-open'), { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    writeFileSync(join(home, 'chat', 'away.json'), '{"at":1700000000}\n', 'utf8')
    const routesFile = join(home, 'routes.json')
    writeFileSync(routesFile, JSON.stringify({ roles: { significant: { via: 'api', model: 'p/test-model' } } }), 'utf8')
    writeFileSync(join(home, 'tasks', 't-open', 'task.json'), JSON.stringify({ name: 't-open', session: 'conv-budget' }), 'utf8')
    writeFileSync(join(home, 'tasks', 't-open', 'status.json'), JSON.stringify({ phase: 'running' }), 'utf8')

    const seenTimeouts: Array<{ args: string[]; timeout: number | undefined }> = []
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 9901,
      env: { WB_ROUTES: routesFile },
      run: async (args, opts) => {
        seenTimeouts.push({ args: [...args], timeout: opts.timeout })
        if (args[0] === 'run' && args[1] === 'flows') {
          return {
            ok: true,
            out: JSON.stringify([{ name: 'audit', where: 'yours', description: 'Audit', command: 'audit-pr', params: {} }]),
          }
        }
        if (args[0] === 'takeover') return { ok: true, out: 'took over t-open' }
        return { ok: true, out: 'ok' }
      },
    })

    for (const [stepIdx, input] of [
      [0, '/workbench deepcode check budget'],
      [1, '/deepmode on'],
      [2, 'deepmode off'],
      [3, '/audit-pr main'],
      [4, `/${UPDATE}`],
      [5, `/${QUIT}`],
      [6, '/workbench'],
      [7, `/${HAND_BACK}`],
      [8, `/${STATUS}`],
    ] as const) {
      await handleHook('PreInvocation', {
        conversationId: 'conv-budget',
        lastUserInput: input,
        cwd: repo,
        stepIdx,
        modelName: 'test-driver-model',
      }, deps)
    }

    expect(seenTimeouts.length).toBeGreaterThan(7)
    expect(seenTimeouts.some((c) => c.args[0] === 'update')).toBe(false)
    for (const call of seenTimeouts) {
      expect(typeof call.timeout).toBe('number')
      expect(call.timeout!).toBeGreaterThan(0)
      expect(call.timeout!).toBeLessThan(HOOK_BUDGET_MS)
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('flow slash commands inject FLOW_NOTE when matched in mode, ignore non-flow /unknown, and skip ordinary prompts', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    seedActiveMode(home, 'conv-flow', repo, 6001)
    const flowRow: FlowCommand = {
      command: 'audit-pr',
      flow: 'audit',
      description: 'Audit changes',
      params: { target: { type: 'text', description: 'branch or PR' } },
    }
    const flowsJson = JSON.stringify([
      { name: 'audit', where: 'yours', description: 'Audit changes', command: 'audit-pr', params: flowRow.params },
      { name: 'repo-only', where: 'repo', description: 'Repo flow', command: 'repo-cmd', params: {} },
    ])
    const flowCalls: string[][] = []
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 6001,
      run: async (args) => {
        if (args[0] === 'run' && args[1] === 'flows') {
          flowCalls.push([...args])
          return { ok: true, out: flowsJson }
        }
        return { ok: true, out: 'ok' }
      },
    })

    // Ordinary prompt pays zero wb run flows --json cost
    const plain = await handleHook('PreInvocation', {
      conversationId: 'conv-flow',
      lastUserInput: 'check the build status',
      cwd: repo,
      stepIdx: 2,
    }, deps)
    expect(plain).toEqual({})
    expect(flowCalls).toEqual([])

    // Matching flow command injects agy's FLOW_NOTE: `wb run start` through the host-side tool (#2039)
    const matched = await handleHook('PreInvocation', {
      conversationId: 'conv-flow',
      lastUserInput: '/audit-pr src/auth.ts',
      cwd: repo,
      stepIdx: 3,
    }, deps)
    expect(flowCalls).toEqual([['run', 'flows', '--json']])
    expect(textsOf(matched)).toEqual([flowNote(flowRow, 'src/auth.ts')])
    const note = flowNote(flowRow, 'src/auth.ts')
    expect(note).toContain('then start it once with `mcp_workbench_wb_run`')
    expect(note).toContain("`wb run start <a run name of yours> --flow audit --args 'src/auth.ts'`")
    expect(note).toContain('WaitMsBeforeAsync: 500')

    // Unknown slash command or repo-only flow injects nothing
    const unknown = await handleHook('PreInvocation', {
      conversationId: 'conv-flow',
      lastUserInput: '/unknown-cmd foo',
      cwd: repo,
      stepIdx: 4,
    }, deps)
    expect(unknown).toEqual({})

    const repoCmd = await handleHook('PreInvocation', {
      conversationId: 'conv-flow',
      lastUserInput: '/repo-cmd',
      cwd: repo,
      stepIdx: 5,
    }, deps)
    expect(repoCmd).toEqual({})
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// A turn's calls as `agy` makes them (#2035): the same `lastUserInput`, `invocationNum` 0 then 1
// then 2, `initialNumSteps` unchanged across them
const turnCalls = (convId: string, input: string, repo: string, steps: number, snake = false) =>
  Array.from({ length: steps }, (_, invocationNum) => ({
    conversationId: convId,
    lastUserInput: input,
    cwd: repo,
    stepIdx: invocationNum,
    ...(snake ? { invocation_num: invocationNum, initial_num_steps: 10 } : { invocationNum, initialNumSteps: 10 }),
  }))

test('#2035: each built-in command runs its wb call and injects its note once per turn, never on its later invocations', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const calls: Array<{ conv: string; args: string[] }> = []
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 4200,
      run: async (args, opts) => {
        calls.push({ conv: opts.session ?? '', args: [...args] })
        return { ok: true, out: args[0] === 'status' ? 'no open tasks\n' : `${args[0]} ok` }
      },
    })
    for (const [i, cmd] of ['/workbench-models', `/${UPDATE}`, `/${STATUS}`, '/workbench-quit', `/${HAND_BACK}`].entries()) {
      const conv = `conv-turn-${i}`
      if (cmd !== '/workbench-models') seedActiveMode(home, conv, repo, 4200)
      calls.length = 0
      let s0: Awaited<ReturnType<typeof handleHook>> = {}
      let later: Awaited<ReturnType<typeof handleHook>>[] = []
      for (const [j, p] of turnCalls(conv, cmd, repo, 3).entries()) {
        const r = await handleHook('PreInvocation', p, deps)
        if (j === 0) s0 = r
        else later.push(r)
      }
      expect([cmd, textsOf(s0).length > 0]).toEqual([cmd, true])
      for (const r of later) expect(r).toEqual({})
      // exactly one wb call per command (`wb update` runs nothing in the hook, the models stamp no
      // `wb` either; quit and hand-back stop or take over once); the chat registration and the driver
      // heartbeat run on every invocation by design, and are no command's (#2035)
      const commands = calls.filter((c) => c.conv === conv && c.args[0] !== 'chat'
        && !(c.args[0] === 'driver' && c.args[1] === 'beat')).map((c) => c.args.join(' '))
      if (cmd === '/workbench-models') expect(commands).toEqual([])
      if (cmd === `/${UPDATE}`) expect(commands).toEqual([])
      if (cmd === `/${STATUS}`) expect(commands).toEqual(['status'])
      if (cmd === '/workbench-quit') expect(commands).toEqual(['stop --all --park-waiting'])
      if (cmd === `/${HAND_BACK}`) expect(commands).toEqual(['takeover --all --user'])
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: a flow command runs wb run flows and injects FLOW_NOTE once per turn, and none on its later invocations', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    seedActiveMode(home, 'conv-flow-turn', repo, 6101)
    const flowsJson = JSON.stringify([
      { name: 'audit', where: 'yours', description: 'Audit changes', command: 'audit-pr', params: { target: { type: 'text', description: 'branch or PR' } } },
    ])
    const flowCalls: string[][] = []
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 6101,
      run: async (args) => {
        if (args[0] === 'run' && args[1] === 'flows') {
          flowCalls.push([...args])
          return { ok: true, out: flowsJson }
        }
        return { ok: true, out: 'ok' }
      },
    })
    const s0 = await handleHook('PreInvocation', {
      conversationId: 'conv-flow-turn', lastUserInput: '/audit-pr main', cwd: repo, stepIdx: 0, invocationNum: 0, initialNumSteps: 10,
    }, deps)
    expect(textsOf(s0)).toHaveLength(2)
    expect(textsOf(s0)[1]).toContain('/audit-pr')
    for (const invocationNum of [1, 2]) {
      expect(await handleHook('PreInvocation', {
        conversationId: 'conv-flow-turn', lastUserInput: '/audit-pr main', cwd: repo, stepIdx: invocationNum, invocationNum, initialNumSteps: 10,
      }, deps)).toEqual({})
    }
    expect(flowCalls).toEqual([['run', 'flows', '--json']])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('subagent metadata (#1325) and synthetic [agent]/[workbench] wakes ignore all commands', async () => {

  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    seedActiveMode(home, 'conv-root', repo, 7001)
    const calls: string[][] = []

    // 1. Subagent via ANTIGRAVITY_SOURCE_METADATA rootConversationId !== conversationId
    const subMetaDeps = makeDeps(home, {
      cwd: repo,
      hostPid: 7001,
      env: { ANTIGRAVITY_SOURCE_METADATA: JSON.stringify({ rootConversationId: 'conv-root' }) },
      run: async (args) => { calls.push([...args]); return { ok: true, out: 'ok' } },
    })
    for (const cmd of ['/workbench-quit', '/workbench-quit-and-hand-back', '/workbench-models', '/workbench-update', '/workbench-status', '/audit-pr']) {
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-child',
        lastUserInput: cmd,
        cwd: repo,
        stepIdx: 0,
      }, subMetaDeps)
      expect(r).toEqual({})
    }
    expect(calls).toEqual([])

    // 2. Subagent via payload parentConversationId !== conversationId even on active conversationId
    const rootDeps = makeDeps(home, {
      cwd: repo,
      hostPid: 7001,
      run: async (args) => {
        if (args[0] === 'stop' || args[0] === 'takeover' || args[0] === 'update' || args[0] === 'run') {
          calls.push([...args])
        }
        return { ok: true, out: 'ok' }
      },
    })
    const parentSub = await handleHook('PreInvocation', {
      conversationId: 'conv-root',
      parentConversationId: 'conv-parent',
      lastUserInput: '/workbench-quit',
      cwd: repo,
      stepIdx: 2,
    }, rootDeps)
    expect(textsOf(parentSub).some((m) => m.includes('Workbench mode is off'))).toBe(false)
    expect(calls).toEqual([])

    // 3. Synthetic wakes ([agent ...], [workbench], [workbench-chat]) ignore commands
    for (const wake of ['[agent carbon] /workbench-quit', '[workbench] /workbench-update', '[workbench-chat] /workbench-models']) {
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-root',
        lastUserInput: wake,
        cwd: repo,
        stepIdx: 3,
      }, rootDeps)
      expect(r).toEqual({})
    }
    expect(calls).toEqual([])

    // Root mode & scout.json remain untouched
    const modes = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as { modes: Record<string, number> }
    expect(typeof modes.modes['conv-root']).toBe('number')
    expect(existsSync(join(home, 'scout.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
