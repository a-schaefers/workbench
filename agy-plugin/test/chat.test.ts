import { expect, test } from 'bun:test'
import { spawn, spawnSync } from 'node:child_process'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { AGY as SAY } from '../../mod/hooks/story.ts'
import {
  AGY_REPLY_ID,
  LATE_MS,
  agyAddressedTo,
  chatPrompt,
  deliverInboundChat,
  finishTurnChat,
  lateNote,
  latestAssistantText,
  normalizeStopErrorCode,
  parseRegisteredThread,
  readChatState,
  startListenerLifecycle,
  stoppedNote,
  syncHostRegistration,
  threadIdFor,
  writeChatState,
  type ChatDeps,
} from '../chat.ts'
import { defaultConsentDeps, handleConsentHook, type ConsentDeps } from '../consent.ts'
import { McpBroker, defaultMcpDeps, mcpToolSchemas, startGateSocket, type McpDeps } from '../mcp.ts'
import { defaultDeps as defaultModeDeps, handleHook, type ModeDeps } from '../mode.ts'
import { defaultNoticesDeps, handleStopHook, type NoticesDeps } from '../notices.ts'

const PLUGIN_ROOT = fileURLToPath(new URL('..', import.meta.url)).replace(/\/$/, '')
const WAIT_BIN = join(PLUGIN_ROOT, 'bin', 'wb-agy-wait')

function makeScratch(prefix = 'wb-agy-chat-'): string {
  const base = process.env.TMPDIR || '/tmp'
  mkdirSync(base, { recursive: true })
  return mkdtempSync(join(base, prefix))
}

function makeModeDeps(home: string, opts?: {
  cwd?: string
  now?: () => number
  hostPid?: number
  env?: Record<string, string | undefined>
  run?: ModeDeps['run']
}): ModeDeps {
  const env = { HOME: home, WB_HOME: home, ...(opts?.env ?? {}) }
  const base = defaultModeDeps(env)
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

function makeNoticesDeps(home: string, opts?: {
  cwd?: string
  now?: () => number
  hostPid?: number
  env?: Record<string, string | undefined>
  run?: NoticesDeps['run']
}): NoticesDeps {
  const env = { HOME: home, WB_HOME: home, ...(opts?.env ?? {}) }
  const base = defaultNoticesDeps(env)
  return {
    ...base,
    home,
    cwd: () => opts?.cwd ?? join(home, 'repo'),
    now: opts?.now ?? (() => 1_700_000_000_000),
    hostPid: () => opts?.hostPid,
    runJobs: false,
    run: opts?.run ?? (async () => ({ code: 0, out: 'ok', err: '' })),
  }
}

function makeMcpDeps(home: string, opts?: {
  now?: () => number
  run?: McpDeps['run']
}): McpDeps {
  return {
    env: { HOME: home, WB_HOME: home },
    pluginRoot: PLUGIN_ROOT,
    home: () => home,
    now: opts?.now ?? (() => 1_700_000_000_000),
    read: (p) => { try { return readFileSync(p, 'utf8') } catch { return undefined } },
    stat: (p) => {
      const st = statSync(p, { throwIfNoEntry: false })
      return st ? { size: st.size, mtimeMs: st.mtimeMs } : undefined
    },
    list: () => [],
    unlink: (p) => { try { rmSync(p, { force: true }) } catch { /* ignore */ } },
    run: opts?.run ?? (async () => ({ code: 0, out: 'sent to the web chat', err: '' })),
    git: async () => '',
  }
}

test('agyAddressedTo, lateNote, stoppedNote, and chatPrompt format', () => {
  expect(agyAddressedTo({ thread: 'claude:abc-1' })).toBe('claude:abc-1')
  expect(agyAddressedTo({ thread: 'opencode:ses_123' })).toBe('opencode:ses_123')
  expect(agyAddressedTo({ thread: 'agy:conv-99_a' })).toBe('agy:conv-99_a')
  expect(agyAddressedTo({ thread: 'other:conv-1' })).toBe('')
  expect(agyAddressedTo({ thread: 'agy:bad/id' })).toBe('')
  expect(agyAddressedTo({})).toBe('')

  const now = 1_700_000_000_000
  expect(lateNote(now / 1000 - (LATE_MS / 1000 - 1), now)).toBe('')
  expect(lateNote(now / 1000 - 180, now)).toBe('(sent 3 minutes ago) ')
  expect(stoppedNote(['m1'], ['m2'])).toContain('message m1')

  const userPrompt = chatPrompt({ id: 'm-1', from: 'user', text: 'check status', ts: now / 1000 })
  expect(userPrompt).toContain('[workbench-chat]')
  expect(userPrompt).toContain('[web chat] check status')
  expect(userPrompt).toContain(AGY_REPLY_ID)

  const agentPrompt = chatPrompt({ id: 'm-2', from: 'carbon', role: 'agent', text: 'line1\nline2', ts: now / 1000 })
  expect(agentPrompt).toContain('[workbench-chat]')
  expect(agentPrompt).toContain('[agent carbon]')
  expect(agentPrompt).toContain('line1\n  line2')
  expect(agentPrompt).toContain(`answer with ${AGY_REPLY_ID}, to m-2`)
})

test('host-PID listener claim renewal & stdio EOF drop, and zero calls without hostPid', async () => {
  const home = makeScratch('chat-lifecycle-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': 1_700_000_000_000 },
      conversations: {},
    }), 'utf8')
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      active: { conversationId: 'conv-1', cwd: repo, hostPid: 4242, updatedAt: 1_700_000_000_000 },
      conversations: { 'conv-1': { thread: 'agy:conv-1', cwd: repo, hostPid: 4242 } },
    }), 'utf8')

    const calls: string[][] = []
    const lc = startListenerLifecycle({
      env: { HOME: home, WB_HOME: home },
      hostPid: 4242,
      run: async (args) => {
        calls.push([...args])
        return { code: 0, out: 'ok' }
      },
    })

    await lc.renewOnce()
    await lc.stop()
    await lc.renewOnce() // stopped: no further renewal

    expect(calls).toEqual([
      ['chat', 'listener', 'conv-1', '--pid', '4242', '--tool', 'agy', '--cwd', repo],
      ['chat', 'listener', '--drop', '--pid', '4242', '--tool', 'agy'],
    ])

    // Without hostPid (sandbox), no listener commands are spawned.
    const noHostCalls: string[][] = []
    const lcNone = startListenerLifecycle({
      env: { HOME: home, WB_HOME: home },
      hostPid: undefined,
      run: async (args) => {
        noHostCalls.push([...args])
        return { code: 0, out: 'ok' }
      },
    })
    await lcNone.renewOnce()
    await lcNone.stop()
    expect(noHostCalls).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

function makeChatDeps(home: string, opts?: {
  cwd?: string
  hostPid?: number
  now?: () => number
  run?: (args: readonly string[], o: { readonly session: string; readonly cwd?: string }) => Promise<{ code: number; out: string }>
}): ChatDeps {
  const read = (p: string) => { try { return readFileSync(p, 'utf8') } catch { return undefined } }
  return {
    env: { HOME: home, WB_HOME: home },
    home,
    cwd: opts?.cwd ?? join(home, 'repo'),
    hostPid: opts?.hostPid,
    now: opts?.now ?? (() => 1_700_000_000_000),
    read,
    size: (p) => statSync(p, { throwIfNoEntry: false })?.size ?? 0,
    writeAtomic: (p, content) => writeFileSync(p, content, 'utf8'),
    run: async (args, o) => (await (opts?.run ?? (async () => ({ code: 0, out: '' })))(args, o)),
  }
}

