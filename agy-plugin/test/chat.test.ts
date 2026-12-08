import { expect, test } from 'bun:test'
import { spawn } from 'node:child_process'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, statSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { AGY as SAY } from '../../mod/hooks/story.ts'
import {
  AGY_REPLY_ID,
  LATE_MS,
  agyAddressedTo,
  chatPrompt,
  lateNote,
  latestAssistantText,
  readChatState,
  startListenerLifecycle,
  stoppedNote,
} from '../chat.ts'
import { defaultConsentDeps, handleConsentHook, type ConsentDeps } from '../consent.ts'
import { McpBroker, mcpToolSchemas, type McpDeps } from '../mcp.ts'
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

    // 1. Guards: WB_TASK makes zero wb calls; USER_CANCELED drops busy without claiming or settling owedIds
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
    expect(cancelCalls.some((c) => c[1] === 'claim' || c[1] === 'reply' || c[1] === 'ended' || c[0] === 'ack')).toBe(false)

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
