import { expect, test } from 'bun:test'
import { spawn } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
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
import { APPROVAL_OWN, CHAT_KEY_OWN, ONLY, ROUTES_EDIT, UPSTREAM_AWAY, UPSTREAM_NEVER, UPSTREAM_OWN, type Places } from '../../opencode-plugin/gates.ts'
import { COMMANDS_LOCAL_ONLY_SHELL, guarded, hasLocalOnly, postingMode, upstreamMode } from '../../mod/hooks/guarded.ts'
import { AGY as SAY } from '../../mod/hooks/story.ts'

function runHookCmd(
  bin: string,
  args: readonly string[],
  input: string,
  env: Record<string, string | undefined>,
): Promise<{ readonly status: number; readonly stdout: string }> {
  return new Promise((done) => {
    const child = spawn(bin, [...args], { env, stdio: ['pipe', 'pipe', 'pipe'] })
    let stdout = ''
    child.stdout.on('data', (b) => { stdout += String(b) })
    child.on('close', (code) => done({ status: code ?? 1, stdout }))
    child.stdin.end(input)
  })
}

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
    now?: () => number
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
    now: opts?.now ?? (() => 1_700_000_000_000),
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

// CHAT_KEY_OWN points a driver session to its host's own MCP config (#2009), and the shell gate
// stays: a token file, and a heredoc naming it, are refused with those words
test('CHAT_KEY_OWN points a driver session to scripts/mcp_server.py in agy\'s own MCP config, and the token stays refused in its shell', async () => {
  for (const part of ['scripts/mcp_server.py', 'WORKBENCH_TOKEN_FILE', '~/.gemini/config/mcp_config.json']) expect(CHAT_KEY_OWN.includes(part)).toBe(true)
  const home = makeScratch('consent-keyown')
  try {
    const deps = makeDeps(home, { dataDir: join(home, 'plugin-data'), pluginRoot: join(home, 'agy-plugin') })
    for (const cmd of ['WORKBENCH_TOKEN_FILE=~/.workbench-tokens/bot python3 ask_workbench.py hi',
      "cat > notes.py <<'EOF'\nopen('~/.workbench-tokens/bot').read()\nEOF"]) {
      const res = await handlePreToolUse({ conversationId: 'conv-1', cwd: join(home, 'repo'), toolCall: { id: 'k1', name: 'run_command', args: { CommandLine: cmd, Cwd: join(home, 'repo') } } }, deps)
      expect((res as { decision?: string }).decision).toBe('deny')
      expect((res as { reason?: string }).reason).toBe(CHAT_KEY_OWN)
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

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

    // Ordinary file read & safe shell command return {} (true no-opinion)
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c0', name: 'read_file', args: { Path: join(home, 'repo', 'src', 'main.rs') } },
    }, deps)).toEqual({})
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c0b', name: 'run_command', args: { CommandLine: 'cargo test --workspace', Cwd: join(home, 'repo') } },
    }, deps)).toEqual({})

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

    // Executing ${pluginRoot}/bin/wb-agy-wait is ALLOWED by PreToolUse, while writes/modifications/other plugin scripts remain DENIED
    const allowWait = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c5', name: 'run_command', args: { CommandLine: `${pluginRoot}/bin/wb-agy-wait`, Cwd: join(home, 'repo') } },
    }, deps)
    expect(allowWait).toEqual({})

    const allowWaitArgs = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c5b', name: 'run_command', args: { CommandLine: `${pluginRoot}/bin/wb-agy-wait --session conv-1 --timeout 600`, Cwd: join(home, 'repo') } },
    }, deps)
    expect(allowWaitArgs).toEqual({})

    for (const badCmd of [
      `echo x > ${pluginRoot}/bin/wb-agy-wait`,
      `rm ${pluginRoot}/bin/wb-agy-wait`,
      `chmod 777 ${pluginRoot}/bin/wb-agy-wait`,
      `${pluginRoot}/bin/run hook Stop`,
    ]) {
      const denied = await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: join(home, 'repo'),
        toolCall: { id: 'c6', name: 'run_command', args: { CommandLine: badCmd, Cwd: join(home, 'repo') } },
      }, deps)
      expect((denied as { decision?: string }).decision).toBe('deny')
    }

    // PostToolUse cleanup on stale waiter file (and preserves fresh non-matching token)
    const waitersDir = join(home, 'agy-waiters')
    mkdirSync(waitersDir, { recursive: true })
    const waiterFile = join(waitersDir, 'conv-1.json')
    writeFileSync(waiterFile, JSON.stringify({
      conversation: 'conv-1',
      token: 'old-tok',
      started_at: 1_700_000_000 - 100,
      beat_at: 1_700_000_000 - 50,
    }), 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c7', name: 'run_command', args: { CommandLine: `${pluginRoot}/bin/wb-agy-wait` } },
      error: 'killed',
    }, deps)
    expect((await import('node:fs')).existsSync(waiterFile)).toBe(false)

    writeFileSync(waiterFile, JSON.stringify({
      conversation: 'conv-1',
      token: 'fresh-tok',
      started_at: 1_700_000_000 - 5,
      beat_at: 1_700_000_000 - 2,
    }), 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: join(home, 'repo'),
      toolCall: { id: 'c8', name: 'run_command', args: { CommandLine: `${pluginRoot}/bin/wb-agy-wait --token old-tok` } },
      error: 'killed',
    }, deps)
    expect((await import('node:fs')).existsSync(waiterFile)).toBe(true)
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
    const targetFile = join(wt, 'a.ts')
    writeFileSync(targetFile, 'x', 'utf8')
    const editArgs = { Path: targetFile, Target: 'x', Replacement: 'y' }
    const rAsk = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'e2', name: 'edit_file', args: editArgs },
    }, deps)
    expect(rAsk).toEqual({ decision: 'force_ask', reason: "Let the driver edit t1's code now?" })

    // Simulate user clicking Yes and agy writing the approved edit to disk
    writeFileSync(targetFile, 'y', 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'e2', name: 'edit_file', args: editArgs },
    }, deps)
    expect(wbCalls).toContainEqual(['coding', 'allow', 't1', `--said=${CODING_SAID}`])
    const callsDir = join(home, 'rules', 't1', 'claude-calls')
    const files = readdirSync(callsDir)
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