test('an attached headless agy conversation keeps the canonical thread `wb chat thread` printed (#2041)', async () => {
  const home = makeScratch('chat-attach-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    const nowMs = 1_700_000_000_000
    const tsSec = Math.floor(nowMs / 1000) - 5
    const conv = 'conv-real'
    const headless = 'agy:conv-0000-0000'
    const said = `--  a headless turn still runs here (since 10:00): typing now forks the conversation; wait, or wb attach --stop\n`
      + `${headless} attach\n`

    // the parsing itself: the last said line wins, never a fork notice's
    expect(parseRegisteredThread(said, conv)).toEqual({ thread: headless, matched: true })
    expect(parseRegisteredThread('agy:conv-a open\r\nagy:conv-b same\r\n', conv)).toEqual({ thread: 'agy:conv-b', matched: true })
    expect(parseRegisteredThread('ok\n', conv)).toEqual({ thread: `agy:${conv}`, matched: false })

    // a pre-fix cache: the hardcoded `agy:<conv>`, no threadParsed, this host's pid
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: { [conv]: { thread: `agy:${conv}`, cwd: repo, hostPid: 7777 } },
    }), 'utf8')

    const ran: string[][] = []
    const deps = makeChatDeps(home, {
      cwd: repo,
      hostPid: 7777,
      now: () => nowMs,
      run: async (args) => {
        ran.push([...args])
        return { code: 0, out: args[1] === 'thread' ? said : 'ok' }
      },
    })
    await syncHostRegistration(conv, false, deps)
    const convState = readChatState(home).conversations[conv]
    expect(convState?.thread).toBe(headless)
    expect(convState?.threadParsed).toBe(true)
    expect(threadIdFor(home, conv)).toBe(headless)
    expect(ran).toContainEqual(['chat', 'thread', '--driver', 'agy', '--session', conv, '--pid', '7777', '--cwd', repo])

    // the next steps on the same host never spawn `wb chat thread` without a new host: the thread is
    // kept as parsed, so a later `same` is not asked for at each step (wb names an attach once)
    ran.length = 0
    await syncHostRegistration(conv, false, makeChatDeps(home, {
      cwd: repo, hostPid: 7777, now: () => nowMs, run: async (args) => { ran.push([...args]); return { code: 0, out: `agy:${conv} same\n` } },
    }))
    await syncHostRegistration(conv, true, makeChatDeps(home, {
      cwd: repo, hostPid: 7777, now: () => nowMs, run: async (args) => { ran.push([...args]); return { code: 0, out: `agy:${conv} same\n` } },
    }))
    expect(ran.filter((a) => a[1] === 'thread')).toEqual([])
    expect(threadIdFor(home, conv)).toBe(headless)

    // wb naming the conversation's own id (`open`) is parsed too: the next steps ask nothing for it
    const opened = 'conv-opened'
    ran.length = 0
    await syncHostRegistration(opened, false, makeChatDeps(home, {
      cwd: repo, hostPid: 9999, now: () => nowMs, run: async (args) => { ran.push([...args]); return { code: 0, out: `agy:${opened} open\n` } },
    }))
    expect(ran.filter((a) => a[1] === 'thread')).toEqual([
      ['chat', 'thread', '--driver', 'agy', '--session', opened, '--pid', '9999', '--cwd', repo],
    ])
    ran.length = 0
    await syncHostRegistration(opened, false, makeChatDeps(home, {
      cwd: repo, hostPid: 9999, now: () => nowMs, run: async (args) => { ran.push([...args]); return { code: 0, out: `agy:${opened} same\n` } },
    }))
    expect(ran.filter((a) => a[1] === 'thread')).toEqual([])

    // the service moved, wb never parsed the conversation's own id: it is parsed at once, not trusted as
    // the old guess (a headless one registered while the service moved is `agy:<placeholder>`)
    ran.length = 0
    await syncHostRegistration(opened, false, makeChatDeps(home, {
      cwd: repo, hostPid: 9998, now: () => nowMs, run: async (args) => { ran.push([...args]); return { code: 0, out: `agy:${opened}-headless attach\n` } },
    }))
    expect(readChatState(home).conversations[opened]?.thread).toBe(`agy:${opened}-headless`)

    // an old wb that said nothing keeps the conversation's own id, said again next step
    const quiet = 'quiet-host'
    await syncHostRegistration(quiet, false, makeChatDeps(home, {
      cwd: repo, hostPid: 7777, run: async () => ({ code: 0, out: 'ok' }),
    }))
    expect(readChatState(home).conversations[quiet]?.thread).toBe(`agy:${quiet}`)
    expect(readChatState(home).conversations[quiet]?.threadParsed).toBe(false)

    // b) an inbound message addressed to the canonical thread is delivered as it
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: {
        'm-addr': { id: 'm-addr', from: 'user', text: 'for the attached one', thread: headless, ts: tsSec },
        'm-guess': { id: 'm-guess', from: 'user', text: 'for the guess', thread: `agy:${conv}`, ts: tsSec + 1 },
      },
    }), 'utf8')
    const inbound: string[][] = []
    const got = await deliverInboundChat(conv, { howDefault: 'now' }, makeChatDeps(home, {
      cwd: repo, hostPid: 7777, now: () => nowMs, run: async (args) => { inbound.push([...args]); return { code: 0, out: 'ok' } },
    }))
    expect(got.claimedIds).toEqual(['m-addr'])
    expect(inbound).toContainEqual(['chat', 'claim', 'm-addr', '--by', conv, '--thread', headless])
    expect(inbound).toContainEqual(['chat', 'ack', 'm-addr', '--by', conv, '--how', 'now', '--thread', headless, '--away'])
    expect(readChatState(home).conversations[conv]?.thread).toBe(headless)
    expect(readChatState(home).conversations[conv]?.owedIds).toEqual(['m-addr'])

    // c) the turn's answer, its ended, and an abnormal Stop's error row all stamp the canonical thread
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'All done.' }),
    ].join('\n') + '\n', 'utf8')
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: {
        [conv]: {
          thread: headless, threadParsed: true, cwd: repo, hostPid: 7777, owedIds: ['m-addr'],
          turnStartStep: 0, transcriptPath: transcript,
        },
      },
    }), 'utf8')
    const turn: string[][] = []
    await finishTurnChat(conv, transcript, makeChatDeps(home, {
      cwd: repo, hostPid: 7777, now: () => nowMs, run: async (args) => { turn.push([...args]); return { code: 0, out: 'ok' } },
    }))
    expect(turn).toContainEqual([
      'chat', 'reply', '--thread', headless, '--turn-answer', '--if-owed', '--text=All done.', '--to=m-addr',
    ])
    expect(turn).toContainEqual(['chat', 'ended', 'm-addr', '--by', conv, '--thread', headless])
    expect(readChatState(home).conversations[conv]?.owedIds).toEqual([])

    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: {
        [conv]: { thread: headless, threadParsed: true, cwd: repo, hostPid: 7777, owedIds: ['m-err'] },
      },
    }), 'utf8')
    const failed: string[][] = []
    await finishTurnChat(conv, undefined, makeChatDeps(home, {
      cwd: repo, hostPid: 7777, now: () => nowMs, run: async (args) => { failed.push([...args]); return { code: 0, out: 'ok' } },
    }), { normalEnd: false, terminationReason: 'ERROR' })
    expect(failed).toContainEqual([
      'chat', 'reply', '--error', 'error', '--text=Antigravity turn ended (ERROR)', '--retry', 'manual',
      '--thread', headless, '--to=m-err',
    ])
    expect(failed).toContainEqual(['chat', 'ended', 'm-err', '--by', conv, '--thread', headless])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('PreInvocation registers thread/listener, delivers #1704 addressed & unaddressed messages, and /workbench-quit drops listener', async () => {
  const home = makeScratch('chat-preinv-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')

    const nowMs = 1_700_000_000_000
    const tsSec = Math.floor(nowMs / 1000) - 10
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: '/workbench' }) + '\n', 'utf8')

    // Listener held by conv-1 on hostPid 7777
    writeFileSync(join(home, 'chat', 'listener.json'), JSON.stringify({
      session: 'conv-1', tool: 'agy', pid: 7777, cwd: repo, busy: false,
    }), 'utf8')

    // 3 messages: addressed to conv-1, unaddressed (goes to listener conv-1), addressed to conv-other (skipped)
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: {
        'm-addr': { id: 'm-addr', from: 'user', text: 'addressed to conv-1', thread: 'agy:conv-1', ts: tsSec },
        'm-unaddr': { id: 'm-unaddr', from: 'carbon', role: 'agent', text: 'unaddressed agent', ts: tsSec + 1 },
        'm-other': { id: 'm-other', from: 'user', text: 'for conv-other', thread: 'agy:conv-other', ts: tsSec + 2 },
      },
    }), 'utf8')

    const ran: string[][] = []
    const deps = makeModeDeps(home, {
      cwd: repo,
      now: () => nowMs,
      hostPid: 7777,
      run: async (args) => {
        ran.push([...args])
        return { ok: true, out: 'ok' }
      },
    })

    const out = await handleHook('PreInvocation', {
      conversationId: 'conv-1',
      lastUserInput: '/workbench',
      transcriptPath: transcript,
      stepIdx: 0,
      cwd: repo,
    }, deps)

    const texts = (out.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)
    expect(texts.some((t) => t.includes('[workbench-chat]') && t.includes('addressed to conv-1'))).toBe(true)
    expect(texts.some((t) => t.includes('[workbench-chat]') && t.includes('[agent carbon]') && t.includes('unaddressed agent'))).toBe(true)
    expect(texts.some((t) => t.includes('for conv-other'))).toBe(false)

    // Verify thread registration, listener --busy, claim, and ack (--away only on user message)
    expect(ran).toContainEqual(['chat', 'thread', '--driver', 'agy', '--session', 'conv-1', '--pid', '7777', '--cwd', repo])
    expect(ran).toContainEqual(['chat', 'listener', 'conv-1', '--pid', '7777', '--tool', 'agy', '--busy', '--cwd', repo])
    expect(ran).toContainEqual(['chat', 'claim', 'm-addr', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(ran).toContainEqual(['chat', 'ack', 'm-addr', '--by', 'conv-1', '--how', 'now', '--thread', 'agy:conv-1', '--away'])
    expect(ran).toContainEqual(['chat', 'claim', 'm-unaddr', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(ran).toContainEqual(['chat', 'ack', 'm-unaddr', '--by', 'conv-1', '--how', 'now', '--thread', 'agy:conv-1'])
    expect(ran.some((a) => a.includes('m-other'))).toBe(false)

    // Owed IDs persisted in agy-chat.json
    const chatState = readChatState(home)
    expect(chatState.conversations['conv-1']?.owedIds).toEqual(['m-addr', 'm-unaddr'])
    expect(chatState.active?.conversationId).toBe('conv-1')
    expect(chatState.active?.hostPid).toBe(7777)

    // Non-listening conv-2 only gets messages addressed to agy:conv-2 (stamped --by conv-2), NOT unaddressed messages
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: {
        'm-unaddr-2': { id: 'm-unaddr-2', from: 'carbon', role: 'agent', text: 'unaddressed agent', ts: tsSec + 1 },
        'm-conv2': { id: 'm-conv2', from: 'user', text: 'for conv-2', thread: 'agy:conv-2', ts: tsSec + 2 },
      },
    }), 'utf8')
    const ran2: string[][] = []
    const deps2 = makeModeDeps(home, {
      cwd: repo,
      now: () => nowMs,
      hostPid: 7777,
      run: async (args) => { ran2.push([...args]); return { ok: true, out: 'ok' } },
    })
    const out2 = await handleHook('PreInvocation', {
      conversationId: 'conv-2',
      lastUserInput: '/workbench',
      stepIdx: 0,
      cwd: repo,
    }, deps2)
    const texts2 = (out2.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)
    expect(texts2.some((t) => t.includes('unaddressed agent'))).toBe(false)
    expect(texts2.some((t) => t.includes('for conv-2'))).toBe(true)
    expect(ran2).toContainEqual(['chat', 'claim', 'm-conv2', '--by', 'conv-2', '--thread', 'agy:conv-2'])
    expect(ran2).toContainEqual(['chat', 'ack', 'm-conv2', '--by', 'conv-2', '--how', 'now', '--thread', 'agy:conv-2', '--away'])

    // /workbench-quit marks standby and drops listener
    ran.length = 0
    await handleHook('PreInvocation', {
      conversationId: 'conv-1',
      lastUserInput: '/workbench-quit',
      stepIdx: 1,
      cwd: repo,
    }, deps)
    expect(ran).toContainEqual(['chat', 'thread', '--standby', '--driver', 'agy', '--session', 'conv-1', '--pid', '7777'])
    expect(ran).toContainEqual(['chat', 'listener', '--drop', '--pid', '7777', '--tool', 'agy'])
    expect(readChatState(home).conversations['conv-1']).toBeUndefined()
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('Stop hook delivers inbound chat, falls back to --turn-answer --if-owed, mirrors when on, and honors guards', async () => {
  const home = makeScratch('chat-stop-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    const nowMs = 1_700_000_000_000
    const tsSec = Math.floor(nowMs / 1000) - 5

    // Active workbench mode for conv-1
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { 'conv-1': nowMs },
      conversations: {},
    }), 'utf8')

    // Transcript with step 0 user input and step 1 model response
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(transcript, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'All checks passed.' }),
    ].join('\n') + '\n', 'utf8')
    expect(latestAssistantText(readFileSync(transcript, 'utf8'), 0)).toBe('All checks passed.')

    // Owed message from turn start
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      active: { conversationId: 'conv-1', cwd: repo, hostPid: 8888, updatedAt: nowMs },
      conversations: {
        'conv-1': {
          thread: 'agy:conv-1',
          cwd: repo,
          hostPid: 8888,
          owedIds: ['m-owed-1'],
          turnStartStep: 0,
          messagesSize: 0,
          transcriptPath: transcript,
        },
      },
    }), 'utf8')

    // Inbound addressed message waiting in open.json
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: {
        'm-next': { id: 'm-next', from: 'user', text: 'follow up question', thread: 'agy:conv-1', ts: tsSec },
      },
    }), 'utf8')

    // 1. Guards: WB_TASK makes zero wb calls; USER_CANCELED settles the owed message as an error row
    // and an ended turn, never claiming m-next nor acking task notices (#2023)
    let wbTaskCalls = 0
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, continuationActive: false, terminationReason: 'NO_TOOL_CALL', transcriptPath: transcript },
      makeNoticesDeps(home, { env: { HOME: home, WB_HOME: home, WB_TASK: 't1' }, cwd: repo, now: () => nowMs, hostPid: 8888, run: async () => { wbTaskCalls++; return { code: 0, out: '', err: '' } } }),
    )).toEqual({})
    expect(wbTaskCalls).toBe(0)

    const cancelCalls: string[][] = []
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, continuationActive: false, terminationReason: 'USER_CANCELED', transcriptPath: transcript },
      makeNoticesDeps(home, { cwd: repo, now: () => nowMs, hostPid: 8888, run: async (args) => { cancelCalls.push([...args]); return { code: 0, out: '', err: '' } } }),
    )).toEqual({})
    expect(cancelCalls).toContainEqual([
      'chat', 'reply', '--error', 'user_canceled', '--text=Antigravity turn ended (USER_CANCELED)', '--retry', 'manual',
      '--thread', 'agy:conv-1', '--to=m-owed-1',
    ])
    expect(cancelCalls).toContainEqual(['chat', 'ended', 'm-owed-1', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(cancelCalls.some((c) => c[1] === 'claim' || c.includes('--turn-answer') || c[0] === 'ack')).toBe(false)
    expect(cancelCalls).toContainEqual(['chat', 'listener', 'conv-1', '--pid', '8888', '--tool', 'agy', '--cwd', repo])
    expect(readChatState(home).conversations['conv-1']?.owedIds).toEqual([])

    // Re-seed m-owed-1 owed at the turn's start for the normal-NO_TOOL_CALL check below
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      active: { conversationId: 'conv-1', cwd: repo, hostPid: 8888, updatedAt: nowMs },
      conversations: {
        'conv-1': {
          thread: 'agy:conv-1',
          cwd: repo,
          hostPid: 8888,
          owedIds: ['m-owed-1'],
          turnStartStep: 0,
          messagesSize: 0,
          transcriptPath: transcript,
        },
      },
    }), 'utf8')

    // 2. Real Stop: posts --turn-answer --if-owed, ended, claims/acks m-next, keeps listener --busy, and returns decision: continue
    const stopCalls: string[][] = []
    const res = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL', transcriptPath: transcript },
      makeNoticesDeps(home, {
        cwd: repo,
        now: () => nowMs,
        hostPid: 8888,
        run: async (args) => {
          stopCalls.push([...args])
          return { code: 0, out: 'ok', err: '' }
        },
      }),
    )

    expect(stopCalls).toContainEqual([
      'chat', 'reply', '--thread', 'agy:conv-1', '--turn-answer', '--if-owed', '--text=All checks passed.', '--to=m-owed-1',
    ])
    expect(stopCalls).toContainEqual(['chat', 'ended', 'm-owed-1', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(stopCalls).toContainEqual(['chat', 'listener', 'conv-1', '--pid', '8888', '--tool', 'agy', '--busy', '--cwd', repo])
    expect(stopCalls).toContainEqual(['chat', 'claim', 'm-next', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(stopCalls).toContainEqual(['chat', 'ack', 'm-next', '--by', 'conv-1', '--how', 'now', '--thread', 'agy:conv-1', '--away'])

    expect((res as { decision?: string }).decision).toBe('continue')
    expect((res as { reason?: string }).reason).toContain('[workbench-chat]')
    expect((res as { reason?: string }).reason).toContain('follow up question')

    // 2b. End of Stop-continued turn (continuationActive: true): settles m-next & sets listener idle, never claims m-third or loops!
    writeFileSync(transcript, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'All checks passed.' }),
      JSON.stringify({ step_index: 2, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'Answered follow up.' }),
    ].join('\n') + '\n', 'utf8')
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: {
        'm-third': { id: 'm-third', from: 'user', text: 'do not loop', thread: 'agy:conv-1', ts: tsSec },
      },
    }), 'utf8')
    const contCalls: string[][] = []
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, continuationActive: true, terminationReason: 'NO_TOOL_CALL', transcriptPath: transcript },
      makeNoticesDeps(home, {
        cwd: repo,
        now: () => nowMs,
        hostPid: 8888,
        run: async (args) => {
          contCalls.push([...args])
          return { code: 0, out: 'ok', err: '' }
        },
      }),
    )).toEqual({})
    expect(contCalls).toContainEqual([
      'chat', 'reply', '--thread', 'agy:conv-1', '--turn-answer', '--if-owed', '--text=Answered follow up.', '--to=m-next',
    ])
    expect(contCalls).toContainEqual(['chat', 'ended', 'm-next', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(contCalls).toContainEqual(['chat', 'listener', 'conv-1', '--pid', '8888', '--tool', 'agy', '--cwd', repo])
    expect(contCalls.some((c) => c[1] === 'claim' || c[0] === 'ack')).toBe(false)

    // Now owedIds holds m-next; clear open.json and turn mirror on for next turn
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({ messages: {} }), 'utf8')
    writeFileSync(join(home, 'chat', 'messages.jsonl'), '{"id":"x"}\n', 'utf8')
    const chatConf = join(home, '.config', 'workbench', 'chat.json')
    mkdirSync(join(home, '.config', 'workbench'), { recursive: true })
    writeFileSync(chatConf, JSON.stringify({ mirror: true }), 'utf8')

    // Simulate m-next cleared (no owedIds) and new model answer for mirror
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: {
        'conv-1': {
          thread: 'agy:conv-1',
          cwd: repo,
          hostPid: 8888,
          owedIds: [],
          turnStartStep: 1,
          messagesSize: 13,
          transcriptPath: transcript,
        },
      },
    }), 'utf8')
    writeFileSync(transcript, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'All checks passed.' }),
      JSON.stringify({ step_index: 2, source: 'USER', type: 'USER_INPUT', content: 'next' }),
      JSON.stringify({ step_index: 3, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'Mirrored terminal reply.' }),
    ].join('\n') + '\n', 'utf8')

    const mirrorCalls: string[][] = []
    const resMirror = await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL', transcriptPath: transcript },
      makeNoticesDeps(home, {
        cwd: repo,
        now: () => nowMs,
        hostPid: 8888,
        run: async (args) => {
          mirrorCalls.push([...args])
          return { code: 0, out: 'ok', err: '' }
        },
      }),
    )
    expect(resMirror).toEqual({})
    expect(mirrorCalls).toContainEqual([
      'chat', 'mirror', '--text=Mirrored terminal reply.', '--after', '13', '--thread', 'agy:conv-1',
    ])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('mcp_workbench_wb_chat_reply invokes wb chat reply --thread agy:<conv> and ask_question refuses while away', async () => {
  const home = makeScratch('chat-mcp-away-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    expect(mcpToolSchemas().some((t) => t.name === 'chat_reply')).toBe(true)

    const ran: Array<{ args: string[]; session: string; cwd?: string }> = []
    const broker = new McpBroker(makeMcpDeps(home, {
      run: async (args, opts) => {
        ran.push({ args: [...args], session: opts.session, cwd: opts.cwd })
        return { code: 0, out: 'sent to the web chat', err: '' }
      },
    }))

    const pre = await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_chat_reply',
      args: { text: 'Done with fix', to: ['m-1'] },
      conversationId: 'conv-z',
      cwd: repo,
      promptable: { ok: true },
    })
    expect(pre).toEqual({ decision: 'allow' })

    const callRes = await broker.callTool('mcp_workbench_wb_chat_reply', { text: 'Done with fix', to: ['m-1'] })
    expect(callRes.isError).toBe(false)
    expect(callRes.text).toBe('sent to the web chat')
    expect(ran).toEqual([{
      args: ['chat', 'reply', '--thread', 'agy:conv-z', '--text=Done with fix', '--to=m-1'],
      session: 'conv-z',
      cwd: repo,
    }])
    expect(readChatState(home).conversations['conv-z']?.repliedExplicitly).toBe(true)

    // an attached headless conversation answers as the thread wb registered, never `agy:<conv>` (#2041)
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: { 'conv-w': { thread: 'agy:conv-w-headless', threadParsed: true, cwd: repo, hostPid: 8888 } },
    }), 'utf8')
    ran.length = 0
    expect(await broker.pretool({
      op: 'pretool',
      toolName: 'mcp_workbench_wb_chat_reply',
      args: { text: 'Attached reply', to: ['m-2'] },
      conversationId: 'conv-w',
      cwd: repo,
      promptable: { ok: true },
    })).toEqual({ decision: 'allow' })
    expect((await broker.callTool('mcp_workbench_wb_chat_reply', { text: 'Attached reply', to: ['m-2'] })).isError).toBe(false)
    expect(ran).toEqual([{
      args: ['chat', 'reply', '--thread', 'agy:conv-w-headless', '--text=Attached reply', '--to=m-2'],
      session: 'conv-w',
      cwd: repo,
    }])
    expect(readChatState(home).conversations['conv-w']?.repliedExplicitly).toBe(true)

    // ask_question while away is denied with SAY['refusal.question']
    let awayFlag = true
    const consentDeps: ConsentDeps = {
      ...defaultConsentDeps({ HOME: home, WB_HOME: home }),
      cwd: () => repo,
      away: async () => awayFlag,
      queryGate: async () => null,
    }

    const denied = await handleConsentHook('PreToolUse', {
      tool_name: 'ask_question',
      tool_input: { questions: [{ header: 'Q', question: 'Which?' }] },
      conversation_id: 'conv-z',
      cwd: repo,
    }, consentDeps)
    expect(denied).toEqual({ decision: 'deny', reason: SAY['refusal.question'] })

    awayFlag = false
    const allowed = await handleConsentHook('PreToolUse', {
      tool_name: 'ask_question',
      tool_input: { questions: [{ header: 'Q', question: 'Which?' }] },
      conversation_id: 'conv-z',
      cwd: repo,
    }, consentDeps)
    expect(allowed).toEqual({})
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('normalizeStopErrorCode maps agy termination reasons to chat.py error codes', () => {
  expect(normalizeStopErrorCode('ERROR')).toBe('error')
  expect(normalizeStopErrorCode('MAX_INVOCATIONS')).toBe('max_invocations')
  expect(normalizeStopErrorCode('USER_CANCELED')).toBe('user_canceled')
  expect(normalizeStopErrorCode('  rate:limited! ')).toBe('rate_limited')
  expect(normalizeStopErrorCode('123')).toBe('error')
  expect(normalizeStopErrorCode('')).toBe('error')
  expect(normalizeStopErrorCode(undefined)).toBe('error')
  expect(normalizeStopErrorCode('a'.repeat(60))).toBe('a'.repeat(40))
})

