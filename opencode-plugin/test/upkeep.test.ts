import { expect, test } from 'bun:test'
import * as core from '../../mod/hooks/core.ts'
import { ChatLane, compactAsks, lane } from '../chat.ts'
import { autoCeiling, AWAY_NOTE, blocksOf, EVENTS, CODING_RULES, KEEP_ON_COMPACT, MODE_NOTE, openListed, openRuns, openTasks, promptTokens, REPORT_BACKOFF_MS,
  REPORT_RETRY_MS, REPORT_TRIES, ROUTES_NOTE, routesSaid, Upkeep,
  TASKS_NOTE, upkeep, WAKE_OFF_NOTE, WORKFLOWS_RULE, type Io, type UpkeepHost } from '../upkeep.ts'
import { CLAUDE_CODE, OPENCODE } from '../../mod/hooks/story.ts'

// The driver's conversation kept (#1315), against an in-memory WB_HOME, a fake wb and a fake
// session API: `BUN_BE_BUN=1 opencode test opencode-plugin/test/upkeep.test.ts`.

const HOME = '/state'
// phases from the kernel's tables, never spelled here (scripts/kernel.py phase_literals): one under
// way, one waiting on the driver, one closed
const RUNNING = [...core.ACTIVE].find(p => core.phaseOf({ phase: p, parked: false }).running)!
const WAITING = [...core.NEEDS].find(p => !core.ACTIVE.has(p) && core.phaseOf({ phase: p, parked: false }).waits)!
const CLOSED = [...core.CLOSED][0]!

function world(files: Record<string, string>, outs: Record<string, string> = {}, env: Record<string, string> = {}) {
  const ran: { args: readonly string[]; session?: string; cwd?: string }[] = []
  const io: Io = {
    read: (p) => files[p],
    list: (dir) => [...new Set(Object.keys(files).filter(p => p.startsWith(dir + '/')).map(p => p.slice(dir.length + 1).split('/')[0]!))],
    run: async (args, opts) => { ran.push({ args, ...opts }); return { ok: true, out: outs[args.join(' ')] ?? '' } },
    env: { HOME: '/h', ...env },
    now: () => 1_000_000,
  }
  return { io, ran, files }
}

const task = (files: Record<string, string>, name: string, phase: string, session = 's1') => {
  files[`${HOME}/tasks/${name}/status.json`] = JSON.stringify({ phase })
  files[`${HOME}/tasks/${name}/task.json`] = JSON.stringify({ name, session })
}

function entriesHost(list: { key: string; value: unknown }[] = []) {
  const calls: string[] = []
  const compacted: string[] = []
  const values: Record<string, string> = {}   // each key's whole text, as last put
  const host = {
    options: {},
    session: {
      hook: async () => ({ dispose: async () => {} }),
      compact: async ({ sessionID }: { sessionID: string }) => { compacted.push(sessionID) },
      instructions: { entry: {
        list: async () => ({ data: list }),
        put: async ({ key, value }: { key: string; value: string }) => { calls.push(`put ${key}: ${value.split('\n')[0]}`); values[key] = value },
        remove: async ({ key }: { key: string }) => { calls.push(`remove ${key}`) },
      } },
    },
    event: { subscribe: async function* () {} },
    model: { list: async () => ({ data: [{ providerID: 'p', id: 'm', limit: { context: 100_000, output: 8_000 } },
      { providerID: 'p', id: 'm64', limit: { context: 65_536, output: 8_000 } }] }) },
  }
  return { host: host as unknown as UpkeepHost, calls, compacted, values }
}

function rules(files: Record<string, string>) {
  files[`${HOME}/notes.md`] = 'Always run the tests.\n'
  files[`${HOME}/coding.json`] = JSON.stringify({ mode: 'only' })
  files[`${HOME}/workflows.json`] = JSON.stringify({ deepmode: 'on' })
  files['/h/.config/workbench/routes.json'] = JSON.stringify({ roles: { significant: { via: 'api', api: 'p/m' } } })
}

test("a Workbench session's entries are the kernel's blocks under the mod's names, each put once", async () => {
  const w = world({}, { route: 'significant  API p/m', status: 't1  running' })
  rules(w.files)
  task(w.files, 't1', RUNNING)
  task(w.files, 't2', RUNNING, 's2') // another session's: never this one's
  const { host, calls } = entriesHost([{ key: 'workbench-routes', value: 'stale' }, { key: 'someone-else', value: 'x' }])
  const u = new Upkeep(core, host, w.io, HOME)
  u.setAgent(u.sess('s1'), 'workbench')
  await u.refresh('s1')
  // tellPlan's order, the mod's block names (SKILL.md names them); a stale one of ours replaced,
  // another plugin's left alone
  expect(calls.map(c => c.slice(0, c.indexOf(':')))).toEqual(['put workbench-mode', 'put claude-coding', 'put user-notes',
    'put dynamic-workflows', 'put workbench-routes', 'put workbench'])
  const said = new Map(u.sess('s1').put)
  expect(said.get('workbench-mode')).toBe(MODE_NOTE)
  expect(said.get('claude-coding')).toBe(CODING_RULES.only)
  expect(said.get('user-notes')).toBe("The user's delegation notes (`wb notes`):\nAlways run the tests.")
  expect(said.get('dynamic-workflows')).toBe(WORKFLOWS_RULE)
  expect(said.get('workbench-routes')!.split('\n').slice(0, 2)).toEqual(["Roles (the user's, `wb route`):", 'significant  API p/m'])
  expect(said.get('workbench')!.split('\n').slice(0, 2)).toEqual(['Tasks delegated to agents with wb (your Workbench instructions) are open:', 't1  running'])
  expect(said.has('someone-else')).toBe(false) // never ours to list, put or remove
  // wb status ran as the session; nothing again while nothing changed
  expect(w.ran.filter(r => r.args[0] === 'status')).toEqual([{ args: ['status'], session: 's1', cwd: '' }])
  calls.length = 0
  await u.refresh('s1')
  expect(calls).toEqual([])
  expect(w.ran.filter(r => r.args[0] === 'status').length).toBe(1) // read again only when its tasks change
  // with the entries API, the requests carry none of it themselves: OpenCode sends the entries
  const system: { type: 'text'; text: string }[] = []
  await u.context({ sessionID: 's1', agent: 'workbench', system })
  expect(system).toEqual([])
})

