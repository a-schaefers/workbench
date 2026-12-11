import { expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { AGY as SAY } from '../../mod/hooks/story.ts'
import { createPathResolver, type PathFs } from '../../opencode-plugin/paths.ts'
import { runCli } from '../cli.ts'
import { SCOUT_NOTE } from '../commands.ts'
import { McpBroker, defaultMcpDeps, startGateSocket, type McpDeps } from '../mcp.ts'
import { defaultNoticesDeps, runIdleJobsIfDue } from '../notices.ts'
import { localMachine } from '../owner.ts'
import { TOGGLED } from '../deep.ts'
import {
  AWAY_NOTE,
  CODING_DECIDE,
  CODING_RULES,
  HOST_MARKS as UNSET_FOR_PANE,
  PANE_SESSION_OPTION,
  WORKFLOWS_OFF,
  WORKFLOWS_RULE,
  ROUTES_NOTE,
  SCOUT_DUE,
  SCOUT_EVERY_MS,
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
  isPidAlive?: ModeDeps['isPidAlive']
  machine?: string
  pidns?: string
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
    ...(opts?.isPidAlive ? { isPidAlive: opts.isPidAlive } : {}),
    ...(opts?.machine !== undefined ? { machine: opts.machine } : {}),
    ...(opts?.pidns !== undefined ? { pidns: opts.pidns } : {}),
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

// A turn's calls as `agy` makes them: the same `lastUserInput`, `invocationNum` 0 then 1 then 2,
// and `initialNumSteps` unchanged across them (#2035)
const STEP = (input: string, stepIdx: number, invocationNum: number, initialNumSteps = 10) =>
  ({ conversationId: 'conv-1', lastUserInput: input, stepIdx, invocationNum, initialNumSteps })

test('#2035: prompt keywords (deepcode, deepmode on) run once on a turn\'s first invocation, never on its later ones', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    mkdirSync(join(home, 'chat'), { recursive: true })
    const deepCalls: string[][] = []
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args[0] === 'deepmode') {
          deepCalls.push([...args])
          if (args[1] === '--rule') return { ok: true, out: 'RULE: run as deep workflow' }
          writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: args[1] }), 'utf8')
          return { ok: true, out: `Dynamic workflows (deepmode): ${args[1] === 'on' ? 'On' : 'Off'}.` }
        }
        return { ok: true, out: '' }
      },
    })
    // entering with `deepcode`: its rule once, and no `wb deepmode` at all on steps 1 and 2
    const enter = await handleHook('PreInvocation', STEP('/workbench deepcode audit the parser', 0, 0), deps)
    expect(textsOf(enter).some((m) => m.includes('[workbench-mode]'))).toBe(true)
    expect(textsOf(enter)).toContain('RULE: run as deep workflow')
    expect(deepCalls).toEqual([['deepmode', '--rule']])
    expect(await handleHook('PreInvocation', STEP('/workbench deepcode audit the parser', 1, 1), deps)).toEqual({})
    expect(await handleHook('PreInvocation', STEP('/workbench deepcode audit the parser', 2, 2), deps)).toEqual({})
    expect(deepCalls).toEqual([['deepmode', '--rule']])

    // the same for a keyword from the web chat: read once on the turn's first invocation, and the
    // mid-turn's own later invocations neither re-run it nor send the message again (`!newTurn`)
    const nowSec = Math.floor(1_700_000_000_000 / 1000) - 5
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: { 'm-web': { id: 'm-web', from: 'user', text: 'deepmode off', thread: 'agy:conv-1', ts: nowSec } },
    }), 'utf8')
    const web = await handleHook('PreInvocation', STEP('/workbench deepcode audit the parser', 3, 0), deps)
    expect(textsOf(web).some((m) => m.startsWith('[workbench-chat]') && m.includes('deepmode off'))).toBe(true)
    expect(textsOf(web)).toContain(TOGGLED(false, 'Dynamic workflows (deepmode): Off.', true, true))
    const inMode = deepCalls.length
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({ messages: {} }), 'utf8')
    expect(await handleHook('PreInvocation', STEP('/workbench deepcode audit the parser', 4, 1), deps)).toEqual({})
    expect(await handleHook('PreInvocation', STEP('/workbench deepcode audit the parser', 5, 2), deps)).toEqual({})
    expect(deepCalls).toHaveLength(inMode)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: /deepmode on runs wb deepmode once a turn, and injects nothing on its later invocations', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    // in mode, from the first call: prompts there check a turn's newly delivered web chat, never the
    // typed words again (a mid-turn `deepmode on` is `/deepmode`'s, not a keyword)
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': 1_700_000_000_000 },
      conversations: {
        'conv-1': {
          lastCheckpointStep: -1,
          lastStepIdx: 1,
          said: { notes: '', wakeOff: false, coding: 'decide', routes: '', workflows: 'off' },
          tasksSig: '',
          away: false,
        },
      },
    }), 'utf8')
    const calls: string[][] = []
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args[0] === 'deepmode') {
          calls.push([...args])
          writeFileSync(join(home, 'workflows.json'), JSON.stringify({ deepmode: 'on' }), 'utf8')
          return { ok: true, out: 'Dynamic workflows (deepmode): On.' }
        }
        return { ok: true, out: '' }
      },
    })
    const s0 = await handleHook('PreInvocation', STEP('/deepmode on', 2, 0), deps)
    expect(textsOf(s0).some((m) => m.includes('The user ran /deepmode on:'))).toBe(true)
    expect(textsOf(s0)).toContain(WORKFLOWS_RULE)
    expect(calls).toEqual([['deepmode', 'on']])
    expect(await handleHook('PreInvocation', STEP('/deepmode on', 3, 1), deps)).toEqual({})
    expect(await handleHook('PreInvocation', STEP('/deepmode on', 4, 2), deps)).toEqual({})
    expect(calls).toEqual([['deepmode', 'on']])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: an unchanged initialNumSteps (snake_case too) suppresses a step-1 re-run on its own, and a later invocation checks a newly delivered web chat message', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    mkdirSync(join(home, 'chat'), { recursive: true })
    const calls: string[][] = []
    let steps = 10
    const deps = makeDeps(home, {
      run: async (args) => {
        calls.push([...args])
        return { ok: true, out: 'ok' }
      },
    })
    const deepmodeCalls = () => calls.filter((a) => a[0] === 'deepmode')
    // a turn's first call, snake_case: `/workbench` entry keeps the budget
    const s0 = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench fix bug', stepIdx: 0, invocation_num: 0, initial_num_steps: steps,
    }, deps)
    expect(textsOf(s0).some((m) => m.includes('[workbench-mode]'))).toBe(true)
    // no invocationNum at all: the same `initial_num_steps` is this turn's next call
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/deepmode on', stepIdx: 1, initial_num_steps: steps,
    }, deps)).toEqual({})
    // a later invocation with the budget in camelCase too
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/deepmode on', stepIdx: 2, initialNumSteps: steps,
    }, deps)).toEqual({})
    // a fresh turn's budget opens the turn again: the command runs
    steps = 12
    const again = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/deepmode on', stepIdx: 3, initial_num_steps: steps,
    }, deps)
    expect(textsOf(again).some((m) => m.includes('The user ran /deepmode on:'))).toBe(true)
    expect(deepmodeCalls()).toEqual([['deepmode', 'on']])

    // snake_case: `invocation_num: 1` of the same turn is a later invocation, so nothing the turn
    // opened runs again, whatever the budget says
    calls.length = 0
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/deepmode on', stepIdx: 4, invocation_num: 1, initial_num_steps: steps,
    }, deps)).toEqual({})
    expect(deepmodeCalls()).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: a multi-step /workbench turn enters and injects the bundle once, and its later invocations run no entry note, route or tmux again', async () => {
  // `PreInvocation` fires before every invocation of a turn, with `lastUserInput` unchanged: entry ran
  // wb route, wb driver, collectEntryDriverNotes and tmux again on every tool step (#2035)
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routesDir = join(home, '.config', 'workbench')
    mkdirSync(routesDir, { recursive: true })
    writeFileSync(join(routesDir, 'routes.json'), JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-a' } },
    }), 'utf8')
    const calls: string[][] = []
    const { fn, calls: tmuxCalls } = tmuxFake([before, users])
    const routesFile = join(routesDir, 'routes.json')
    let routeCalls = 0
    const deps = {
      ...makeDeps(home, {
        env: { ...intoMode, WB_HOME: home, HOME: home, WB_ROUTES: routesFile },
        run: async (args) => {
          calls.push([...args])
          if (args.length === 1 && args[0] === 'route') {
            routeCalls++
            return { ok: true, out: 'significant: acme/model-a' }
          }
          return { ok: true, out: '' }
        },
      }),
      tmux: fn,
      // the entry's `collectEntryDriverNotes` runs through `DriverRun`
      driverRun: async (args: readonly string[]) => {
        calls.push([...args])
        if (args[0] === 'driver' && args.includes('--json')) {
          return { code: 0, out: JSON.stringify({ notes: [{ text: 'the driver note' }] }) }
        }
        return { code: 0, out: '' }
      },
    }

    const s0 = textsOf(await handleHook('PreInvocation', STEP('/workbench fix bug', 2, 0), deps))
    expect(s0.filter((m) => m.includes('[workbench-mode]'))).toHaveLength(1)
    expect(s0).toContain('note: the driver note')
    expect(routeCalls).toBe(1)
    expect(calls.some((a) => a[0] === 'driver' && a.includes('--once'))).toBe(true)
    // the panel beside the conversation was opened, once
    expect(tmuxCalls.filter((a) => a[0] === 'split-window')).toHaveLength(1)

    const afterStep0 = calls.length
    const tmuxAfterStep0 = tmuxCalls.length
    const s1 = await handleHook('PreInvocation', STEP('/workbench fix bug', 3, 1), deps)
    const s2 = await handleHook('PreInvocation', STEP('/workbench fix bug', 4, 2), deps)
    expect(s1).toEqual({})
    expect(s2).toEqual({})
    expect(routeCalls).toBe(1)
    // no wb route, `wb driver --once --json` nor `route driver --json` in steps 1 and 2, and no tmux
    const later = calls.slice(afterStep0)
    expect(later.some((a) => (a.length === 1 && a[0] === 'route') || (a[0] === 'driver' && a.includes('--once'))
      || (a[0] === 'route' && a.includes('driver')))).toBe(false)
    expect(tmuxCalls).toHaveLength(tmuxAfterStep0)

    // a rule changing mid-turn still injects on the step it changed (never a second entry bundle)
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'ask' }), 'utf8')
    const s3 = await handleHook('PreInvocation', STEP('/workbench fix bug', 5, 3), deps)
    expect(textsOf(s3)).toEqual([CODING_RULES.ask!])
    expect(routeCalls).toBe(1)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: a later invocation never sees /workbench as the entry', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const deps = makeDeps(home)
    const s0 = await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench fix bug', stepIdx: 0, invocationNum: 0 }, deps)
    expect(textsOf(s0).some((m) => m.includes('[workbench-mode]'))).toBe(true)
    expect(await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench fix bug', stepIdx: 1, invocationNum: 1 }, deps))
      .toEqual({})
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: the next turn opens again with an unchanged initialNumSteps, and so does a /compact\'s', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const routesDir = join(home, '.config', 'workbench')
    mkdirSync(routesDir, { recursive: true })
    writeFileSync(join(routesDir, 'routes.json'), JSON.stringify({
      roles: { significant: { via: 'api', api: 'acme/model-a' } },
    }), 'utf8')
    let routeCalls = 0
    const deps = makeDeps(home, {
      run: async (args) => {
        if (args.length === 1 && args[0] === 'route') {
          routeCalls++
          return { ok: true, out: 'significant: acme/model-a' }
        }
        return { ok: true, out: '' }
      },
    })
    const enter = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench fix bug', stepIdx: 0, invocationNum: 0, initialNumSteps: 10,
    }, deps)
    expect(textsOf(enter).some((m) => m.includes('[workbench-mode]'))).toBe(true)
    expect(await handleHook('PreInvocation', { conversationId: 'conv-1', lastUserInput: '/workbench fix bug', stepIdx: 1, invocationNum: 1, initialNumSteps: 10 }, deps))
      .toEqual({})
    expect(routeCalls).toBe(1)

    // the user's next message is a turn of its own (`initialNumSteps` advances with the trajectory,
    // whether `invocationNum: 0` is present or omitted under proto3 `omitempty`): both run commands
    const statusTurn = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-status', stepIdx: 2, invocationNum: 0, initialNumSteps: 12,
    }, deps)
    expect(textsOf(statusTurn).some((m) => m.includes('/workbench-status'))).toBe(true)
    const statusTurnOmitempty = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-status', stepIdx: 4, initialNumSteps: 14,
    }, deps)
    expect(textsOf(statusTurnOmitempty).some((m) => m.includes('/workbench-status'))).toBe(true)
    // `/compact` between them opens its turn too (even when `invocationNum` is omitted and `initialNumSteps`
    // happens to equal an earlier count): mode comes back with the tasks
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, CHECKPOINT, 'utf8')
    const packed = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-status', stepIdx: 0, initialNumSteps: 14, transcriptPath: transcript,
    }, deps)
    expect(textsOf(packed).some((m) => m.includes('[workbench-mode]'))).toBe(true)
    expect(textsOf(packed).some((m) => m.includes('/workbench-status'))).toBe(true)
    // a later invocation of the same compaction turn injects nothing: no second bundle, no more wb route
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-status', stepIdx: 1, invocationNum: 1, initialNumSteps: 14, transcriptPath: transcript,
    }, deps)).toEqual({})
    expect(routeCalls).toBe(2)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#2035: an unchanged initialNumSteps alone (no invocationNum) marks a mid-turn call, and the last one seen is persisted', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': 1_700_000_000_000 },
      conversations: {
        'conv-1': {
          lastCheckpointStep: -1,
          lastStepIdx: 1,
          lastInitialNumSteps: 10,
          said: { notes: '', wakeOff: false, coding: 'decide', routes: '', workflows: 'off' },
          tasksSig: '',
          away: false,
        },
      },
    }), 'utf8')
    const deps = makeDeps(home)
    // no invocationNum at all: the same budget as the last call is still this turn's step 1
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-models', stepIdx: 2, initial_num_steps: 10,
    }, deps)).toEqual({})
    expect(existsSync(join(home, 'scout.json'))).toBe(false)

    // a different budget opens a turn: the command runs once and the new budget is kept
    const r = await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-models', stepIdx: 3, initial_num_steps: 12,
    }, deps)
    expect(textsOf(r)).toEqual([SCOUT_NOTE])
    const saved = JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as {
      conversations: Record<string, { lastInitialNumSteps?: number; lastStepIdx?: number }>
    }
    expect(saved.conversations['conv-1']!.lastInitialNumSteps).toBe(12)
    expect(saved.conversations['conv-1']!.lastStepIdx).toBe(3)
    // camelCase reads the same field, and an unchanged one is a later call of the same turn
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-1', lastUserInput: '/workbench-models', stepIdx: 4, initialNumSteps: 12,
    }, deps)).toEqual({})
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('PreInvocation in Workbench mode runs wb scout --if-due when idle and due, injects SCOUT_DUE for the winner, and re-offers 7 days after an unacted offered_at', async () => {
  const home = makeScratch()
  try {
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    let nowMs = 1_800_000_000_000
    const scoutCalls: string[][] = []
    let winner = true
    const deps = makeDeps(home, {
      now: () => nowMs,
      run: async (args) => {
        if (args[0] === 'scout') {
          scoutCalls.push([...args])
          if (!winner) return { ok: false, out: 'not due' }
          writeFileSync(join(home, 'scout.json'), JSON.stringify({ offered_at: nowMs / 1000 }), 'utf8')
          return { ok: true, out: 'the weekly model check is due: ask your driver to run it' }
        }
        return { ok: false, out: '' }
      },
    })

    // Enter Workbench mode on turn 0 (does not offer on initial activation)
    await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: '/workbench', stepIdx: 0, invocationNum: 0, initialNumSteps: 2,
    }, deps)
    expect(scoutCalls).toEqual([])

    // Active task (even another session's) blocks wb scout --if-due
    writeTask(home, 't-busy', { session: 'conv-other', cwd: '/other' }, { phase: 'running' })
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: 'status?', stepIdx: 1, invocationNum: 0, initialNumSteps: 4,
    }, deps)).toEqual({})
    expect(scoutCalls).toEqual([])

    // Clear active task; mid-turn invocation (invocationNum: 1) still skips it
    writeTask(home, 't-busy', { session: 'conv-other', cwd: '/other' }, { phase: 'closed' })
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: 'status?', stepIdx: 2, invocationNum: 1, initialNumSteps: 4,
    }, deps)).toEqual({})
    expect(scoutCalls).toEqual([])

    // Lost race (exit 1): no SCOUT_DUE injected
    winner = false
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: 'next', stepIdx: 3, invocationNum: 0, initialNumSteps: 6,
    }, deps)).toEqual({})
    expect(scoutCalls).toEqual([['scout', '--if-due']])

    // Winner (exit 0): stamps scout.json and injects SCOUT_DUE
    winner = true
    const offered = await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: 'next', stepIdx: 4, invocationNum: 0, initialNumSteps: 8,
    }, deps)
    expect(textsOf(offered)).toEqual([SCOUT_DUE])
    expect(scoutCalls).toEqual([['scout', '--if-due'], ['scout', '--if-due']])

    // Before 7 days pass: scout.json suppresses even calling wb scout --if-due
    nowMs += SCOUT_EVERY_MS - 60_000
    expect(await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: 'next', stepIdx: 5, invocationNum: 0, initialNumSteps: 10,
    }, deps)).toEqual({})
    expect(scoutCalls).toHaveLength(2)

    // 7 days after the unacted offered_at: due again
    nowMs += 60_000
    const reoffered = await handleHook('PreInvocation', {
      conversationId: 'conv-scout', lastUserInput: 'next', stepIdx: 6, invocationNum: 0, initialNumSteps: 12,
    }, deps)
    expect(textsOf(reoffered)).toEqual([SCOUT_DUE])
    expect(scoutCalls).toHaveLength(3)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 10: PreInvocation evaluates away in-process for >6h sessionless directory-owned tasks and chat/switch.json with zero wb chat away subprocesses', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    const other = join(home, 'other')
    mkdirSync(repo, { recursive: true })
    mkdirSync(other, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const t0 = 1_800_000_000_000
    let nowMs = t0 + 7 * 3600_000
    const calls: string[][] = []
    const deps = makeDeps(home, {
      now: () => nowMs,
      run: async (args) => {
        calls.push([...args])
        if (args[0] === 'status') return { ok: true, out: 'no open tasks' }
        return { ok: true, out: '' }
      },
    })

    // Enter Workbench mode cleanly before testing PreInvocation away transitions
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: '/workbench', stepIdx: 0, invocationNum: 0, initialNumSteps: 2,
    }, deps)

    const modes = () => JSON.parse(readFileSync(join(home, 'agy-modes.json'), 'utf8')) as {
      conversations: Record<string, { away: boolean }>
    }

    // >6h with no open tasks -> not away
    writeFileSync(join(home, 'chat', 'away.json'), JSON.stringify({ at: t0 / 1000 }), 'utf8')
    const noTasks = await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 1, invocationNum: 0, initialNumSteps: 4,
    }, deps)
    expect(textsOf(noTasks).some((m) => m.includes(AWAY_NOTE))).toBe(false)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    // >6h with a sessionless directory-owned open task -> away (injects AWAY_NOTE)
    writeTask(home, 'dir-task', { session: '', cwd: repo, repo }, { phase: 'running' })
    const dirOwned = await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 2, invocationNum: 0, initialNumSteps: 6,
    }, deps)
    expect(textsOf(dirOwned).some((m) => m.includes(AWAY_NOTE))).toBe(true)
    expect(modes().conversations['conv-away']!.away).toBe(true)

    // Parked or another directory -> not away
    writeTask(home, 'dir-task', { session: '', cwd: repo, repo }, { phase: 'review', parked: true })
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 3, invocationNum: 0, initialNumSteps: 8,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    writeTask(home, 'dir-task', { session: '', cwd: other, repo: other }, { phase: 'review', parked: false })
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 4, invocationNum: 0, initialNumSteps: 10,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    // >6h: another live agy session's open task in the SAME repo does NOT keep conv-away away,
    // while conv-away's own open task (even in /other) DOES, unless bench: true
    writeTask(home, 'other-conv', { session: 'conv-other', driver: { tool: 'agy' }, cwd: repo, repo }, { phase: 'running' })
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 5, invocationNum: 0, initialNumSteps: 12,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    writeTask(home, 'own-bench', { session: 'conv-away', driver: { tool: 'agy' }, cwd: other, repo: other, bench: true }, { phase: 'running' })
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 6, invocationNum: 0, initialNumSteps: 14,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    writeTask(home, 'own-task', { session: 'conv-away', driver: { tool: 'agy' }, cwd: other, repo: other }, { phase: 'running' })
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 7, invocationNum: 0, initialNumSteps: 16,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(true)

    // chat/switch.json {"on": false, "v": 2} -> not away even <6h
    nowMs = t0 + 10_000
    writeFileSync(join(home, 'chat', 'switch.json'), JSON.stringify({ on: false, v: 2 }), 'utf8')
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 8, invocationNum: 0, initialNumSteps: 18,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    // Legacy chat/switch.json {"on": false} (no v) without chat/port.json -> away; with port.json -> not away
    writeFileSync(join(home, 'chat', 'switch.json'), JSON.stringify({ on: false }), 'utf8')
    const legacyNoPort = await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 9, invocationNum: 0, initialNumSteps: 20,
    }, deps)
    expect(textsOf(legacyNoPort).some((m) => m.includes(AWAY_NOTE))).toBe(true)
    expect(modes().conversations['conv-away']!.away).toBe(true)

    writeFileSync(join(home, 'chat', 'port.json'), JSON.stringify({ port: 8090 }), 'utf8')
    await handleHook('PreInvocation', {
      conversationId: 'conv-away', cwd: repo, lastUserInput: 'check', stepIdx: 10, invocationNum: 0, initialNumSteps: 22,
    }, deps)
    expect(modes().conversations['conv-away']!.away).toBe(false)

    expect(calls.filter((a) => a[0] === 'chat' && a[1] === 'away')).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 7: scoutIfDue uses quietForJobs so recent (<12h) unparked waiting tasks of this session hold it off, while parked/other-session/>12h tasks allow it', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    const other = join(home, 'other')
    mkdirSync(repo, { recursive: true })
    mkdirSync(other, { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    let nowMs = 1_700_000_000_000
    const scoutCalls: string[][] = []
    const deps = makeDeps(home, {
      now: () => nowMs,
      isPidAlive: () => true,
      run: async (args) => {
        if (args[0] === 'scout') {
          scoutCalls.push([...args])
          return { ok: true, out: 'the weekly model check is due: ask your driver' }
        }
        return { ok: false, out: '' }
      },
    })

    // Enter mode
    await handleHook('PreInvocation', {
      conversationId: 'conv-q7', cwd: repo, lastUserInput: '/workbench', stepIdx: 0, invocationNum: 0, initialNumSteps: 2,
    }, deps)

    // 1. Recent (<12h) unparked waiting task of this session -> holds off wb scout --if-due
    const nowS = Math.floor(nowMs / 1000)
    writeTask(home, 't-wait', { session: 'conv-q7', driver: { tool: 'agy' }, repo, cwd: repo }, {
      phase: 'review', parked: false, updated_at: nowS - 1800,
    })
    const held = await handleHook('PreInvocation', {
      conversationId: 'conv-q7', cwd: repo, lastUserInput: 'next', stepIdx: 1, invocationNum: 0, initialNumSteps: 4,
    }, deps)
    expect(scoutCalls).toEqual([])
    expect(textsOf(held).some((m) => m.includes(SCOUT_DUE))).toBe(false)

    // 2. Another session's recent waiting task does NOT hold off wb scout --if-due
    writeTask(home, 't-wait', { session: 'conv-other', driver: { tool: 'agy', pid: 5555 }, repo: other, cwd: other }, {
      phase: 'review', parked: false, updated_at: nowS - 60,
    })
    const otherRes = await handleHook('PreInvocation', {
      conversationId: 'conv-q7', cwd: repo, lastUserInput: 'next', stepIdx: 2, invocationNum: 0, initialNumSteps: 6,
    }, deps)
    expect(scoutCalls).toEqual([['scout', '--if-due']])
    expect(textsOf(otherRes)).toContain(SCOUT_DUE)

    // 3. Parked waiting task of this session does NOT hold it off
    writeTask(home, 't-wait', { session: 'conv-q7', driver: { tool: 'agy' }, repo, cwd: repo }, {
      phase: 'stuck', parked: true, updated_at: nowS - 60,
    })
    const parkedRes = await handleHook('PreInvocation', {
      conversationId: 'conv-q7', cwd: repo, lastUserInput: 'next', stepIdx: 3, invocationNum: 0, initialNumSteps: 8,
    }, deps)
    expect(scoutCalls).toHaveLength(2)
    expect(textsOf(parkedRes)).toContain(SCOUT_DUE)

    // 4. >12h unparked waiting task of this session does NOT hold it off
    writeTask(home, 't-wait', { session: 'conv-q7', driver: { tool: 'agy' }, repo, cwd: repo }, {
      phase: 'failed', parked: false, updated_at: nowS - 13 * 3600,
    })
    const oldRes = await handleHook('PreInvocation', {
      conversationId: 'conv-q7', cwd: repo, lastUserInput: 'next', stepIdx: 4, invocationNum: 0, initialNumSteps: 10,
    }, deps)
    expect(scoutCalls).toHaveLength(3)
    expect(textsOf(oldRes)).toContain(SCOUT_DUE)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 8: Stop queues pendingUpdate in agy-jobs.json, PreInvocation injects it once, stamps update-told.json, and skips if already told', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const nowMs = 1_700_000_000_000
    const modeDeps = makeDeps(home, { now: () => nowMs })
    const nBase = defaultNoticesDeps({ HOME: home, WB_HOME: home })

    // Enter mode first
    await handleHook('PreInvocation', {
      conversationId: 'conv-upd', cwd: repo, lastUserInput: '/workbench', stepIdx: 0, invocationNum: 0, initialNumSteps: 2,
    }, modeDeps)

    // 1. Stop's runIdleJobsIfDue queues pendingUpdate and leaves update-told.json absent
    await runIdleJobsIfDue(home, 'conv-upd', repo, {
      ...nBase,
      home,
      userHome: home,
      now: () => nowMs,
      run: async (args) => (args[0] === 'update'
        ? { code: 0, out: 'update available 2.6.8-1', err: '' }
        : { code: 0, out: '', err: '' }),
    })
    expect(existsSync(join(home, 'update-told.json'))).toBe(false)
    expect(JSON.parse(readFileSync(join(home, 'agy-jobs.json'), 'utf8')).pendingUpdate).toBe('update available 2.6.8-1')

    // 2. Next PreInvocation in Workbench mode surfaces [workbench] update available ..., stamps update-told.json, and clears pendingUpdate
    const surfaced = await handleHook('PreInvocation', {
      conversationId: 'conv-upd', cwd: repo, lastUserInput: 'continue', stepIdx: 1, invocationNum: 0, initialNumSteps: 4,
    }, modeDeps)
    expect(textsOf(surfaced)).toEqual(['[workbench] update available 2.6.8-1'])
    const told = JSON.parse(readFileSync(join(home, 'update-told.json'), 'utf8')) as { said: string; at: number }
    expect(told.said).toBe('update available 2.6.8-1')
    expect(JSON.parse(readFileSync(join(home, 'agy-jobs.json'), 'utf8')).pendingUpdate).toBeUndefined()

    // 3. Subsequent turn does not repeat it
    const nextTurn = await handleHook('PreInvocation', {
      conversationId: 'conv-upd', cwd: repo, lastUserInput: 'next', stepIdx: 2, invocationNum: 0, initialNumSteps: 6,
    }, modeDeps)
    expect(nextTurn).toEqual({})

    // 4. If another host (Claude Code / OpenCode) already stamped update-told.json with the same line before PreInvocation, PreInvocation clears pendingUpdate without re-injecting
    const curJobs = JSON.parse(readFileSync(join(home, 'agy-jobs.json'), 'utf8')) as Record<string, unknown>
    writeFileSync(join(home, 'agy-jobs.json'), JSON.stringify({ ...curJobs, pendingUpdate: 'update available 2.6.8-1' }), 'utf8')
    const dupTurn = await handleHook('PreInvocation', {
      conversationId: 'conv-upd', cwd: repo, lastUserInput: 'again', stepIdx: 3, invocationNum: 0, initialNumSteps: 8,
    }, modeDeps)
    expect(dupTurn).toEqual({})
    expect(JSON.parse(readFileSync(join(home, 'agy-jobs.json'), 'utf8')).pendingUpdate).toBeUndefined()
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 11: PreInvocation openTasks and sessionAway adopt dead agy PID tasks in the same repo, never live ones or other drivers', async () => {
  const home = makeScratch()
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    const nowMs = 1_700_000_000_000
    const ts = Math.floor(nowMs / 1000) - 5
    const mach = localMachine()

    writeTask(home, 't-dead-agy', {
      session: 'conv-old', driver: { tool: 'agy', pid: 41111, machine: mach }, repo, cwd: repo,
    }, { phase: 'review', updated_at: ts })
    writeTask(home, 't-live-agy', {
      session: 'conv-live', driver: { tool: 'agy', pid: 42222, machine: mach }, repo, cwd: repo,
    }, { phase: 'review', updated_at: ts })
    writeTask(home, 't-dead-oc', {
      session: 'ses-oc', driver: { tool: 'opencode', pid: 41112 }, repo, cwd: repo,
    }, { phase: 'review', updated_at: ts })
    writeFileSync(join(home, 'chat', 'away.json'), JSON.stringify({ at: ts }), 'utf8')

    const deps = makeDeps(home, {
      now: () => nowMs,
      machine: mach,
      isPidAlive: (pid) => pid === 42222,
      run: async (args) => (args[0] === 'status' ? { ok: true, out: 't-dead-agy  review' } : { ok: false, out: '' }),
    })

    const out = await handleHook('PreInvocation', {
      conversationId: 'conv-new', cwd: repo, lastUserInput: '/workbench', stepIdx: 0, invocationNum: 0, initialNumSteps: 2,
    }, deps)
    const msgs = textsOf(out)
    expect(msgs.some((m) => m.includes('t-dead-agy'))).toBe(true)
    expect(msgs.some((m) => m.includes(AWAY_NOTE))).toBe(true)
    expect(msgs.some((m) => m.includes('t-live-agy') || m.includes('t-dead-oc'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