test('an abnormal Stop settles owed m1 with an error row and never lets a later turn answer it (#2023)', async () => {
  const home = makeScratch('chat-stop-error-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    const nowMs = 1_700_000_000_000
    const transcript = join(home, 'transcript.jsonl')
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({ modes: { 'conv-1': nowMs } }), 'utf8')
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({ messages: {} }), 'utf8')
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: {
        'conv-1': {
          thread: 'agy:conv-1', cwd: repo, hostPid: 8888, owedIds: ['m1'], repliedExplicitly: false,
          turnStartStep: 0, transcriptPath: transcript,
        },
      },
    }), 'utf8')

    // Turn 1: the model started something, then the turn failed with ERROR
    writeFileSync(transcript, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'partial work' }),
    ].join('\n') + '\n', 'utf8')
    const errCalls: string[][] = []
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'ERROR', transcriptPath: transcript },
      makeNoticesDeps(home, {
        cwd: repo, now: () => nowMs, hostPid: 8888,
        run: async (args) => { errCalls.push([...args]); return { code: 0, out: 'ok', err: '' } },
      }),
    )).toEqual({})
    expect(errCalls).toContainEqual([
      'chat', 'reply', '--error', 'error', '--text=Antigravity turn ended (ERROR)', '--retry', 'manual',
      '--thread', 'agy:conv-1', '--to=m1',
    ])
    expect(errCalls).toContainEqual(['chat', 'ended', 'm1', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    expect(errCalls.some((c) => c.includes('--turn-answer') || c[1] === 'mirror' || c[1] === 'claim')).toBe(false)
    expect(readChatState(home).conversations['conv-1']?.owedIds).toEqual([])

    // Turn 2: its own answer never goes to m1
    writeFileSync(transcript, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'partial work' }),
      JSON.stringify({ step_index: 2, source: 'USER', type: 'USER_INPUT', content: 'again' }),
      JSON.stringify({ step_index: 3, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'UNRELATED TURN 2 ANSWER' }),
    ].join('\n') + '\n', 'utf8')
    const turn2Calls: string[][] = []
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'NO_TOOL_CALL', transcriptPath: transcript },
      makeNoticesDeps(home, {
        cwd: repo, now: () => nowMs, hostPid: 8888,
        run: async (args) => { turn2Calls.push([...args]); return { code: 0, out: 'ok', err: '' } },
      }),
    )).toEqual({})
    expect(turn2Calls.some((c) => (c[1] === 'reply' || c[1] === 'ended') && c.includes('m1'))).toBe(false)
    expect(turn2Calls.some((c) => c.includes('UNRELATED TURN 2 ANSWER') || c.includes('--text=UNRELATED TURN 2 ANSWER'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('an abnormal Stop after an explicit reply never posts an error row, yet ends the turn (#2023)', async () => {
  const home = makeScratch('chat-stop-explicit-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const nowMs = 1_700_000_000_000
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({ modes: { 'conv-1': nowMs } }), 'utf8')
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: {
        'conv-1': { thread: 'agy:conv-1', cwd: repo, hostPid: 8888, owedIds: ['m2'], repliedExplicitly: true },
      },
    }), 'utf8')

    const calls: string[][] = []
    expect(await handleStopHook(
      { conversationId: 'conv-1', cwd: repo, terminationReason: 'MAX_INVOCATIONS' },
      makeNoticesDeps(home, {
        cwd: repo, now: () => nowMs, hostPid: 8888,
        run: async (args) => { calls.push([...args]); return { code: 0, out: 'ok', err: '' } },
      }),
    )).toEqual({})
    expect(calls.some((c) => c[1] === 'reply' && c.includes('--error'))).toBe(false)
    expect(calls).toContainEqual(['chat', 'ended', 'm2', '--by', 'conv-1', '--thread', 'agy:conv-1'])
    const conv = readChatState(home).conversations['conv-1']
    expect(conv?.owedIds).toEqual([])
    expect(conv?.repliedExplicitly).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('an abnormal Stop through real bin/wb settles the sender wait, and the next turn answers it nothing (#2023)', async () => {
  const home = makeScratch('chat-stop-e2e-')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    const nowMs = Date.now()
    const conv = 'conv-e2e'
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({ modes: { [conv]: nowMs } }), 'utf8')

    // A terminal's wb opens agy:conv-e2e; the page posts m1 to it and its turn takes it
    const plain: Record<string, string | undefined> = { ...process.env, HOME: home, WB_HOME: home }
    for (const k of ['WB_TASK', 'OPENCODE_SESSION_ID', 'CLAUDECODE', 'ANTIGRAVITY_AGENT',
      'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA']) delete plain[k]
    const wbBin = join(PLUGIN_ROOT, '..', 'bin', 'wb')
    const run = (args: string[], extra: Record<string, string> = {}) => spawnSync(wbBin, args, {
      cwd: repo, env: { ...plain, ...extra }, encoding: 'utf8',
    })
    expect(run(['chat', 'thread', '--driver', 'agy', '--session', conv, '--pid', String(process.pid), '--cwd', repo]).status).toBe(0)
    const py = (code: string) => spawnSync('python3', ['-c', code], {
      cwd: repo, encoding: 'utf8', env: { ...plain, WB_HOME: home, PYTHONPATH: join(PLUGIN_ROOT, '..') },
    })
    const sent = py('from workbench import chat\n'
      + `print(chat.send('ping from the page', 'user', thread='agy:${conv}')['id'])`)
    expect(sent.status).toBe(0)
    const m1 = sent.stdout.trim()
    expect(m1.length).toBeGreaterThan(0)

    const agy: Record<string, string> = { HOME: home, WB_HOME: home, ANTIGRAVITY_AGENT: '1' }
    expect(run(['chat', 'claim', m1, '--by', conv, '--thread', `agy:${conv}`], agy).status).toBe(0)
    expect(run(['chat', 'ack', m1, '--by', conv, '--how', 'now', '--thread', `agy:${conv}`, '--away'], agy).status).toBe(0)

    const t1 = join(home, 'transcript-1.jsonl')
    writeFileSync(t1, JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }) + '\n', 'utf8')
    writeFileSync(join(home, 'agy-chat.json'), JSON.stringify({
      conversations: { [conv]: { thread: `agy:${conv}`, cwd: repo, owedIds: [m1], turnStartStep: 0, transcriptPath: t1 } },
    }), 'utf8')

    const waitState = () => {
      const res = py('import json\nfrom workbench import chat\n'
        + `print(json.dumps(chat.wait_state(${JSON.stringify(m1)}, 'user')))`)
      expect(res.status).toBe(0)
      return JSON.parse(res.stdout.trim()) as { done: boolean; replies: Array<{ kind?: string; code?: string }> }
    }
    // The Stop hook's env is the host's: a bun test runs under some marks (a lane's WB_TASK) it never
    // has, and makeNoticesDeps lets its own env win over these; its default run is a stub, so the real
    // wb runs here
    const hookEnv: Record<string, string | undefined> = { ...process.env, HOME: home, WB_HOME: home, WB_BIN: wbBin }
    for (const k of ['WB_TASK', 'WB_HEADLESS', 'WB_SCHEDULE', 'OPENCODE_SESSION_ID', 'CLAUDECODE',
      'ANTIGRAVITY_CONVERSATION_ID', 'ANTIGRAVITY_SOURCE_METADATA']) delete hookEnv[k]
    const hookDeps = () => ({ ...makeNoticesDeps(home, { cwd: repo, env: hookEnv }), run: defaultNoticesDeps(hookEnv).run })

    // Before the failed Stop, the sender's wait is not settled
    expect(waitState().done).toBe(false)

    expect(await handleStopHook(
      { conversationId: conv, cwd: repo, terminationReason: 'ERROR', transcriptPath: t1 },
      hookDeps(),
    )).toEqual({})
    const settled = waitState()
    expect(settled.done).toBe(true)
    expect(settled.replies.some((r) => r.kind === 'error' && r.code === 'error')).toBe(true)
    expect(readChatState(home).conversations[conv]?.owedIds).toEqual([])

    // The next turn's own answer never reaches m1
    const t2 = join(home, 'transcript-2.jsonl')
    writeFileSync(t2, [
      JSON.stringify({ step_index: 0, source: 'USER', type: 'USER_INPUT', content: 'hi' }),
      JSON.stringify({ step_index: 1, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'UNRELATED' }),
    ].join('\n') + '\n', 'utf8')
    const turn2Calls: string[][] = []
    expect(await handleStopHook(
      { conversationId: conv, cwd: repo, terminationReason: 'NO_TOOL_CALL', transcriptPath: t2 },
      { ...hookDeps(),
        run: async (args, opts) => {
          turn2Calls.push([...args])
          return defaultNoticesDeps(hookEnv).run(args, opts)
        } },
    )).toEqual({})
    expect(turn2Calls.some((c) => (c[1] === 'reply' || c[1] === 'ended') && c.includes(`--to=${m1}`))).toBe(false)
    const rows = readFileSync(join(home, 'chat', 'messages.jsonl'), 'utf8').trim().split('\n')
      .map((l) => JSON.parse(l) as { from?: string; re?: string[]; text?: string })
    expect(rows.some((r) => r.from === 'claude' && (r.re ?? []).includes(m1) && r.text === 'UNRELATED')).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
}, 120_000)  // six real `bin/wb`/`cli.ts` spawns: > 5 s with 2+ panes running, and far more on a loaded host (Bun's default per-test limit)