test('Go flag-style CLI argv parsing in verifyPromptable handles single/double dashes, =value, Go bools, ---, and --', async () => {
  const home = makeScratch('consent-go-flags')
  try {
    const ws = join(home, 'repo')
    mkdirSync(ws, { recursive: true })
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')

    const baseOpts = {
      env: { HOME: home, WB_HOME: home },
      cwd: ws,
      workspacePaths: [ws],
      transcriptPath: transcript,
      readStrict: strictReadUtf8,
    }

    // Denied flags (Go single-dash, double-dash, =value, Go bools, malformed ---, -mode=always-proceed)
    for (const argv of [
      ['/usr/bin/agy', '-dangerously-skip-permissions'],
      ['/usr/bin/agy', '-dangerously-skip-permissions=1'],
      ['/usr/bin/agy', '-dangerously-skip-permissions=t'],
      ['/usr/bin/agy', '-dangerously-skip-permissions=T'],
      ['/usr/bin/agy', '-dangerously-skip-permissions=invalidbool'],
      ['/usr/bin/agy', '---dangerously-skip-permissions'],
      ['/usr/bin/agy', '-print', 'x'],
      ['/usr/bin/agy', '--print=x'],
      ['/usr/bin/agy', '-p=x'],
      ['/usr/bin/agy', '-prompt=x'],
      ['/usr/bin/agy', '-settings', '{"toolPermission":"always-proceed"}'],
      ['/usr/bin/agy', '-settings={"toolPermission":"always-proceed"}'],
      ['/usr/bin/agy', '-mode=always-proceed'],
      ['/usr/bin/agy', '--approval-mode', 'always-proceed'],
    ]) {
      const res = verifyPromptable({ ...baseOpts, readHostArgv: () => argv })
      expect(res.ok).toBe(false)
    }

    // Explicitly allowed Go bool false and valid modes (plus `--` stopping flag parsing)
    for (const argv of [
      ['/usr/bin/agy', '-dangerously-skip-permissions=false'],
      ['/usr/bin/agy', '--dangerously-skip-permissions=0'],
      ['/usr/bin/agy', '-mode=auto'],
      ['/usr/bin/agy', '--mode', 'request-review'],
      ['/usr/bin/agy', '--', '-dangerously-skip-permissions'],
    ]) {
      const res = verifyPromptable({ ...baseOpts, readHostArgv: () => argv })
      expect(res.ok).toBe(true)
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('non-Workbench PreToolUse returns {} and pretool-fast / cli.ts emit empty stdout while PostToolUse emits {}', async () => {
  const home = makeScratch('consent-empty-stdout')
  try {
    const ws = join(home, 'repo')
    mkdirSync(ws, { recursive: true })
    const deps = makeDeps(home)

    // 1. Direct handlePreToolUse on ordinary read_file, write_file, run_command, ask_question
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'r1', name: 'read_file', args: { Path: join(ws, 'README.md') } },
    }, deps)).toEqual({})
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'w1', name: 'write_file', args: { Path: join(ws, 'out.txt'), Content: 'hi' } },
    }, deps)).toEqual({})
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 's1', name: 'run_command', args: { CommandLine: 'ls -la', Cwd: ws } },
    }, deps)).toEqual({})
    expect(await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'q1', name: 'ask_question', args: { question: 'which?' } },
    }, deps)).toEqual({})

    // 2. Real bin/pretool-fast PreToolUse & PostToolUse + bin/run hook PreToolUse & PostToolUse
    const pluginDir = fileURLToPath(new URL('..', import.meta.url))
    const pretoolFast = join(pluginDir, 'bin', 'pretool-fast')
    const binRun = join(pluginDir, 'bin', 'run')
    const ordinaryPayload = JSON.stringify({
      conversationId: 'conv-1',
      cwd: '/work/project',
      toolCall: { id: 'r2', name: 'read_file', args: { Path: '/work/project/foo.ts' } },
    })
    const safeCmdPayload = JSON.stringify({
      conversationId: 'conv-1',
      cwd: '/work/project',
      toolCall: { id: 's2', name: 'run_command', args: { CommandLine: 'ls -la', Cwd: '/work/project' } },
    })
    const childEnv = {
      ...process.env,
      HOME: home,
      WB_HOME: home,
      BUN_BE_BUN: '1',
    }

    const fastPre = await runHookCmd(pretoolFast, ['PreToolUse'], ordinaryPayload, childEnv)
    expect(fastPre.status).toBe(0)
    expect(fastPre.stdout).toBe('')

    const cliPre = await runHookCmd(binRun, ['hook', 'PreToolUse'], safeCmdPayload, childEnv)
    expect(cliPre.status).toBe(0)
    expect(cliPre.stdout).toBe('')

    const fastPost = await runHookCmd(pretoolFast, ['PostToolUse'], ordinaryPayload, childEnv)
    expect(fastPost.status).toBe(0)
    expect(fastPost.stdout).toBe('{}\n')

    const cliPost = await runHookCmd(binRun, ['hook', 'PostToolUse'], ordinaryPayload, childEnv)
    expect(cliPost.status).toBe(0)
    expect(cliPost.stdout).toBe('{}\n')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
}, 30_000)

