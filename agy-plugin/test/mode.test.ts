import { expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { AGY as SAY } from '../../mod/hooks/story.ts'
import { createPathResolver, type PathFs } from '../../opencode-plugin/paths.ts'
import { runCli } from '../cli.ts'
import { McpBroker, defaultMcpDeps, startGateSocket, type McpDeps } from '../mcp.ts'
import {
  CODING_DECIDE,
  CODING_RULES,
  HOST_MARKS as UNSET_FOR_PANE,
  PANE_SESSION_OPTION,
  WORKFLOWS_OFF,
  WORKFLOWS_RULE,
  ROUTES_NOTE,
  defaultDeps,
  handleHook,
  latestCheckpointStep,
  type ModeDeps,
} from '../mode.ts'

const FIXTURE = fileURLToPath(new URL('./fixtures/compact_transcript.jsonl', import.meta.url))
const FIXTURE_LINES = readFileSync(FIXTURE, 'utf8').trimEnd().split('\n')
const PAID_LIMIT = JSON.parse(
  readFileSync(fileURLToPath(new URL('../../tests/fixtures/route_dry_run.json', import.meta.url)), 'utf8'),
) as { route_paid_limit_normal: unknown }

function makeScratch(): string {
  const base = process.env.TMPDIR || join(process.env.HOME || '.', '.cache', 'wb-scratch')
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, 'wb-agy-mode-'))
}

function makeDeps(home: string, opts?: {
  now?: () => number
  env?: Record<string, string | undefined>
  run?: ModeDeps['run']
  paths?: ModeDeps['paths']
}): ModeDeps {
  const env = { HOME: home, WB_HOME: home, ...(opts?.env ?? {}) }
  const base = defaultDeps(env)
  return {
    ...base,
    home,
    skillDir: '/home/u/.gemini/config/skills/workbench',
    cwd: () => '/repo',
    now: opts?.now ?? (() => 1_700_000_000_000),
    run: opts?.run ?? (async () => ({ ok: false, out: '' })),
    paths: opts?.paths ?? base.paths,
  }
}

// A task on disk as `wb start` writes it (`session` '' for one started in a terminal or a flow)
function writeTask(home: string, name: string, spec: Record<string, unknown>, status: Record<string, unknown>): void {
  const dir = join(home, 'tasks', name)
  mkdirSync(dir, { recursive: true })
  writeFileSync(join(dir, 'task.json'), JSON.stringify({ name, created_at: 1_700_000_000, ...spec }), 'utf8')
  writeFileSync(join(dir, 'status.json'), JSON.stringify({ updated_at: 1_700_000_000, ...status }), 'utf8')
}

// Enter mode in a fresh home, then `/compact`: the only turn that re-injects TASKS_NOTE for a task
// the directory check did not find
const CHECKPOINT = '{"type":"CHECKPOINT","step_index":0}\n'

async function tasksAfterCompact(home: string, cwd: string, deps: ModeDeps): Promise<string> {
  await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 0 }, deps)
  const out = await handleHook('PreInvocation', {
    conversationId: 'conv-1', lastUserInput: 'next', stepIdx: 1, cwd, transcriptPath: join(home, 'transcript.jsonl'),
  }, deps)
  return textsOf(out).filter((m) => m.startsWith('Tasks delegated to agents')).join('\n')
}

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

test('#2020: /workbench TASKS_NOTE owns a session-less task started in a real symlinked folder', async () => {
  const scratch = makeScratch()
  try {
    const home = join(scratch, 'home')
    mkdirSync(home, { recursive: true })
    const realRepo = join(scratch, 'real-repo')
    mkdirSync(join(realRepo, '.git'), { recursive: true })
    const linkRepo = join(scratch, 'link-repo')
    symlinkSync(realRepo, linkRepo)
    writeFileSync(join(home, 'transcript.jsonl'), CHECKPOINT, 'utf8')
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    writeTask(home, 'sym-task', { session: '', cwd: realRepo, repo: realRepo }, { phase: 'review', tests: { ok: true } })

    const deps = makeDeps(home, { run: async (args) => (args[0] === 'status' ? { ok: false, out: '' } : { ok: true, out: '' }) })
    expect(await tasksAfterCompact(home, linkRepo, deps)).toContain('sym-task: review')

    // agy's directory is the symlink and `$HOME` a symlink too: both resolved, then one broad home
    const linkHome = join(scratch, 'home-link')
    symlinkSync(home, linkHome)
    const linked = makeDeps(home, {
      env: { HOME: linkHome },
      run: async (args) => (args[0] === 'status' ? { ok: false, out: '' } : { ok: true, out: '' }),
    })
    expect(await tasksAfterCompact(home, linkRepo, linked)).toContain('sym-task: review')
  } finally {
    rmSync(scratch, { recursive: true, force: true })
  }
})