test('the page names an Antigravity conversation its own driver: a UUID receipt reads Antigravity, and its open thread names the strip and the box (#2029)', () => {
  // the built page's own code, not a copy of it: DRIVER_NAMES to readBy, and driverKind, sliced out of
  // workbench/chat_static/app.js as web.py builds it and run on stubs of what they read
  const page = readFileSync(join(PLUGIN_ROOT, '..', 'workbench/chat_static/app.js'), 'utf8')
  const from = page.indexOf('const DRIVER_NAMES ='), to = page.indexOf('function metaFor(')
  expect(from).toBeGreaterThan(0)
  expect(to).toBeGreaterThan(from)
  const kindFrom = page.indexOf('function driverKind()'), kindTo = page.indexOf('function storyInto(')
  expect(kindFrom).toBeGreaterThan(0)
  expect(kindTo).toBeGreaterThan(kindFrom)
  const uuid = 'e9ea867b-6bdf-4ffc-aaf3-8da4aef2d7a8', AGY = 'agy:' + uuid, PL = 'claude:cc-1'
  const threads = [
    { thread: PL, title: 'cc-wb', repo: '/home/u/wb', driver: 'claude' },
    { thread: AGY, title: 'workbench · e9ea86', repo: '/home/u/wb', driver: 'agy' },
  ]
  const make = (open: string) => {
    const state = { messages: [], listener: { session: 'cc-1', tool: 'claude', cwd: '/home/u/other', driver: { tool: 'claude' } },
      threads, driver: { driver: 'claude-code', state: 'idle' } }
    const threadOf = (id: string) => threads.find(t => t.thread === id) || null
    const openThread = () => (open && threadOf(open) ? open : '')
    const STORY_DRIVERS = { 'claude-code': { who: 'Claude' }, opencode: { who: 'OpenCode' }, agy: { who: 'Antigravity' }, any: { who: 'Claude or OpenCode' } }
    const fn = new Function('state', 'threadOf', 'openThread', 'STORY_DRIVERS', 't',
      page.slice(from, to) + '\n' + page.slice(kindFrom, kindTo)
      + '\nreturn { threadDriverName, driverName, readBy, driverKind }')
    return fn(state, threadOf, openThread, STORY_DRIVERS, (s: string) => s) as {
      threadDriverName(id?: string): string; driverName(): string; readBy(m: unknown): string; driverKind(): string }
  }
  const receipt = (thread: string | undefined, by: string) => ({ from: 'user', ts: 1, received: { by, how: 'now', ts: 1, ...(thread ? { thread } : {}) }, ...(thread ? { thread } : {}) })
  // the conversation shown names the strip, the box and the story, whatever listens elsewhere
  const all = make('')
  expect(all.driverName()).toBe('Claude')
  expect(all.driverKind()).toBe('claude-code')
  const onAgy = make(AGY)
  expect(onAgy.driverName()).toBe('Antigravity')
  expect(onAgy.driverKind()).toBe('agy')
  expect(onAgy.threadDriverName(AGY)).toBe('Antigravity')
  expect(make(PL).driverName()).toBe('Claude')
  expect(make(PL).driverKind()).toBe('claude-code')
  // Read by: readBy's receipt, by its conversation; a bare UUID by its `agy:<id>` in the list; a
  // legacy one with no conversation by Claude Code's UUID; OpenCode's `ses_…`
  expect(all.readBy(receipt(AGY, uuid))).toBe('Antigravity')
  expect(onAgy.readBy(receipt(AGY, uuid))).toBe('Antigravity')
  expect(all.readBy(receipt(undefined, uuid))).toBe('Antigravity')
  expect(make('claude:other').readBy(receipt(undefined, '8c2f5f4e-0000-4000-8000-000000000000'))).toBe('Claude')
  expect(all.readBy(receipt('opencode:ses_1', 'ses_1'))).toBe('OpenCode')
  expect(all.readBy(receipt(undefined, 'ses_1'))).toBe('OpenCode')
  expect(all.readBy(receipt(PL, 'cc-1'))).toBe('Claude')
  // drawOpenDependent must not suppress drawStory when the state's driver first arrives with no
  // conversation open: at boot render() draws the story's `any` ("Message Claude or OpenCode"), then
  // apply()'s first state names Claude, and the box must change (#2029, the review)
  const depFrom = page.indexOf('let openDrawn ='), depTo = page.indexOf('const threadsOn =')
  expect(depFrom).toBeGreaterThan(0)
  expect(depTo).toBeGreaterThan(depFrom)
  const boot = (() => {
    const state = { messages: [] as unknown[], listener: { session: 'cc-1', tool: 'claude', cwd: '/home/u/other', driver: { tool: 'claude' } },
      threads, driver: null as { driver: string } | null }
    const threadOf = (id: string) => threads.find(t => t.thread === id) || null
    const openThread = () => ''
    const STORY_DRIVERS = { 'claude-code': { who: 'Claude' }, opencode: { who: 'OpenCode' }, agy: { who: 'Antigravity' }, any: { who: 'Claude or OpenCode' } }
    const draws: string[] = []
    const fn = new Function('state', 'threadOf', 'openThread', 'STORY_DRIVERS', 'drawTasks', 'drawStory',
      page.slice(from, to) + '\n' + page.slice(kindFrom, kindTo) + '\n' + page.slice(depFrom, depTo)
      + '\nreturn { driverKind, drawOpenDependent }')
    return { state, draws, r: fn(state, threadOf, openThread, STORY_DRIVERS, () => draws.push('tasks'), () => draws.push('story')) as {
      driverKind(): string; drawOpenDependent(): void } }
  })()
  boot.r.drawOpenDependent()  // boot: nothing known yet, the story's `any`
  expect(boot.draws).toEqual(['tasks', 'story'])
  expect(boot.r.driverKind()).toBe('any')
  boot.state.driver = { driver: 'claude-code' }  // the first state, still no conversation open
  boot.draws.length = 0
  boot.r.drawOpenDependent()
  expect(boot.draws).toEqual(['tasks', 'story'])  // the box says Claude now, not Claude or OpenCode
  expect(boot.r.driverKind()).toBe('claude-code')
})