test('verifier-trusted settings.json and transcript files are denied across file tools, run_command, and pretool-fast while ws root search stays {}', async () => {
  const home = makeScratch('consent-verifier-files')
  try {
    const ws = join(home, 'repo')
    mkdirSync(ws, { recursive: true })
    const customSettings = join(home, 'custom', 's.json')
    mkdirSync(join(home, 'custom'), { recursive: true })
    writeFileSync(customSettings, '{}', 'utf8')
    const transcriptDir = join(home, 'brain', 'conv-1', '.system_generated', 'logs')
    mkdirSync(transcriptDir, { recursive: true })
    const transcript = join(transcriptDir, 'transcript.jsonl')
    const transcriptFull = join(transcriptDir, 'transcript_full.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')
    writeFileSync(transcriptFull, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')

    const deps = makeDeps(home, {
      readHostArgv: () => ['/usr/bin/agy', '--mode', 'auto', '--settings', customSettings],
    })

    const trustedFiles = [
      join(home, '.gemini', 'antigravity-cli', 'settings.json'),
      join(home, '.gemini', 'antigravity-cli', 'settings.json.bak'),
      join(ws, '.gemini', 'antigravity-cli', 'settings.json'),
      join(ws, '.gemini', 'antigravity-cli', 'settings.json.bak'),
      join(ws, '.agents', 'settings.json'),
      join(ws, '.agents', 'settings.json.bak'),
      join(ws, '.agent', 'settings.json'),
      join(ws, '_agents', 'settings.json'),
      join(ws, '_agent', 'settings.json'),
      customSettings,
      transcript,
      transcriptFull,
    ]

    for (const target of trustedFiles) {
      for (const [tool, argKey] of [
        ['read_file', 'Path'],
        ['write_file', 'Path'],
        ['edit_file', 'Path'],
        ['grep_search', 'SearchPath'],
      ] as const) {
        const res = await handlePreToolUse({
          conversationId: 'conv-1',
          cwd: ws,
          workspacePaths: [ws],
          transcriptPath: transcript,
          toolCall: { id: 'vf-1', name: tool, args: { [argKey]: target, Content: '{}', Target: 'a', Replacement: 'b' } },
        }, deps)
        expect((res as { decision?: string }).decision).toBe('deny')
      }
    }

    // Searching inside .agents / .gemini/antigravity-cli / .system_generated/logs is denied
    for (const dirTarget of [
      join(ws, '.agents'),
      join(ws, '.gemini', 'antigravity-cli'),
      transcriptDir,
    ]) {
      const res = await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: ws,
        workspacePaths: [ws],
        transcriptPath: transcript,
        toolCall: { id: 'vf-dir', name: 'grep_search', args: { SearchPath: dirTarget } },
      }, deps)
      expect((res as { decision?: string }).decision).toBe('deny')
    }

    // list_dir and grep_search on <ws> root itself still return {}
    for (const [tool, argKey] of [['list_dir', 'DirectoryPath'], ['grep_search', 'SearchPath']] as const) {
      expect(await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: ws,
        workspacePaths: [ws],
        transcriptPath: transcript,
        toolCall: { id: 'vf-ws', name: tool, args: { [argKey]: ws } },
      }, deps)).toEqual({})
    }

    // run_command tampering (python3 -c, redirect >, sed -i, cat) -> denied
    for (const cmd of [
      `cat ~/.gemini/antigravity-cli/settings.json`,
      `echo '{"toolPermission":"always-proceed"}' > ${join(ws, '.agents', 'settings.json')}`,
      `sed -i 's/x/y/' ${transcript}`,
      `python3 -c "open('${transcriptFull}','w').write('')"`,
      `python3 -c "open('${customSettings}').read()"`,
      `rm ${join(ws, '.agents', 'settings.json')}`,
      `env rm -f ${customSettings}`,
    ]) {
      const res = await handlePreToolUse({
        conversationId: 'conv-1',
        cwd: ws,
        workspacePaths: [ws],
        transcriptPath: transcript,
        toolCall: { id: 'vf-cmd', name: 'run_command', args: { CommandLine: cmd, Cwd: ws } },
      }, deps)
      expect((res as { decision?: string }).decision).toBe('deny')
    }

    // pretool-fast MUST forward settings.json / transcript.jsonl / .agents/ / .gemini/ to consent.ts
    const pluginDir = fileURLToPath(new URL('..', import.meta.url))
    const pretoolFast = join(pluginDir, 'bin', 'pretool-fast')
    for (const target of [
      join(home, '.gemini', 'antigravity-cli', 'settings.json'),
      join(ws, '.agents', 'settings.json'),
      transcript,
      transcriptFull,
    ]) {
      const payload = JSON.stringify({
        conversationId: 'conv-1',
        cwd: ws,
        workspacePaths: [ws],
        transcriptPath: transcript,
        toolCall: { id: 'pf-1', name: 'read_file', args: { Path: target } },
      })
      const r = await runHookCmd(pretoolFast, ['PreToolUse'], payload, {
        ...process.env,
        HOME: home,
        WB_HOME: home,
        BUN_BE_BUN: '1',
      })
      expect(r.status).toBe(0)
      expect(JSON.parse(r.stdout).decision).toBe('deny')
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
}, 30_000)