test("switching away from the Workbench agent drops the mode's blocks, and nothing open drops the rest", async () => {
  const w = world({}, { route: 'significant  API p/m', status: 't1  running' })
  rules(w.files)
  task(w.files, 't1', RUNNING)
  const { host, calls } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  u.setAgent(u.sess('s1'), 'workbench')
  await u.refresh('s1')
  calls.length = 0
  // OpenCode says the removal to the model itself ("… no longer applies"): the mod's midway row
  await u.event({ type: 'session.agent.selected', data: { sessionID: 's1', agent: 'build' } })
  expect(calls).toEqual(['remove workbench-mode', 'remove user-notes'])
  calls.length = 0
  task(w.files, 't1', CLOSED)
  await u.refresh('s1')
  expect(calls.sort()).toEqual(['remove claude-coding', 'remove dynamic-workflows', 'remove workbench', 'remove workbench-routes'])
})

test('a switch to the Workbench agent puts its blocks before the session makes a request', async () => {
  const w = world({})
  const { host, calls } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  await u.event({ type: 'session.agent.selected', data: { sessionID: 's5', agent: 'build' } })
  expect(calls).toEqual([]) // a session no hook named, on another agent: not this part's
  await u.event({ type: 'session.agent.selected', data: { sessionID: 's5', agent: 'workbench' } })
  expect(calls).toEqual([`put workbench-mode: ${MODE_NOTE}`])
})

test('the blocks follow the kernel: no roles block without an API role, the default coding said by nothing', () => {
  const want = { notes: '', wakeOff: false, coding: 'decide', routes: '', workflows: 'off' }
  expect(blocksOf(core, want, true, '', '').map(b => b[0])).toEqual(['workbench-mode'])
  expect(blocksOf(core, want, false, '', '')).toEqual([])
  expect(blocksOf(core, { ...want, coding: 'ask' }, false, '', 't1').map(b => b[0])).toEqual(['claude-coding', 'workbench'])
})

test('Orchestrator only: while subagents are paused the solo rule replaces the delegation rules, and they come back with its end', async () => {
  // the Agents switch's fourth stop (2026-12-07): subagents.json, its end judged by the clock (modeline.ts soloOf)
  const w = world({}, { route: 'significant  API p/m', status: 't1  running' })
  rules(w.files)
  task(w.files, 't1', RUNNING)
  w.files[`${HOME}/subagents.json`] = JSON.stringify({ paused: true, until: 1000 + 3600, said: 'until 09:00' })
  const { host } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  u.setAgent(u.sess('s1'), 'workbench')
  await u.refresh('s1')
  const said = new Map(u.sess('s1').put)
  expect([...said.keys()]).toEqual(['workbench-mode', 'user-notes', 'workbench'])   // no coding rule, workflows or roles
  expect(said.get('workbench-mode')).toBe(`Subagents are paused until 09:00. ${OPENCODE['solo.rule']}`)
  // a session not delegating, with a task open, is told it too
  const v = new Upkeep(core, entriesHost().host, w.io, HOME)
  await v.refresh('s1')
  expect(new Map(v.sess('s1').put).get('workbench-mode')).toBe(`Subagents are paused until 09:00. ${OPENCODE['solo.rule']}`)
  // its time read past: the rules as before, nothing written
  w.files[`${HOME}/subagents.json`] = JSON.stringify({ paused: true, until: 1000, said: 'until 09:00' })
  await u.refresh('s1')
  const back = new Map(u.sess('s1').put)
  expect(back.get('workbench-mode')).toBe(MODE_NOTE)
  expect([...back.keys()].sort()).toEqual(['claude-coding', 'dynamic-workflows', 'user-notes', 'workbench', 'workbench-mode', 'workbench-routes'])
})

test('#1515: the open-tasks note follows a task with wb wait, never a bare wb watch, in the mod\'s words', () => {
  // wb watch follows a task until it closes: a driver that ran it on a task at review waited out
  // its shell's timeout. wb wait ends when the task needs the driver
  const note = TASKS_NOTE('t1   review')
  expect(note.includes('`wb wait <name>`')).toBe(true)
  expect(note.includes('`wb watch <name>`')).toBe(false)
  expect(note.endsWith(`\n${CLAUDE_CODE['tasks.pickup']}`)).toBe(true) // the mod's block ends with the same line
})

test('#1491: a run waiting at review with no task open is said in the workbench entry, its lines alone', async () => {
  // wb status prints a run's lines after `no open tasks`: dropping the whole text, and asking wb
  // status only with a task open, hid a run done overnight (a scheduled flow's) from the session
  const status = 'no open tasks (wb status --all shows closed ones)\nrun aud · flow triage · review · $0 of $0\n  why: its final stage is Claude\'s'
  const w = world({}, { status })
  w.files[`${HOME}/runs/aud/status.json`] = JSON.stringify({ phase: WAITING })
  w.files[`${HOME}/runs/old/status.json`] = JSON.stringify({ phase: 'closed' })
  const { host } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  await u.refresh('s1')
  const said = u.sess('s1').put?.get('workbench') ?? ''
  expect(said.split('\n').slice(1, 3)).toEqual(['run aud · flow triage · review · $0 of $0', "  why: its final stage is Claude's"])
  expect(said.includes('no open tasks')).toBe(false)
  expect(openRuns(w.io, HOME)).toEqual([`aud:${WAITING}`])            // a closed run is nothing open
  // nothing open in wb's answer (another session's run): no entry
  const quiet = world({}, { status: 'no open tasks (wb status --all shows closed ones)' })
  quiet.files[`${HOME}/runs/aud/status.json`] = JSON.stringify({ phase: WAITING })
  const v = new Upkeep(core, entriesHost().host, quiet.io, HOME)
  await v.refresh('s1')
  expect(v.sess('s1').put?.has('workbench') ?? false).toBe(false)
})

test('#1705: with no task open, the owed line is kept, so the session still knows a web chat message waits on it', () => {
  const owed = 'owed: 1800000000000-abc123 (agent hermes): answer each with `wb chat reply --to <id>` (wb chat owed lists them)'
  expect(openListed(`no open tasks (wb status --all shows closed ones)\n${owed}`)).toBe(owed)
  expect(openListed('no open tasks (wb status --all shows closed ones)\nrun aud · review\n' + owed)).toBe(`run aud · review\n${owed}`)
  expect(openListed('no open tasks (wb status --all shows closed ones)')).toBe('')
})