test('wb-agy-wait passes --chat by default for bare wait and omits --chat for --backlog or named task', async () => {
  const home = makeScratch('chat-wait-bin-')
  try {
    const fakeWb = join(home, 'fake-wb')
    const outArgs = join(home, 'wb.args')
    writeFileSync(
      fakeWb,
      [
        '#!/bin/sh',
        'set -eu',
        `printf '%s\n' "$*" > "${outArgs}"`,
        'exit 0',
      ].join('\n') + '\n',
      'utf8',
    )
    chmodSync(fakeWb, 0o755)

    const runWait = (args: string[]) => new Promise<number | null>((done) => {
      const child = spawn(WAIT_BIN, args, {
        env: { ...process.env, HOME: home, WB_HOME: home, WB_BIN: fakeWb },
        stdio: ['ignore', 'pipe', 'pipe'],
      })
      child.on('close', (c) => done(c))
    })

    expect(await runWait(['--session', 'conv-w1', '--timeout', '5'])).toBe(0)
    expect(readFileSync(outArgs, 'utf8').trim()).toBe('wait --chat --timeout 5')

    expect(await runWait(['--session', 'conv-w1', '--chat', '--timeout', '5'])).toBe(0)
    expect(readFileSync(outArgs, 'utf8').trim()).toBe('wait --chat --timeout 5')

    expect(await runWait(['--session', 'conv-w1', '--backlog', 'nightly'])).toBe(0)
    expect(readFileSync(outArgs, 'utf8').trim()).toBe('wait --backlog nightly')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})


test('#2035: a turn\'s later PreInvocation still clears a denied ticket and delivers the web chat, but keeps its start\'s messagesSize so Stop mirrors the reply once', async () => {
  const home = makeScratch('chat-turn-')
  const gate = join(home, 'agy-gate')
  try {
    const repo = join(home, 'repo')
    mkdirSync(repo, { recursive: true })
    mkdirSync(join(home, 'chat'), { recursive: true })
    const nowMs = 1_700_000_000_000
    const tsSec = Math.floor(nowMs / 1000) - 5
    const conv = 'conv-1'
    writeFileSync(join(home, 'setup.json'), '{"done":true}\n', 'utf8')
    // in mode already: a turn's start shows its context, opens nothing else, and its claim takes the
    // boundary the step 0 `wb_chat_reply` is written past
    writeFileSync(join(home, 'agy-modes.json'), JSON.stringify({
      modes: { [conv]: nowMs },
      conversations: { [conv]: { lastCheckpointStep: 12, lastStepIdx: 12, said: { notes: '', wakeOff: false, coding: 'decide', routes: '', workflows: 'off' }, tasksSig: '', away: false } },
    }) + '\n', 'utf8')
    const conf = join(home, '.config', 'workbench')
    mkdirSync(conf, { recursive: true })
    writeFileSync(join(conf, 'chat.json'), JSON.stringify({ mirror: true }), 'utf8')
    writeFileSync(join(home, 'chat', 'messages.jsonl'), '{"id":"x"}\n', 'utf8')
    writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
      messages: { 'm-web': { id: 'm-web', from: 'carbon', role: 'agent', text: 'status?', thread: `agy:${conv}`, ts: tsSec } },
    }), 'utf8')

    // a `force_ask` ticket the user never answered is left unconsumed: agy skips PostToolUse on a Deny
    const env = { HOME: home, WB_HOME: home, WB_AGY_GATE_DIR: gate }
    const broker = new McpBroker({ ...defaultMcpDeps(env), env, now: () => nowMs, run: async () => ({ code: 0, out: '', err: '' }) })
    const server = await startGateSocket(broker, { dataDir: gate })
    let atStart = 0
    let preStep = 0
    try {
      broker._seedTicketForTest('route', { args: ['trivial', 'm-one'] }, conv, repo)
      // a `gated: true` one, as a `force_ask` left it (the helper's own are unprompted and stay)
      const seeded = (broker as unknown as { tickets: Map<string, { gated: boolean }> }).tickets
      for (const t of seeded.values()) t.gated = true
      expect(broker.hasTicket('route', { args: ['trivial', 'm-one'] })).toBe(true)

      const deps = makeModeDeps(home, { cwd: repo, hostPid: 7777, now: () => nowMs, env, run: async () => ({ ok: true, out: 'ok' }) })
      const hooked = { ...deps, clearGated: async (cid: string) => broker.clearGated(cid) }
      const transcript = join(home, 'transcript.jsonl')
      const answer = { conversationId: conv, lastUserInput: '/workbench check the build', cwd: repo, initialNumSteps: 10 }
      writeFileSync(transcript, [
        JSON.stringify({ step_index: 12, source: 'USER', type: 'USER_INPUT', content: '/workbench check the build' }),
        JSON.stringify({ step_index: 13, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'Let me reply.' }),
      ].join('\n') + '\n', 'utf8')

      // step 0's `wb_chat_reply` answered m-web itself, and that row is past the turn's start
      writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({ messages: {} }), 'utf8')
      writeChatState(home, {
        conversations: { [conv]: { thread: `agy:${conv}`, cwd: repo, hostPid: 7777, owedIds: [], repliedExplicitly: true, turnStartStep: 12, messagesSize: 11, transcriptPath: transcript, updatedAt: nowMs } },
      })
      writeFileSync(join(home, 'chat', 'messages.jsonl'), '{"id":"x"}\n{"id":"reply"}\n', 'utf8')
      preStep = statSync(join(home, 'chat', 'messages.jsonl'), { throwIfNoEntry: false })?.size ?? 0

      // the turn's start also delivers a new message into it
      writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({
        messages: { 'm-next': { id: 'm-next', from: 'user', text: 'and then?', thread: `agy:${conv}`, ts: tsSec + 1 } },
      }), 'utf8')
      await handleHook('PreInvocation', {
        ...answer, stepIdx: 12, invocationNum: 0, transcriptPath: transcript,
      }, hooked)
      atStart = readChatState(home).conversations[conv]!.messagesSize ?? 0
      // the turn's start takes the boundary past the step 0 reply, so Stop never mirrors it again
      expect(atStart).toBe(preStep)

      // invocation 1 of the same turn: the denied ticket is cleared and the web chat is delivered
      const s1 = textsOf(await handleHook('PreInvocation', {
        ...answer, stepIdx: 13, invocationNum: 1, transcriptPath: transcript,
      }, hooked))
      expect(broker.hasTicket('route', { args: ['trivial', 'm-one'] })).toBe(false)
      expect(s1.some((t) => t.includes('[workbench-chat]') && t.includes('and then?'))).toBe(true)

      // invocation 2 claims no message, but a reply row of the step before is written by then: the
      // boundary is the turn's, never a step's, so it is not moved past that step's reply (#2035)
      writeFileSync(join(home, 'chat', 'messages.jsonl'), '{"id":"x"}\n{"id":"reply"}\n{"id":"mid"}\n', 'utf8')
      writeFileSync(join(home, 'chat', 'open.json'), JSON.stringify({ messages: {} }), 'utf8')
      expect(await handleHook('PreInvocation', {
        ...answer, stepIdx: 14, invocationNum: 2, transcriptPath: transcript,
      }, hooked)).toBeDefined()
      expect(readChatState(home).conversations[conv]!.messagesSize).toBe(atStart)
    } finally {
      await server.close()
    }

    // a later step answered m-next itself (its `wb chat reply` empties `owedIds`): then the turn's
    // end is a mirror, whose start must still be the turn's boundary, not a later step's
    const settled = readChatState(home)
    writeChatState(home, {
      ...settled,
      conversations: { ...settled.conversations, [conv]: { ...settled.conversations[conv]!, owedIds: [], repliedExplicitly: true } },
    })

    // Stop, mirror on: the turn's answer is mirrored once, after the reply step 0 already made
    writeFileSync(join(home, 'transcript.jsonl'), [
      JSON.stringify({ step_index: 12, source: 'USER', type: 'USER_INPUT', content: '/workbench check the build' }),
      JSON.stringify({ step_index: 13, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'Let me reply.' }),
      JSON.stringify({ step_index: 14, source: 'MODEL', type: 'PLANNER_RESPONSE', content: 'All checks passed.' }),
    ].join('\n') + '\n', 'utf8')
    const stopCalls: string[][] = []
    await handleStopHook(
      { conversationId: conv, cwd: repo, terminationReason: 'NO_TOOL_CALL', transcriptPath: join(home, 'transcript.jsonl') },
      makeNoticesDeps(home, {
        cwd: repo, now: () => nowMs, hostPid: 7777,
        run: async (args) => { stopCalls.push([...args]); return { code: 0, out: 'ok', err: '' } },
      }),
    )
    const mirrored = stopCalls.filter((a) => a[1] === 'mirror')
    expect(mirrored).toHaveLength(1)
    expect(mirrored[0]).toEqual(['chat', 'mirror', '--text=All checks passed.', '--after', String(atStart), '--thread', `agy:${conv}`])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

const textsOf = (out: { injectSteps?: readonly { systemMessage: { systemMessage: string } }[] }): string[] =>
  (out.injectSteps ?? []).map((s) => s.systemMessage.systemMessage)
