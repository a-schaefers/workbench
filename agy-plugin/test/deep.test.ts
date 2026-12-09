import { expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { DEEPMODE, FALLBACK, TOGGLED, WORKBENCH_DEEPMODE, handleDeepCommand, handleDeepKeywords, keywords, onlyToggles } from '../deep.ts'
import { WORKFLOWS_RULE, defaultDeps, handleHook, type ModeDeps } from '../mode.ts'
import type { Ran } from '../wb.ts'

function makeScratch(prefix = 'wb-agy-deep-'): string {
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

test('keywords.ts matches every single vector in tests/fixtures/keywords.json and onlyToggles', () => {
  const fixturePath = fileURLToPath(new URL('../../tests/fixtures/keywords.json', import.meta.url))
  const doc = JSON.parse(readFileSync(fixturePath, 'utf8')) as {
    cases: Array<{ text: string; deepcode: boolean; deepmode: boolean | null }>
  }
  expect(doc.cases.length).toBeGreaterThan(10)
  for (const c of doc.cases) {
    expect([c.text, keywords(c.text)]).toEqual([c.text, { deepcode: c.deepcode, deepmode: c.deepmode }])
  }
  expect(onlyToggles('  deepmode on\n')).toBe(true)
  expect(onlyToggles('deepmode on\nrename the flag')).toBe(false)
  expect(onlyToggles('rename the flag')).toBe(false)
})

test('/deepmode and /workbench-deepmode handle bare, on, off, invalid args, non-zero exit, and same-turn workflows.json sync', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')

    const calls: string[][] = []
    let failNext = false
    const deps = makeDeps(home, {
      cwd: repo,
      run: async (args) => {
        calls.push([...args])
        if (args[0] === 'deepmode') {
          if (failNext) return { ok: false, out: 'workflows.json unwritable' }
          if (args[1] === 'on' || args[1] === 'off') {
            writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: args[1] }), 'utf8')
            return { ok: true, out: `Dynamic workflows (deepmode): ${args[1] === 'on' ? 'On' : 'Off'}.` }
          }
          return { ok: true, out: 'Dynamic workflows (deepmode): Off.' }
        }
        return { ok: true, out: 'ok' }
      },
    })

    // Outside Workbench mode: /deepmode, /deepmode on, /workbench-deepmode off work without activating mode
    const bare = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: `/${DEEPMODE}`, cwd: repo, stepIdx: 0 }, deps)
    expect(textsOf(bare)).toEqual([`[workbench] The user ran /${DEEPMODE}: Dynamic workflows (deepmode): Off.\nNothing else to do for it: say so in one line.`])

    const onOut = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: `/${DEEPMODE} ON`, cwd: repo, stepIdx: 1 }, deps)
    expect(textsOf(onOut)[0]).toContain(`The user ran /${DEEPMODE} on: Dynamic workflows (deepmode): On.`)

    const wbOff = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: `/${WORKBENCH_DEEPMODE} off`, cwd: repo, stepIdx: 2 }, deps)
    expect(textsOf(wbOff)[0]).toContain(`The user ran /${WORKBENCH_DEEPMODE} off: Dynamic workflows (deepmode): Off.`)
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)

    // Invalid arg injects usage without calling wb
    const beforeInvalid = calls.length
    const badArg = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: `/${DEEPMODE} maybe`, cwd: repo, stepIdx: 3 }, deps)
    expect(calls.length).toBe(beforeInvalid)
    expect(textsOf(badArg)).toEqual([`[workbench] Usage: /${DEEPMODE} on, /${DEEPMODE} off, or /${DEEPMODE} alone to see it.`])

    // Non-zero exit reports failure clearly
    failNext = true
    const failed = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: `/${DEEPMODE} on`, cwd: repo, stepIdx: 4 }, deps)
    expect(textsOf(failed)).toEqual([`[workbench] The user ran /${DEEPMODE} on, but \`wb deepmode\` failed: workflows.json unwritable`])
    failNext = false

    // Inside Workbench mode: /deepmode on runs BEFORE workflows.json is read so tellPlan sees it in the same turn
    await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: '/workbench', cwd: repo, stepIdx: 5 }, deps)
    const inModeOn = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: `/${DEEPMODE} on`, cwd: repo, stepIdx: 6 }, deps)
    const inModeMsgs = textsOf(inModeOn)
    expect(inModeMsgs).toContain(WORKFLOWS_RULE)
    expect(inModeMsgs.some((m) => m.includes(`The user ran /${DEEPMODE} on:`))).toBe(true)

    // Next turn has no duplicate WORKFLOWS_RULE or conflict
    const nextTurn = await handleHook('PreInvocation', { conversationId: 'conv-dm', lastUserInput: 'carry on', cwd: repo, stepIdx: 7 }, deps)
    expect(nextTurn).toEqual({})
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('prompt deepmode on|off and deepcode (direct, /workbench entry, and [web chat]) inject rule/toggle while ignoring wakes, backticks, and subagents (#1325)', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')

    let ruleOk = true
    const deepCalls: string[][] = []
    const deps = makeDeps(home, {
      cwd: repo,
      hostPid: 8181,
      run: async (args) => {
        if (args[0] === 'deepmode') {
          deepCalls.push([...args])
          if (args[1] === '--rule') {
            return ruleOk ? { ok: true, out: 'RULE: run as deep workflow' } : { ok: false, out: '' }
          }
          writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: args[1] }), 'utf8')
          return { ok: true, out: `Dynamic workflows (deepmode): ${args[1] === 'on' ? 'On' : 'Off'}.` }
        }
        return { ok: true, out: 'ok' }
      },
    })

    // 1. Entering /workbench with deepcode injects the rule
    const enterDeep = await handleHook('PreInvocation', {
      conversationId: 'conv-kw',
      lastUserInput: '/workbench deepcode audit the parser',
      cwd: repo,
      stepIdx: 0,
    }, deps)
    expect(textsOf(enterDeep)).toContain('RULE: run as deep workflow')

    // 2. Direct prompt `deepmode on` (onlyToggles = true) runs BEFORE workflows.json is read
    const dmOn = await handleHook('PreInvocation', {
      conversationId: 'conv-kw',
      lastUserInput: 'deepmode on',
      cwd: repo,
      stepIdx: 1,
    }, deps)
    expect(textsOf(dmOn)).toContain(TOGGLED(true, 'Dynamic workflows (deepmode): On.', true, true))
    expect(textsOf(dmOn)).toContain(WORKFLOWS_RULE)
    // the rule points wb run at the host-side tool, never the sandbox's run_command (#2039)
    expect(WORKFLOWS_RULE).toContain('mcp_workbench_wb_run')
    expect(WORKFLOWS_RULE).toContain('`args: ["flows"]`')

    // 3. Combined `deepmode off\ndeepcode rename` (onlyToggles = false) + fallback when --rule fails
    ruleOk = false
    const combo = await handleHook('PreInvocation', {
      conversationId: 'conv-kw',
      lastUserInput: 'deepmode off\ndeepcode rename the flag',
      cwd: repo,
      stepIdx: 2,
    }, deps)
    expect(textsOf(combo)).toContain(TOGGLED(false, 'Dynamic workflows (deepmode): Off.', true, false))
    expect(textsOf(combo)).toContain(FALLBACK)
    ruleOk = true

    // 4. [web chat] user message with deepmode on & deepcode triggers both, while [agent ...] message does not
    const nowSec = Math.floor(1_700_000_000_000 / 1000) - 5
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: {
        'm-agent': { id: 'm-agent', from: 'carbon', role: 'agent', text: 'deepmode off\ndeepcode ignore agent', thread: 'agy:conv-kw', ts: nowSec },
        'm-user': { id: 'm-user', from: 'user', text: 'deepmode on\ndeepcode web request', thread: 'agy:conv-kw', ts: nowSec + 1 },
      },
    }), 'utf8')
    const webTurn = await handleHook('PreInvocation', {
      conversationId: 'conv-kw',
      lastUserInput: '',
      cwd: repo,
      stepIdx: 3,
    }, deps)
    const webMsgs = textsOf(webTurn)
    expect(webMsgs).toContain(TOGGLED(true, 'Dynamic workflows (deepmode): On.', true, false))
    expect(webMsgs).toContain('RULE: run as deep workflow')
    // Clear open.json after web turn
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({ messages: {} }), 'utf8')

    // 5. Backticks, fences, synthetic wakes ([agent ...], [workbench]), and subagents (#1325) do nothing
    const beforeIgnored = deepCalls.length
    for (const ignored of [
      'what does `deepcode` do?',
      '```\ndeepcode\ndeepmode off\n```',
      '[agent carbon] deepmode off\ndeepcode it',
      '[workbench] deepmode off\ndeepcode it',
    ]) {
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-kw',
        lastUserInput: ignored,
        cwd: repo,
        stepIdx: 4,
      }, deps)
      expect(r).toEqual({})
    }

    const subDeps = makeDeps(home, {
      cwd: repo,
      hostPid: 8181,
      env: { ANTIGRAVITY_SOURCE_METADATA: JSON.stringify({ rootConversationId: 'conv-kw' }) },
      run: async (args) => { deepCalls.push([...args]); return { ok: true, out: 'ok' } },
    })
    const subRes = await handleHook('PreInvocation', {
      conversationId: 'conv-child',
      lastUserInput: 'deepmode off\ndeepcode from subagent',
      cwd: repo,
      stepIdx: 0,
    }, subDeps)
    expect(subRes).toEqual({})
    expect(deepCalls.length).toBe(beforeIgnored)

    // Direct unit checks on deep.ts guards (#1325)
    expect(await handleDeepKeywords(['deepmode off\ndeepcode it'], {
      conversationId: 'conv-child', cwd: repo, inMode: true, isSubagent: true, run: async () => ({ ok: true, out: '' }),
    })).toEqual({ notes: [] })
    expect(await handleDeepKeywords(['[agent carbon] deepmode off\ndeepcode it'], {
      conversationId: 'conv-kw', cwd: repo, inMode: true, isSubagent: false, run: async () => ({ ok: true, out: '' }),
    })).toEqual({ notes: [] })
    expect(await handleDeepCommand('/deepmode off', {
      conversationId: 'conv-child', cwd: repo, isSubagent: true, isSyntheticWake: false, run: async () => ({ ok: true, out: '' }),
    })).toEqual({ handled: false, notes: [] })
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