test("without OpenCode's entries API the blocks go into the session's own requests' system prompt", async () => {
  const w = world({}, { route: 'significant  API p/m' })
  rules(w.files)
  const { host } = entriesHost()
  delete (host.session as { instructions?: unknown }).instructions
  const u = new Upkeep(core, host, w.io, HOME)
  const system: { type: 'text'; text: string }[] = []
  await u.context({ sessionID: 's1', agent: 'workbench', system })
  expect(system.map(p => p.text.split('\n')[0])).toEqual(['<context key="workbench-mode">', '<context key="claude-coding">',
    '<context key="user-notes">', '<context key="dynamic-workflows">', '<context key="workbench-routes">'])
  const other: { type: 'text'; text: string }[] = []
  await u.context({ sessionID: 's2', agent: 'build', system: other })
  expect(other).toEqual([])
})

test("the web-chat block is the session's while away in-process, and goes when they are back", async () => {
  const w = world({})
  const { host, calls } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  u.setAgent(u.sess('s1'), 'workbench')
  await u.refresh('s1')
  // no time in chat/away.json: never away, and no wb run to learn it
  expect(w.ran.filter(r => r.args[0] === 'chat')).toEqual([])
  expect(u.sess('s1').put!.has('web-chat')).toBe(false)
  w.files[`${HOME}/chat/away.json`] = JSON.stringify({ at: 999, by: 's1' })
  calls.length = 0
  await u.refresh('s1')
  expect(calls).toEqual([`put web-chat: ${AWAY_NOTE}`]) // OpenCode says the new context at the next step
  expect(AWAY_NOTE.includes('workbench_chat_reply')).toBe(true) // the tool's name as the model sees it
  expect(w.ran.filter(r => r.args[0] === 'chat')).toEqual([]) // evaluated in-process: zero wb chat away subprocesses
  // the user typed in the terminal (chat.ts's `wb chat back`): the entry goes ("… no longer applies")
  w.files[`${HOME}/chat/away.json`] = JSON.stringify({ at: 0 })
  calls.length = 0
  await u.refresh('s1')
  expect(calls).toEqual(['remove web-chat'])
  // chat off (switch.json {"on": false, "v": 2}): no block either, zero wb chat away subprocesses
  w.files[`${HOME}/chat/away.json`] = JSON.stringify({ at: 999 })
  w.files[`${HOME}/chat/switch.json`] = JSON.stringify({ on: false, v: 2 })
  const here = world({ ...w.files })
  const v = new Upkeep(core, entriesHost().host, here.io, HOME)
  v.setAgent(v.sess('s1'), 'workbench')
  await v.refresh('s1')
  expect(v.sess('s1').put!.has('web-chat')).toBe(false)
  expect(here.ran.filter(r => r.args[0] === 'chat')).toEqual([])
  // a session out of the mode with nothing open isn't Workbench's to tell: no block, no wb run
  const other = world({ [`${HOME}/chat/away.json`]: JSON.stringify({ at: 999 }) })
  const o = new Upkeep(core, entriesHost().host, other.io, HOME)
  o.setAgent(o.sess('s3'), 'build')
  await o.refresh('s3')
  expect([o.sess('s3').put!.size, other.ran.length]).toEqual([0, 0])
})

test('a prompt the user typed is them back at the terminal: that turn gets no web-chat block, a web message\'s does', async () => {
  const w = world({ [`${HOME}/chat/away.json`]: JSON.stringify({ at: 999 }) })
  const { host, calls } = entriesHost()
  const hooks = new Map<string, (e: unknown) => unknown>()
  ;(host.session as { hook: unknown }).hook = async (name: string, cb: (e: unknown) => unknown) => {
    hooks.set(name, cb)
    return { dispose: async () => {} }
  }
  ;(host.session as { get: unknown }).get = async () => ({ data: { agent: 'workbench', location: { directory: '/r' } } })
  ;(host as { options: unknown }).options = { env: { WB_HOME: HOME } }
  const stop = await upkeep(host, core, w.io)
  // chat.ts's own delivery (its metadata): the user is still away
  await hooks.get('prompt')!({ sessionID: 's1', prompt: { text: '[web chat] hi' }, metadata: { source: 'workbench.chat' } })
  expect(calls.includes(`put web-chat: ${AWAY_NOTE}`)).toBe(true)
  // typed in the terminal: away.json may still have its time (chat.ts's `wb chat back` runs beside
  // this hook, not before it), and the block goes before the turn all the same
  calls.length = 0
  await hooks.get('prompt')!({ sessionID: 's1', prompt: { text: 'carry on' } })
  expect(calls).toEqual(['remove web-chat'])
  await stop!()
})

// #1492 (2026-11-26): `back` asked whether a TUI showed the session, but the TUI shows a new
// session only after its first prompt, so a user back from the phone typing in a new session got
// the away block telling the driver to answer on the phone
test('a prompt typed in a new session no TUI has shown yet, with the chat lane up, gets no web-chat block', async () => {
  const w = world({ [`${HOME}/chat/away.json`]: JSON.stringify({ at: 999 }) })
  const { host, calls } = entriesHost()
  const hooks = new Map<string, (e: unknown) => unknown>()
  ;(host.session as { hook: unknown }).hook = async (name: string, cb: (e: unknown) => unknown) => {
    hooks.set(name, cb)
    return { dispose: async () => {} }
  }
  ;(host.session as { get: unknown }).get = async () => ({ data: { agent: 'workbench', location: { directory: '/r' } } })
  ;(host as { options: unknown }).options = { env: { WB_HOME: HOME } }
  // the lane chat() always makes on this server, which no TUI has told of ses_new
  lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME }))
  try {
    const stop = await upkeep(host, core, w.io)
    await hooks.get('prompt')!({ sessionID: 'ses_new', prompt: { text: 'carry on' } })
    expect(calls.filter(c => c.startsWith('put ')).map(c => c.slice(0, c.indexOf(':')))).toEqual(['put workbench-mode'])
    await stop!()
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

test("the workbench-wake block says wakes are off while the plugin's wake option is off, in the mode or with a task open", async () => {
  const w = world({}, { status: 't1  running' })
  const { host, calls } = entriesHost()
  ;(host as { options: unknown }).options = { wake: 'off' }
  const u = new Upkeep(core, host, w.io, HOME)
  u.setAgent(u.sess('s1'), 'build')
  await u.refresh('s1')
  expect(calls).toEqual([]) // out of the mode with nothing open: nothing to say
  task(w.files, 't1', RUNNING)
  await u.refresh('s1')
  expect(calls).toEqual([`put workbench-wake: ${WAKE_OFF_NOTE}`, 'put workbench: Tasks delegated to agents with wb (your Workbench instructions) are open:'])
  const on = world({}, {})
  const v = new Upkeep(core, entriesHost().host, on.io, HOME)
  v.setAgent(v.sess('s1'), 'workbench')
  await v.refresh('s1')
  expect(v.sess('s1').put!.has('workbench-wake')).toBe(false) // wakes on (no option): no block
})

// a session in the mode, its first step's prompt `first` long (the fixed prompt: 1K unless
// given), its task t1 open at one look and closed at the next, the last step's prompt `tokens`
// long, on a 100K window (OpenCode compacts by itself at 84K)
async function boundary(tokens: number, opts: { env?: Record<string, string>; agent?: string; also?: string; model?: string; first?: number } = {}) {
  const w = world({}, {}, opts.env)
  task(w.files, 't1', RUNNING)
  if (opts.also) task(w.files, 't9', opts.also)
  const { host, compacted } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  await u.context({ sessionID: 's1', agent: opts.agent ?? 'workbench', model: { providerID: 'p', id: opts.model ?? 'm' }, system: [] })
  await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
  await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: opts.first ?? 1_000 } } })
  await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
  expect(compacted).toEqual([]) // nothing closed yet
  task(w.files, 't1', CLOSED)
  await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
  await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: tokens - 20_000, output: 900, reasoning: 0, cache: { read: 20_000, write: 0 } } } })
  await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
  const first = [...compacted]
  await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } }) // checked once
  return { first, compacted }
}

