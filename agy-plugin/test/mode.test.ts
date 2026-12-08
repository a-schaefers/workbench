import { expect, test } from 'bun:test'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { AGY as SAY } from '../../mod/hooks/story.ts'
import { runCli } from '../cli.ts'
import {
  CODING_DECIDE,
  CODING_RULES,
  WORKFLOWS_OFF,
  WORKFLOWS_RULE,
  defaultDeps,
  handleHook,
  latestCheckpointStep,
  type ModeDeps,
} from '../mode.ts'

const FIXTURE = fileURLToPath(new URL('./fixtures/compact_transcript.jsonl', import.meta.url))
const FIXTURE_LINES = readFileSync(FIXTURE, 'utf8').trimEnd().split('\n')

function makeScratch(): string {
  const base = process.env.TMPDIR || '/tmp'
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, 'wb-agy-mode-'))
}

function makeDeps(home: string, opts?: {
  now?: () => number
  env?: Record<string, string | undefined>
  run?: ModeDeps['run']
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
  }
}

const textsOf = (out: { injectSteps?: readonly { systemMessage: { systemMessage: string } }[] }): string[] =>
  (out.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)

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
