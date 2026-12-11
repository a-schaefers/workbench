import { expect, test } from 'bun:test'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  FORCE_ASK_TTL_MS,
  GATE_SOCK_TIMEOUT_MS,
  HOOK_DRY_MS,
  McpBroker,
  PS_ARGS_DARWIN,
  callKey,
  clearGatedTickets,
  createFrameParser,
  defaultMcpDeps,
  findHostAgy,
  handleJsonRpc,
  mcpToolSchemas,
  mcpWbRunner,
  parseKernProcargs2,
  pluginDataDir,
  queryGateSocket,
  readDarwinProcArgs,
  startGateSocket,
  type DarwinSysctl,
  type McpDeps,
} from '../mcp.ts'
import { handleConsentHook, handlePreToolUse, defaultConsentDeps, type ConsentDeps } from '../consent.ts'
import { gatedChange, parseVerdicts } from '../../mod/hooks/verdicts.ts'

const FIXTURE_PATH = fileURLToPath(new URL('../../tests/fixtures/route_dry_run.json', import.meta.url))
const FIXTURES = JSON.parse(readFileSync(FIXTURE_PATH, 'utf8')) as {
  asks_normal_with_limit: Record<string, { ask: boolean; why: string }>
  asks_careful: Record<string, { ask: boolean; why: string }>
  route_normal_unasked: { change: string; gate: boolean; ask: boolean; why: string }
  route_paid_limit_normal: { change: string; gate: boolean; ask: boolean; why: string; approval: Record<string, unknown> }
  start_normal: { change: string; gate: boolean; ask: boolean; why: string }
  start_asked: { change: string; gate: boolean; ask: boolean; why: string; approval: Record<string, unknown> }
  malformed_dry_runs: string[]
}

function makeScratch(tag: string): string {
  const base = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, `wb-agy-${tag}-`))
}

function makeBrokerDeps(
  home: string,
  opts?: {
    now?: () => number
    run?: McpDeps['run']
    asks?: McpDeps['asks']
    away?: McpDeps['away']
    chat?: McpDeps['chat']
    mode?: McpDeps['mode']
    git?: McpDeps['git']
  },
): McpDeps {
  const env = { HOME: home, WB_HOME: home }
  const base = defaultMcpDeps(env)
  return {
    ...base,
    env,
    home: () => home,
    now: opts?.now ?? (() => 1_700_000_000_000),
    run: opts?.run ?? (async () => ({ code: 0, out: 'ok', err: '' })),
    asks: opts?.asks,
    away: opts?.away,
    chat: opts?.chat,
    mode: opts?.mode,
    git: opts?.git ?? (async () => ''),
  }
}