test("a task closing compacts the Workbench session once it is halfway to OpenCode's own compaction", async () => {
  expect(autoCeiling(100_000)).toBe(84_000)
  expect(promptTokens({ input: 1, output: 5, cache: { read: 2, write: 3 } })).toBe(6)
  // halfway from the 1K first step to 84K: 42.5K
  const past = await boundary(43_000)
  expect(past.first).toEqual(['s1'])
  expect(past.compacted).toEqual(['s1'])
  expect((await boundary(42_000)).compacted).toEqual([])
})

// #1569 (2026-11-26): a 64K OpenCode driver (the fit note's) compacted at every task close: its
// fixed prompt, the procedure and OpenCode's own (about 28K), was over half of its 49.5K
// compaction point, and each compaction freed about 2K
test('the boundary compaction of a 64K OpenCode driver waits for its conversation, not its fixed prompt (#1569)', async () => {
  const ceiling = autoCeiling(65_536)
  expect(ceiling).toBe(49_536)
  const at = (last: number) => boundary(last, { model: 'm64', first: 28_000 })
  expect((await at(30_700)).compacted).toEqual([])
  expect((await at(28_000 + 0.5 * (ceiling - 28_000) + 1)).compacted).toEqual(['s1'])
  // a first step over the compaction point (#1487's band): OpenCode compacts every request itself
  expect((await boundary(80_000, { model: 'm64', first: 50_000 })).compacted).toEqual([])
})

test('after a compaction the boundary is measured from the first step that follows it (#1569)', async () => {
  const w = world({})
  task(w.files, 't1', RUNNING)
  const { host, compacted } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  const step = async (input: number) => {
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input } } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
  }
  await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
  await step(1_000)
  await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1' } }) // OpenCode's own, say
  await step(30_000) // the summary and the fixed prompt: the new floor
  task(w.files, 't1', CLOSED)
  await step(50_000) // 20K past the floor, under half of the 54K left: measured from 1K it would compact
  expect(compacted).toEqual([])
})

// #1578 (2026-11-26): the TUI opens on Build, so a session's first step was often Build's 10K
// prompt, and #1569's floor stayed there after /workbench: the boundary compaction came about
// 10K early and freed about 2K
test('a session that began on Build is measured from its first Workbench step (#1578)', async () => {
  const fromBuild = async (last: number) => {
    const w = world({})
    task(w.files, 't1', RUNNING)
    const { host, compacted } = entriesHost()
    const u = new Upkeep(core, host, w.io, HOME)
    const step = async (agent: string, input: number) => {
      await u.context({ sessionID: 's1', agent, model: { providerID: 'p', id: 'm64' }, system: [] })
      await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
      await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input } } })
      await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    }
    await step('build', 10_300)
    await step('workbench', 28_100)
    task(w.files, 't1', CLOSED)
    await step('workbench', last)
    return { compacted, floor: u.sess('s1').floor }
  }
  expect(await fromBuild(30_200)).toEqual({ compacted: [], floor: 28_100 })
  expect((await fromBuild(28_100 + 0.5 * (autoCeiling(65_536) - 28_100) + 1)).compacted).toEqual(['s1'])
})

test('the boundary compaction follows WB_COMPACT_AT, waits for every task waiting on the driver, and is the mode\'s alone', async () => {
  expect((await boundary(2_000, { env: { WB_COMPACT_AT: '1' } })).first).toEqual(['s1'])
  expect((await boundary(80_000, { env: { WB_COMPACT_AT: '0' } })).compacted).toEqual([])
  expect((await boundary(80_000, { also: WAITING })).compacted).toEqual([])
  expect((await boundary(80_000, { agent: 'build' })).compacted).toEqual([])
  // a model whose window OpenCode doesn't list: never compacted early, as OpenCode never compacts it
  expect((await boundary(80_000, { model: 'unlisted' })).compacted).toEqual([])
})

test('a compaction of a session that delegated, with a task of its own open, is told what to keep, once', async () => {
  const w = world({})
  task(w.files, 't1', RUNNING)
  const { host } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  const system: { type: 'text'; text: string }[] = []
  u.setAgent(u.sess('s1'), 'build')
  u.compaction({ sessionID: 's1', system })
  expect(system).toEqual([]) // a session never in the mode here
  u.setAgent(u.sess('s1'), 'workbench')
  u.compaction({ sessionID: 's1', system })
  u.compaction({ sessionID: 's1', system })
  expect(system).toEqual([{ type: 'text', text: KEEP_ON_COMPACT }])
  task(w.files, 't1', CLOSED)
  const none: { type: 'text'; text: string }[] = []
  u.compaction({ sessionID: 's1', system: none })
  expect(none).toEqual([])
})

test('the boundary compaction after the last task closed is told what to keep, once, and a later one without a task is not', async () => {
  const w = world({})
  task(w.files, 't1', RUNNING)
  const { host } = entriesHost()
  const systems: string[][] = []
  const u = new Upkeep(core, host, w.io, HOME)
  // OpenCode runs every compaction request through the `compaction` hook (core/src/session/model-request.ts)
  const compact = (sessionID: string) => {
    const system: { type: 'text'; text: string }[] = []
    u.compaction({ sessionID, system })
    systems.push(system.map(p => p.text))
  }
  ;(host.session as { compact: unknown }).compact = async ({ sessionID }: { sessionID: string }) => {
    compact(sessionID)
    await u.event({ type: 'session.compaction.ended', data: { sessionID } })
  }
  await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
  await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 1_000 } } })
  await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
  task(w.files, 't1', CLOSED)
  await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 60_000 } } })
  await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
  expect(systems).toEqual([[KEEP_ON_COMPACT]])
  compact('s1') // the user's own /compact afterwards, nothing open: as before, nothing added
  expect(systems[1]).toEqual([])
})