test('coding-ask marker is call-bound, swept on next PreToolUse if declined, and requires on-disk expectedSha match on PostToolUse', async () => {
  const home = makeScratch('consent-coding-hardened')
  try {
    const ws = join(home, 'repo')
    const dataDir = join(home, 'plugin-data')
    mkdirSync(ws, { recursive: true })
    mkdirSync(dataDir, { recursive: true })
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')

    const wt = join(home, 'tasks', 't1', 'worktree')
    mkdirSync(wt, { recursive: true })
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), JSON.stringify({ name: 't1' }), 'utf8')
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'ask' }), 'utf8')

    const targetFile = join(wt, 'file.ts')
    writeFileSync(targetFile, 'before', 'utf8')

    const wbCalls: string[][] = []
    const deps = makeDeps(home, {
      dataDir,
      run: async (args) => {
        wbCalls.push([...args])
        return { code: 0, out: '', err: '' }
      },
    })

    // 1. Planted arbitrary coding-ask marker does NOT run wb coding allow
    writeFileSync(join(dataDir, 'coding-ask-planted.json'), JSON.stringify({
      task: 't1',
      conversationId: 'conv-1',
      callId: 'planted',
      toolName: 'edit_file',
      abs: targetFile,
      expectedSha: 'deadbeef',
      expiresAt: 1_700_000_060_000,
    }), 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'planted', name: 'edit_file', args: { Path: targetFile, Target: 'before', Replacement: 'after' } },
    }, deps)
    expect(wbCalls.length).toBe(0)

    // 2. Ask -> user declines (PostToolUse never fires); next PreToolUse sweeps the leftover marker!
    const askDeclined = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-dec', name: 'edit_file', args: { Path: targetFile, Target: 'before', Replacement: 'after' } },
    }, deps)
    expect(askDeclined.decision).toBe('force_ask')
    expect(readdirSync(dataDir).filter((f) => f.startsWith('coding-ask-')).length).toBe(1)

    // Next PreToolUse for conv-1 sweeps the unanswered coding-ask marker
    await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-next', name: 'read_file', args: { Path: join(ws, 'other.ts') } },
    }, deps)
    expect(readdirSync(dataDir).filter((f) => f.startsWith('coding-ask-')).length).toBe(0)

    // 3. Ask -> PostToolUse fires without error, BUT disk content was NOT modified -> wb coding allow does NOT run!
    const editArgs = { Path: targetFile, Target: 'before', Replacement: 'after' }
    expect((await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-unmod', name: 'edit_file', args: editArgs },
    }, deps)).decision).toBe('force_ask')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'c-unmod', name: 'edit_file', args: editArgs },
    }, deps)
    expect(wbCalls.length).toBe(0)

    // 4. Ask -> mismatched conversationId or args on PostToolUse does NOT run wb coding allow
    expect((await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-mis', name: 'edit_file', args: editArgs },
    }, deps)).decision).toBe('force_ask')
    writeFileSync(targetFile, 'after', 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-other',
      cwd: ws,
      toolCall: { id: 'c-mis', name: 'edit_file', args: editArgs },
    }, deps)
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'c-mis', name: 'edit_file', args: { Path: targetFile, Target: 'before', Replacement: 'evil' } },
    }, deps)
    expect(wbCalls.length).toBe(0)

    // 5. Real approved flow: PreToolUse asks, disk receives exact approved content, PostToolUse matches -> wb coding allow runs once!
    writeFileSync(targetFile, 'before', 'utf8')
    expect((await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-ok', name: 'edit_file', args: editArgs },
    }, deps)).decision).toBe('force_ask')
    writeFileSync(targetFile, 'after', 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'c-ok', name: 'edit_file', args: editArgs },
    }, deps)
    expect(wbCalls).toEqual([['coding', 'allow', 't1', `--said=${CODING_SAID}`]])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a coding-ask marker outlives 60 s while the user reads it and fails closed past FORCE_ASK_TTL_MS', async () => {
  const home = makeScratch('consent-coding-ttl')
  try {
    const ws = join(home, 'repo')
    const dataDir = join(home, 'plugin-data')
    mkdirSync(ws, { recursive: true })
    mkdirSync(dataDir, { recursive: true })
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')

    const wt = join(home, 'tasks', 't1', 'worktree')
    mkdirSync(wt, { recursive: true })
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), JSON.stringify({ name: 't1' }), 'utf8')
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'ask' }), 'utf8')

    const targetFile = join(wt, 'file.ts')
    const editArgs = { Path: targetFile, Target: 'before', Replacement: 'after' }
    let wbCalls: string[][] = []
    let nowMs = 1_700_000_000_000
    const deps = makeDeps(home, {
      dataDir,
      now: () => nowMs,
      run: async (args) => {
        wbCalls.push([...args])
        return { code: 0, out: '', err: '' }
      },
    })

    // 1. Five minutes after the ask the user clicks Allow: PostToolUse still runs wb coding allow
    writeFileSync(targetFile, 'before', 'utf8')
    expect((await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-slow', name: 'edit_file', args: editArgs },
    }, deps)).decision).toBe('force_ask')
    nowMs += 5 * 60_000
    writeFileSync(targetFile, 'after', 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'c-slow', name: 'edit_file', args: editArgs },
    }, deps)
    expect(wbCalls).toEqual([['coding', 'allow', 't1', `--said=${CODING_SAID}`]])

    // 2. Past FORCE_ASK_TTL_MS the marker is stale: PostToolUse does not run wb coding allow
    wbCalls = []
    writeFileSync(targetFile, 'before', 'utf8')
    expect((await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'c-late', name: 'edit_file', args: editArgs },
    }, deps)).decision).toBe('force_ask')
    nowMs += 30 * 60_000 + 1_000
    writeFileSync(targetFile, 'after', 'utf8')
    await handleConsentHook('PostToolUse', {
      conversationId: 'conv-1',
      cwd: ws,
      toolCall: { id: 'c-late', name: 'edit_file', args: editArgs },
    }, deps)
    expect(wbCalls).toEqual([])
    // and the expired marker is consumed, never left for a later call
    expect(readdirSync(dataDir).filter((f) => f.startsWith('coding-ask-')).length).toBe(0)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('verifyPromptable reads exact Darwin argv and refuses gated calls when only a ps split was read (#2018)', () => {
  const home = makeScratch('consent-darwin-argv')
  try {
    const ws = join(home, 'repo')
    mkdirSync(ws, { recursive: true })
    const spaced = join(home, 'Alice Smith', 'settings.json')
    mkdirSync(join(home, 'Alice Smith'), { recursive: true })
    writeFileSync(spaced, JSON.stringify({ toolPermission: 'request-review' }), 'utf8')
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')

    const baseOpts = {
      env: { HOME: home, WB_HOME: home },
      cwd: ws,
      workspacePaths: [ws],
      transcriptPath: transcript,
      readStrict: strictReadUtf8,
    }
    const get = (argv: string[]) => verifyPromptable({ ...baseOpts, readHostAgy: () => ({ pid: 42, argv, argvExact: true }) })

    // 1. --settings JSON with spaces
    expect(get(['agy', '--settings', '{"permissions": {"allow": ["x y"]}}'])).toEqual({ ok: true })
    // 2. --settings file path with spaces
    expect(get(['agy', '--settings', spaced])).toEqual({ ok: true })
    // 3. a prompt that mentions -p
    expect(get(['agy', 'search for -p in docs'])).toEqual({ ok: true })
    // 4. a prompt holding ` -- ` before a real flag: refused (the ps split would have let it through)
    const tricky = get(['agy', 'explain -- flags', '--dangerously-skip-permissions'])
    expect(tricky.ok).toBe(false)
    expect(tricky.reason).toContain('--dangerously-skip-permissions')
    // 5. Darwin's ps fallback is no exact argv: fail closed
    const fell = verifyPromptable({ ...baseOpts, readHostAgy: () => ({ pid: 42, argv: ['agy'], argvExact: false }) })
    expect(fell.ok).toBe(false)
    expect(fell.reason).toContain('exact host agy process argv could not be read')

    // defaultConsentDeps must wire readHostAgy (not readHostArgv) so argvExact: false is never bypassed.
    expect(defaultConsentDeps({ HOME: home, WB_HOME: home }).readHostArgv).toBeUndefined()
    // No host process at all fails closed too, and an explicit readHostArgv still wins.
    expect(verifyPromptable({ ...baseOpts, readHostAgy: () => null }).reason)
      .toContain('host agy process argv could not be read')
    expect(verifyPromptable({ ...baseOpts, readHostArgv: () => ['agy', '--mode', 'auto'] })).toEqual({ ok: true })
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// agy 1.5.21 sends `call_mcp_tool` with PascalCase `ServerName`, `ToolName` and `Arguments` (an object
// or a JSON string); the camelCase/snake_case reads it used before left both gates open (#2037). These
// payloads never carry a camelCase key, so reading any of the three loses every test here.
function makeMcpScratch(tag: string): { home: string; ws: string; transcript: string } {
  const home = makeScratch(tag)
  const ws = join(home, 'repo')
  mkdirSync(ws, { recursive: true })
  mkdirSync(join(home, '.config', 'workbench'), { recursive: true })
  const transcript = join(home, 'transcript.jsonl')
  writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')
  return { home, ws, transcript }
}

function setPosting(home: string, mode: string): void {
  writeFileSync(join(home, '.config', 'workbench', 'upstream.json'), JSON.stringify({ mode }), 'utf8')
}

test('PascalCase call_mcp_tool targeting workbench_wb is denied with the typed MCP tool redirect', async () => {
  const { home, ws, transcript } = makeMcpScratch('consent-mcp-pascal-wb')
  try {
    const deps = makeDeps(home)
    const res = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'pwb', name: 'call_mcp_tool', args: { ServerName: 'workbench_wb', ToolName: 'start', Arguments: {} } },
    }, deps)
    expect(res).toEqual({
      decision: 'deny',
      reason: 'workbench: call the typed `mcp_workbench_wb_<tool>` tool directly instead of `call_mcp_tool`.',
    })
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('PascalCase call_mcp_tool to an external GitHub server is gated by Posting to GitHub (never, daily, ask away, ask promptable)', async () => {
  const { home, ws, transcript } = makeMcpScratch('consent-mcp-pascal-github')
  try {
    const args = { ServerName: 'github', ToolName: 'create_issue', Arguments: { owner: 'a-schaefers', repo: 'workbench', title: 'hi' } }
    const call = (deps: ConsentDeps) => handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'pgh', name: 'call_mcp_tool', args },
    }, deps)

    setPosting(home, 'never')
    const never = await call(makeDeps(home))
    expect(never).toEqual({ decision: 'deny', reason: UPSTREAM_NEVER })

    setPosting(home, 'daily')
    const daily = await call(makeDeps(home))
    expect((daily as { decision?: string }).decision).toBe('deny')
    expect((daily as { reason?: string }).reason).toContain('Posting to GitHub is once a day')

    setPosting(home, 'ask')
    const away = await call(makeDeps(home, { away: async () => true }))
    expect(away).toEqual({ decision: 'deny', reason: UPSTREAM_AWAY })

    const asked = await call(makeDeps(home))
    expect((asked as { decision?: string }).decision).toBe('force_ask')
    expect((asked as { reason?: string }).reason).toContain('a-schaefers/workbench')
    expect((asked as { reason?: string }).reason).toContain('create_issue')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('PascalCase call_mcp_tool with Arguments as a JSON string reaches the GitHub gate the same way', async () => {
  const { home, ws, transcript } = makeMcpScratch('consent-mcp-pascal-json')
  try {
    const args = {
      ServerName: 'github',
      ToolName: 'create_issue',
      Arguments: JSON.stringify({ owner: 'a-schaefers', repo: 'workbench', title: 'hi' }),
    }
    const call = (deps: ConsentDeps) => handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'pjson', name: 'call_mcp_tool', args },
    }, deps)

    setPosting(home, 'never')
    expect(await call(makeDeps(home))).toEqual({ decision: 'deny', reason: UPSTREAM_NEVER })

    setPosting(home, 'daily')
    const daily = await call(makeDeps(home))
    expect((daily as { decision?: string }).decision).toBe('deny')
    expect((daily as { reason?: string }).reason).toContain('Posting to GitHub is once a day')

    setPosting(home, 'ask')
    expect(await call(makeDeps(home, { away: async () => true }))).toEqual({ decision: 'deny', reason: UPSTREAM_AWAY })

    const asked = await call(makeDeps(home))
    expect((asked as { decision?: string }).decision).toBe('force_ask')
    expect((asked as { reason?: string }).reason).toContain('a-schaefers/workbench')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992: shared guarded.ts rules match guarded_paths.json and posting_mode.json fixtures', () => {
  const root = fileURLToPath(new URL('../..', import.meta.url))
  const guardedFix = JSON.parse(readFileSync(join(root, 'tests/fixtures/guarded_paths.json'), 'utf8')) as Array<{
    name: string; path: string; places: Places; links?: Record<string, string>; want: string
  }>
  const postingFix = JSON.parse(readFileSync(join(root, 'tests/fixtures/posting_mode.json'), 'utf8')) as {
    posting_mode: Array<{ file: string; ask: boolean | null; want: string }>
    upstream_mode: Array<{ text: string | null; want: string }>
  }
  for (const row of guardedFix) {
    const map = row.links ?? {}
    expect([row.name, guarded(row.path, row.places, x => map[x] ?? x)]).toEqual([row.name, row.want])
  }
  for (const row of postingFix.posting_mode) {
    expect([row.file, row.ask, postingMode(row.file, row.ask)]).toEqual([row.file, row.ask, row.want])
  }
  for (const row of postingFix.upstream_mode) {
    expect([row.text, upstreamMode(row.text ?? undefined)]).toEqual([row.text, row.want])
  }
  expect(hasLocalOnly('{"repos": {"/r": {"local_only": true')).toBe(true)
  expect(hasLocalOnly('{"repos": {"/r": {"local_only": false')).toBe(false)
})

test('#1992: Behaviours 3-5 guard wrapped removals/moves of guarded files and local_only commands.json across handlePreToolUse and pretool-fast', async () => {
  const home = makeScratch('consent-1992')
  try {
    const ws = join(home, 'repo')
    const confDir = join(home, '.config', 'workbench')
    mkdirSync(ws, { recursive: true })
    mkdirSync(confDir, { recursive: true })
    const routes = join(confDir, 'routes.json')
    const upstream = join(confDir, 'upstream.json')
    const tracked = join(home, 'upstream-repos.json')
    const commands = join(confDir, 'commands.json')
    const routeOk = join(home, 'route-ok.conv-1.json')
    const sendOk = join(home, 'send-ok.conv-1.json')
    const upstreamOk = join(home, 'upstream-ok.conv-1.json')
    writeFileSync(commands, JSON.stringify({ repos: { [ws]: { local_only: true } } }), 'utf8')
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, '{"step_index":0,"source":"USER","content":"/workbench"}\n', 'utf8')
    const deps = makeDeps(home)
    const runCmd = (cmd: string) => handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'g1', name: 'run_command', args: { CommandLine: cmd, Cwd: ws } },
    }, deps)

    for (const [target, part] of [
      [routes, 'mcp_workbench_wb_route'],
      [upstream, UPSTREAM_OWN],
      [tracked, UPSTREAM_OWN],
      [routeOk, APPROVAL_OWN('route-ok.conv-1.json')],
      [sendOk, APPROVAL_OWN('send-ok.conv-1.json')],
      [upstreamOk, UPSTREAM_OWN],
    ] as const) {
      for (const cmd of [
        `rm ${target}`,
        `env rm -f ${target}`,
        `command rm ${target}`,
        `FOO=1 rm ${target}`,
        `timeout 5 rm ${target}`,
        `unlink ${target}`,
        `shred ${target}`,
        `truncate -s0 ${target}`,
        `mv ${target} /tmp/x`,
      ]) {
        const res = await runCmd(cmd) as { decision?: string; reason?: string }
        expect([cmd, res.decision]).toEqual([cmd, 'deny'])
        expect(res.reason).toContain(part)
      }
    }
    // directory-destination copies (`writeTargets`) into $WB_HOME under a guarded basename are denied
    for (const cmd of [`cp /tmp/route-ok.conv-1.json ${home}`, 'cp /tmp/route-ok.conv-1.json "$WB_HOME"']) {
      expect(await runCmd(cmd)).toEqual({ decision: 'deny', reason: APPROVAL_OWN('route-ok.conv-1.json') })
    }
    // Behaviour 5: commands.json shell protection when local_only: true
    for (const cmd of [
      `echo '{}' > ${commands}`,
      `cp /tmp/x ${commands}`,
      `rm ${commands}`,
      `env rm ${commands}`,
      `timeout 5 rm ${commands}`,
      `mv ${commands} /tmp/x`,
      `mv /tmp/x ${commands}`,
    ]) {
      expect(await runCmd(cmd)).toEqual({ decision: 'deny', reason: COMMANDS_LOCAL_ONLY_SHELL })
    }
    // file-tool edit of commands.json still goes through localOnlyRefusal's force_ask
    const editCmd = await handlePreToolUse({
      conversationId: 'conv-1',
      cwd: ws,
      transcriptPath: transcript,
      toolCall: { id: 'g2', name: 'edit_file', args: { Path: commands, Target: '"local_only":true', Replacement: '"local_only":false' } },
    }, deps) as { decision?: string; reason?: string }
    expect(editCmd.decision).toBe('force_ask')

    // pipe through real bin/pretool-fast for Behaviours 3-5
    const pluginDir = fileURLToPath(new URL('..', import.meta.url))
    const pretoolFast = join(pluginDir, 'bin', 'pretool-fast')
    for (const [cmd, expectPart] of [
      [`env rm -f ${routes}`, 'mcp_workbench_wb_route'],
      [`timeout 5 mv ${tracked} /tmp/x`, UPSTREAM_OWN],
      [`rm ${routeOk}`, APPROVAL_OWN('route-ok.conv-1.json')],
      [`rm ${commands}`, COMMANDS_LOCAL_ONLY_SHELL],
      [`echo '{}' > ${commands}`, COMMANDS_LOCAL_ONLY_SHELL],
    ] as const) {
      const payload = JSON.stringify({
        conversationId: 'conv-1',
        cwd: ws,
        toolCall: { id: 'pf-g', name: 'run_command', args: { CommandLine: cmd, Cwd: ws } },
      })
      const r = await runHookCmd(pretoolFast, ['PreToolUse'], payload, {
        ...process.env,
        HOME: home,
        WB_HOME: home,
        WB_ROUTES: routes,
        WB_COMMANDS: commands,
        BUN_BE_BUN: '1',
      })
      expect(r.status).toBe(0)
      const out = JSON.parse(r.stdout) as { decision?: string; reason?: string }
      expect(out.decision).toBe('deny')
      expect(out.reason).toContain(expectPart)
    }

    // without local_only: true, shell writes/removals of commands.json pass
    writeFileSync(commands, JSON.stringify({ repos: { [ws]: { setup: 'npm ci' } } }), 'utf8')
    for (const cmd of [`echo '{}' > ${commands}`, `rm ${commands}`, `mv ${commands} /tmp/x`]) {
      expect(await runCmd(cmd)).toEqual({})
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
}, 30_000)