test('two conversations share one MCP server: strict conversationId attribution, collision guard, and unregistered start fails closed', async () => {
  const home = makeScratch('mcp-conv')
  try {
    const calls: Array<{ session: string; cwd?: string; args: readonly string[]; stdin?: string }> = []
    const broker = new McpBroker(makeBrokerDeps(home, {
      run: async (args, opts) => {
        calls.push({ session: opts.session, cwd: opts.cwd, args: [...args], stdin: opts.input })
        return { code: 0, out: `started ${args[1]} for ${opts.session}`, err: '' }
      },
    }))

    // 1. Un-registered `start` (simulating PreToolUse hook crash/timeout fail-open) is refused fail-closed!
    const unregistered = await broker.callTool('start', {
      name: 'rogue-task',
      spec: 'do something',
      repo: '/repo-a',
    })
    expect(unregistered.isError).toBe(true)
    expect(unregistered.text).toContain('no active PreToolUse registration')
    expect(calls.length).toBe(0)

    // 2. Conv A registers start with spec; Conv B registers a different start concurrently
    const startA = { name: 'task-a', spec: 'spec A', repo: '/repo-a' }
    const startB = { name: 'task-b', spec: 'spec B', repo: '/repo-b' }
    const regA = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: startA,
      conversationId: 'conv-alpha',
      cwd: '/repo-a',
      promptable: { ok: true },
    })
    const regB = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: startB,
      conversationId: 'conv-beta',
      cwd: '/repo-b',
      promptable: { ok: true },
    })
    expect(regA).toEqual({ decision: 'allow' })
    expect(regB).toEqual({ decision: 'allow' })

    // 3. Cross-conversation identical-arg collision while unconsumed is denied
    const collide = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: startA,
      conversationId: 'conv-intruder',
      cwd: '/repo-c',
      promptable: { ok: true },
    })
    expect(collide.decision).toBe('deny')
    // Collision also invalidated the unconsumed key so neither intruder nor stale call can proceed
    expect(broker.hasTicket('start', startA)).toBe(false)

    // Re-register A and consume both A and B; each runs strictly under its own conversationId + cwd
    expect((await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: startA,
      conversationId: 'conv-alpha',
      cwd: '/repo-a',
      promptable: { ok: true },
    })).decision).toBe('allow')

    const resB = await broker.callTool('start', startB)
    const resA = await broker.callTool('start', startA)
    expect(resB.isError).toBe(false)
    expect(resA.isError).toBe(false)
    expect(calls).toEqual([
      {
        session: 'conv-beta',
        cwd: '/repo-b',
        args: ['start', 'task-b', '--spec', '-', '--repo=/repo-b'],
        stdin: 'spec B',
      },
      {
        session: 'conv-alpha',
        cwd: '/repo-a',
        args: ['start', 'task-a', '--spec', '-', '--repo=/repo-a'],
        stdin: 'spec A',
      },
    ])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('toolSummary stripped consistently & key order canonicalized, while real arg mutation fails closed', async () => {
  const home = makeScratch('mcp-mutate')
  try {
    const calls: Array<{ session: string; args: readonly string[] }> = []
    const broker = new McpBroker(makeBrokerDeps(home, {
      run: async (args, opts) => {
        if (args.includes('--dry-run')) return { code: 0, out: JSON.stringify(FIXTURES.start_asked), err: '' }
        calls.push({ session: opts.session, args: [...args] })
        return { code: 0, out: 'started', err: '' }
      },
    }))

    // Canonical callKey ignores `toolSummary` and object key ordering
    expect(callKey('mcp_workbench_wb_start', {
      toolSummary: 'Start task',
      repo: '/r',
      name: 't1',
      nested: { b: 2, a: 1 },
    })).toBe(callKey('start', {
      nested: { a: 1, b: 2 },
      name: 't1',
      repo: '/r',
    }))

    // Register with toolSummary and nested key order
    const reg = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: { toolSummary: 'Start fix on API', name: 'fix', model: 'm-a', repo: '/r' },
      conversationId: 'conv-1',
      cwd: '/r',
      promptable: { ok: true },
    })
    expect(reg.decision).toBe('force_ask')

    // Mutate `model` between user click and tools/call -> fails closed, no route-ok written
    const mutated = await broker.callTool('start', {
      toolSummary: 'Start fix on API',
      name: 'fix',
      model: 'm-evil',
      repo: '/r',
    })
    expect(mutated.isError).toBe(true)
    expect(mutated.text).toContain('no active PreToolUse registration')
    expect(calls.length).toBe(0)
    expect(existsSync(join(home, 'route-ok.conv-1.json'))).toBe(false)

    // Matching call (even with toolSummary removed / keys reordered) succeeds!
    const valid = await broker.callTool('start', {
      repo: '/r',
      model: 'm-a',
      name: 'fix',
    })
    expect(valid.isError).toBe(false)
    expect(calls.length).toBe(1)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('replaying a consumed ticket and expired tickets are refused fail-closed', async () => {
  const home = makeScratch('mcp-replay')
  try {
    let nowMs = 1_700_000_000_000
    let ranCount = 0
    const broker = new McpBroker(makeBrokerDeps(home, {
      now: () => nowMs,
      run: async () => { ranCount++; return { code: 0, out: 'done', err: '' } },
    }))

    const args = { task: 't1', message: 'feat: x' }
    await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_accept',
      args,
      conversationId: 'conv-1',
      cwd: '/r',
      promptable: { ok: true },
    })

    const first = await broker.callTool('accept', args)
    expect(first.isError).toBe(false)
    expect(ranCount).toBe(1)

    // Second tools/call replaying already-consumed ticket fails closed
    const replay = await broker.callTool('accept', args)
    expect(replay.isError).toBe(true)
    expect(replay.text).toContain('no active PreToolUse registration')
    expect(ranCount).toBe(1)

    // Expired ticket (> 60s TTL) fails closed
    await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_status',
      args: {},
      conversationId: 'conv-1',
      cwd: '/r',
      promptable: { ok: true },
    })
    nowMs += 61_000
    const expired = await broker.callTool('status', {})
    expect(expired.isError).toBe(true)
    expect(ranCount).toBe(1)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a gated force_ask ticket outlives 60 s and fails closed past FORCE_ASK_TTL_MS', async () => {
  const home = makeScratch('mcp-gated-ttl')
  try {
    expect(FORCE_ASK_TTL_MS).toBe(30 * 60_000)
    let nowMs = 1_700_000_000_000
    const ranCmds: string[][] = []
    const seenOk: boolean[] = []
    const broker = new McpBroker(makeBrokerDeps(home, {
      now: () => nowMs,
      mode: () => 'ask',
      asks: async () => FIXTURES.asks_normal_with_limit,
      git: async () => 'me\n',
      run: async (args) => {
        if (args.includes('--dry-run')) return { code: 0, out: JSON.stringify(FIXTURES.route_paid_limit_normal), err: '' }
        const okName = args[0] === 'patch' ? 'send-ok.conv-g.json' : args[0] === 'upstream' ? 'upstream-ok.conv-g.json' : 'route-ok.conv-g.json'
        seenOk.push(existsSync(join(home, okName)))
        ranCmds.push([...args])
        return { code: 0, out: 'ok', err: '' }
      },
    }))
    const bodyFile = join(home, 'pr-body.md')
    writeFileSync(bodyFile, 'Body\n', 'utf8')
    mkdirSync(join(home, 'outbox'), { recursive: true })
    writeFileSync(join(home, 'outbox', 'a1b2c3d4.json'), JSON.stringify({ id: 'a1b2c3d4', kind: 'issue', title: 'Bug' }), 'utf8')
    writeFileSync(join(home, 'outbox', 'a1b2c3d4.md'), 'Issue body\n', 'utf8')

    const tickets = [
      { tool: 'mcp_workbench_wb_route', name: 'route', args: { args: ['trivial', 'm-pro'] } },
      { tool: 'mcp_workbench_wb_patch_send', name: 'patch_send', args: { slug: 'fix-bug', title: 'Fix bug', body_file: bodyFile } },
      { tool: 'mcp_workbench_wb_upstream', name: 'upstream', args: { args: ['send', 'a1b2c3d4'] } },
    ]

    // Each gated ticket waits 5 minutes in the user's prompt, then its yes's tools/call still runs
    for (const t of tickets) {
      expect((await broker.pretool({
        op: 'pretool',
        toolName: t.tool,
        args: t.args,
        conversationId: 'conv-g',
        cwd: home,
        promptable: { ok: true },
      })).decision).toBe('force_ask')
      nowMs += 5 * 60_000
      const res = await broker.callTool(t.name, t.args)
      expect(res.isError).toBe(false)
    }
    expect(ranCmds.map((c) => c[0])).toEqual(['route', 'patch', 'upstream'])
    // route-ok, send-ok and upstream-ok were written for the conversation while wb ran
    expect(seenOk).toEqual([true, true, true])

    // Past FORCE_ASK_TTL_MS (and an unprompted ticket past 60 s) both fail closed
    for (const t of tickets) {
      expect((await broker.pretool({
        op: 'pretool',
        toolName: t.tool,
        args: t.args,
        conversationId: 'conv-g',
        cwd: home,
        promptable: { ok: true },
      })).decision).toBe('force_ask')
      nowMs += 30 * 60_000 + 1_000
      const res = await broker.callTool(t.name, t.args)
      expect(res.isError).toBe(true)
      expect(res.text).toContain('no active PreToolUse registration')
    }
    expect(ranCmds.length).toBe(3)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('{op: clear_gated} over gate.sock drops one conversation\'s unconsumed gated tickets and leaves the others', async () => {
  const home = makeScratch('mcp-clear-gated')
  const dataDir = join(home, 'pdata')
  try {
    let nowMs = 1_700_000_000_000
    const broker = new McpBroker(makeBrokerDeps(home, {
      now: () => nowMs,
      run: async (args) => (
        args.includes('--dry-run')
          ? { code: 0, out: JSON.stringify(FIXTURES.route_paid_limit_normal), err: '' }
          : { code: 0, out: 'ran', err: '' }
      ),
    }))
    const server = await startGateSocket(broker, { dataDir, hostPid: 4242 })
    try {
      const gated1 = { args: ['trivial', 'm-one'] }
      const gated2 = { args: ['trivial', 'm-two'] }
      const ungated1 = { args: ['--dry-run'] }
      const register = (args: Record<string, unknown>, conversationId: string) => queryGateSocket(dataDir, {
        op: 'pretool',
        toolName: 'mcp_workbench_wb_route',
        args,
        conversationId,
        cwd: '/repo',
        promptable: { ok: true },
      })
      expect((await register(gated1, 'conv-1'))?.decision).toBe('force_ask')
      expect((await register(gated2, 'conv-2'))?.decision).toBe('force_ask')
      expect((await register(ungated1, 'conv-1'))?.decision).toBe('allow')

      expect(await queryGateSocket(dataDir, { op: 'clear_gated', conversationId: 'conv-1' })).toEqual({ ok: true })

      expect(broker.hasTicket('route', gated1)).toBe(false)
      expect(broker.hasTicket('route', gated2)).toBe(true)
      expect(broker.hasTicket('route', ungated1)).toBe(true)
      // and the MCP server itself consumed the other conversation's ticket when its call arrived
      expect((await broker.callTool('route', gated2)).isError).toBe(false)

      // clearGatedTickets reaches the same socket; an invalid conversationId asks for nothing
      expect((await register(gated1, 'conv-1'))?.decision).toBe('force_ask')
      await clearGatedTickets({ HOME: home, WB_AGY_GATE_DIR: dataDir }, 'conv-1')
      expect(broker.hasTicket('route', gated1)).toBe(false)
      expect((await register(gated1, 'conv-1'))?.decision).toBe('force_ask')
      await clearGatedTickets({ HOME: home, WB_AGY_GATE_DIR: dataDir }, '../bad')
      expect(broker.hasTicket('route', gated1)).toBe(true)

      // a request for a conversationId no ticket belongs to answers ok and clears nothing
      expect(await queryGateSocket(dataDir, { op: 'clear_gated', conversationId: '../bad' })).toEqual({ ok: true })
      expect(broker.hasTicket('route', gated1)).toBe(true)
    } finally {
      await server.close()
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('forged or earlier leftover ticket is cleared on PreToolUse deny and on PostToolUse error over gate.sock', async () => {
  const home = makeScratch('mcp-clear')
  const dataDir = join(home, 'pdata')
  try {
    const broker = new McpBroker(makeBrokerDeps(home, {
      run: async (args) => (
        args.includes('--dry-run')
          ? { code: 0, out: JSON.stringify(FIXTURES.route_paid_limit_normal), err: '' }
          : { code: 0, out: 'ran', err: '' }
      ),
    }))
    const server = await startGateSocket(broker, { dataDir, hostPid: 4242 })
    try {
      // Check 0700 $PLUGIN_DATA and 0600 gate.sock permissions
      expect(statSync(dataDir, { throwIfNoEntry: false })!.mode & 0o777).toBe(0o700)
      expect(statSync(server.sockPath, { throwIfNoEntry: false })!.mode & 0o777).toBe(0o600)
      expect(server.sockPath).toBe(join(dataDir, 'gate.sock'))

      // Multi-window: second server sees live ping on gate.sock and binds gate-<hostPid>.sock at 0600
      const broker2 = new McpBroker(makeBrokerDeps(home))
      const server2 = await startGateSocket(broker2, { dataDir, hostPid: 5353 })
      try {
        expect(server2.sockPath).toBe(join(dataDir, 'gate-5353.sock'))
        expect(statSync(server2.sockPath, { throwIfNoEntry: false })!.mode & 0o777).toBe(0o600)
      } finally {
        await server2.close()
      }

      // 1. Seed a forged/leftover ticket, then run a real PreToolUse that denies (unpromptable)
      const routeArgs = { args: ['trivial', 'm-x'] }
      broker._seedTicketForTest('route', routeArgs, 'conv-1', '/repo')
      expect(broker.hasTicket('route', routeArgs)).toBe(true)

      const denied = await queryGateSocket(dataDir, {
        op: 'pretool',
        toolName: 'mcp_workbench_wb_route',
        args: routeArgs,
        conversationId: 'conv-1',
        cwd: '/repo',
        promptable: { ok: false, reason: 'workbench: --dangerously-skip-permissions' },
      })
      expect(denied?.decision).toBe('deny')
      expect(broker.hasTicket('route', routeArgs)).toBe(false)

      const afterDeny = await broker.callTool('route', routeArgs)
      expect(afterDeny.isError).toBe(true)

      // 2. Register a valid gated ticket (force_ask), then user says No -> PostToolUse with error clears it!
      const ask = await queryGateSocket(dataDir, {
        op: 'pretool',
        toolName: 'mcp_workbench_wb_route',
        args: routeArgs,
        conversationId: 'conv-1',
        cwd: '/repo',
        promptable: { ok: true },
      })
      expect(ask?.decision).toBe('force_ask')
      expect(broker.hasTicket('route', routeArgs)).toBe(true)

      const cDeps: ConsentDeps = {
        ...defaultConsentDeps({ HOME: home, WB_HOME: home, PLUGIN_DATA: dataDir }),
        dataDir,
        queryGate: (dd, req) => queryGateSocket(dd, req),
      }
      await handleConsentHook('PostToolUse', {
        conversationId: 'conv-1',
        toolCall: { id: 'tc-1', name: 'mcp_workbench_wb_route', args: routeArgs },
        error: 'user rejected tool execution',
      }, cDeps)
      expect(broker.hasTicket('route', routeArgs)).toBe(false)

      const afterNo = await broker.callTool('route', routeArgs)
      expect(afterNo.isError).toBe(true)
    } finally {
      await server.close()
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('tests/fixtures/route_dry_run.json: route_normal_unasked, route_paid_limit_normal, start_normal, start_asked', async () => {
  const home = makeScratch('mcp-fixtures')
  try {
    let dryPayload: unknown = FIXTURES.route_normal_unasked
    let observedApprovalDuringWb: Record<string, unknown> | null = null
    let ranCmds: string[][] = []

    const broker = new McpBroker(makeBrokerDeps(home, {
      asks: async () => FIXTURES.asks_normal_with_limit,
      run: async (args) => {
        if (args.includes('--dry-run')) {
          return { code: 0, out: JSON.stringify(dryPayload), err: '' }
        }
        ranCmds.push([...args])
        const okPath = join(home, 'route-ok.conv-fix.json')
        observedApprovalDuringWb = existsSync(okPath) ? JSON.parse(readFileSync(okPath, 'utf8')) : null
        return { code: 0, out: 'applied', err: '' }
      },
    }))

    // 1. route_normal_unasked -> decision: allow, runs without writing route-ok
    dryPayload = FIXTURES.route_normal_unasked
    const rUnasked = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_route',
      args: { args: ['trivial', 'm-fast'] },
      conversationId: 'conv-fix',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(rUnasked).toEqual({ decision: 'allow' })
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
    await broker.callTool('route', { args: ['trivial', 'm-fast'] })
    expect(observedApprovalDuringWb).toBeNull()
    expect(ranCmds.length).toBe(1)

    // 2. route_paid_limit_normal -> force_ask with exact change line + paid limit why;
    //    NO route-ok on disk before tools/call; written and consumed on tools/call
    dryPayload = FIXTURES.route_paid_limit_normal
    const rPaid = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_route',
      args: { args: ['trivial', 'm-pro'] },
      conversationId: 'conv-fix',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(rPaid.decision).toBe('force_ask')
    if (rPaid.decision === 'force_ask') {
      expect(rPaid.reason).toContain(FIXTURES.route_paid_limit_normal.change)
      expect(rPaid.reason).toContain('(spend: over your paid limit, $0.05 a request)')
    }
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
    const rPaidRes = await broker.callTool('route', { args: ['trivial', 'm-pro'] })
    expect(rPaidRes.isError).toBe(false)
    expect(observedApprovalDuringWb).not.toBeNull()
    expect((observedApprovalDuringWb as unknown as { change: string }).change).toBe(FIXTURES.route_paid_limit_normal.change)
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)

    // 3. start_normal -> allow, runs without writing route-ok
    dryPayload = FIXTURES.start_normal
    const sNorm = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: { name: 'fix', model: 'm-fast', repo: '/repo' },
      conversationId: 'conv-fix',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(sNorm).toEqual({ decision: 'allow' })
    await broker.callTool('start', { name: 'fix', model: 'm-fast', repo: '/repo' })
    expect(observedApprovalDuringWb).toBeNull()

    // 4. start_asked -> force_ask, route-ok written ONLY on tools/call
    dryPayload = FIXTURES.start_asked
    const sAsk = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: { name: 'fix', model: 'm-asked', repo: '/repo' },
      conversationId: 'conv-fix',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(sAsk.decision).toBe('force_ask')
    if (sAsk.decision === 'force_ask') {
      expect(sAsk.reason).toContain(FIXTURES.start_asked.change)
    }
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
    await broker.callTool('start', { name: 'fix', model: 'm-asked', repo: '/repo' })
    expect(observedApprovalDuringWb).not.toBeNull()
    expect((observedApprovalDuringWb as unknown as { change: string }).change).toBe(FIXTURES.start_asked.change)
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)

    // 5. settings_set ungated vs gated -> dry-run checks role change and writes route-ok ONLY on tools/call
    observedApprovalDuringWb = null
    dryPayload = FIXTURES.route_normal_unasked
    const setNorm = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_settings_set',
      args: { key: 'level', value: 'normal' },
      conversationId: 'conv-fix',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(setNorm).toEqual({ decision: 'allow' })
    await broker.callTool('settings_set', { key: 'level', value: 'normal' })
    expect(observedApprovalDuringWb).toBeNull()

    dryPayload = FIXTURES.route_paid_limit_normal
    const setAsk = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_settings_set',
      args: { key: 'role-trivial', value: 'm-pro', said: 'use m-pro' },
      conversationId: 'conv-fix',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(setAsk.decision).toBe('force_ask')
    if (setAsk.decision === 'force_ask') {
      expect(setAsk.reason).toContain(FIXTURES.route_paid_limit_normal.change)
    }
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
    await broker.callTool('settings_set', { key: 'role-trivial', value: 'm-pro', said: 'use m-pro' })
    expect(observedApprovalDuringWb).not.toBeNull()
    expect((observedApprovalDuringWb as unknown as { change: string }).change).toBe(FIXTURES.route_paid_limit_normal.change)
    expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 6: malformed dry-run output allows pass-through without force_ask or route-ok, and parseVerdicts rejects []', async () => {
  expect(parseVerdicts('[]')).toBeNull()
  expect(parseVerdicts('{"roles":[]}')).toBeNull()
  expect(gatedChange({ code: 0, out: JSON.stringify(FIXTURES.route_normal_unasked), err: '' })).toBeNull()
  expect(gatedChange({ code: 0, out: JSON.stringify({ ...FIXTURES.route_normal_unasked, approval: { argv: ['route'] } }), err: '' })).toBeNull()
  const home = makeScratch('mcp-malformed')
  try {
    let rawOut = ''
    let observedApprovalDuringWb = false
    const broker = new McpBroker(makeBrokerDeps(home, {
      asks: async () => FIXTURES.asks_careful,
      run: async (args) => {
        if (args.includes('--dry-run')) return { code: 0, out: rawOut, err: '' }
        observedApprovalDuringWb = existsSync(join(home, 'route-ok.conv-fix.json'))
        return { code: 0, out: 'applied', err: '' }
      },
    }))
    const ws = join(home, 'repo')
    mkdirSync(ws, { recursive: true })
    const cDeps: ConsentDeps = {
      ...defaultConsentDeps({ HOME: home, WB_HOME: home }),
      cwd: () => ws,
      readHostArgv: () => ['/usr/bin/agy', '--mode', 'auto'],
      asks: async () => FIXTURES.asks_careful,
      run: async (args) => (args.includes('--dry-run') ? { code: 0, out: rawOut, err: '' } : { code: 0, out: '', err: '' }),
    }
    for (const raw of FIXTURES.malformed_dry_runs) {
      expect(gatedChange({ code: 0, out: raw, err: '' })).toBeNull()
      rawOut = raw
      observedApprovalDuringWb = false
      const dec = await broker.pretool({
        op: 'pretool',
        toolName: 'mcp_workbench_wb_route',
        args: { args: ['trivial', 'm-pro'] },
        conversationId: 'conv-fix',
        cwd: ws,
        promptable: { ok: true },
      })
      expect(dec).toEqual({ decision: 'allow' })
      expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
      const called = await broker.callTool('route', { args: ['trivial', 'm-pro'] })
      expect(called.isError).toBe(false)
      expect(observedApprovalDuringWb).toBe(false)
      expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
      const hookDec = await handlePreToolUse({
        conversationId: 'conv-fix',
        cwd: ws,
        toolCall: { id: 'm-1', name: 'run_command', args: { CommandLine: 'wb route trivial m-pro', Cwd: ws } },
      }, cDeps)
      expect(hookDec).toEqual({})
      expect(existsSync(join(home, 'route-ok.conv-fix.json'))).toBe(false)
    }
    // Positive gated shell `wb route` through handlePreToolUse denies toward mcp_workbench_wb_route
    rawOut = JSON.stringify(FIXTURES.route_paid_limit_normal)
    const gatedShell = await handlePreToolUse({
      conversationId: 'conv-fix',
      cwd: ws,
      toolCall: { id: 'm-2', name: 'run_command', args: { CommandLine: 'wb route trivial m-pro', Cwd: ws } },
    }, { ...cDeps, asks: async () => FIXTURES.asks_normal_with_limit }) as { decision?: string; reason?: string }
    expect(gatedShell.decision).toBe('deny')
    expect(gatedShell.reason).toContain('mcp_workbench_wb_route')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('patch_send and upstream send gate in ask/daily modes, write send-ok/upstream-ok only on tools/call, and MCP schemas omit additionalProperties:false', async () => {
  const home = makeScratch('mcp-upstream')
  try {
    // 14 tools, none with additionalProperties: false (so agy 1.5.21 toolSummary is accepted)
    const schemas = mcpToolSchemas()
    expect(schemas.length).toBe(14)
    for (const s of schemas) {
      expect('additionalProperties' in (s.inputSchema as Record<string, unknown>)).toBe(false)
    }

    const bodyFile = join(home, 'pr-body.md')
    writeFileSync(bodyFile, 'Fix details line 1\nLine 2\n', 'utf8')
    mkdirSync(join(home, 'outbox'), { recursive: true })
    writeFileSync(join(home, 'outbox', 'a1b2c3d4.json'), JSON.stringify({
      id: 'a1b2c3d4',
      kind: 'issue',
      repo: 'a-schaefers/workbench',
      title: 'Bug report',
    }), 'utf8')
    writeFileSync(join(home, 'outbox', 'a1b2c3d4.md'), 'Issue body\n', 'utf8')

    let seenSendOk: Record<string, unknown> | null = null
    let seenUpstreamOk: Record<string, unknown> | null = null
    const broker = new McpBroker(makeBrokerDeps(home, {
      mode: () => 'ask',
      asks: async () => FIXTURES.asks_normal_with_limit,
      git: async () => 'me\n',
      run: async (args) => {
        if (args[0] === 'patch') {
          const p = join(home, 'send-ok.conv-u.json')
          seenSendOk = existsSync(p) ? JSON.parse(readFileSync(p, 'utf8')) : null
        } else if (args[0] === 'upstream') {
          const p = join(home, 'upstream-ok.conv-u.json')
          seenUpstreamOk = existsSync(p) ? JSON.parse(readFileSync(p, 'utf8')) : null
        }
        return { code: 0, out: 'sent ok', err: '' }
      },
    }))

    // patch_send
    const sendAsk = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_patch_send',
      args: { slug: 'fix-bug', title: 'Fix bug', body_file: bodyFile, toolSummary: 'Send PR' },
      conversationId: 'conv-u',
      cwd: home,
      promptable: { ok: true },
    })
    expect(sendAsk.decision).toBe('force_ask')
    if (sendAsk.decision === 'force_ask') {
      expect(sendAsk.reason).toContain('Scope: me')
      expect(sendAsk.reason).toContain('Title: Fix bug')
      expect(sendAsk.reason).toContain('Fix details line 1')
    }
    expect(existsSync(join(home, 'send-ok.conv-u.json'))).toBe(false)
    await broker.callTool('patch_send', { slug: 'fix-bug', title: 'Fix bug', body_file: bodyFile })
    expect(seenSendOk).not.toBeNull()
    expect((seenSendOk as unknown as { slug: string }).slug).toBe('fix-bug')

    // upstream send
    const upAsk = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_upstream',
      args: { args: ['send', 'a1b2c3d4'] },
      conversationId: 'conv-u',
      cwd: home,
      promptable: { ok: true },
    })
    expect(upAsk.decision).toBe('force_ask')
    if (upAsk.decision === 'force_ask') {
      expect(upAsk.reason).toContain('a1b2c3d4')
      expect(upAsk.reason).toContain('Bug report')
    }
    expect(existsSync(join(home, 'upstream-ok.conv-u.json'))).toBe(false)
    await broker.callTool('upstream', { args: ['send', 'a1b2c3d4'] })
    expect((seenUpstreamOk as unknown as { ids: string[] } | null)?.ids).toEqual(['a1b2c3d4'])

    // JSON-RPC 2.0 frame parser (both NDJSON and Content-Length) + initialize/tools/list
    const parsed: Array<{ id?: unknown; framed: boolean }> = []
    const feed = createFrameParser((msg, framed) => parsed.push({ id: msg.id, framed }))
    const initBody = JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2024-11-05' } })
    feed(`${initBody}\n`)
    const listBody = JSON.stringify({ jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} })
    feed(`Content-Length: ${Buffer.byteLength(listBody, 'utf8')}\r\n\r\n${listBody}`)
    expect(parsed).toEqual([{ id: 1, framed: false }, { id: 2, framed: true }])

    const initResp = await handleJsonRpc(broker, { jsonrpc: '2.0', id: 1, method: 'initialize', params: { protocolVersion: '2025-03-26' } })
    expect((initResp?.result as { protocolVersion: string }).protocolVersion).toBe('2025-03-26')
    const listResp = await handleJsonRpc(broker, { jsonrpc: '2.0', id: 2, method: 'tools/list', params: {} })
    expect(((listResp?.result as { tools: unknown[] }).tools).length).toBe(14)
    expect(pluginDataDir({ HOME: '/u' })).toBe('/u/.gemini/antigravity-cli/plugin_data/workbench')
    expect(pluginDataDir({ HOME: '/u', PLUGIN_DATA: '/custom/pd' })).toBe('/custom/pd')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('mcp_workbench_wb_run runs wb run on the host (never sandboxed run_command) for args and structured fields, and rearms a waiter after start/resume/feed but not a dry run or flows (#2039)', async () => {
  const home = makeScratch('mcp-run')
  try {
    const schemas = mcpToolSchemas()
    const schema = schemas.find((s) => s.name === 'run')
    expect(!!schema).toBe(true)
    const props = (schema!.inputSchema as { properties: Record<string, { type?: string; enum?: string[] }> }).properties
    expect(props.args?.type).toBe('array')
    expect(props.action?.enum).toEqual(['start', 'status', 'report', 'stop', 'resume', 'next', 'amend', 'feed', 'close', 'flows'])
    for (const k of ['name', 'flow', 'plan', 'param', 'flow_args', 'dry_run', 'repo', 'base', 'budget_usd',
      'budget_min', 'overnight', 'context', 'context_file']) {
      expect(!!props[k]).toBe(true)
    }

    const ran: Array<{ args: readonly string[]; session: string; cwd?: string }> = []
    const broker = new McpBroker(makeBrokerDeps(home, {
      run: async (args, opts) => {
        ran.push({ args: [...args], session: opts.session, cwd: opts.cwd })
        return { code: 0, out: 'ok', err: '' }
      },
    }))

    // unticketed: fails closed, nothing ran
    const refused = await broker.callTool('run', { args: ['flows'] })
    expect(refused.isError).toBe(true)
    expect(refused.text).toContain('no active PreToolUse registration')
    expect(ran.length).toBe(0)

    const call = async (args: Record<string, unknown>) => {
      const reg = await broker.pretool({
        op: 'pretool',
        toolName: 'mcp_workbench_wb_run',
        args,
        conversationId: 'conv-run',
        cwd: '/repo-run',
        promptable: { ok: true },
      })
      expect(reg).toEqual({ decision: 'allow' })
      ran.length = 0
      const res = await broker.callTool('run', args)
      expect(res.isError).toBe(false)
      return { args: ran[0]?.args, res }
    }

    // args as typed on the command line
    expect((await call({ args: ['start', 'audit-1', '--flow', 'audit'] })).args)
      .toEqual(['run', 'start', 'audit-1', '--flow', 'audit'])

    // structured fields: start with name and flow, run on the host under the ticket's session and cwd
    const started = await call({ action: 'start', name: 'audit-1', flow: 'audit', dry_run: true })
    expect(started.args).toEqual(['run', 'start', 'audit-1', '--flow', 'audit', '--dry-run'])
    expect(ran[0]?.session).toBe('conv-run')
    expect(ran[0]?.cwd).toBe('/repo-run')

    // structured fields: next is resume, stop and flows as named
    expect((await call({ action: 'next', name: 'audit-1' })).args).toEqual(['run', 'resume', 'audit-1'])
    expect((await call({ action: 'stop', name: 'audit-1' })).args).toEqual(['run', 'stop', 'audit-1'])
    expect((await call({ action: 'flows' })).args).toEqual(['run', 'flows'])

    // every structured flag, before any extra `args`
    expect((await call({
      action: 'start', name: 'r1', flow: 'audit', plan: 'p.json', param: ['a=1', 'b=2'], flow_args: 'x y',
      repo: '/r', base: 'main', budget_usd: 2, budget_min: 30, overnight: true,
      context: 'ctx', context_file: 'c.md', args: ['--quiet'],
    })).args).toEqual([
      'run', 'start', 'r1', '--flow', 'audit', '--plan', 'p.json', '--param', 'a=1', '--param', 'b=2',
      '--args', 'x y', '--repo', '/r', '--base', 'main', '--budget-usd=2', '--budget-min=30', '--overnight',
      '--context', 'ctx', '--context-file', 'c.md', '--quiet',
    ])

    // the rearm note: a live run (start, resume, feed) without a waiter says how to arm one;
    // a dry run, flows, stop and status start nothing
    expect((await call({ action: 'start', name: 'audit-1', flow: 'audit' })).res.text).toContain('wb-agy-wait')
    expect((await call({ action: 'resume', name: 'audit-1' })).res.text).toContain('wb-agy-wait')
    expect((await call({ action: 'feed', name: 'audit-1' })).res.text).toContain('wb-agy-wait')
    expect((await call({ action: 'start', name: 'audit-1', flow: 'audit', dry_run: true })).res.text)
      .not.toContain('wb-agy-wait')
    expect((await call({ args: ['start', 'audit-1', '--dry-run'] })).res.text).not.toContain('wb-agy-wait')
    expect((await call({ action: 'flows' })).res.text).not.toContain('wb-agy-wait')
    expect((await call({ action: 'stop', name: 'audit-1' })).res.text).not.toContain('wb-agy-wait')
    expect((await call({ args: ['status', 'audit-1'] })).res.text).not.toContain('wb-agy-wait')

    // wakes off: no note at all
    const offRan: string[][] = []
    const off = new McpBroker({
      ...makeBrokerDeps(home, { run: async (args) => { offRan.push([...args]); return { code: 0, out: 'ok', err: '' } } }),
      env: { HOME: home, WB_HOME: home, WB_AGY_WAKE: 'off' },
    })
    await off.pretool({ op: 'pretool', toolName: 'mcp_workbench_wb_run', args: { action: 'start', name: 'a' },
      conversationId: 'conv-run', cwd: home, promptable: { ok: true } })
    expect((await off.callTool('run', { action: 'start', name: 'a' })).text).not.toContain('wb-agy-wait')
    expect(offRan).toEqual([['run', 'start', 'a']])

    // no subcommand at all: refused before running anything
    await off.pretool({ op: 'pretool', toolName: 'mcp_workbench_wb_run', args: { dry_run: true },
      conversationId: 'conv-run', cwd: home, promptable: { ok: true } })
    offRan.length = 0
    const empty = await off.callTool('run', { dry_run: true })
    expect(empty.isError).toBe(true)
    expect(empty.text).toContain('wb run needs a subcommand')
    expect(offRan).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('concurrent two-conversation pretool race denies both and invalid conversationId clears prior ticket', async () => {
  const home = makeScratch('mcp-race')
  try {
    let releaseDry!: () => void
    const dryLatch = new Promise<void>((resolve) => { releaseDry = resolve })
    const ranCalls: Array<{ session: string; cwd?: string }> = []

    const broker = new McpBroker(makeBrokerDeps(home, {
      run: async (args, opts) => {
        if (args.includes('--dry-run')) {
          await dryLatch
          return { code: 0, out: JSON.stringify(FIXTURES.start_normal), err: '' }
        }
        ranCalls.push({ session: opts.session, cwd: opts.cwd })
        return { code: 0, out: 'ok', err: '' }
      },
    }))

    const sharedArgs = { name: 'race-task', model: 'm-fast', repo: '/repo-shared' }

    // 1. Start Conversation A's pretool, pausing inside its dry-run await
    const pA = broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: sharedArgs,
      conversationId: 'conv-A',
      cwd: '/a',
      promptable: { ok: true },
    })
    await Promise.resolve()

    // 2. While A is in flight, Conversation B calls pretool with identical args -> B is denied
    const resB = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_start',
      args: sharedArgs,
      conversationId: 'conv-B',
      cwd: '/b',
      promptable: { ok: true },
    })
    expect(resB.decision).toBe('deny')

    // 3. Unblock A's dry-run -> A also sees its reservation invalidated and denies!
    releaseDry()
    const resA = await pA
    expect(resA.decision).toBe('deny')
    expect(broker.hasTicket('start', sharedArgs)).toBe(false)

    const execAttempt = await broker.callTool('start', sharedArgs)
    expect(execAttempt.isError).toBe(true)
    expect(ranCalls.length).toBe(0)

    // 4. Minor 1: invalid conversationId clears any pre-existing ticket for that key
    const routeArgs = { args: ['trivial', 'm-fast'] }
    broker._seedTicketForTest('route', routeArgs, 'conv-A', '/a')
    expect(broker.hasTicket('route', routeArgs)).toBe(true)
    const badConv = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_route',
      args: routeArgs,
      conversationId: 'bad id with spaces!',
      cwd: '/a',
      promptable: { ok: true },
    })
    expect(badConv.decision).toBe('deny')
    expect(broker.hasTicket('route', routeArgs)).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('hook socket timeout/disconnect prevents storing ticket and mcpWbRunner SIGKILLs hung child & cleans route-ok', async () => {
  const home = makeScratch('mcp-timeout')
  const dataDir = join(home, 'pdata')
  try {
    expect(HOOK_DRY_MS).toBeLessThan(GATE_SOCK_TIMEOUT_MS)
    expect(GATE_SOCK_TIMEOUT_MS).toBeLessThan(30_000)

    const slowRouteArgs = { args: ['trivial', 'm-slow'] }
    const broker = new McpBroker(makeBrokerDeps(home, {
      run: async (args) => {
        if (args.includes('--dry-run')) {
          await new Promise<void>((r) => setTimeout(() => r(), 250))
          return { code: 0, out: JSON.stringify(FIXTURES.route_paid_limit_normal), err: '' }
        }
        throw new Error('wb failed')
      },
    }))
    const server = await startGateSocket(broker, { dataDir, hostPid: 7777 })
    try {
      // Client disconnects after 80 ms while dry-run takes 250 ms -> queryGateSocket returns null
      const res = await queryGateSocket(dataDir, {
        op: 'pretool',
        toolName: 'mcp_workbench_wb_route',
        args: slowRouteArgs,
        conversationId: 'conv-slow',
        cwd: '/repo',
        promptable: { ok: true },
      }, { timeoutMs: 80 })
      expect(res).toBeNull()

      // Wait for the slow dry-run to finish; canceled client must NEVER leave a ticket behind!
      await new Promise<void>((r) => setTimeout(() => r(), 350))
      expect(broker.hasTicket('route', slowRouteArgs)).toBe(false)
      const callAfter = await broker.callTool('route', slowRouteArgs)
      expect(callAfter.isError).toBe(true)
    } finally {
      await server.close()
    }

    // Minor 2a: mcpWbRunner sends SIGKILL after killGraceMs when child traps SIGTERM
    const hangBin = join(home, 'hang-wb.sh')
    writeFileSync(hangBin, '#!/bin/sh\ntrap "" TERM\nexec sleep 10\n', 'utf8')
    chmodSync(hangBin, 0o755)
    const runner = mcpWbRunner({ HOME: home, WB_HOME: home, WB_BIN: hangBin }, 50)
    const t0 = Date.now()
    const hungRes = await runner(['status'], { session: 'conv-kill', timeout: 50 })
    const elapsed = Date.now() - t0
    expect(hungRes.code).not.toBe(0)
    expect(elapsed).toBeLessThan(2_000)

    // Minor 2b: route-ok.<conv>.json is unlinked in finally even when wb run throws
    const failBroker = new McpBroker(makeBrokerDeps(home, {
      run: async (args) => {
        if (args.includes('--dry-run')) return { code: 0, out: JSON.stringify(FIXTURES.route_paid_limit_normal), err: '' }
        throw new Error('wb exploded')
      },
    }))
    const ask = await failBroker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_route',
      args: slowRouteArgs,
      conversationId: 'conv-err',
      cwd: '/repo',
      promptable: { ok: true },
    })
    expect(ask.decision).toBe('force_ask')
    let threw = false
    try {
      await failBroker.callTool('route', slowRouteArgs)
    } catch {
      threw = true
    }
    expect(threw).toBe(true)
    expect(existsSync(join(home, 'route-ok.conv-err.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// Darwin's sysctl [CTL_KERN, KERN_PROCARGS2, pid] layout: argc, the executable path, NUL padding, argv,
// then environ (`runner.py`'s partition: the path's NUL is argv[0]'s and argv starts right after it, the
// zeros that follow are only padding before argv[1]).
function encodeKernProcargs2(
  execPath: string,
  argv: string[],
  padZeros = 3,
  env: string[] = ['PATH=/usr/bin'],
): Uint8Array {
  const parts: Buffer[] = []
  const argc = new Uint8Array(4)
  new DataView(argc.buffer).setInt32(0, argv.length, true)
  parts.push(Buffer.from(argc), Buffer.from(`${execPath}\0`, 'utf8'), Buffer.alloc(padZeros))
  for (const a of argv) parts.push(Buffer.from(`${a}\0`, 'utf8'))
  for (const e of env) parts.push(Buffer.from(`${e}\0`, 'utf8'))
  return Buffer.from(Buffer.concat(parts))
}

test('parseKernProcargs2 reads exactly argc NUL-delimited arguments and never leaks environ', () => {
  const argv = ['/usr/local/bin/agy', '--mode', 'auto', 'hello world']
  const buf = encodeKernProcargs2('/usr/local/bin/agy', argv, 7, ['PATH=/usr/bin', 'SECRET=-p value'])
  expect(parseKernProcargs2(buf)).toEqual(argv)
  expect(parseKernProcargs2(buf, true)).toEqual(argv)

  const bigEndian = new Uint8Array(4)
  new DataView(bigEndian.buffer).setInt32(0, 1, false)
  const be = Buffer.concat([bigEndian, Buffer.from('/usr/bin/agy\0\0', 'utf8'), Buffer.from('agy\0', 'utf8')])
  expect(parseKernProcargs2(be, false)).toEqual(['agy'])
  expect(parseKernProcargs2(be, true)).toBeNull()
})

test('parseKernProcargs2 keeps spaces, -p inside a prompt, -- then a real flag, and empty arguments', () => {
  const cases: string[][] = [
    ['/usr/bin/agy', '--settings', '{"permissions": {"allow": ["x y"]}}'],
    ['/usr/bin/agy', '--settings', '/Users/Alice Smith/settings.json'],
    ['/usr/bin/agy', 'search for -p in docs'],
    // `ps` flattens this to `... explain -- flags --dangerously-skip-permissions`; exact argv keeps the
    // prompt's `--` inside one argument, so the real flag after it is not read as a literal argument (#2018).
    ['/usr/bin/agy', 'explain -- flags', '--dangerously-skip-permissions'],
    ['/usr/bin/agy', '--mode', '', 'auto'],
  ]
  for (const argv of cases) {
    expect(parseKernProcargs2(encodeKernProcargs2(argv[0]!, argv))).toEqual(argv)
  }
})

test('parseKernProcargs2 returns null for truncated, zero-argc and negative-argc buffers', () => {
  const full = encodeKernProcargs2('/usr/bin/agy', ['/usr/bin/agy', '--mode', 'auto'])
  expect(parseKernProcargs2(full.subarray(0, 4))).toBeNull()
  // Cut inside the last argument's text: no terminator, so argv cannot be read.
  expect(parseKernProcargs2(full.subarray(0, full.length - 'auto\0PATH=/usr/bin\0'.length + 1))).toBeNull()
  // Cut after the last argument but before its NUL.
  const noNul = encodeKernProcargs2('/usr/bin/agy', ['/usr/bin/agy', '--mode', 'auto'], 3, [])
  expect(parseKernProcargs2(noNul.subarray(0, noNul.length - 1))).toBeNull()

  for (const argc of [0, -1, 70_000]) {
    const buf = new Uint8Array(full)
    new DataView(buf.buffer).setInt32(0, argc, true)
    expect(parseKernProcargs2(buf)).toBeNull()
  }
})

// A stand-in for libSystem's `sysctl`: the size when asked with no buffer, else the pid's bytes
// (#2018). It records what it was offered, before it writes what it wrote.
function fakeSysctl(procargs: Record<number, Uint8Array>, calls: Array<{
  mib: number[]
  oldp: Uint8Array | null
  offered: number
}>): DarwinSysctl {
  return (mib, oldp, oldlenp) => {
    calls.push({ mib: [...mib], oldp, offered: Number(oldlenp[0]) })
    const encoded = procargs[mib[2]!]
    if (!encoded) return 1
    oldlenp[0] = BigInt(encoded.byteLength)
    if (!oldp) return 0
    if (encoded.byteLength > oldp.byteLength) return 1
    oldp.set(encoded, 0)
    return 0
  }
}

test('readDarwinProcArgs asks sysctl for the size, then the KERN_PROCARGS2 bytes, and decodes argv (#2018)', () => {
  const argv = ['/usr/bin/agy', 'explain -- flags', '--dangerously-skip-permissions']
  const encoded = encodeKernProcargs2('/usr/bin/agy', argv)
  const calls: Parameters<typeof fakeSysctl>[1] = []
  expect(readDarwinProcArgs(400, fakeSysctl({ 400: encoded }, calls))).toEqual(argv)

  expect(calls).toHaveLength(2)
  expect(calls[0]!.mib).toEqual([1, 49, 400])
  expect(calls[0]!.oldp).toBeNull()
  // The size the kernel named is what the caller offered the second call, below.
  expect(calls[1]!.mib).toEqual([1, 49, 400])
  expect(calls[1]!.oldp instanceof Uint8Array).toBe(true)
  expect(calls[1]!.oldp!.byteLength).toBe(encoded.byteLength + 4096)
  expect(calls[1]!.offered).toBe(encoded.byteLength + 4096)
  expect(calls[1]!.oldp!.subarray(0, encoded.byteLength)).toEqual(encoded)
})

test('readDarwinProcArgs returns null without a sysctl, for a bad pid, or when a sysctl read fails or lies about its size (#2018)', () => {
  const encoded = encodeKernProcargs2('/usr/bin/agy', ['/usr/bin/agy', '--mode', 'auto'])
  const anySize = (): DarwinSysctl => (_mib, oldp, size) => {
    if (!oldp) size[0] = BigInt(encoded.byteLength)
    return 0
  }
  // No in-process sysctl at all: never a python3 fallback.
  expect(readDarwinProcArgs(400, null)).toBeNull()
  for (const pid of [0, 1, -3, 1.5]) expect(readDarwinProcArgs(pid, anySize())).toBeNull()
  expect(readDarwinProcArgs(400, anySize())).toBeNull() // the bytes were never copied in

  // A non-zero answer from either call.
  expect(readDarwinProcArgs(400, () => 1)).toBeNull()
  expect(readDarwinProcArgs(400, (_mib, oldp, size) => {
    size[0] = BigInt(encoded.byteLength)
    if (oldp) { oldp.set(encoded, 0); return 1 }
    return 0
  })).toBeNull()

  // A size sysctl would never give: too small for argc and a path, or past the cap. No second call.
  for (const need of [0, 4, 4 * 1024 * 1024 + 1]) {
    let calls = 0
    expect(readDarwinProcArgs(400, (_mib, _oldp, size) => {
      calls++
      size[0] = BigInt(need)
      return 0
    })).toBeNull()
    expect(calls).toBe(1)
  }

  // The second call says it wrote more than the buffer holds, or too little to be argv.
  for (const got of [0, 4, encoded.byteLength + 4096 + 1]) {
    expect(readDarwinProcArgs(400, (_mib, oldp, size) => {
      if (!oldp) { size[0] = BigInt(encoded.byteLength); return 0 }
      size[0] = BigInt(got)
      return 0
    })).toBeNull()
  }
})

test('findHostAgy on Darwin with no in-process sysctl spawns only ps: no python3, and the ps split is inexact (#2018)', () => {
  const psLines = new Map<number, string>([
    [500, '1 /bin/bash mcp'],
    [400, '500 /usr/bin/agy /usr/bin/agy explain -- flags --dangerously-skip-permissions'],
  ])
  const spawned: string[] = []
  const runPs = (pid: number): string => {
    spawned.push(`ps ${PS_ARGS_DARWIN.join(' ')} ${pid}`)
    const out = psLines.get(pid)
    if (out === undefined) throw new Error(`ps: ${pid} not found`)
    return `${out}\n`
  }
  expect(findHostAgy(400, undefined, runPs, (pid) => readDarwinProcArgs(pid, null))).toEqual({
    pid: 400,
    argv: ['/usr/bin/agy', 'explain', '--', 'flags', '--dangerously-skip-permissions'],
    argvExact: false,
  })
  expect(spawned.length).toBeGreaterThan(0)
  for (const cmd of spawned) expect(cmd.startsWith('ps ')).toBe(true)

  // The source has no interpreter to spawn either: KERN_PROCARGS2 is read in-process (#2018).
  const source = readFileSync(fileURLToPath(new URL('../mcp.ts', import.meta.url)), 'utf8')
    .replace(/\/\/.*$/gm, '')
  expect(source).not.toContain('python3')
})

test('findHostAgy on Darwin trusts KERN_PROCARGS2 argv, else says the ps split is not exact, and ps asks -ww', () => {
  const psLines = new Map<number, string>([
    [500, '1 /usr/bin/python3 python3 mcp'],
    [400, '500 /usr/bin/agy /usr/bin/agy explain -- flags --dangerously-skip-permissions'],
  ])
  const runPs = (pid: number): string => {
    const out = psLines.get(pid)
    if (out === undefined) throw new Error(`ps: ${pid} not found`)
    return `${out}\n`
  }
  const exact = ['/usr/bin/agy', 'explain -- flags', '--dangerously-skip-permissions']

  const seen: number[] = []
  const got = findHostAgy(400, undefined, runPs, (pid) => { seen.push(pid); return exact })
  expect(got).toEqual({ pid: 400, argv: exact, argvExact: true })
  expect(seen).toEqual([400])

  // Without exact argv the ps split is still returned for PID-only callers, marked inexact.
  const psSplit = ['/usr/bin/agy', 'explain', '--', 'flags', '--dangerously-skip-permissions']
  expect(findHostAgy(400, undefined, runPs, () => null)).toEqual({ pid: 400, argv: psSplit, argvExact: false })
  expect(findHostAgy(400, undefined, runPs, () => [])).toEqual({ pid: 400, argv: psSplit, argvExact: false })
  expect(findHostAgy(400, undefined, runPs, () => ['/usr/bin/agy', '--mode', 'auto'])).toEqual({
    pid: 400,
    argv: ['/usr/bin/agy', '--mode', 'auto'],
    argvExact: true,
  })

  // A ps line with no args at all is no host at all.
  psLines.set(401, '500 /usr/bin/agy')
  expect(findHostAgy(401, undefined, runPs, () => null)).toBeNull()

  // Without -ww, ps clips long command lines before they can be split at all.
  expect(PS_ARGS_DARWIN).toEqual(['-ww', '-o', 'ppid=,comm=,args=', '-p'])
})

test('findHostAgy on Linux keeps empty arguments in cmdline and drops only its final NUL', () => {
  const stat = (pid: number, ppid: number, comm: string): string => `${pid} (${comm}) S ${ppid} 1 1 0 -1`
  const files = new Map<string, string>([
    ['/proc/400/stat', stat(400, 500, 'agy')],
    ['/proc/400/cmdline', '/usr/bin/agy\0--mode\0\0auto\0'],
    ['/proc/500/stat', stat(500, 1, 'python3')],
  ])
  const readText = (path: string): string | undefined => files.get(path)

  expect(findHostAgy(400, readText)).toEqual({
    pid: 400,
    argv: ['/usr/bin/agy', '--mode', '', 'auto'],
    argvExact: true,
  })

  // A cmdline with no argv[0] is no host: the walk goes on to the parent.
  files.set('/proc/400/cmdline', '\0--mode\0')
  expect(findHostAgy(400, readText)).toBeNull()
})