test("the roles block is said for any setup but the plain default, a GPU-only one too, as the mod's", async () => {
  expect(routesSaid(undefined)).toBe(false)
  expect(routesSaid('{}')).toBe(false)
  expect(routesSaid(JSON.stringify({ roles: { trivial: { via: 'gpu', gpu: 'auto', thinking: 'off' } } }))).toBe(false)
  expect(routesSaid(JSON.stringify({ roles: { trivial: { thinking: 'on' } } }))).toBe(true)
  expect(routesSaid(JSON.stringify({ day_usd: 2 }))).toBe(true)
  expect(routesSaid('{not json')).toBe(true)
  const w = world({}, { route: 'trivial  GPU g/pinned' })
  w.files['/h/.config/workbench/routes.json'] = JSON.stringify({ roles: { trivial: { gpu: 'g/pinned' } } })
  const { host, calls } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  await u.context({ sessionID: 's1', agent: 'workbench', system: [] })
  expect(calls.includes("put workbench-routes: Roles (the user's, `wb route`):")).toBe(true)
})

test("the roles block is said for a role picked by its Used for or Skills on the GPU's automatic model, as wb route says it (#1652)", async () => {
  // 2026-11-28: a user's own role, a rewritten Used for, Skills Mine or a generator, all on the
  // plain GPU default, read as plain, so the OpenCode driver was told no roles to pick from
  for (const row of [{ custom: true, label: 'Sound effects', about: 'short sound effects' }, { custom: true, label: 'Sfx' },
    { about: 'renames' }, { skills_mode: 'mine', skills: ['house-style'] }, { generator: 'image:sketch' }])
    expect([row, routesSaid(JSON.stringify({ roles: { sfx: { via: 'gpu', ...row } } }))]).toEqual([row, true])
  expect(routesSaid(JSON.stringify({ roles: { trivial: { skills_mode: 'auto' } } }))).toBe(false)
  const said = 'sfx          GPU (the router picks)\n             used for: short sound effects'
  const w = world({}, { route: said })
  w.files['/h/.config/workbench/routes.json'] = JSON.stringify({ roles: { sfx: { via: 'gpu', custom: true, label: 'Sound effects', about: 'short sound effects' } } })
  const { host, values } = entriesHost()
  const u = new Upkeep(core, host, w.io, HOME)
  await u.context({ sessionID: 's1', agent: 'workbench', system: [] })
  expect(values['workbench-routes']?.startsWith("Roles (the user's, `wb route`):\n" + said + '\nPick each task\'s role (--role) by its "used for"')).toBe(true)
})

test('the roles\' note lets the driver run the --learned changes wb prints, and no other change of its own (#1733)', () => {
  // #1733's second review: it once said "never on your own initiative" beside the skill's exception,
  // so the driver only recommended the changes wb route seen and wb route learn print
  const note = ROUTES_NOTE('trivial  GPU (the router picks)')
  expect(note.includes('never on your own initiative')).toBe(false)
  expect(note.includes('on your own only the --learned changes `wb route seen` and `wb route learn` print')).toBe(true)
  expect(note.includes('when the user asks (their words are the yes)')).toBe(true)
})

test("a session's open tasks are those wb start recorded for it, active or waiting on it, never a bench replay", () => {
  const w = world({})
  task(w.files, 'a', RUNNING)
  task(w.files, 'b', WAITING)
  task(w.files, 'c', CLOSED)
  task(w.files, 'd', RUNNING, 's2')
  w.files[`${HOME}/tasks/e/status.json`] = JSON.stringify({ phase: RUNNING })
  w.files[`${HOME}/tasks/e/task.json`] = JSON.stringify({ name: 'e', session: 's1', bench: true })
  expect(openTasks(core, w.io, HOME, 's1').map(t => t.name)).toEqual(['a', 'b'])
})

test('a task that records no session is the open task of a session near it by directory, never one elsewhere or in ~ (#1493)', () => {
  // a `wb start` typed in a terminal, or a scheduled flow's: notices.ts wakes the session in its
  // repo for it, and the session's context names it (wb status as the session, in its directory)
  const w = world({})
  task(w.files, 'mine', RUNNING)
  w.files[`${HOME}/tasks/t9/status.json`] = JSON.stringify({ phase: WAITING })
  w.files[`${HOME}/tasks/t9/task.json`] = JSON.stringify({ name: 't9', cwd: '/src/app', repo: '/src/app' })
  const at = (dir: string) => openTasks(core, w.io, HOME, 's1', { dir, home: '/home/u', fold: false }).map(t => t.name)
  expect(at('/src/app/web')).toEqual(['mine', 't9'])
  expect(at('/src/other')).toEqual(['mine'])
  expect(at('/home/u')).toEqual(['mine'])
  expect(openTasks(core, w.io, HOME, 's1').map(t => t.name)).toEqual(['mine'])
})

test('the setup takes the kernel from the membrane and registers the prompt, context and compaction hooks', async () => {
  const hooks: string[] = []
  const stop = await upkeep({
    options: {},
    session: { hook: async (name: string) => { hooks.push(name); return { dispose: async () => {} } } },
    event: { subscribe: async function* () {} },
  } as unknown as UpkeepHost)
  expect(hooks).toEqual(['prompt', 'context', 'compaction'])
  await stop!()
  // a server without the session hooks or the event stream: nothing
  expect(await upkeep({ options: {} } as unknown as UpkeepHost)).toBeUndefined()
})