test('#2020: /workbench folds case on a case-folding mount, not on a distinct-inode one, and never claims a session at the symlinked $HOME', async () => {
  const scratch = makeScratch()
  try {
    const home = join(scratch, 'home')
    mkdirSync(home, { recursive: true })
    writeFileSync(join(home, 'transcript.jsonl'), CHECKPOINT, 'utf8')
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    writeTask(home, 'wsl-task', { session: '', cwd: '/mnt/c/Users/Alice/MyRepo', repo: '/mnt/c/Users/Alice/MyRepo' },
      { phase: 'review', tests: { ok: true } })
    const realHome = join(scratch, 'real', 'home', 'alice')
    mkdirSync(realHome, { recursive: true })
    const linkHome = '/home/alice-link'
    const env = { HOME: linkHome }
    const noStatus = async (args: readonly string[]) => (args[0] === 'status' ? { ok: false, out: '' } : { ok: true, out: '' })

    const folding = foldFs({
      '/mnt/c/Users/Alice/MyRepo': 99, '/mnt/c/Users/Alice': 98, '/mnt/c/Users': 97, '/mnt/c': 96,
      '/mnt/c/Users/Alice/Home-Proj': 95,
    })
    const paths = createPathResolver({ real: (p: string) => (p === linkHome ? realpathSync(realHome) : p), stat: folding.stat })
    expect(await tasksAfterCompact(home, '/mnt/c/Users/Alice/myrepo',
      makeDeps(home, { env, paths, run: noStatus }))).toContain('wsl-task: review')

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
    expect(await tasksAfterCompact(home, '/mnt/c/Users/Alice/myrepo',
      makeDeps(home, { env, paths: ext4, run: noStatus }))).not.toContain('wsl-task')

    // cwd is the symlinked `$HOME` itself: resolved, `here === home`, broad: a task under it is no one's
    writeTask(home, 'under-home', { session: '', cwd: '/mnt/c/Users/Alice/Home-Proj', repo: '/mnt/c/Users/Alice/Home-Proj' },
      { phase: 'review', tests: { ok: true } })
    const homePaths = createPathResolver({ real: (p: string) => (p === linkHome ? '/mnt/c/Users/Alice' : p), stat: folding.stat })
    const atHome = await tasksAfterCompact(home, linkHome, makeDeps(home, { env, paths: homePaths, run: noStatus }))
    expect(atHome).not.toContain('under-home')
  } finally {
    rmSync(scratch, { recursive: true, force: true })
  }
})

const textsOf = (out: { injectSteps?: readonly { systemMessage: { systemMessage: string } }[] }): string[] =>
  (out.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)

// tmux, as /workbench and /workbench-quit run it (#2002): each call recorded and answered as tmux
// would, from the window it is told about. The prompt's pane comes first; wb's split is listed once
// it is made. A `-F` asks the ids alone (`openTmuxPane`'s) or that and wb's two options and the
// title (`closeTmuxPane`'s); `list-panes -t` lists the pane it names before them, as it does.
type Pane = (made: boolean) => string[]
const pane = (id: string, active = '0', ours = '', session = '', title = ''): Pane => () =>
  [id, active, ours, session, title]
