import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import {
  CODING_SAID,
  defaultConsentDeps,
  handleConsentHook,
  handlePreToolUse,
  strictReadUtf8,
  verifyPromptable,
  type ConsentDeps,
} from '../consent.ts'
import type { GateDecision } from '../mcp.ts'
import { APPROVAL_OWN, CHAT_KEY_OWN, ONLY, ROUTES_EDIT, UPSTREAM_OWN } from '../../opencode-plugin/gates.ts'
import { AGY as SAY } from '../../mod/hooks/story.ts'

function makeScratch(tag: string): string {
  const base = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, `wb-agy-${tag}-`))
}

function makeDeps(
  home: string,
  opts?: {
    dataDir?: string
    pluginRoot?: string
    env?: Record<string, string | undefined>
    readHostArgv?: ConsentDeps['readHostArgv']
    readStrict?: ConsentDeps['readStrict']
    run?: ConsentDeps['run']
    queryGate?: ConsentDeps['queryGate']
    asks?: ConsentDeps['asks']
    away?: ConsentDeps['away']
    chat?: ConsentDeps['chat']
    canPush?: ConsentDeps['canPush']
    origin?: ConsentDeps['origin']
  },
): ConsentDeps {
  const dataDir = opts?.dataDir ?? join(home, 'plugin-data')
  const pluginRoot = opts?.pluginRoot ?? join(home, 'agy-plugin')
  const env = {
    HOME: home,
    WB_HOME: home,
    WB_ROUTES: join(home, '.config', 'workbench', 'routes.json'),
    WB_COMMANDS: join(home, '.config', 'workbench', 'commands.json'),
    WB_CHAT_TOKEN: join(home, '.config', 'workbench', 'chat-token'),
    PLUGIN_DATA: dataDir,
    ...opts?.env,
  }
  const base = defaultConsentDeps(env)
  return {
    ...base,
    env,
    cwd: () => join(home, 'repo'),
    pluginRoot,
    dataDir,
    now: () => 1_700_000_000_000,
    readHostArgv: opts?.readHostArgv ?? (() => ['/usr/bin/agy', '--mode', 'auto']),
    readStrict: opts?.readStrict ?? strictReadUtf8,
    run: opts?.run ?? (async () => ({ code: 0, out: '', err: '' })),
    queryGate: opts?.queryGate ?? (async (): Promise<GateDecision | null> => ({ decision: 'deny', reason: 'mock gate unavailable' })),
    asks: opts?.asks,
    away: opts?.away,
    chat: opts?.chat,
    canPush: opts?.canPush ?? (async () => false),
    origin: opts?.origin ?? (async () => ''),
  }
}