// A conversation's controls (2026-12-05): GET /api/usage and /api/mode read what the plugin reports
test('a conversation of the chat\'s reports its context, its agent and the primary agents once each change, and another session never', async () => {
  const w = world({})
  const { host } = entriesHost()
  ;(host as { agent: unknown }).agent = { list: async () => ({ data: [
    { id: 'build', mode: 'primary', hidden: false }, { id: 'plan', mode: 'primary', hidden: false },
    { id: 'workbench', mode: 'all', hidden: false }, { id: 'explore', mode: 'subagent', hidden: false },
    { id: 'title', mode: 'primary', hidden: true }, { id: 'wb-code', mode: 'primary', hidden: false }] }) }
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  l.threads.set('s1', 'on')
  try {
    const u = new Upkeep(core, host, w.io, HOME)
    await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 20_000, cache: { read: 5_000 } } } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })   // nothing changed: no second report
    const reports = () => w.ran.filter(r => r.args[0] === 'chat' && r.args[1] === 'thread')
    expect(reports().map(r => [r.args, r.session])).toEqual([[['chat', 'thread', '--usage',
      JSON.stringify({ context: { used: 25_000, limit: 100_000 }, limits: null }), '--mode', 'workbench',
      '--modes', 'build,plan,workbench', '--working', '0', '--pid', String(process.pid)], 's1']])
    await u.event({ type: 'session.agent.selected', data: { sessionID: 's1', agent: 'plan' } })
    expect(reports().at(-1)!.args.slice(4, 6)).toEqual(['--mode', 'plan'])
    u.setAgent(u.sess('s2'), 'workbench')                                       // no conversation of the chat's
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's2' } })
    expect(reports().length).toBe(2)
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

// the batch's first review, 2026-12-05: the first hook to run took them, so an automatic
// compaction ahead of the one asked left it none, and one that never ran the hook (nothing to
// compact, a held summary swapped in) left them for an unrelated compaction hours later
test('a client\'s instructions reach every compaction of that session until the manual one asked ends or fails', async () => {
  const w = world({})
  const u = new Upkeep(core, entriesHost().host, w.io, HOME)
  const hook = (sessionID: string) => {
    const system: { type: 'text'; text: string }[] = []
    u.compaction({ sessionID, system })
    return system.map(p => p.text)
  }
  compactAsks().set('s1', { text: 'keep the plan', started: false })
  try {
    expect(hook('s2')).toEqual([])                                                       // another session's
    expect(hook('s1')).toEqual(['keep the plan'])                                        // an automatic one ahead of it
    await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1', reason: 'auto' } })
    await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1', reason: 'manual' } }) // one begun before the ask
    expect(hook('s1')).toEqual(['keep the plan'])
    await u.event({ type: 'session.compaction.started', data: { sessionID: 's1', reason: 'manual' } })
    expect(hook('s1')).toEqual(['keep the plan'])                                        // the one asked
    await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1', reason: 'manual' } })
    expect(hook('s1')).toEqual([])
    // nothing to compact: it fails without running the hook, and leaves nothing behind
    compactAsks().set('s1', { text: 'keep the tests', started: false })
    await u.event({ type: 'session.compaction.started', data: { sessionID: 's1', reason: 'manual' } })
    await u.event({ type: 'session.compaction.failed', data: { sessionID: 's1', reason: 'manual',
      error: { type: 'compaction.unavailable', message: 'Nothing to compact yet' } } })
    expect(compactAsks().has('s1')).toBe(false)
    expect(EVENTS.filter(t => t.startsWith('session.compaction.'))).toEqual(['session.compaction.started', 'session.compaction.ended', 'session.compaction.failed'])
  } finally {
    compactAsks().clear()
  }
})

test('a client\'s instructions go with the queued compaction a committed revert drops unrun, never into a later one; one under way keeps them (the batch\'s tenth review, 2026-12-05)', async () => {
  // /undo of the running turn, then a prompt: OpenCode deleted the queued compaction with the turn's
  // inbox rows and published no compaction event, and every later automatic compaction (and the
  // user's own /compact) got the client's text
  const w = world({})
  const u = new Upkeep(core, entriesHost().host, w.io, HOME)
  const hook = (sessionID: string) => {
    const system: { type: 'text'; text: string }[] = []
    u.compaction({ sessionID, system })
    return system.map(p => p.text)
  }
  try {
    expect(EVENTS.includes('session.revert.committed')).toBe(true)
    compactAsks().set('s1', { text: 'keep the plan', started: false })
    compactAsks().set('s2', { text: 'keep the tests', started: false })
    await u.event({ type: 'session.revert.committed', data: { sessionID: 's1', to: 'msg_1' } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })   // the next prompt's turn: none started
    expect(hook('s1')).toEqual([])                                                       // the next automatic one
    expect(hook('s2')).toEqual(['keep the tests'])                                       // another session's stands
    await u.event({ type: 'session.compaction.started', data: { sessionID: 's2', reason: 'manual' } })
    await u.event({ type: 'session.revert.committed', data: { sessionID: 's2', to: 'msg_2' } })
    expect(hook('s2')).toEqual(['keep the tests'])                                       // under way: its own end clears it
  } finally {
    compactAsks().clear()
  }
})

test('a client\'s instructions stay with a queued compaction a committed revert left in place, and go with it when it runs (the batch\'s eleventh review, 2026-12-05)', async () => {
  // an /undo of a message steered in after the compaction was queued: the revert's boundary is past
  // its row, which OpenCode keeps and runs next, and the commit dropped the text all the same
  const w = world({})
  const u = new Upkeep(core, entriesHost().host, w.io, HOME)
  const hook = (sessionID: string) => {
    const system: { type: 'text'; text: string }[] = []
    u.compaction({ sessionID, system })
    return system.map(p => p.text)
  }
  try {
    compactAsks().set('s1', { text: 'keep the plan', started: false })
    await u.event({ type: 'session.revert.committed', data: { sessionID: 's1', to: 'msg_steered' } })
    await u.event({ type: 'session.compaction.started', data: { sessionID: 's1', reason: 'manual' } })
    expect(hook('s1')).toEqual(['keep the plan'])                                        // the one asked, run after the commit
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    expect(hook('s1')).toEqual(['keep the plan'])                                        // under way: its own end clears it
    await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1', reason: 'manual' } })
    expect(hook('s1')).toEqual([])
  } finally {
    compactAsks().clear()
  }
})