const before = pane('%0', '1', '', '', 'agy') // the prompt's own pane: shown, not wb's
const wb = pane('%9', '0', '1', 'conv-1', 'wb pane · conv-1')             // this conversation's split
const users = pane('%5', '0', '', '', 'bash')                            // the user's own split
const other = pane('%6', '0', '1', 'conv-2', 'wb pane · conv-2')         // another conversation's
function tmuxFake(panes: Pane[]) {
  const calls: string[][] = []
  const made = () => calls.some(args => args[0] === 'split-window')
  const fn = async (args: readonly string[]): Promise<{ code: number; out: string }> => {
    calls.push([...args])
    if (args[0] === 'list-panes') {
      // only the columns the `-F` asks for, as tmux prints them: the id, the `@option` (`''`
      // when unset), the title… Each row is that format's cells, the opener `-t` names first
      const format = args[args.indexOf('-F') + 1] ?? ''
      const fetched = [...format.matchAll(/#\{([^}]*)\}/g)].map(m => m[1]!)
      const row = (c: string[]) => fetched.map(name => ({
        pane_id: c[0], pane_active: c[1], '@wb_pane': c[2], '@wb_pane_session': c[3], pane_title: c[4],
      })[name] ?? '')
      const shown = panes.filter((_, i) => format.includes('#{pane_active}') || i > 0)
      const opener = format.includes('#{pane_active}') ? [] : [row(panes[0]!(made()))]
      // the split `/workbench` made is the window's last: tagged for its conversation once the
      // options are set, as `wb` lists it after the ones the window had
      const madePane = calls.some(args => args[0] === 'set-option' && args[1] === '-p' && args[4] === PANE_SESSION_OPTION)
        && !panes.some(p => p(made())[0] === '%9')
      const split = madePane ? [row(['%9', '0', '1', 'conv-1', 'wb pane · conv-1'])] : []
      const out = [...opener, ...shown.map(p => row(p(made()))), ...split].map(c => c.join('\t')).join('\n') + '\n'
      return { code: 0, out }
    }
    if (args[0] === 'split-window') return { code: 0, out: '%9\n' }
    return { code: 0, out: '' }
  }
  return { fn, calls }
}
const WB_BIN = '/pkg/bin/wb'
const intoMode = { HOME: '/h', TMUX: '/tmp/tmux-1000/default,1,0', TMUX_PANE: '%0', WB_BIN }

test('fresh install /workbench injects AGY firstrun.note word for word and persists conversationId', async () => {
  const home = makeScratch()
  try {
    const deps = makeDeps(home)
    const out = await handleHook('PreInvocation', {
      conversationId: 'conv-fresh',
      lastUserInput: '/workbench',
      stepIdx: 0,
    }, deps)
    const msgs = textsOf(out)
    expect(msgs.some((m) => m.includes('[workbench-mode]'))).toBe(true)
    expect(msgs).toContain(SAY['firstrun.note'])

    const saved = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as {
      modes: Record<string, number>
      conversations: Record<string, unknown>
    }
    expect(typeof saved.modes['conv-fresh']).toBe('number')
    expect(saved.conversations['conv-fresh'] !== undefined).toBe(true)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test(`PreInvocation clears a denied force_ask ticket for the conversation over gate.sock, leaving another conversation's`, async () => {
  const home = makeScratch()
  const gate = join(home, 'agy-gate')
  try {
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
        op: 'pretool', toolName: 'mcp_workbench_wb_route', args, conversationId, cwd: '/repo', promptable: { ok: true },
      })
      // Denied prompts: agy skips PostToolUse, so these stay unconsumed
      const mine = { args: ['trivial', 'm-one'] }
      const theirs = { args: ['trivial', 'm-two'] }
      expect((await register('conv-1', mine)).decision).toBe('force_ask')
      expect((await register('conv-2', theirs)).decision).toBe('force_ask')

      await handleHook('PreInvocation', {
        conversationId: 'conv-1',
        lastUserInput: 'carry on',
        stepIdx: 1,
      }, makeDeps(home, { env }))

      expect(broker.hasTicket('route', mine)).toBe(false)
      expect(broker.hasTicket('route', theirs)).toBe(true)
    } finally {
      await server.close()
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('completed install /workbench activates mode without firstrun.note, non-entry commands stay inactive, and ordinary turns inject {}', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const deps = makeDeps(home, {
      run: async (args) => (args[0] === 'stop' || args[0] === 'deepmode' || args[0] === 'update'
        ? { ok: true, out: `${args[0]} ok` }
        : { ok: false, out: '' }),
    })

    // Non-Workbench commands and ordinary text return {} and never activate Workbench mode
    for (const cmd of ['/other', '/status', 'hello']) {
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-done',
        lastUserInput: cmd,
        stepIdx: 0,
      }, deps)
      expect(r).toEqual({})
    }
    // Workbench utility commands run without activating Workbench mode
    for (const cmd of ['/workbench-quit', '/workbench-deepmode', '/workbench-models', '/workbench-update']) {
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-done',
        lastUserInput: cmd,
        stepIdx: 0,
      }, deps)
      expect(textsOf(r).length).toBe(1)
    }
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)

    // Activation injects [workbench-mode] and NOT firstrun.note
    const enter = await handleHook('PreInvocation', {
      conversationId: 'conv-done',
      lastUserInput: '/workbench build a widget',
      stepIdx: 1,
    }, deps)
    const enterMsgs = textsOf(enter)
    expect(enterMsgs.length).toBe(1)
    expect(enterMsgs[0]).toContain('[workbench-mode]')
    expect(enterMsgs[0]).toContain('/home/u/.gemini/config/skills/workbench/SKILL.md')
    expect(enterMsgs.includes(SAY['firstrun.note'])).toBe(false)

    // Ordinary subsequent turns return {} (no duplicate context spam)
    const turn2 = await handleHook('PreInvocation', {
      conversationId: 'conv-done',
      lastUserInput: 'how is it going?',
      stepIdx: 2,
    }, deps)
    expect(turn2).toEqual({})

    const turn3 = await handleHook('PreInvocation', {
      conversationId: 'conv-done',
      lastUserInput: 'great, continue',
      stepIdx: 3,
    }, deps)
    expect(turn3).toEqual({})

    // /workbench-quit removes the conversation from agy-modes.json when wb stop succeeds
    const quit = await handleHook('PreInvocation', {
      conversationId: 'conv-done',
      lastUserInput: '/workbench-quit',
      stepIdx: 4,
    }, deps)
    expect(textsOf(quit)[0]).toContain('Workbench mode is off')
    const saved = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as {
      modes: Record<string, number>
    }
    expect(saved.modes['conv-done']).toBeUndefined()
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('replaying real compact_transcript.jsonl re-injects [workbench-mode] and open task once after CHECKPOINT step 7', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const taskDir = join(home, 'tasks', 't1')
    mkdirSync(taskDir, { recursive: true })
    writeFileSync(join(taskDir, 'task.json'), JSON.stringify({ name: 't1', session: 'conv-compact', cwd: '/repo' }), 'utf8')
    writeFileSync(join(taskDir, 'status.json'), JSON.stringify({ phase: 'review' }), 'utf8')

    const transcript = join(home, 'transcript.jsonl')
    const deps = makeDeps(home, {
      run: async (args) => (args[0] === 'status' ? { ok: true, out: 't1  review  ready for review' } : { ok: false, out: '' }),
    })

    // Step 0: /workbench entry before any CHECKPOINT
    writeFileSync(transcript, FIXTURE_LINES.slice(0, 1).join('\n') + '\n', 'utf8')
    expect(latestCheckpointStep(readFileSync(transcript, 'utf8'))).toBe(-1)
    const s0 = await handleHook('PreInvocation', {
      conversationId: 'conv-compact',
      lastUserInput: '/workbench',
      transcriptPath: transcript,
      stepIdx: 0,
    }, deps)
    expect(textsOf(s0).some((m) => m.includes('[workbench-mode]'))).toBe(true)

    // Step 5 (before CHECKPOINT at step 7): ordinary turn injects nothing
    writeFileSync(transcript, FIXTURE_LINES.slice(0, 6).join('\n') + '\n', 'utf8')
    const s5 = await handleHook('PreInvocation', {
      conversationId: 'conv-compact',
      lastUserInput: 'Status?',
      transcriptPath: transcript,
      stepIdx: 5,
    }, deps)
    expect(s5).toEqual({})

    // Step 8 (right after CHECKPOINT at step 7): re-injects [workbench-mode] naming SKILL.md and open task with tasks.pickup
    writeFileSync(transcript, FIXTURE_LINES.slice(0, 9).join('\n') + '\n', 'utf8')
    expect(latestCheckpointStep(readFileSync(transcript, 'utf8'))).toBe(7)
    const s8 = await handleHook('PreInvocation', {
      conversationId: 'conv-compact',
      lastUserInput: 'Check on t1 now.',
      transcriptPath: transcript,
      stepIdx: 8,
    }, deps)
    const s8Msgs = textsOf(s8)
    expect(s8Msgs.length).toBeGreaterThan(1)
    expect(s8Msgs[0]).toContain('[workbench-mode]')
    expect(s8Msgs[0]).toContain('/home/u/.gemini/config/skills/workbench/SKILL.md')
    expect(s8Msgs[0]).toContain('references/*.md')
    expect(s8Msgs.some((m) => m.includes('t1  review') && m.includes(SAY['tasks.pickup']))).toBe(true)

    // Step 10 (still past CHECKPOINT 7, no newer CHECKPOINT): returns {} (no repeat spam)
    writeFileSync(transcript, FIXTURE_LINES.join('\n') + '\n', 'utf8')
    const s10 = await handleHook('PreInvocation', {
      conversationId: 'conv-compact',
      lastUserInput: 'Let us accept once ready.',
      transcriptPath: transcript,
      stepIdx: 10,
    }, deps)
    expect(s10).toEqual({})

    // A newer CHECKPOINT (step 12) triggers re-injection again
    writeFileSync(
      transcript,
      FIXTURE_LINES.join('\n') + '\n'
        + JSON.stringify({ step_index: 12, source: 'SYSTEM', type: 'CHECKPOINT', status: 'DONE', content: 'Compacted again' }) + '\n',
      'utf8',
    )
    const s13 = await handleHook('PreInvocation', {
      conversationId: 'conv-compact',
      lastUserInput: 'Continue',
      transcriptPath: transcript,
      stepIdx: 13,
    }, deps)
    expect(textsOf(s13).some((m) => m.includes('[workbench-mode]'))).toBe(true)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('rule changes midway (coding.json, notes.md, workflows.json, subagents.json solo pause & resume) inject only the changed blocks', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    let nowMs = 1_700_000_000_000
    const deps = makeDeps(home, { now: () => nowMs })

    await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: '/workbench', stepIdx: 0 }, deps)

    // 1. coding.json -> ask
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'ask' }), 'utf8')
    const rAsk = textsOf(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 1 }, deps))
    expect(rAsk).toEqual([CODING_RULES.ask!])

    // 2. notes.md -> added
    writeFileSync(join(home, 'notes.md'), 'Keep diffs small.', 'utf8')
    const rNotes = textsOf(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 2 }, deps))
    expect(rNotes.length).toBe(1)
    expect(rNotes[0]).toContain('Keep diffs small.')

    // 3. workflows.json -> deepmode on
    writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: 'on' }), 'utf8')
    const rWfOn = textsOf(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 3 }, deps))
    expect(rWfOn).toEqual([WORKFLOWS_RULE])

    // 4. subagents.json -> solo pause active (masks coding/workflows, emits solo.rule)
    writeFileSync(
      join(home, 'subagents.json'),
      JSON.stringify({ paused: true, until: nowMs / 1000 + 3600, said: 'for 1 hour' }),
      'utf8',
    )
    const rSolo = textsOf(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 4 }, deps))
    expect(rSolo.length).toBe(1)
    expect(rSolo[0]).toContain('Subagents are paused for 1 hour.')
    expect(rSolo[0]).toContain(SAY['solo.rule'])

    // No change while solo continues -> {}
    expect(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 5 }, deps)).toEqual({})

    // 5. solo expires -> emits solo.back and restores active coding/workflows rules
    nowMs += 4000 * 1000
    const rResume = textsOf(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 6 }, deps))
    expect(rResume).toContain(CODING_RULES.ask!)
    expect(rResume).toContain(SAY['solo.back'])
    expect(rResume).toContain(WORKFLOWS_RULE)

    // 6. coding.json -> decide, workflows.json -> off
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'decide' }), 'utf8')
    writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: 'off' }), 'utf8')
    const rBack = textsOf(await handleHook('PreInvocation', { conversationId: 'conv-rules', lastUserInput: 'next', stepIdx: 7 }, deps))
    expect(rBack).toEqual([CODING_DECIDE, WORKFLOWS_OFF])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('under WB_SCHEDULE or WB_HEADLESS a PreInvocation returns {} with no agy-modes.json and no wb call', async () => {
  // #2022: a headless `agy -p` turn's `/workbench` is nobody's entry, and its `wb` calls (deepmode,
  // chat thread, chat listener, driver) acted for the placeholder conversation the index never lists
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const calls: string[][] = []
    let writeCount = 0
    const base = makeDeps(home, {
      env: { WB_SCHEDULE: 'nightly' },
      run: async (args) => {
        calls.push([...args])
        return args[0] === 'deepmode' ? { ok: true, out: 'deepmode on' } : { ok: true, out: '' }
      },
    })
    for (const mark of [{ WB_SCHEDULE: 'nightly' }, { WB_HEADLESS: 'agy:placeholder' }]) {
      const deps: ModeDeps = {
        ...base,
        env: { HOME: home, WB_HOME: home, ...mark },
        writeAtomic: (p, c) => { writeCount++; base.writeAtomic(p, c) },
      }
      const out = await handleHook('PreInvocation', {
        conversationId: 'conv-headless',
        lastUserInput: '/workbench\ndeepmode on',
      }, deps)
      expect(out).toEqual({})
    }
    expect(writeCount).toBe(0)
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)
    // deepmode, chat thread, chat listener, driver: none of them spawns in the hook's first guard
    expect(calls).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('WB_TASK set returns {} immediately without reading or writing agy-modes.json', async () => {
  const home = makeScratch()
  try {
    let readCount = 0
    let writeCount = 0
    const base = makeDeps(home, { env: { WB_TASK: 't1' } })
    const deps: ModeDeps = {
      ...base,
      read: (p) => { readCount++; return base.read(p) },
      writeAtomic: (p, c) => { writeCount++; base.writeAtomic(p, c) },
    }
    const out = await handleHook('PreInvocation', {
      conversationId: 'conv-agent',
      lastUserInput: '/workbench',
      stepIdx: 0,
    }, deps)
    expect(out).toEqual({})
    expect(readCount).toBe(0)
    expect(writeCount).toBe(0)
    expect(existsSync(join(home, 'agy-modes.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('an API role runs wb route once on /workbench and never again while routes.json is unchanged', async () => {
  // #2003: every turn in [workbench-mode] spawned `wb route`, ~1s of wb per message
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routesDir = join(home, '.config', 'workbench')
    mkdirSync(routesDir, { recursive: true })
    const routesFile = join(routesDir, 'routes.json')
    writeFileSync(routesFile, JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-a', used_for: 'big work' } },
    }), 'utf8')
    let routeCalls = 0
    const said = 'significant: acme/model-a (used for: big work)'
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args.length === 1 && args[0] === 'route') {
          routeCalls++
          return { ok: true, out: said }
        }
        return { ok: false, out: '' }
      },
    })

    const enter = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-routes', lastUserInput: '/workbench', stepIdx: 0,
    }, deps))
    expect(enter.some((m) => m === ROUTES_NOTE(said))).toBe(true)
    expect(routeCalls).toBe(1)

    // Ordinary turns: routes.json unchanged, so wb route is not spawned and nothing is said
    for (const step of [1, 2, 3]) {
      const r = await handleHook('PreInvocation', {
        conversationId: 'conv-routes', lastUserInput: 'carry on', stepIdx: step,
      }, deps)
      expect(r).toEqual({})
    }
    expect(routeCalls).toBe(1)

    // The raw text is persisted so a new process reads it back instead of running wb again
    const saved = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as {
      conversations: Record<string, { routesRaw?: string }>
    }
    expect(saved.conversations['conv-routes']!.routesRaw).toContain('acme/model-a')
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-routes', lastUserInput: 'and again', stepIdx: 4,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(1)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a routes.json changed mid-conversation runs wb route once and injects the updated Roles', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routesDir = join(home, '.config', 'workbench')
    mkdirSync(routesDir, { recursive: true })
    const routesFile = join(routesDir, 'routes.json')
    writeFileSync(routesFile, JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-a' } },
    }), 'utf8')
    let routeCalls = 0
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args.length === 1 && args[0] === 'route') {
          routeCalls++
          return { ok: true, out: `route said ${routeCalls}` }
        }
        return { ok: false, out: '' }
      },
    })

    const enter = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-change', lastUserInput: '/workbench', stepIdx: 0,
    }, deps))
    expect(enter).toContain(ROUTES_NOTE('route said 1'))
    expect(routeCalls).toBe(1)

    // The user edits routes.json: the next turn re-reads it through wb route, once
    writeFileSync(routesFile, JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-b' } },
    }), 'utf8')
    const changed = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-change', lastUserInput: 'next', stepIdx: 1,
    }, deps))
    expect(changed).toEqual([ROUTES_NOTE('route said 2')])
    expect(routeCalls).toBe(2)

    // Unchanged again: no wb route, nothing said
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-change', lastUserInput: 'next', stepIdx: 2,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(2)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a transient wb route failure keeps the prior Roles and never ping-pongs the next turn', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routesDir = join(home, '.config', 'workbench')
    mkdirSync(routesDir, { recursive: true })
    const routesFile = join(routesDir, 'routes.json')
    writeFileSync(routesFile, JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-a' } },
    }), 'utf8')
    let routeCalls = 0
    let failing = false
    let routeOut = 'significant: acme/model-a'
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args.length === 1 && args[0] === 'route') {
          routeCalls++
          return failing ? { ok: false, out: '' } : { ok: true, out: routeOut }
        }
        return { ok: false, out: '' }
      },
    })

    const enter = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-fail', lastUserInput: '/workbench', stepIdx: 0,
    }, deps))
    expect(enter).toContain(ROUTES_NOTE('significant: acme/model-a'))

    // routes.json changes but wb route times out: the prior Roles stand, nothing injected, and
    // routesRaw stays on model-a's text so a later turn still sees the file as changed
    writeFileSync(routesFile, JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-b' } },
    }), 'utf8')
    routeOut = 'significant: acme/model-b'
    failing = true
    const failed = await handleHook('PreInvocation', {
      conversationId: 'conv-fail', lastUserInput: 'next', stepIdx: 1,
    }, deps)
    expect(failed).toEqual({})
    expect(textsOf(failed).some((m) => m.includes('routes.json exists'))).toBe(false)
    expect(routeCalls).toBe(2)

    // A second failure is quiet too: prior stays prior, no ping-pong
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-fail', lastUserInput: 'next', stepIdx: 2,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(3)

    // The very next ordinary turn retries (routesRaw still names model-a, so the file reads as
    // changed), injecting the updated Roles once, with no /compact needed
    failing = false
    const back = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-fail', lastUserInput: 'continue', stepIdx: 3,
    }, deps))
    expect(back).toEqual([ROUTES_NOTE('significant: acme/model-b')])

    // And the turn after is quiet: no flip back to the fallback string, no more wb route
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-fail', lastUserInput: 'continue', stepIdx: 4,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(4)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a wb route failure on /workbench entry says the fallback once and heals without a ping-pong', async () => {
  // #2003's review: !prior keeps routesRaw undefined, so repeated failures don't flip, and the
  // first success on a later ordinary turn heals to the real Roles and locks in the raw text
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routesDir = join(home, '.config', 'workbench')
    mkdirSync(routesDir, { recursive: true })
    writeFileSync(join(routesDir, 'routes.json'), JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-a' } },
    }), 'utf8')
    let routeCalls = 0
    let failing = true
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args.length === 1 && args[0] === 'route') {
          routeCalls++
          return failing ? { ok: false, out: '' } : { ok: true, out: 'significant: acme/model-a' }
        }
        return { ok: false, out: '' }
      },
    })

    const enter = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-heal', lastUserInput: '/workbench', stepIdx: 0,
    }, deps))
    expect(enter).toContain(ROUTES_NOTE('routes.json exists (run `wb route` to inspect)'))
    expect(routeCalls).toBe(1)

    // entry says the fallback, so an unchanged file on an ordinary turn runs wb route again; it
    // fails again, the fallback stands, nothing is injected
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-heal', lastUserInput: 'next', stepIdx: 1,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(2)

    // It answers now (still no change to routes.json): the real Roles are injected once and the
    // raw text is kept
    failing = false
    const healed = textsOf(await handleHook('PreInvocation', {
      conversationId: 'conv-heal', lastUserInput: 'next', stepIdx: 2,
    }, deps))
    expect(healed).toEqual([ROUTES_NOTE('significant: acme/model-a')])

    // Then it is quiet: the raw is compared to the unchanged file, so no more wb route
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-heal', lastUserInput: 'next', stepIdx: 3,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(3)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('render-skill CLI writes SKILL.md and all 18 references/*.md files cleanly', async () => {
  const outDir = makeScratch()
  try {
    const code = await runCli(['render-skill', outDir])
    expect(code).toBe(0)
    const skillText = readFileSync(join(outDir, 'SKILL.md'), 'utf8')
    expect(Buffer.byteLength(skillText, 'utf8')).toBeLessThan(20_000)
    expect(skillText).toContain(join(outDir, 'references/planning-and-roles.md'))
    expect(existsSync(join(outDir, 'references/planning-and-roles.md'))).toBe(true)
    expect(existsSync(join(outDir, 'references/spec-and-dispatch.md'))).toBe(true)
    expect(existsSync(join(outDir, 'references/review-and-finish.md'))).toBe(true)
    expect(existsSync(join(outDir, 'references/driving.md'))).toBe(true)
  } finally {
    rmSync(outDir, { recursive: true, force: true })
  }
})

test('/workbench inside tmux opens wb pane in a right-hand split, tagged for its conversation, once', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    // the window has agy's prompt and the user's own split; no `wb pane` of wb's yet
    const { fn, calls } = tmuxFake([before, users])
    const deps = { ...makeDeps(home, { env: { ...intoMode, WB_HOME: home } }), tmux: fn }
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 0 }, deps)
    const split = calls.find(args => args[0] === 'split-window')!
    expect(split).toContain('-h')
    expect(split).toContain('-d') // the keyboard stays with agy's prompt
    expect(split.slice(split.indexOf('-l'), split.indexOf('-l') + 2)).toEqual(['-l', '45%'])
    expect(split.slice(split.indexOf('-t'), split.indexOf('-t') + 2)).toEqual(['-t', '%0'])
    expect(split.slice(split.indexOf('-c'), split.indexOf('-c') + 2)).toEqual(['-c', '/repo'])
    // `env -u` every mark, and agy's session's; then every WB_* of the shell's but the task's and
    // the driver's; then wb pane, scoped to the conversation and the directory
    // each `-u` takes the name after it (`env -u K`, two words: not the `KEY=VAL`s that follow)
    const said = split.slice(split.indexOf('env') + 1, -6)
    expect(said.filter((a, i) => said[i - 1] === '-u')).toEqual(UNSET_FOR_PANE)
    expect(said.filter((_, i) => said[i - 1] !== '-u' && said[i] !== '-u'))
      .toEqual([`WB_BIN=${WB_BIN}`, `WB_HOME=${home}`]) // sorted, as `carried` takes them
    expect(split.slice(-6)).toEqual([WB_BIN, 'pane', '--session', 'conv-1', '--cwd', '/repo'])
    // wb's own: tagged for its conversation, named with it, and the options say wb opened it
    expect(calls).toContainEqual(['set-option', '-p', '-t', '%9', '@wb_pane', '1'])
    expect(calls).toContainEqual(['set-option', '-p', '-t', '%9', '@wb_pane_session', 'conv-1'])
    expect(calls).toContainEqual(['select-pane', '-t', '%9', '-T', 'wb pane · conv-1'])
    // `/workbench` again while the split is still open: `list-panes` sees `@wb_pane=1`, no duplicate
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 1 }, deps)
    expect(calls.filter(args => args[0] === 'split-window')).toHaveLength(1)
    // Once the user closes `wb pane` with `q` (no tagged pane left in the window), `/workbench` re-opens it
    const closed = tmuxFake([before, users])
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 2 },
      { ...deps, tmux: closed.fn })
    expect(closed.calls.filter(args => args[0] === 'split-window')).toHaveLength(1)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench with a wb pane split already in the window opens no second one, and carries WB_ROUTES without the task\'s marks', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routes = '/k/routes.json'
    const { fn, calls } = tmuxFake([before, wb])
    const env = { ...intoMode, WB_HOME: home, WB_ROUTES: routes }
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 0 },
      { ...makeDeps(home, { env }), tmux: fn })
    // the tagged pane is listed: nothing more is opened, nor tagged
    expect(calls.filter(args => args[0] !== 'list-panes')).toEqual([])
    expect(calls[0]!.slice(0, 3)).toEqual(['list-panes', '-t', '%0'])
    // with no split of wb's open, the carried variables are every WB_* but the driver's (and the
    // task's, which makes a hook return `{}` before it gets here): a second conversation's
    // window, whose `/workbench` is its own entry
    const other = tmuxFake([before, users])
    await handleHook('PreInvocation', { conversationId: 'conv-2', lastUserInput: '/workbench', stepIdx: 0 },
      { ...makeDeps(home, { env: { ...env, WB_DRIVER: '1' } }), tmux: other.fn })
    const split = other.calls.find(args => args[0] === 'split-window')!
    const said = split.slice(split.indexOf('env') + 1, -6)
    const kept = said.filter((_, i) => said[i - 1] !== '-u' && said[i] !== '-u')
    expect(kept).toEqual([`WB_BIN=${WB_BIN}`, `WB_HOME=${home}`, `WB_ROUTES=${routes}`])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('/workbench-quit closes the split its conversation opened: not the user\'s own, nor another conversation\'s', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    // this conversation's split, the user's own, and another conversation's beside them
    const panes = [before, wb, users, other]
    const { fn, calls } = tmuxFake(panes)
    const deps = { ...makeDeps(home, { env: { ...intoMode, WB_HOME: home } }), tmux: fn }
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 0 }, deps)
    // `/workbench-quit` stops the session's agents first: its wb answers
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench-quit', stepIdx: 1 },
      { ...deps, run: async () => ({ ok: true, out: 'stopped' }) })
    // `%9` is this conversation's (its option, whatever its title been); `%5` is no wb pane's and
    // `%6` is another conversation's, and both stay
    expect(calls.filter(args => args[0] === 'kill-pane').map(args => args[args.length - 1])).toEqual(['%9'])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('outside tmux /workbench runs no tmux at all: the README\'s second terminal is the panel', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const { fn, calls } = tmuxFake([])
    const deps = { ...makeDeps(home, { env: { WB_HOME: home } }), tmux: fn }
    await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench', stepIdx: 0 }, deps)
    expect(calls).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