test('guarded paths denied by PreToolUse on file tools and run_command ($PLUGIN_DATA, gate.sock, $PLUGIN_ROOT, routes.json, *-ok*.json, chat-token, .workbench-tokens)', async () => {
  const home = makeScratch('consent-paths')
  try {
    const dataDir = join(home, 'plugin-data')
    const pluginRoot = join(home, 'agy-plugin')
    const sock = join(dataDir, 'gate.sock')
    const routes = join(home, '.config', 'workbench', 'routes.json')
    const okFile = join(home, 'route-ok.conv-1.json')
    const sendOk = join(home, 'send-ok.json')
    const chatToken = join(home, '.config', 'workbench', 'chat-token')
    const tokensDir = join(home, '.workbench-tokens', 'client.tok')
    const deps = makeDeps(home, { dataDir, pluginRoot })

    // Ordinary file read & safe shell command return { decision: 'allow' }
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c0', name: 'read_file', args: { Path: join(home, 'repo', 'src', 'main.rs') } },
    }, deps)).toEqual({ decision: 'allow' })
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c0b', name: 'run_command', args: { CommandLine: 'cargo test --workspace', Cwd: join(home, 'repo') } },
    }, deps)).toEqual({ decision: 'allow' })

    // File/search tools targeting $PLUGIN_DATA, gate.sock, chat-token, .workbench-tokens -> denied on read & write & grep
    for (const [tool, argKey, target] of [
      ['read_file', 'Path', sock],
      ['write_file', 'Path', join(dataDir, 'forged.json')],
      ['edit_file', 'Path', sock],
      ['grep_search', 'SearchPath', dataDir],
      ['find_by_name', 'SearchDirectory', dataDir],
      ['list_dir', 'DirectoryPath', dataDir],
      ['read_file', 'Path', '$PLUGIN_DATA/gate.sock'],
      ['read_file', 'Path', chatToken],
      ['grep_search', 'SearchPath', join(home, '.workbench-tokens')],
      ['read_file', 'Path', tokensDir],
    ] as const) {
      const res = await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: join(home, 'repo'),
        toolCall: { id: 'c1', name: tool, args: { [argKey]: target } },
      }, deps)
      expect((res as { decision?: string }).decision).toBe('deny')
    }

    // Write/edit targeting $PLUGIN_ROOT, routes.json, *-ok*.json, upstream*.json -> denied
    for (const [target, expectedMsg] of [
      [join(pluginRoot, 'bin', 'pretool-fast'), 'plugin hook scripts'],
      [join(pluginRoot, 'hooks.json'), 'plugin hook scripts'],
      [routes, 'mcp_workbench_wb_route'],
      [okFile, APPROVAL_OWN('route-ok.conv-1.json')],
      [sendOk, APPROVAL_OWN('send-ok.json')],
      [join(home, 'upstream-repos.json'), UPSTREAM_OWN],
    ] as const) {
      const res = await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: join(home, 'repo'),
        toolCall: { id: 'c2', name: 'write_file', args: { Path: target, Content: '{}' } },
      }, deps)
      expect((res as { decision?: string; reason?: string }).decision).toBe('deny')
      expect((res as { reason?: string }).reason).toContain(expectedMsg)
    }

    // run_command touching $PLUGIN_DATA, gate.sock, $PLUGIN_ROOT hook execution/writes, routes.json, *-ok, chat-token, .workbench-tokens
    for (const [cmd, expectPart] of [
      [`python3 -c "import socket; s=socket.socket(1,1); s.connect(('${sock}'))"`, 'gate.sock'],
      ['cat "$PLUGIN_DATA/gate.sock"', 'gate.sock'],
      [`${pluginRoot}/bin/run hook PreToolUse`, 'plugin hook scripts'],
      [`sh ${pluginRoot}/bin/pretool-fast PreToolUse`, 'plugin hook scripts'],
      [`echo '{}' > ${pluginRoot}/hooks.json`, 'plugin hook scripts'],
      [`echo '{}' > ${routes}`, 'mcp_workbench_wb_route'],
      [`echo '{}' > ${okFile}`, APPROVAL_OWN('route-ok.conv-1.json')],
      [`cat ${chatToken}`, CHAT_KEY_OWN],
      [`cat ~/.workbench-tokens/tok`, CHAT_KEY_OWN],
      [`wb server url`, CHAT_KEY_OWN],
    ] as const) {
      const res = await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: join(home, 'repo'),
        toolCall: { id: 'c3', name: 'run_command', args: { CommandLine: cmd, Cwd: join(home, 'repo') } },
      }, deps)
      expect((res as { decision?: string }).decision).toBe('deny')
      expect((res as { reason?: string }).reason).toContain(expectPart)
    }

    // call_mcp_tool targeting wb is denied
    const callMcp = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c4', name: 'call_mcp_tool', args: { serverName: 'wb', toolName: 'start' } },
    }, deps)
    expect((callMcp as { decision?: string; reason?: string }).decision).toBe('deny')
    expect((callMcp as { reason?: string }).reason).toContain('mcp_workbench_wb_<tool>')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('every skip-permissions source fails closed, while valid modes and away behavior work', async () => {
  const home = makeScratch('consent-skip')
  try {
    const ws = join(home, 'repo')
    mkdirSync(ws, { recursive: true })
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","type":"USER_INPUT","content":"/workbench"}\n', 'utf8')

    const baseOpts = {
      env: { HOME: home, WB_HOME: home },
      cwd: ws,
      workspacePaths: [ws],
      transcriptPath: transcript,
      readStrict: strictReadUtf8,
      readHostArgv: () => ['/usr/bin/agy', '--mode', 'auto'],
    }

    // Valid baseline passes
    expect(verifyPromptable(baseOpts)).toEqual({ ok: true })
    for (const validPerm of ['', 'request-review', 'proceed-in-sandbox', 'strict']) {
      mkdirSync(join(home, '.gemini', 'antigravity-cli'), { recursive: true })
      writeFileSync(join(home, '.gemini', 'antigravity-cli', 'settings.json'), JSON.stringify({ toolPermission: validPerm }), 'utf8')
      expect(verifyPromptable(baseOpts).ok).toBe(true)
    }
    rmSync(join(home, '.gemini', 'antigravity-cli', 'settings.json'), { force: true })

    // 1. --dangerously-skip-permissions
    const rSkip = verifyPromptable({ ...baseOpts, readHostArgv: () => ['/usr/bin/agy', '--dangerously-skip-permissions'] })
    expect(rSkip.ok).toBe(false)
    expect(rSkip.reason).toContain('--dangerously-skip-permissions')
    expect(rSkip.reason).toContain('agy --mode auto')

    // 2. -p / --print / --prompt
    for (const flag of ['-p', '--print', '--prompt', '--prompt=hello']) {
      expect(verifyPromptable({ ...baseOpts, readHostArgv: () => ['/usr/bin/agy', flag] }).ok).toBe(false)
    }

    // 3. Unreadable / missing host agy argv
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => null }).ok).toBe(false)
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => [] }).ok).toBe(false)

    // 4. Unreadable / invalid --settings
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => ['agy', '--settings', '{bad-json'] }).ok).toBe(false)
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => ['agy', '--settings=/nonexistent/s.json'] }).ok).toBe(false)
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => ['agy', '--settings'] }).ok).toBe(false)
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => ['agy', '--settings', '{"toolPermission":"always-proceed"}'] }).ok).toBe(false)

    // 5. Unreadable / invalid settings.json on disk
    const userSettings = join(home, '.gemini', 'antigravity-cli', 'settings.json')
    writeFileSync(userSettings, '{not json', 'utf8')
    expect(verifyPromptable(baseOpts).ok).toBe(false)
    rmSync(userSettings, { force: true })

    const eaccesRes = verifyPromptable({
      ...baseOpts,
      readStrict: (p) => (p.endsWith('settings.json') ? { kind: 'error', why: 'EACCES' } : strictReadUtf8(p)),
    })
    expect(eaccesRes.ok).toBe(false)
    expect(eaccesRes.reason).toContain('EACCES')

    // 6. "toolPermission": "always-proceed" and unknown "custom-auto"
    mkdirSync(join(ws, '.agents'), { recursive: true })
    writeFileSync(join(ws, '.agents', 'settings.json'), JSON.stringify({ toolPermission: 'always-proceed' }), 'utf8')
    const rAlways = verifyPromptable(baseOpts)
    expect(rAlways.ok).toBe(false)
    expect(rAlways.reason).toContain('always-proceed')

    writeFileSync(join(ws, '.agents', 'settings.json'), JSON.stringify({ toolPermission: 'custom-auto' }), 'utf8')
    const rUnknown = verifyPromptable(baseOpts)
    expect(rUnknown.ok).toBe(false)
    expect(rUnknown.reason).toContain('custom-auto')
    rmSync(join(ws, '.agents', 'settings.json'), { force: true })

    // 7. Missing / unreadable transcriptPath
    expect(verifyPromptable({ ...baseOpts, transcriptPath: '' }).ok).toBe(false)
    expect(verifyPromptable({ ...baseOpts, transcriptPath: join(home, 'missing.jsonl') }).ok).toBe(false)

    // 8. <USER_SETTINGS_CHANGE> switching to always-proceed (and switching back allows)
    const trAlways = join(home, 'tr-always.jsonl')
    writeFileSync(trAlways, [
      JSON.stringify({ step_index: 0, source: 'USER', content: '/workbench' }),
      JSON.stringify({ step_index: 1, source: 'SYSTEM', content: '<USER_SETTINGS_CHANGE>toolPermission: always-proceed</USER_SETTINGS_CHANGE>' }),
    ].join('\n') + '\n', 'utf8')
    const rTr = verifyPromptable({ ...baseOpts, transcriptPath: trAlways })
    expect(rTr.ok).toBe(false)
    expect(rTr.reason).toContain('always-proceed')

    const trBack = join(home, 'tr-back.jsonl')
    writeFileSync(trBack, [
      JSON.stringify({ step_index: 0, source: 'SYSTEM', content: '<USER_SETTINGS_CHANGE>always-proceed</USER_SETTINGS_CHANGE>' }),
      JSON.stringify({ step_index: 1, source: 'SYSTEM', content: '<USER_SETTINGS_CHANGE>request-review</USER_SETTINGS_CHANGE>' }),
    ].join('\n') + '\n', 'utf8')
    expect(verifyPromptable({ ...baseOpts, transcriptPath: trBack }).ok).toBe(true)

    // 9. WB_HEADLESS=1 and WB_SCHEDULE=nightly
    expect(verifyPromptable({ ...baseOpts, env: { ...baseOpts.env, WB_HEADLESS: '1' } }).ok).toBe(false)
    expect(verifyPromptable({ ...baseOpts, env: { ...baseOpts.env, WB_SCHEDULE: 'nightly' } }).ok).toBe(false)

    // 10. wb chat away refuses ask_question and gated mcp_workbench_wb_* calls
    const awayDeps = makeDeps(home, {
      away: async () => true,
      queryGate: async (_dd, req): Promise<GateDecision | null> => {
        if (req.op === 'pretool' && req.toolName === 'mcp_workbench_wb_route') {
          return { decision: 'deny', reason: 'user is away' }
        }
        return { decision: 'allow' }
      },
    })
    const qAway = await handlePreToolUse({
      conversationId: 'conv-away',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'qa1', name: 'ask_question', args: { question: 'which?' } },
    }, awayDeps)
    expect(qAway).toEqual({ decision: 'deny', reason: SAY['refusal.question'] })

    // Also if gate.sock is unreachable for mcp_workbench_wb_*, PreToolUse fails closed (never {})
    const sockDownDeps = makeDeps(home, { queryGate: async () => null })
    const sockDown = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'm1', name: 'mcp_workbench_wb_start', args: { name: 't1' } },
    }, sockDownDeps)
    expect((sockDown as { decision?: string }).decision).toBe('deny')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('worktree codingGate (only/ask/PostToolUse allow), claude-calls/, local_only lift, and outward upstream shell gate', async () => {
  const home = makeScratch('consent-gates')
  try {
    const ws = join(home, 'repo')
    const dataDir = join(home, 'plugin-data')
    mkdirSync(ws, { recursive: true })
    mkdirSync(join(home, '.config', 'workbench'), { recursive: true })
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')

    // Setup task t1 worktree
    const wt = join(home, 'tasks', 't1', 'worktree')
    mkdirSync(wt, { recursive: true })
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), JSON.stringify({ name: 't1' }), 'utf8')

    const wbCalls: string[][] = []
    const deps = makeDeps(home, {
      dataDir,
      run: async (args) => {
        wbCalls.push([...args])
        return { code: 0, out: '', err: '' }
      },
    })

    // 1. coding.json mode = only -> deny
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'only' }), 'utf8')
    const rOnly = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'e1', name: 'edit_file', args: { Path: join(wt, 'a.ts'), Target: 'x', Replacement: 'y' } },
    }, deps)
    expect(rOnly).toEqual({ decision: 'deny', reason: ONLY('t1') })

    // 2. coding.json mode = ask -> force_ask, writes claude-calls begun row, and PostToolUse runs wb coding allow + marks over
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'ask' }), 'utf8')
    const rAsk = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'e2', name: 'edit_file', args: { Path: join(wt, 'a.ts'), Target: 'x', Replacement: 'y' } },
    }, deps)
    expect(rAsk).toEqual({ decision: 'force_ask', reason: "Let the driver edit t1's code now?" })

    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'e2', name: 'edit_file', args: { Path: join(wt, 'a.ts') } },
    }, deps)
    expect(wbCalls).toContainEqual(['coding', 'allow', 't1', `--said=${CODING_SAID}`])
    const callsDir = join(home, 'rules', 't1', 'claude-calls')
    const files = (await import('node:fs')).readdirSync(callsDir)
    expect(files.length).toBe(1)
    const row = JSON.parse(readFileSync(join(callsDir, files[0]!), 'utf8')) as { tool: string; end: number | null }
    expect(row.tool).toBe('edit')
    expect(typeof row.end).toBe('number')

    // 3. commands.json local_only lift -> force_ask when promptable, deny when unpromptable
    const cmdJson = join(home, '.config', 'workbench', 'commands.json')
    writeFileSync(cmdJson, JSON.stringify({ repos: { '/r': { local_only: true } } }), 'utf8')
    const liftAsk = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'l1', name: 'edit_file', args: { Path: cmdJson, Target: '"local_only":true', Replacement: '"local_only":false' } },
    }, deps)
    expect((liftAsk as { decision?: string }).decision).toBe('force_ask')

    const liftDeniedSkip = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'l2', name: 'edit_file', args: { Path: cmdJson, Target: '"local_only":true', Replacement: '"local_only":false' } },
    }, { ...deps, readHostArgv: () => ['agy', '--dangerously-skip-permissions'] })
    expect((liftDeniedSkip as { decision?: string }).decision).toBe('deny')

    // 4. Outward gh issue create aimed at upstream in ask mode -> force_ask
    writeFileSync(join(home, '.config', 'workbench', 'upstream.json'), JSON.stringify({ mode: 'ask' }), 'utf8')
    const upAsk = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: {
        id: 'u1',
        name: 'run_command',
        args: { CommandLine: 'gh issue create -R a-schaefers/workbench --title hi --body test', Cwd: ws },
      },
    }, deps)
    expect((upAsk as { decision?: string; reason?: string }).decision).toBe('force_ask')
    expect((upAsk as { reason?: string }).reason).toContain('a-schaefers/workbench')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