// the batch's first review, 2026-12-05: GET /api/activity said idle for a conversation whose
// terminal ran a turn but didn't listen: its host now reports each turn's start and end
test('a conversation of the chat\'s reports working at its turn\'s start and not at its end, once each change', async () => {
  const w = world({})
  const { host } = entriesHost()
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  l.threads.set('s1', 'on')
  try {
    const u = new Upkeep(core, host, w.io, HOME)
    const working = () => w.ran.filter(r => r.args[1] === 'thread').map(r => r.args[r.args.indexOf('--working') + 1])
    await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })     // no change: said once
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    await u.event({ type: 'session.execution.failed', data: { sessionID: 's1' } })
    expect(working()).toEqual(['1', '0', '1', '0'])
    u.setAgent(u.sess('s2'), 'workbench')                                               // not the chat's: never
    await u.event({ type: 'session.execution.started', data: { sessionID: 's2' } })
    expect(working().length).toBe(4)
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

// the batch's second review, 2026-12-05: typed() registers a thread only after several wb calls, the
// turn already begun and its start's report skipped: GET /api/activity read idle for that whole
// turn, and /api/mode had no modes and told the user to update a current plugin
test('a conversation the chat lane begins hosting after its turn began reports that turn working, its mode and modes, at once', async () => {
  const w = world({})
  const { host } = entriesHost()
  const h = host as unknown as Record<string, any>
  h.agent = { list: async () => ({ data: [{ id: 'build', mode: 'primary' }, { id: 'workbench', mode: 'all' }] }) }
  h.session.get = async () => ({ id: 's1', agent: 'workbench', location: { directory: '/p' } })
  let prompt: ((e: unknown) => Promise<void>) | undefined
  h.session.hook = async (name: string, fn: (e: unknown) => Promise<void>) => { if (name === 'prompt') prompt = fn; return { dispose: async () => {} } }
  const feed: unknown[] = []
  let wake = () => {}
  h.event = { subscribe: async function* ({ signal }: { signal: AbortSignal }) {
    while (!signal.aborted) {
      while (feed.length) yield feed.shift()
      await new Promise(r => { wake = () => r(undefined) })
    }
  } }
  const settle = async () => { for (let i = 0; i < 20; i++) await new Promise(r => setTimeout(() => r(undefined), 0)) }
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  const stop = await upkeep(host, core, w.io)
  const reports = () => w.ran.filter(r => r.args[0] === 'chat' && r.args[1] === 'thread').map(r => r.args.slice(4, 10))
  try {
    await prompt!({ sessionID: 's1', prompt: { text: 'go' } })
    feed.push({ type: 'session.execution.started', data: { sessionID: 's1' } })
    wake()
    await settle()
    expect(reports()).toEqual([])                                         // not the chat's yet
    await l.thread('s1', '')                                              // `wb chat thread` answered
    await settle()
    expect(reports()).toEqual([['--mode', 'workbench', '--modes', 'build,workbench', '--working', '1']])
  } finally {
    await stop!()
    wake()
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

// the batch's third review, 2026-12-05: the hosted hook's report ran beside the event loop's, and a
// fast turn's `--working 1` could land after its end's `--working 0`, leaving GET /api/activity at
// working for the whole next idle
test('a conversation\'s reports go one at a time, each reading the state when it runs', async () => {
  const w = world({})
  const { host } = entriesHost()
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  l.threads.set('s1', 'on')
  let release = () => {}
  let running = 0, most = 0
  const io: Io = { ...w.io, run: async (args, opts) => {
    running++; most = Math.max(most, running)
    if (!w.ran.length) await new Promise(r => { release = () => r(undefined) })  // the first one is slow
    w.ran.push({ args, ...opts })
    running--
    return { ok: true, out: '' }
  } }
  try {
    const u = new Upkeep(core, host, io, HOME)
    const working = () => w.ran.filter(r => r.args[1] === 'thread').map(r => r.args[r.args.indexOf('--working') + 1])
    await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
    u.sess('s1').busy = true
    const first = u.hosted('s1')                                          // the hosted hook's, mid-turn
    await new Promise(r => setTimeout(() => r(undefined), 0))
    const end = u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    await new Promise(r => setTimeout(() => r(undefined), 0))
    release()
    await first
    await end
    expect(most).toBe(1)
    expect(working()).toEqual(['1', '0'])
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

// the batch's third review, 2026-12-05: a failed report stayed marked said, so a turn end's
// `--working 0` lost to a passing failure was never sent again; and only an older wb stops them
test('a failed report is sent again, backing off after REPORT_TRIES, and only an older wb\'s refusal stops the reports', async () => {
  const w = world({})
  const { host } = entriesHost()
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  l.threads.set('s1', 'on')
  let answer = { ok: false, out: 'wb: hosts.lock busy' }
  const io: Io = { ...w.io, run: async (args, opts) => { w.ran.push({ args, ...opts }); return answer } }
  try {
    const u = new Upkeep(core, host, io, HOME)
    const waits: number[] = []
    let retry = () => {}
    u.later = (fn, ms) => { waits.push(ms); retry = fn; return 0 as unknown as ReturnType<typeof setTimeout> }
    const sent = () => w.ran.filter(r => r.args[1] === 'thread').length
    await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    expect(sent()).toBe(1)
    await u.report('s1', u.sess('s1'))                                    // the same report, its retry not due: waits
    expect(sent()).toBe(1)
    for (let i = 0; i < REPORT_TRIES + 1; i++) { retry(); await new Promise(r => setTimeout(() => r(undefined), 0)) }
    expect(sent()).toBe(REPORT_TRIES + 2)
    expect(waits).toEqual([...Array(REPORT_TRIES - 1).fill(REPORT_RETRY_MS), REPORT_BACKOFF_MS, REPORT_BACKOFF_MS * 2, REPORT_BACKOFF_MS * 4])
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } }) // a changed one: at once
    expect(sent()).toBe(REPORT_TRIES + 3)
    answer = { ok: true, out: '' }
    retry()
    await new Promise(r => setTimeout(() => r(undefined), 0))
    expect(sent()).toBe(REPORT_TRIES + 4)
    await u.report('s1', u.sess('s1'))                                    // said: once
    expect(sent()).toBe(REPORT_TRIES + 4)
    answer = { ok: false, out: 'wb chat thread: error: unrecognized arguments: --working' }
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    expect(sent()).toBe(REPORT_TRIES + 5)
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    expect(sent()).toBe(REPORT_TRIES + 5)                                 // an older wb: never again
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

// the batch's twelfth review, 2026-12-06: reported only at a turn's start and end, GET /api/usage
// kept the fill from before a compaction until the next turn began, then said null for that whole
// turn, though the docs promised its first request's size
test('a compaction\'s end reports the context null at once, and the next turn\'s first step its size before that turn ends', async () => {
  const w = world({})
  const { host } = entriesHost()
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  l.threads.set('s1', 'on')
  try {
    const u = new Upkeep(core, host, w.io, HOME)
    const usage = () => w.ran.filter(r => r.args[1] === 'thread').map(r => JSON.parse(r.args[3] as string).context)
    await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 92_000 } } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    expect(usage().at(-1)).toEqual({ used: 92_000, limit: 100_000 })
    await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1', reason: 'manual' } })   // idle: no execution ends
    expect(usage().at(-1)).toBe(null)
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 30_000 } } })
    expect(usage().at(-1)).toEqual({ used: 30_000, limit: 100_000 })                                // before the turn's end
    const n = usage().length
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 35_000 } } })
    expect(usage().length).toBe(n)                                                                  // later steps: at the end
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    expect(usage().at(-1)).toEqual({ used: 35_000, limit: 100_000 })
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

// the batch's first review, 2026-12-05: a compaction set the context to 0, and that 0 went out as
// the meter (0%) until the next turn, though the summary and the fixed prompt fill it
test('after a compaction a conversation\'s context is unknown until the next step measures it', async () => {
  const w = world({})
  const { host } = entriesHost()
  const l = lane(() => new ChatLane({ run: async () => ({ ok: true, out: '' }), read: () => undefined, size: () => -1, now: () => 1, pid: 1, home: HOME })).lane
  l.on = true
  l.threads.set('s1', 'on')
  try {
    const u = new Upkeep(core, host, w.io, HOME)
    const usage = () => w.ran.filter(r => r.args[1] === 'thread').map(r => JSON.parse(r.args[3] as string).context)
    await u.context({ sessionID: 's1', agent: 'workbench', model: { providerID: 'p', id: 'm' }, system: [] })
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 40_000 } } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    await u.event({ type: 'session.execution.started', data: { sessionID: 's1' } })
    await u.event({ type: 'session.compaction.ended', data: { sessionID: 's1', reason: 'manual' } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    await u.event({ type: 'session.step.ended', data: { sessionID: 's1', tokens: { input: 30_000 } } })
    await u.event({ type: 'session.execution.succeeded', data: { sessionID: 's1' } })
    // each change once (a turn's start reports its working too, the context unchanged)
    expect(usage().filter((c, i, all) => i === 0 || JSON.stringify(c) !== JSON.stringify(all[i - 1])))
      .toEqual([{ used: 40_000, limit: 100_000 }, null, { used: 30_000, limit: 100_000 }])
  } finally {
    delete (globalThis as Record<string, unknown>).__workbenchChatLane
  }
})

test('#1992 Behaviour 10: in-process away evaluates >6h sessionless directory-owned tasks and chat/switch.json with zero wb chat away subprocesses', async () => {
  const t0 = 1_800_000_000_000
  const files: Record<string, string> = {}
  const ran: { args: readonly string[]; session?: string }[] = []
  let nowMs = t0 + 7 * 3600_000
  const io: Io = {
    read: (p) => files[p],
    list: (dir) => [...new Set(Object.keys(files).filter(p => p.startsWith(dir + '/')).map(p => p.slice(dir.length + 1).split('/')[0]!))],
    run: async (args, opts) => { ran.push({ args, session: opts?.session }); return { ok: true, out: '' } },
    env: { HOME: '/h' },
    now: () => nowMs,
  }
  const makeUpkeep = (dir: string) => {
    const { host } = entriesHost()
    const u = new Upkeep(core, host, io, HOME)
    u.setAgent(u.sess('s1'), 'workbench')
    u.sess('s1').dir = dir
    return u
  }

  // >6h with no open tasks -> not away
  files[`${HOME}/chat/away.json`] = JSON.stringify({ at: t0 / 1000 })
  expect(makeUpkeep('/repo').away('s1')).toBe(false)

  // >6h with a sessionless directory-owned open task (ACTIVE or unparked NEEDS) -> away
  files[`${HOME}/tasks/dir-task/task.json`] = JSON.stringify({ name: 'dir-task', session: '', cwd: '/repo', repo: '/repo' })
  files[`${HOME}/tasks/dir-task/status.json`] = JSON.stringify({ phase: RUNNING })
  expect(makeUpkeep('/repo').away('s1')).toBe(true)
  files[`${HOME}/tasks/dir-task/status.json`] = JSON.stringify({ phase: WAITING, parked: false })
  expect(makeUpkeep('/repo').away('s1')).toBe(true)
  // Parked or owned by another directory -> not away
  files[`${HOME}/tasks/dir-task/status.json`] = JSON.stringify({ phase: WAITING, parked: true })
  expect(makeUpkeep('/repo').away('s1')).toBe(false)
  files[`${HOME}/tasks/dir-task/status.json`] = JSON.stringify({ phase: RUNNING })
  expect(makeUpkeep('/other').away('s1')).toBe(false)

  // >6h: another session's open task in the SAME directory /repo does NOT keep s1 away,
  // while s1's own open task (even started in /elsewhere) DOES, unless it is a bench task
  delete files[`${HOME}/tasks/dir-task/task.json`]
  delete files[`${HOME}/tasks/dir-task/status.json`]
  files[`${HOME}/tasks/other-ses/task.json`] = JSON.stringify({ name: 'other-ses', session: 's_other', driver: { tool: 'opencode' }, cwd: '/repo', repo: '/repo' })
  files[`${HOME}/tasks/other-ses/status.json`] = JSON.stringify({ phase: RUNNING })
  expect(makeUpkeep('/repo').away('s1')).toBe(false)

  files[`${HOME}/tasks/own-ses/task.json`] = JSON.stringify({ name: 'own-ses', session: 's1', driver: { tool: 'opencode' }, cwd: '/elsewhere', repo: '/elsewhere', bench: true })
  files[`${HOME}/tasks/own-ses/status.json`] = JSON.stringify({ phase: RUNNING })
  expect(makeUpkeep('/repo').away('s1')).toBe(false)

  files[`${HOME}/tasks/own-ses/task.json`] = JSON.stringify({ name: 'own-ses', session: 's1', driver: { tool: 'opencode' }, cwd: '/elsewhere', repo: '/elsewhere' })
  expect(makeUpkeep('/repo').away('s1')).toBe(true)

  // chat/switch.json {"on": false, "v": 2} -> not away even <6h
  nowMs = t0 + 10_000
  files[`${HOME}/chat/switch.json`] = JSON.stringify({ on: false, v: 2 })
  expect(makeUpkeep('/repo').away('s1')).toBe(false)

  // Legacy chat/switch.json {"on": false} (no v) without chat/port.json -> away; with port.json -> not away
  files[`${HOME}/chat/switch.json`] = JSON.stringify({ on: false })
  expect(makeUpkeep('/repo').away('s1')).toBe(true)
  files[`${HOME}/chat/port.json`] = JSON.stringify({ port: 8090 })
  expect(makeUpkeep('/repo').away('s1')).toBe(false)

  expect(ran.filter(r => r.args[0] === 'chat' && r.args[1] === 'away')).toEqual([])
})
