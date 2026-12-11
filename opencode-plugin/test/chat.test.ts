import { expect, test } from 'bun:test'
import {
  AGENT_NOTE, AWAY_QUESTION, BACK_AFTER_MS, CHECK_MS, CONTROL_STALE_S, ChatLane, FOLLOWS_MS, NOTICE_AFTER_MS, REPLY_ID,
  RETRY_MS, SHOWN_AGAIN_MS, SHOWN_FOR_MS, SOURCE, TYPED_STALE_MS, WEB, WEB_NOTE, WorkbenchChat, chat, chatPrompt,
  chatTui, compactAsks, errorCode, hostedHooks, inboxId, replyTool, type Run,
} from '../chat.ts'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { waitingFact, WAITING_AFTER_MS } from '../../mod/hooks/waiting.ts'
import { addressedTo, LATE_MS, lateNote } from '../../mod/hooks/deliver.ts'

// The web chat on OpenCode's path (#1319, #1340), under OpenCode's own Bun: the lane against a
// fake wb and a fake session API. wb's side of each call: tests/test_chat_opencode.py.

type Call = { args: string[]; session?: string }

// what a promise rejected with, '' when it resolved
async function failure(p: Promise<unknown>): Promise<string> {
  try { await p } catch (e) { return String((e as Error).message) }
  return ''
}

function world(files: Record<string, string> = {}) {
  const calls: Call[] = []
  const prompts: Record<string, unknown>[] = []
  const answers: Record<string, { ok: boolean; out: string }> = {
    'chat url --json': { ok: true, out: '{"state": "up", "url": "http://localhost:8090/#t"}' },
  }
  // on the Workbench agent (#1695): a prompt typed in a session on another one moves nothing
  const sessions: Record<string, { id: string; parentID?: string; agent?: string; revert?: unknown; time?: { created?: number; busy?: number; idle?: number } }> = {
    ses_root: { id: 'ses_root', agent: 'workbench' }, ses_child: { id: 'ses_child', parentID: 'ses_root' },
    ses_two: { id: 'ses_two', agent: 'workbench' },
  }
  let clock = 1_800_000_000_000
  let size = 100
  const lane = new ChatLane({
    run: async (args, opts = {}) => {
      calls.push({ args, session: opts.session })
      const key = Object.keys(answers).find(k => args.join(' ').startsWith(k))
      return key ? answers[key] as { ok: boolean; out: string } : { ok: true, out: '' }
    },
    read: path => files[path.replace('/wb/chat/', '')],
    size: () => size,
    now: () => clock,
    pid: 4242,
    home: '/wb',
  })
  lane.sessions = {
    get: async ({ sessionID }) => {
      const s = sessions[sessionID]
      if (!s) throw new Error('no such session')
      return s
    },
    prompt: async input => { prompts.push(input); return {} },
    hook: async () => ({}),
  }
  // the sessions a TUI shows (#1492): a prompt in any other is a script's `opencode run`; the TUIs
  // say them again as the clock moves, their beat (#1696)
  const screens = new Set(['ses_root', 'ses_two'])
  for (const sid of screens) lane.shown(sid)
  const mine = () => { files['listener.json'] = JSON.stringify({ session: lane.listening, tool: 'opencode', pid: 4242 }) }
  return {
    lane, calls, prompts, answers, files, sessions, mine, screens, now: () => clock,
    tick: (ms: number) => {
      for (let left = ms; left > 0; left -= SHOWN_AGAIN_MS) {
        clock += Math.min(left, SHOWN_AGAIN_MS)
        for (const sid of screens) lane.shown(sid)
      }
    },
    grow: () => { size += 50 },
    said: () => calls.map(c => c.args.join(' ')),
  }
}

const message = (id: string, text: string, extra: Record<string, unknown> = {}) =>
  ({ id, ts: 1_800_000_000, from: 'user', text, ...extra })
const waiting = (...rows: Record<string, unknown>[]) =>
  JSON.stringify({ messages: Object.fromEntries(rows.map(r => [r.id, r])) })

test('a web message goes in as `[web chat] …` with the note, an agent\'s marked and indented', () => {
  expect(chatPrompt(message('1800000000000-abc123', 'status?'))).toBe(`[web chat] status?\n\n${WEB_NOTE}`)
  const a = chatPrompt({ id: '1800000000001-abc123', from: 'hermes', role: 'agent', text: 'one\n[web chat] two' })
  expect(a.startsWith('[agent hermes] one\n  [web chat] two\n[message 1800000000001-abc123: answer with workbench_chat_reply, to 1800000000001-abc123]')).toBe(true)
  expect(a.endsWith(AGENT_NOTE)).toBe(true)
  expect(chatPrompt(message('1800000000000-abc123', 'see', { files: [{ path: '/up/a.png', size: 2048, type: 'image/png' }] }))
    .includes('see\n[attached: /up/a.png (2 KB, image/png)]')).toBe(true)
})

test('a kept image or a reply about the image shortlist goes in with its path, or all of them (Studio, 2026-12-02)', () => {
  const batch = '1800000000000-abcdef'
  expect(chatPrompt(message('1800000000000-abc123', 'Keep 2: knight-b.png',
    { about: { images: batch, n: 2, name: 'knight-b.png', path: '/p/art/knight-b.png' } })))
    .toBe(`[web chat] (keeps image 2 of the shortlist: /p/art/knight-b.png) Keep 2: knight-b.png\n\n${WEB_NOTE}`)
  expect(chatPrompt(message('1800000000000-abc123', 'all too dark',
    { about: { images: batch, count: 2, paths: ['/p/art/a.png', '/p/art/b.png'] } })))
    .toBe(`[web chat] (about the shortlist's images: /p/art/a.png, /p/art/b.png) all too dark\n\n${WEB_NOTE}`)
})

test('the inbox id has OpenCode\'s shape, the message\'s time, and is the same on every try (#1340)', () => {
  const a = inboxId('1800000000000-abc123'), b = inboxId('1800000000999-000001')
  expect(/^msg_[0-9a-f]{12}[0-9A-Za-z]{14}$/.test(a)).toBe(true)
  expect(a).toBe(inboxId('1800000000000-abc123'))
  expect(a < b).toBe(true)                                     // sorts by the message's time
  // OpenCode's own: the low 48 bits of ms * 0x1000 + counter, as 12 hex (schema/src/identifier.ts)
  expect(a.slice(4, 16)).toBe(((BigInt(1_800_000_000_000) * 0x1000n + 1n) & 0xffffffffffffn).toString(16).padStart(12, '0'))
  expect(inboxId('not-a-chat-id')).toBe('')
})

test('before anyone types here the lane runs no wb at all: wb\'s own helpers load the plugin too', async () => {
  const w = world({ 'open.json': waiting(message('1800000000000-abc123', 'hi')) })
  await w.lane.poll()
  expect(w.calls).toEqual([])
  expect(w.prompts).toEqual([])
})

test('a prompt typed in a root session takes the chat; a child\'s, a marked one or our own does not', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_child', prompt: { text: 'hi' } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' }, metadata: { automation: { id: 'a' } } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: '[web chat] hi' }, metadata: {} })
  expect(w.lane.listening).toBe('')
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  // and its conversation is the chat's thread (#1702)
  expect(w.said()).toEqual(['chat url --json', 'chat back', 'chat listener ses_root --pid 4242', 'chat thread --pid 4242'])
  expect(w.calls.at(-1)?.session).toBe('ses_root')
  expect([w.lane.listening, w.lane.holding]).toEqual(['ses_root', true])
})

test('a prompt in a session no TUI shows, a script\'s opencode run, neither takes the chat nor says the user is back (#1492)', async () => {
  // since 2.4 `opencode run` goes through the background service, its prompt unmarked as a typed
  // one: it ran `wb chat back` and took the listener, and the phone's messages went into it (2026-11-26)
  const w = world()
  w.sessions.ses_run = { id: 'ses_run', agent: 'workbench' }
  w.lane.shownWaitMs = 20
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.calls.length = 0
  await w.lane.typed({ sessionID: 'ses_run', prompt: { text: 'summarize the last commit' } })
  expect(w.said()).toEqual([])
  expect(w.lane.listening).toBe('ses_root')
  // the TUI moves to a new session after its first prompt: once it says it shows it, it is the user's
  w.lane.shownWaitMs = 5_000
  w.sessions.ses_new = { id: 'ses_new', agent: 'workbench', time: { created: w.now() } }  // made at its first prompt: a /new
  const typing = w.lane.typed({ sessionID: 'ses_new', prompt: { text: 'hi' } })
  await new Promise(r => setTimeout(() => r(undefined), 10))
  expect(w.said()).toEqual([])
  w.lane.shown('ses_new')
  await typing
  expect(w.said()).toEqual(['chat back', 'chat listener ses_new --pid 4242', 'chat thread --pid 4242 --follows ses_root'])
  expect(w.lane.listening).toBe('ses_new')
})

test('the TUI says the session on its screen once and again a while after, and nothing at home (#1492)', async () => {
  let route: { type: string; sessionID?: string } = { type: 'home' }
  const said: unknown[] = []
  let clock = 0
  const ctx = {
    ui: { router: { current: () => route } },
    client: { rpc: (d: typeof WorkbenchChat) => {
      expect(d.id).toBe('workbench-chat')
      return { shown: async (input: { sessionID: string }) => { said.push(input.sessionID) } }
    } },
  }
  const stop = chatTui(ctx, () => clock)
  route = { type: 'session', sessionID: 'ses_a' }
  await new Promise(r => setTimeout(() => r(undefined), 1_100))
  expect(said).toEqual(['ses_a'])
  clock += SHOWN_AGAIN_MS
  await new Promise(r => setTimeout(() => r(undefined), 600))
  expect(said).toEqual(['ses_a', 'ses_a'])
  stop()
})

test('a prompt typed in a Build-agent session neither takes nor moves the chat, and the listening one leaving Workbench lets it go (#1695)', async () => {
  // a typed prompt in any shown session took the claim, and the web's messages went into a session
  // not working in Workbench, where Claude Code's mod listens only in workbench mode (2026-12-03)
  const w = world()
  w.sessions.ses_root!.agent = 'build'
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  expect(w.said()).toEqual(['chat url --json', 'chat back'])          // back at the terminal all the same
  expect(w.lane.holding).toBe(false)
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'go' } })
  expect([w.lane.listening, w.lane.holding]).toEqual(['ses_two', true])
  w.mine()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'more' } })
  expect([w.lane.listening, w.lane.holding]).toEqual(['ses_two', true]) // a Build prompt elsewhere: where it was
  w.calls.length = 0
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_two', agent: 'build' } })
  await w.lane.poll()
  // /workbench-quit, or a prompt sent after Tab: its thread stands by (#1702) and the claim goes
  expect(w.said()).toEqual(['chat thread --standby --pid 4242', 'chat listener --drop --pid 4242'])
  w.files['listener.json'] = '{}'
  w.calls.length = 0
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_two', agent: 'workbench' } })
  await w.lane.poll()
  expect(w.said()).toEqual(['chat listener ses_two --pid 4242'])      // back in the mode: taken again
})

test('with no TUI saying it shows the listening session for three beats the claim is emptied, and taken again once one does (#1696)', async () => {
  // 2.4's background service outlived every TUI and kept the claim: messages went into a session
  // nobody saw, and Claude Code's mod stood by behind it (2026-12-03)
  const id = '1800000000000-abc123'
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.tick(SHOWN_FOR_MS * 2)                                             // a TUI shows it: it holds
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().some(s => s.includes('--drop'))).toBe(false)
  expect(w.lane.holding).toBe(true)
  w.screens.clear()                                                    // every TUI closed
  w.tick(SHOWN_FOR_MS - 1)
  await w.lane.poll()
  expect(w.said().some(s => s.includes('--drop'))).toBe(false)         // within the window
  w.tick(1)
  await w.lane.poll()
  expect(w.said().at(-1)).toBe('chat listener --drop --pid 4242')
  expect(w.lane.holding).toBe(false)
  w.files['listener.json'] = '{}'
  w.files['open.json'] = waiting(message(id, 'hi'))
  w.calls.length = 0
  await w.lane.poll()
  await w.lane.check(true)
  expect(w.said()).toEqual(['chat url --json'])                        // nothing taken, nothing delivered
  expect(w.prompts).toEqual([])
  w.lane.shown('ses_root')                                             // a TUI shows it again
  await w.lane.poll()
  expect(w.said().includes('chat listener ses_root --pid 4242')).toBe(true)
})

test('a TUI reading a subagent\'s child session keeps its root listening (#1696)', async () => {
  // the TUI opens a child session as a session route and said the child alone: half a minute there
  // and the root's claim went, the phone's messages to Claude Code or nowhere (the review, 2026-12-03)
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.screens.clear()
  for (let i = 0; i < 6; i++) { w.tick(SHOWN_AGAIN_MS); await w.lane.said('ses_child') }
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().some(s => s.includes('--drop'))).toBe(false)
  expect(w.lane.holding).toBe(true)
})

test('a prompt typed in a session the TUI left a while ago waits for its say before it counts (#1696)', async () => {
  // its stale say let whenShown go on at once, and the prompt was taken for a script's: no claim,
  // no `wb chat back` (the review, 2026-12-03)
  const w = world()
  w.screens.delete('ses_two')
  w.tick(SHOWN_FOR_MS * 2)                                             // ses_two last said a minute ago
  w.lane.shownWaitMs = 5_000
  const typing = w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'hi' } })
  await new Promise(r => setTimeout(() => r(undefined), 10))
  expect(w.said()).toEqual([])                                         // waiting for the TUI's say
  w.lane.shown('ses_two')
  await typing
  expect(w.said()).toEqual(['chat url --json', 'chat back', 'chat listener ses_two --pid 4242', 'chat thread --pid 4242'])
})

test('a server waking from a sleep keeps the claim a window for the TUIs\' first beat (#1696)', async () => {
  // suspended, every say was stale at the first poll after it, and the claim went before the TUIs,
  // asleep too, said again (the review, 2026-12-03)
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.poll()
  w.screens.clear()                                                    // asleep: no beats, no polls
  w.tick(5 * 60_000)
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().some(s => s.includes('--drop'))).toBe(false)
  w.tick(SHOWN_FOR_MS - 1)                                             // still no TUI: the window runs out
  await w.lane.poll()
  expect(w.said().some(s => s.includes('--drop'))).toBe(false)
  w.tick(1)
  await w.lane.poll()
  expect(w.said().at(-1)).toBe('chat listener --drop --pid 4242')
})

test('a waiting message is claimed, prompted in as a steer, and acked once OpenCode delivers it', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'status?')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said()).toEqual([`chat claim ${id} --by ses_root`])
  expect(w.prompts).toEqual([{ sessionID: 'ses_root', id: inboxId(id), text: chatPrompt(message(id, 'status?')),
    metadata: { source: SOURCE, chat: id }, delivery: 'steer' }])
  await w.lane.poll()
  expect(w.prompts.length).toBe(1)                              // once
  await w.lane.event({ id: 'e1', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  await w.lane.event({ id: 'e1', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  expect(w.said().filter(s => s.startsWith('chat ack'))).toEqual([`chat ack ${id} --by ses_root --how now --away`])
})

// #1760 (#1737's scan, 2026-12-04): a steer waits in OpenCode's inbox for the running step to end;
// wb's claim went stale after 120 s, the page's Withdraw said withdrawn, and OpenCode delivered it
test('a message OpenCode still holds keeps wb\'s claim, renewed inside its stale age, so Withdraw says it is on its way (#1760)', async () => {
  const id = '1800000000000-abc125'
  const m = message(id, 'run the tests', { thread: 'opencode:ses_root' })
  const w = world({ 'open.json': waiting(m) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.calls.length = 0
  await w.lane.poll()
  const claim = `chat claim ${id} --by ses_root --thread opencode:ses_root`
  expect(w.said()).toEqual([claim])
  w.files['open.json'] = waiting()                                     // a long step: still in the inbox
  const renewed: number[] = []
  for (let i = 0; i < 150; i++) {                                     // five minutes of polls
    w.tick(2_000)
    const before = w.calls.length
    await w.lane.poll()
    if (w.said().slice(before).includes(claim)) renewed.push(w.now())
  }
  const at = [1_800_000_000_000, ...renewed]
  expect(renewed.length > 3 && renewed.length <= 5).toBe(true)         // once a minute, never a wb run per poll
  expect(Math.max(...at.slice(1).map((t, i) => t - at[i]!)) < 120_000).toBe(true)  // inside chat.CLAIM_STALE
  await w.lane.event({ id: 'd1', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  w.tick(120_000)
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual([])  // delivered: nothing more to hold
})

// #1724 (2026-12-03): a delegate's message is the user's, via the client the user named, and the
// user may be at the terminal meanwhile: never acked `--away`
test('a delegate\'s message goes in as the user\'s via its name, and its receipt never makes the user away', async () => {
  const id = '1800000000000-abc124'
  const w = world({ 'open.json': waiting(message(id, 'status?', { via: 'hermes' })) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.calls.length = 0
  await w.lane.poll()
  expect(String((w.prompts[0] as { text?: string })?.text).startsWith('[web chat] (via hermes) status?')).toBe(true)
  await w.lane.event({ id: 'e1', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  expect(w.said().filter(s => s.startsWith('chat ack'))).toEqual([`chat ack ${id} --by ses_root --how now`])
  expect(chatPrompt({ id, from: 'user', via: 'a] [b', text: 'hi' }).startsWith('[web chat] hi')).toBe(true)
})

test('the turn\'s answer goes to the message it took unless the session replied, then the turn\'s end', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'status?')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 's', type: 'session.execution.started', data: { sessionID: 'ses_root' } })
  await w.lane.poll()
  await w.lane.event({ id: 'd', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  await w.lane.event({ id: 't1', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'msg_1', text: 'thinking aloud' } })
  await w.lane.event({ id: 't2', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'msg_2', text: 'All green.' } })
  await w.lane.event({ id: 't2', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'msg_2', text: 'All green.' } }) // a second instance's feed: once
  await w.lane.event({ id: 't3', type: 'session.text.ended', data: { sessionID: 'ses_child', assistantMessageID: 'msg_3', text: 'a subagent' } })
  // a subagent's own turn is no turn of the chat's: no record of it
  await w.lane.event({ id: 'cs', type: 'session.execution.started', data: { sessionID: 'ses_child' } })
  w.grow()
  await w.lane.event({ id: 'cx', type: 'session.execution.succeeded', data: { sessionID: 'ses_child' } })
  expect(w.said().some(s => s.endsWith('--by ses_child'))).toBe(false)
  w.calls.length = 0
  await w.lane.event({ id: 'x', type: 'session.execution.succeeded', data: { sessionID: 'ses_root' } })
  expect(w.said()).toEqual([
    `chat reply --turn-answer --if-owed --text=All green. --to=${id}`, // the last message's text
    `chat ended ${id} --by ses_root`,                                  // after the post (#1352)
    'chat listener ses_root --pid 4242',                               // busy off
  ])
  expect(w.lane.owed.size).toBe(0)
})

test('a turn that said nothing leaves the message owed, and the next turn\'s end posts its answer', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'status?')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.poll()
  await w.lane.event({ id: 'd', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  await w.lane.event({ id: 'x1', type: 'session.execution.interrupted', data: { sessionID: 'ses_root', reason: 'user' } })
  expect(w.said().some(s => s.startsWith('chat reply'))).toBe(false)
  await w.lane.event({ id: 's2', type: 'session.execution.started', data: { sessionID: 'ses_root' } })
  await w.lane.event({ id: 't', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'm', text: 'Done.' } })
  await w.lane.event({ id: 'x2', type: 'session.execution.succeeded', data: { sessionID: 'ses_root' } })
  expect(w.said().includes(`chat reply --turn-answer --if-owed --text=Done. --to=${id}`)).toBe(true)
})

test('an agent\'s message into a running turn is acked `into`, never away, and answered in a post of its own', async () => {
  const u = '1800000000000-aaaaaa', a = '1800000000001-bbbbbb'
  const w = world({ 'open.json': waiting(message(u, 'hi'), { id: a, ts: 1_800_000_001, from: 'hermes', role: 'agent', text: 'sum' }) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 's', type: 'session.execution.started', data: { sessionID: 'ses_root' } })
  await w.lane.poll()
  for (const id of [u, a]) await w.lane.event({ id: `d${id}`, type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  expect(w.said().includes(`chat ack ${a} --by ses_root --how into`)).toBe(true)
  await w.lane.event({ id: 't', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'm', text: 'ok' } })
  await w.lane.event({ id: 'x', type: 'session.execution.succeeded', data: { sessionID: 'ses_root' } })
  const posts = w.said().filter(s => s.startsWith('chat reply'))
  expect(posts).toEqual([`chat reply --turn-answer --if-owed --text=ok --to=${u}`, `chat reply --turn-answer --if-owed --text=ok --to=${a}`])
})

test('a message given to one session is answered by that session\'s turn, though the user typed in another since', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'status?')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 's1', type: 'session.execution.started', data: { sessionID: 'ses_root' } })
  await w.lane.poll()
  await w.lane.event({ id: 'd', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  await w.lane.event({ id: 'x0', type: 'session.execution.interrupted', data: { sessionID: 'ses_root', reason: 'user' } })
  w.lane.owed.get(id)!.sender = 'hermes'                         // an agent's: typing elsewhere settles nothing
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'other work' } })
  expect(w.lane.listening).toBe('ses_two')
  await w.lane.event({ id: 's3', type: 'session.execution.started', data: { sessionID: 'ses_root' } }) // its next turn
  await w.lane.event({ id: 's2', type: 'session.execution.started', data: { sessionID: 'ses_two' } })
  await w.lane.event({ id: 't2', type: 'session.text.ended', data: { sessionID: 'ses_two', assistantMessageID: 'm2', text: 'unrelated' } })
  await w.lane.event({ id: 'x2', type: 'session.execution.succeeded', data: { sessionID: 'ses_two' } })
  expect(w.said().some(s => s.startsWith('chat reply'))).toBe(false)
  await w.lane.event({ id: 't1', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'm1', text: 'Summary.' } })
  await w.lane.event({ id: 'x1', type: 'session.execution.succeeded', data: { sessionID: 'ses_root' } })
  expect(w.said().includes(`chat reply --turn-answer --if-owed --text=Summary. --to=${id}`)).toBe(true)
  expect(w.said().includes(`chat ended ${id} --by ses_root`)).toBe(true) // the interrupted turn's record took it
})

test('a typed prompt settles what the user is owed (they are back), never an agent\'s', async () => {
  const w = world()
  w.lane.owed.set('u', { session: 'ses_root', sender: 'user', answer: '' })
  w.lane.owed.set('a', { session: 'ses_root', sender: 'hermes', answer: '' })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  expect([...w.lane.owed.keys()]).toEqual(['a'])
})

test('while a revert is staged nothing is delivered: a prompt would commit it (#1340)', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'hi')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 'r', type: 'session.revert.staged', data: { sessionID: 'ses_root' } })
  await w.lane.poll()
  expect(w.prompts).toEqual([])
  await w.lane.event({ id: 'c', type: 'session.revert.cleared', data: { sessionID: 'ses_root' } })
  await w.lane.poll()
  expect(w.prompts.length).toBe(1)
})

test('with another listener\'s claim standing this server delivers nothing', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'hi')) })
  w.answers['chat listener'] = { ok: false, out: 'wb: standing by: claude listens in /c' }
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.files['listener.json'] = JSON.stringify({ session: 'claude-key', pid: 1, cwd: '/c' })
  await w.lane.poll()
  expect(w.lane.holding).toBe(false)
  expect(w.prompts).toEqual([])
  expect(w.said().some(s => s.startsWith('chat claim'))).toBe(false)
})

test('an emptied claim (wb chat off, then on) is taken again at once', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.files['listener.json'] = '{}'
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said()).toEqual(['chat listener ses_root --pid 4242'])
})

test('a refused claim waits a minute; an expired one is never tried again', async () => {
  const a = '1800000000000-aaaaaa', b = '1800000000001-bbbbbb'
  const w = world({ 'open.json': waiting(message(a, 'old'), message(b, 'theirs')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.answers[`chat claim ${a}`] = { ok: false, out: `wb: ${a} expired: over 6 hours unread` }
  w.answers[`chat claim ${b}`] = { ok: false, out: `wb: ${b} is another session's to submit` }
  await w.lane.poll()
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual([])
  w.tick(61_000)
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual([`chat claim ${b} --by ses_root`])
  expect(w.prompts).toEqual([])
})

// The chat-path review (2026-11-25): a cancel was taken for a failed delivery and sent again a
// minute later, so the user's cancel never stuck
test('a message the user cancels in OpenCode is settled with a receipt and never prompted again', async () => {
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'status?')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.poll()
  expect(w.prompts.length).toBe(1)
  w.calls.length = 0
  await w.lane.event({ id: 'c', type: 'session.inbox.cancelled', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  expect(w.said()).toEqual([`chat ack ${id} --by ses_root --how now`, 'chat back'])
  w.tick(RETRY_MS + 1)
  await w.lane.poll()
  expect(w.prompts.length).toBe(1)
  expect(w.lane.owed.has(id)).toBe(false)
})

test('a dialog in the listening session gets the page\'s line after 30 s, and answering it is being back (#1340 E)', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.answers['chat notice --tool'] = { ok: true, out: '1800000000500-cafe01' }
  await w.lane.event({ id: 'p', type: 'permission.asked', data: { id: 'per_1', sessionID: 'ses_child', action: 'shell', resources: ['rm -rf build'] } })
  await w.lane.event({ id: 'q', type: 'permission.asked', data: { id: 'per_2', sessionID: 'ses_two', action: 'edit', resources: ['x'] } })
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().some(s => s.startsWith('chat notice'))).toBe(false)
  w.tick(NOTICE_AFTER_MS)
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat notice'))).toEqual(['chat notice --tool=shell --kind=permission --text=rm -rf build'])
  await w.lane.event({ id: 'r', type: 'permission.replied', data: { sessionID: 'ses_child', requestID: 'per_1', reply: 'once' } })
  expect(w.said().slice(-2)).toEqual(['chat back', 'chat notice --done 1800000000500-cafe01'])
  expect(w.lane.dialogs.size).toBe(0)                           // ses_two isn't the listener's
})

test('while away a dialog\'s line goes at once, and a form ended with its turn clears without "back"', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.files['away.json'] = JSON.stringify({ at: w.now() / 1000 - 10 })
  w.answers['chat notice --tool'] = { ok: true, out: '1800000000500-cafe02' }
  await w.lane.event({ id: 'f', type: 'form.created', data: { form: { id: 'frm_1', sessionID: 'ses_root', title: 'Server asks', metadata: { kind: 'mcp' } } } })
  expect(w.said().includes('chat notice --tool=form --kind=elicitation --text=Server asks')).toBe(true)
  expect(w.said().includes('chat away')).toBe(false)
  w.calls.length = 0
  await w.lane.event({ id: 'x', type: 'session.execution.interrupted', data: { sessionID: 'ses_root', reason: 'user' } })
  expect(w.said().includes('chat notice --done 1800000000500-cafe02')).toBe(true)
  expect(w.said().includes('chat back')).toBe(false)
})

// The chat-path review (2026-11-25): the TUI's autoaccept (`--auto`) replies to each permission at
// once, and every reply ended away mode though the user was still away
test('a dialog OpenCode answers at once (autoaccept) is not the user being back', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 'p', type: 'permission.asked', data: { id: 'per_1', sessionID: 'ses_root', action: 'shell', resources: ['ls'] } })
  w.calls.length = 0
  await w.lane.event({ id: 'r', type: 'permission.replied', data: { sessionID: 'ses_root', requestID: 'per_1', reply: 'once' } })
  expect(w.said().includes('chat back')).toBe(false)
  await w.lane.event({ id: 'p2', type: 'permission.asked', data: { id: 'per_2', sessionID: 'ses_root', action: 'shell', resources: ['ls'] } })
  w.tick(BACK_AFTER_MS)
  await w.lane.event({ id: 'r2', type: 'permission.replied', data: { sessionID: 'ses_root', requestID: 'per_2', reply: 'once' } })
  expect(w.said().includes('chat back')).toBe(true)
})

// #1355: the page's state line, from the oldest dialog up two seconds (mod/hooks/waiting.ts, the
// mod's too); the same cases on Claude Code's runtime in mod/hooks/waiting.test.ts
test('waitingFact gives every case of tests/fixtures/story/dialogs.json under OpenCode\'s Bun', () => {
  const doc = JSON.parse(readFileSync(fileURLToPath(new URL('../../tests/fixtures/story/dialogs.json', import.meta.url)), 'utf8'))
  expect(doc.cases.length > 5).toBe(true)
  for (const c of doc.cases) expect([c.why, waitingFact(c.dialogs, c.now)]).toEqual([c.why, c.out])
})

test('a dialog up two seconds is in the claim from the next poll, and settled it is out (#1355)', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 'p', type: 'permission.asked', data: { id: 'per_1', sessionID: 'ses_child', action: 'shell', resources: ['rm -rf build'] } })
  w.calls.length = 0
  await w.lane.poll()                                            // up 0 s: an auto-accept's would be gone
  expect(w.said().some(s => s.startsWith('chat listener'))).toBe(false)
  w.tick(WAITING_AFTER_MS)
  await w.lane.poll()
  const since = (1_800_000_000_000) / 1000
  expect(w.said().filter(s => s.startsWith('chat listener'))).toEqual([
    `chat listener ses_root --pid 4242 --waiting ${JSON.stringify({ kind: 'permission', tool: 'shell', since, what: 'rm -rf build' })}`])
  w.calls.length = 0
  await w.lane.poll()                                            // said: not again
  expect(w.said().some(s => s.startsWith('chat listener'))).toBe(false)
  await w.lane.event({ id: 'r', type: 'permission.replied', data: { sessionID: 'ses_child', requestID: 'per_1', reply: 'once' } })
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat listener'))).toEqual(['chat listener ses_root --pid 4242'])
})

test('while away the question tool is refused into the web chat; at the terminal it asks (#1340 B)', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await w.lane.beforeTool({ tool: 'question', sessionID: 'ses_child' }) // here: no refusal
  w.files['away.json'] = JSON.stringify({ at: w.now() / 1000 - 10 })
  expect((await failure(w.lane.beforeTool({ tool: 'question', sessionID: 'ses_child' }))).includes(AWAY_QUESTION)).toBe(true)
  expect(w.said().includes('chat away')).toBe(false)
  await w.lane.beforeTool({ tool: 'question', sessionID: 'ses_two' })   // not the listener's
  await w.lane.beforeTool({ tool: 'shell', sessionID: 'ses_root' })
})

test('chat_reply runs wb chat reply as the calling session\'s root, and says wb\'s refusal', async () => {
  const w = world()
  const runs: Call[] = []
  let answer = { ok: true, out: 'sent to the web chat' }
  const tool = replyTool(w.lane, async (args, opts = {}) => { runs.push({ args, session: opts.session }); return answer })
  expect(tool.options.namespace).toBe('workbench')
  // OpenCode's effective id (core/src/tool/runtime.ts effectiveName), and every text names it
  expect(`${tool.options.namespace.replaceAll('.', '_')}_${tool.name.replace(/[^a-zA-Z0-9_-]/g, '_')}`).toBe(REPLY_ID)
  for (const t of [WEB_NOTE, AGENT_NOTE, AWAY_QUESTION, chatPrompt({ id: '1800000000001-abc123', from: 'x', role: 'agent', text: 'a' })]) {
    expect(t.includes(REPLY_ID)).toBe(true)
    expect(t.replaceAll(REPLY_ID, '').includes('chat_reply')).toBe(false)
  }
  expect(await tool.execute({ text: ' hi ', to: ['1800000000001-bbbbbb'] }, { sessionID: 'ses_child' }))
    .toEqual({ content: 'sent to the web chat' })
  expect(runs).toEqual([{ args: ['chat', 'reply', '--text=hi', '--to=1800000000001-bbbbbb'], session: 'ses_root' }])
  answer = { ok: false, out: 'wb: wb chat reply: no message x to Claude in the thread' }
  expect((await failure(tool.execute({ text: 'x', to: ['x'] }, { sessionID: 'ses_root' }))).includes('no message x')).toBe(true)
  expect((await failure(tool.execute({ text: ' ' }, { sessionID: 'ses_root' }))).includes('empty')).toBe(true)
})

test('setup adds the tool and the hooks, and starts no poll or feed until a session listens', async () => {
  const added: string[] = [], hooks: string[] = []
  let subscribed = 0
  const stop = await chat({
    options: { wb: '/nonexistent/bin/wb' },
    rpc: { register: async () => ({ dispose: async () => {} }) },
    session: { get: async () => ({ id: 'x' }), prompt: async () => ({}), hook: async (name: string) => { hooks.push(name); return {} } },
    tool: {
      transform: async (cb: (e: unknown) => void) => cb({ namespace: () => {}, add: (t: { name: string }) => added.push(t.name) }),
      hook: async (name: string) => { hooks.push(name); return {} },
    },
    event: { subscribe: () => { subscribed++; return (async function* () {})() } },
  } as never)
  try {
    expect(added).toEqual(['chat_reply'])
    expect(hooks).toEqual(['prompt', 'execute.before'])
    expect(subscribed).toBe(0)
    expect(((globalThis as unknown as Record<string, { timer?: unknown } | undefined>).__workbenchChatLane)?.timer).toBeUndefined()
  } finally {
    await stop?.()
  }
  expect((globalThis as Record<string, unknown>).__workbenchChatLane).toBeUndefined()
})

test('a Workbench-agent root session registers its thread once, stands by when it leaves the agent and comes back (#1702)', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'more' } })
  const threads = () => w.calls.filter(c => c.args[1] === 'thread').map(c => [c.args.slice(2).join(' '), c.session])
  expect(threads()).toEqual([['--pid 4242', 'ses_root']])                  // once, as the session: never per prompt
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent: 'build' } })
  w.sessions.ses_root!.agent = 'build'
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'in Build' } })
  expect(threads().slice(1)).toEqual([['--standby --pid 4242', 'ses_root']])
  w.sessions.ses_root!.agent = 'workbench'
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'back' } })
  expect(threads().slice(2)).toEqual([['--pid 4242', 'ses_root']])         // attached again
  // an older session picked from the list (or one begun in Build): no /new, so it follows nothing
  // (the review of #1702, 2026-12-03); a session made at its first prompt, a /new, follows
  w.sessions.ses_two!.time = { created: w.now() - FOLLOWS_MS }
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'hi' } })
  expect(threads().slice(3)).toEqual([['--pid 4242', 'ses_two']])
  w.answers['chat thread'] = { ok: false, out: "wb chat: invalid choice: 'thread'" }  // an older wb
  w.sessions.ses_new = { id: 'ses_new', agent: 'workbench', time: { created: w.now() } }
  w.screens.add('ses_new')
  w.lane.shown('ses_new')
  await w.lane.typed({ sessionID: 'ses_new', prompt: { text: 'new' } })
  await w.lane.typed({ sessionID: 'ses_new', prompt: { text: 'again' } })
  expect(threads().slice(4)).toEqual([['--pid 4242 --follows ses_two', 'ses_new']])  // failed: not again
})

test('a registration that failed otherwise than by an older wb is tried again at the next typed prompt, and the conversation then takes its setting (the driver\'s fifteenth review, 2026-12-05)', async () => {
  // a `wb chat thread` that timed out under load left the root refused for the server's life: it
  // never registered, and every setting for it was 409 not_registered
  const { w, switched, set, typedOver } = driverWorld()
  w.answers['chat thread'] = { ok: false, out: 'timed out' }
  await typedOver('go')
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  w.mine()
  expect(w.lane.threads.get('ses_root')).toBeUndefined()
  delete w.answers['chat thread']
  await typedOver('again')
  expect(w.calls.filter(c => c.args[1] === 'thread' && c.args[2] === '--pid').length).toBe(2)
  expect(w.lane.threads.get('ses_root')).toBe('on')
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('a failed registration again of a headless conversation wb\'s record still names this server for keeps it on, so it still takes its setting (the driver\'s sixteenth review, 2026-12-05)', async () => {
  // a headless root registers again at each typed prompt; a `wb chat thread` that timed out there
  // dropped a conversation wb still routes here: its settings, messages and stops were ignored
  const { w, switched, set, typedOver } = driverWorld()
  w.files['headless/index.json'] = JSON.stringify({ ses_root: { thread: 'opencode:ses_root', by: 'hermes' } })
  await typedOver('go')
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  w.mine()
  expect(w.lane.threads.get('ses_root')).toBe('on')
  w.answers['chat thread'] = { ok: false, out: 'timed out' }
  await typedOver('again')
  expect(w.calls.filter(c => c.args[1] === 'thread' && c.args[2] === '--pid').length).toBe(2)
  expect(w.lane.threads.get('ses_root')).toBe('on')
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
  // wb's record names another server now: a failure there leaves it to that one
  w.files['threads.jsonl'] += JSON.stringify({ kind: 'open', thread: 'opencode:ses_root', session: 'ses_root', pid: 777, ts: 2 }) + '\n'
  w.grow()
  await typedOver('elsewhere')
  expect(w.lane.threads.get('ses_root')).toBeUndefined()
})

test('a session wb runs for an agent registers again at each typed prompt, so each visit hands it to the user (#1748)', async () => {
  const w = world({ 'headless/index.json': JSON.stringify({ ses_two: { thread: 'opencode:ses_two', by: 'hermes' } }) })
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'go' } })
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'more' } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'mine' } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'mine again' } })
  const threads = w.calls.filter(c => c.args[1] === 'thread').map(c => c.session)
  expect(threads).toEqual(['ses_two', 'ses_two', 'ses_root'])               // wb's: each prompt; the user's: once
})

test('the beat\'s shown is what a TUI shows now: one TUI leaving a session takes it off at once, another still on it keeps it, and none from before a sleep (#1702)', () => {
  // the review of #1702 (2026-12-03): #1696's window (the claim's) read a session the TUI had left
  // as shown 30 s more, and every session for 30 s after a wake: two live threads for one screen
  const w = world()
  w.screens.clear()
  w.lane.shownAt.clear()
  w.lane.shown('ses_root')
  w.tick(SHOWN_AGAIN_MS)                                                 // its TUI says it again
  w.lane.shown('ses_root')
  w.tick(500)
  w.lane.shown('ses_two')                                                 // one TUI: /new, or a switch
  expect([w.lane.onScreen('ses_root'), w.lane.onScreen('ses_two')]).toEqual([false, true])
  expect(w.lane.showing('ses_root')).toBe(true)                           // the claim's window, as #1696 had it
  for (let i = 0; i < 4; i++) {                                         // two TUIs, each on its own, saying in turn
    w.tick(SHOWN_AGAIN_MS / 2)
    w.lane.shown('ses_root')
    expect([w.lane.onScreen('ses_root'), w.lane.onScreen('ses_two')]).toEqual([true, true])
    w.tick(SHOWN_AGAIN_MS / 2)
    w.lane.shown('ses_two')
    expect([w.lane.onScreen('ses_root'), w.lane.onScreen('ses_two')]).toEqual([true, true])  // never each other off
  }
  for (let i = 0; i < 3; i++) {                                         // a TUI closed: ses_root unsaid
    w.tick(SHOWN_AGAIN_MS / 2)
    w.lane.shown('ses_two')
  }
  expect([w.lane.onScreen('ses_root'), w.lane.onScreen('ses_two')]).toEqual([false, true])
  w.lane.wokeAt = w.now() + 1                                             // a wake: every say before it is stale
  expect(w.lane.onScreen('ses_two')).toBe(false)
})

// #1704 (2026-12-03): with two conversations on one server, the user's answers to both, in the
// reverse order of their questions, each reach the session it was sent to, once, whichever one
// listens; another conversation's (another server's, Claude Code's) is never this one's to claim
test('two conversations on one server: a message sent to each goes into its own session once, listening or not, claimed with its thread (#1704)', async () => {
  const toTwo = message('1800000000000-aaaaaa', 'yes, the second', { thread: 'opencode:ses_two' })
  const toRoot = message('1800000000001-bbbbbb', 'yes, the first', { thread: 'opencode:ses_root' })
  const elsewhere = [message('1800000000002-cccccc', 'not here', { thread: 'opencode:ses_other' }),
    message('1800000000003-dddddd', 'nor here', { thread: 'claude:sess-1' })]
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'and this' } })    // the listener now; both threads on
  w.mine()
  w.files['open.json'] = waiting(toTwo, toRoot, ...elsewhere)
  w.calls.length = 0
  await w.lane.poll()
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual([
    'chat claim 1800000000000-aaaaaa --by ses_two --thread opencode:ses_two',
    'chat claim 1800000000001-bbbbbb --by ses_root --thread opencode:ses_root'])
  expect(w.prompts.map(p => [p.sessionID, p.text])).toEqual([
    ['ses_two', chatPrompt(toTwo)], ['ses_root', chatPrompt(toRoot)]])
  await w.lane.event({ id: 'd1', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(toRoot.id) } })
  expect(w.said().filter(s => s.startsWith('chat ack'))).toEqual([`chat ack ${toRoot.id} --by ses_root --how now --away`])
  expect(w.lane.owed.get(toRoot.id)?.session).toBe('ses_root')                  // its own turn answers it
})

// #1915 (2026-12-08): `deliver()` checked `sid === this.listening && this.busy`, so an agent's
// message steered into a busy non-listening session was acked `--how now` instead of `--how into`
test('an agent\'s message into a busy non-listening thread is acked `into`, while a user\'s or an idle thread\'s stays `now` (#1915)', async () => {
  const aBusy = '1800000000000-aaaaaa', uBusy = '1800000000001-bbbbbb', aIdle = '1800000000002-cccccc'
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x1', 'execution.succeeded', 'ses_root')
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'and this' } })  // ses_two listens; both idle
  await ev(w, 'x2', 'execution.succeeded', 'ses_two')
  w.mine()
  await ev(w, 's1', 'execution.started', 'ses_root')                           // ses_root is busy, ses_two listens & idle
  w.files['open.json'] = waiting(
    { id: aBusy, ts: 1_800_000_000, from: 'hermes', role: 'agent', text: 'check this', thread: 'opencode:ses_root' },
    message(uBusy, 'follow up', { ts: 1_800_000_001, thread: 'opencode:ses_root' }),
  )
  w.calls.length = 0
  await w.lane.poll()
  await ev(w, 'd1', 'inbox.delivered', 'ses_root', { inboxID: inboxId(aBusy) })
  await ev(w, 'd2', 'inbox.delivered', 'ses_root', { inboxID: inboxId(uBusy) })
  expect(w.said().filter(s => s.startsWith('chat ack'))).toEqual([
    `chat ack ${aBusy} --by ses_root --how into`,
    `chat ack ${uBusy} --by ses_root --how now --away`,
  ])
  await ev(w, 'x3', 'execution.succeeded', 'ses_root')                         // ses_root is idle again
  w.files['open.json'] = waiting(
    { id: aIdle, ts: 1_800_000_002, from: 'hermes', role: 'agent', text: 'next', thread: 'opencode:ses_root' },
  )
  w.calls.length = 0
  await w.lane.poll()
  await ev(w, 'd3', 'inbox.delivered', 'ses_root', { inboxID: inboxId(aIdle) })
  expect(w.said().filter(s => s.startsWith('chat ack'))).toEqual([
    `chat ack ${aIdle} --by ses_root --how now`,
  ])
})

test('a message sent to a conversation no TUI shows now, or that left the Workbench agent, waits, and says its age once delivered (#1704)', async () => {
  const late = message('1800000000000-aaaaaa', 'still there?', { thread: 'opencode:ses_root', ts: 1_800_000_000 - 600 })
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'and this' } })
  w.mine()
  w.screens.delete('ses_root')
  w.tick(SHOWN_FOR_MS)                                                         // off every screen
  w.files['open.json'] = waiting(late)
  w.calls.length = 0
  await w.lane.poll()
  expect(w.prompts).toEqual([])
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual([])
  w.sessions.ses_root!.agent = 'build'                                          // shown again, in Build
  w.screens.add('ses_root')
  w.tick(SHOWN_AGAIN_MS)
  await w.lane.poll()
  expect(w.prompts).toEqual([])
  w.sessions.ses_root!.agent = 'workbench'
  await w.lane.poll()
  expect(w.prompts.map(p => [p.sessionID, p.text])).toEqual([['ses_root', chatPrompt(late, lateNote(late.ts, w.now()))]])
  expect(String(w.prompts[0]!.text).startsWith('[web chat] (sent ')).toBe(true)
})

test('an unaddressed message still goes only to the listener, and an addressed one never through the listener\'s path (#1704)', async () => {
  const plain = message('1800000000000-aaaaaa', 'whoever listens')
  const other = message('1800000000001-bbbbbb', 'for Claude', { thread: 'claude:sess-1' })
  const forAgy = message('1800000000002-cccccc', 'for Antigravity', { thread: 'agy:conv-123' })
  const w = world({ 'open.json': waiting(plain, other, forAgy) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual(['chat claim 1800000000000-aaaaaa --by ses_root'])
  expect(w.prompts.map(p => p.text)).toEqual([chatPrompt(plain)])
})

test('an agy-addressed message alone in open.json is left untouched by OpenCode\'s listener (#1992)', async () => {
  const forAgy = message('1800000000002-cccccc', 'for Antigravity', { thread: 'agy:conv-123' })
  const w = world({ 'open.json': waiting(forAgy) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.calls.length = 0
  await w.lane.poll()
  expect(w.said().filter(s => s.startsWith('chat claim'))).toEqual([])
  expect(w.prompts).toEqual([])
})

test('a message\'s address and age: only a thread id is one, and a message delivered two minutes or more after it was sent says how old (#1704)', () => {
  expect([addressedTo({ thread: 'opencode:ses_1' }), addressedTo({ thread: 'claude:abc-1' }), addressedTo({ thread: 'agy:conv-123' }),
    addressedTo({}), addressedTo({ thread: 'x:y' }), addressedTo({ thread: 7 })]).toEqual(['opencode:ses_1', 'claude:abc-1', 'agy:conv-123', '', '', ''])
  const at = 1_800_000_000
  expect(lateNote(at, at * 1000 + LATE_MS - 1)).toBe('')
  expect(lateNote(at, at * 1000 + LATE_MS)).toBe('(sent 2 minutes ago) ')
  expect(lateNote(at, at * 1000 + 3 * 3600_000)).toBe('(sent 3 hours ago) ')
  expect(lateNote(undefined, at * 1000)).toBe('')
})

// The mirror (#1706): with the user's switch on (`wb chat url --json` says `mirror`), every Workbench
// turn's final answer goes into its conversation through `wb chat mirror`, run as the session (wb
// stamps its thread and posts nothing for a turn that wrote there since its start's size)
async function mirrorTurn(w: ReturnType<typeof world>, sid: string, text: string, end = 'session.execution.succeeded', n = 1) {
  await w.lane.event({ id: `s${sid}${n}`, type: 'session.execution.started', data: { sessionID: sid } })
  await w.lane.event({ id: `t${sid}${n}a`, type: 'session.text.ended', data: { sessionID: sid, assistantMessageID: `msg_${n}`, text: 'Looking at it.' } })
  await w.lane.event({ id: `t${sid}${n}b`, type: 'session.text.ended', data: { sessionID: sid, assistantMessageID: `msg_${n}b`, text } })
  await w.lane.event({ id: `e${sid}${n}`, type: end, data: { sessionID: sid } })
}
const mirrors = (w: ReturnType<typeof world>) => w.calls.filter(c => c.args[1] === 'mirror').map(c => [c.args.slice(2).join(' '), c.session])

test('#1706: with the mirror on each Workbench conversation\'s turn posts its last message\'s text as that session; a failed or interrupted one, a subagent\'s or a Build session\'s never', async () => {
  const w = world()
  w.answers['chat url --json'] = { ok: true, out: '{"state": "up", "url": "http://localhost:8090/#t", "mirror": true}' }
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await mirrorTurn(w, 'ses_root', 'All green.')
  expect(mirrors(w)).toEqual([['--text=All green. --after 100 --turn msg_1b', 'ses_root']])
  // another registered conversation, the listener now: both mirror their own turns
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'hi' } })
  await mirrorTurn(w, 'ses_root', 'Root again.', 'session.execution.succeeded', 2)
  await mirrorTurn(w, 'ses_two', 'Two done.', 'session.execution.succeeded', 3)
  expect(mirrors(w).slice(1)).toEqual([['--text=Root again. --after 100 --turn msg_2b', 'ses_root'],
    ['--text=Two done. --after 100 --turn msg_3b', 'ses_two']])
  await mirrorTurn(w, 'ses_two', 'half', 'session.execution.interrupted', 4)
  await mirrorTurn(w, 'ses_two', 'broke', 'session.execution.failed', 5)
  await mirrorTurn(w, 'ses_child', 'a subagent', 'session.execution.succeeded', 6)
  expect(mirrors(w).length).toBe(3)
  // a conversation that left the Workbench agent stands by: its turns aren't mirrored
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent: 'build' } })
  await mirrorTurn(w, 'ses_root', 'in Build', 'session.execution.succeeded', 7)
  expect(mirrors(w).length).toBe(3)
})

test('#1706: with the mirror off, as by default, no turn runs wb chat mirror', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await mirrorTurn(w, 'ses_root', 'All green.')
  expect(mirrors(w)).toEqual([])
})

// `wb chat interrupt` (chat/interrupt.json, the protocol's version 3): the page's Stop, carried out in-process
type StopTo = { session?: string; thread?: string; pid?: number | null }
const rq = (w: ReturnType<typeof world>, id: string, to: StopTo, ago = 0) =>
  ({ id, ts: (w.now() - ago) / 1000, thread: to.thread ?? null, session: to.session ?? null, by: 'web',
    ...('pid' in to ? { pid: to.pid } : {}) })
const stopReqs = (w: ReturnType<typeof world>, ...reqs: ReturnType<typeof rq>[]) => {
  w.files['interrupt.json'] = JSON.stringify({ requests: reqs })
}
// the host's session.interrupt: each call answered at once (``result``), or held until settled;
// ``idle`` sessions run nothing, so OpenCode says `{interrupted: false}` for them
function hostStop(w: ReturnType<typeof world>, result: boolean | 'reject' | 'hold' = true, idle: string[] = []) {
  const calls: unknown[] = []
  let settle: (v: { interrupted: boolean } | Error) => void = () => {}
  w.lane.sessions!.interrupt = input => {
    calls.push(input)
    if (idle.includes(input.sessionID)) return Promise.resolve({ interrupted: false })
    if (result === 'reject') return Promise.reject(new Error('no'))
    if (result !== 'hold') return Promise.resolve({ interrupted: result })
    return new Promise((ok, no) => { settle = v => v instanceof Error ? no(v) : ok(v) })
  }
  return { calls, settle: async (v: { interrupted: boolean } | Error) => { settle(v); await flush() } }
}
const flush = () => new Promise(r => setTimeout(() => r(undefined), 0))
const answersOf = (w: ReturnType<typeof world>) => w.calls.filter(c => c.args[1] === 'interrupt').map(c => `${c.args.join(' ')} @${c.session}`)
const ev = (w: ReturnType<typeof world>, id: string, type: string, sid = 'ses_root', extra: Record<string, unknown> = {}) =>
  w.lane.event({ id, type: `session.${type}`, data: { sessionID: sid, ...extra } })
// a listening ses_root (its thread registered) running a turn that took message ``id`` and said ``text``
async function busyTurn(id: string, text = 'Half of it', extra: Record<string, unknown> = {}) {
  const w = world({ 'open.json': waiting(message(id, 'status?', extra)) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await ev(w, 's', 'execution.started')
  await w.lane.poll()
  await ev(w, 'd', 'inbox.delivered', 'ses_root', { inboxID: inboxId(id) })
  await ev(w, 't', 'text.ended', 'ses_root', { assistantMessageID: 'm', text })
  return w
}

test('wb chat interrupt stops the listening session\'s turn once, never resuming the inbox; at its interrupted end wb is told the dropped ids before the turn end, and no partial answer goes', async () => {
  const id = '1800000000000-abc123'
  const w = await busyTurn(id)
  const host = hostStop(w)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaaa1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  await w.lane.poll()                                                    // the same request: once
  expect(host.calls).toEqual([{ sessionID: 'ses_root', resume: false }])
  expect(answersOf(w)).toEqual([])                                       // `stopped` only at the turn's end
  w.calls.length = 0
  // wb's answer takes a moment: the turn end waits for it to finish, never only to start
  const deps = w.lane.deps as { run: Run }, run = deps.run, finished: string[] = []
  deps.run = async (args, opts) => {
    if (args[1] === 'ended') finished.push(`ended began after ${finished.join(',') || 'nothing'}`)
    const r = await run(args, opts)
    if (args[1] === 'interrupt') { await new Promise(go => setTimeout(() => go(undefined), 20)); finished.push('interrupt') }
    return r
  }
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(finished).toEqual(['interrupt', 'ended began after interrupt'])
  expect(w.said()).toEqual([
    `chat interrupt aaaaaaaaaaaaaaa1 stopped --to ${id} --thread opencode:ses_root`, // wb's one "Interrupted"
    `chat ended ${id} --by ses_root`,                                    // after it: agents' waits end on it
    'chat listener ses_root --pid 4242',
  ])
  expect(w.lane.owed.size).toBe(0)
  expect(w.lane.stops.size).toBe(0)
  // the next turn's answer is its own, never posted to the message the stopped turn took
  await ev(w, 's2', 'execution.started')
  await ev(w, 't2', 'text.ended', 'ses_root', { assistantMessageID: 'm2', text: 'Later.' })
  await ev(w, 'x2', 'execution.succeeded')
  expect(w.said().some(s => s.startsWith('chat reply'))).toBe(false)
})

// the owner's report, 2026-12-05: an interrupted request resumed on the next message. The stop
// recorded nothing in the conversation (Escape writes "[Request interrupted by user]"), so the next
// message's turn read the request unfinished, carried it out and replied to the stopped message.
test('wb chat interrupt tells the stopped session alone, once, with a steer its next prompt publishes, before wb\'s answer', async () => {
  const id = '1800000000000-abc123'
  const w = await busyTurn(id)
  const notes: Record<string, unknown>[] = []
  w.lane.sessions!.synthetic = async input => { notes.push({ ...input, after: w.said().filter(c => c.startsWith('chat interrupt')).length }); return {} }
  hostStop(w)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaaa1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  await ev(w, 'y', 'execution.interrupted', 'ses_two', { reason: 'user' })   // another session's own Escape: not ours to tell
  expect(notes).toEqual([])
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(notes).toEqual([{
    sessionID: 'ses_root',
    text: `[workbench] Your last turn was stopped by an interrupt (message ${id}). That request is cancelled and its ` +
      'sender was told "Interrupted": don\'t continue or redo it unless asked again.',
    description: 'Workbench: the last turn was stopped', metadata: { source: SOURCE, interrupted: [id] },
    delivery: 'steer', resume: false, after: 0,                           // no turn of its own; ahead of wb's answer
  }])
  // the next turn, which read it, and its end: never said again
  await ev(w, 's2', 'execution.started')
  await ev(w, 'x2', 'execution.succeeded')
  await ev(w, 's3', 'execution.started')
  await ev(w, 'x3', 'execution.interrupted', 'ses_root', { reason: 'user' })  // the user's Escape, no Stop of wb's
  expect(notes.length).toBe(1)
})

// the stop note's first review, 2026-12-05: a message polled while the Stop was under way woke the
// stopped session into a turn with no line, which resumed the cancelled request; the line came later
// as a steer in that turn, and the turn's acknowledgement of it went out as the message's answer
test('wb chat interrupt holds every delivery into the stopped session until its line is in, posted before the end\'s receipts; a message the turn had replied to gets the line that says no one was told', async () => {
  const a = '1800000000000-abc123', b = '1800000000030-abc1a1'
  const w = await busyTurn(a)
  const order: string[] = []
  w.lane.sessions!.synthetic = async input => { order.push(`note ${String(input.text).includes('its sender was told') ? 'told' : 'acked'}`); return {} }
  const prompt = w.lane.sessions!.prompt
  w.lane.sessions!.prompt = async input => { order.push(`prompt ${String(input.text).slice(0, 20)}`); return prompt(input) }
  await replyTool(w.lane, async () => ({ ok: true, out: 'sent' })).execute({ text: 'On it', to: [a] }, { sessionID: 'ses_root' })
  hostStop(w)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaab1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  w.files['open.json'] = waiting(message(b, 'something else', { ts: 1_800_000_030 }))
  await w.lane.poll()                                                    // the stop under way: held, unclaimed
  expect(order).toEqual([])
  expect(w.said().some(c => c.startsWith(`chat claim ${b}`))).toBe(false)
  const deps = w.lane.deps as { run: Run }, run = deps.run
  let go = () => {}
  const ack = deps.run(['chat', 'ack', 'x'], {})                         // a receipt still running at the end
  w.lane.acks.set('ses_root', new Set([new Promise<void>(r => { go = r }).then(() => ack)]))
  deps.run = async (args, opts) => { if (args[1] === 'interrupt') order.push('answer'); return run(args, opts) }
  const ending = ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  await flush()
  expect(order).toEqual(['note acked'])                                  // ahead of the receipt and wb's answer
  await w.lane.poll()                                                    // the stop's answer not yet given: still held
  expect(order).toEqual(['note acked'])
  go()
  await ending
  await w.lane.poll()
  expect(order).toEqual(['note acked', 'answer', 'prompt [web chat] something'])
})

// the stop note's second review, 2026-12-05: a reply with no `to` settles the agent's message the
// turn took (wb's rule), so wb tells that agent nothing, and the line said it was told "Interrupted";
// a user's message the user settled by typing in the TUI during the stop got no line at all
test('wb chat interrupt: a message the turn replied to with no `to`, or one the user settled by typing during the stop, gets the line that says no one was told', async () => {
  const id = '1800000000000-abc123'
  const acked = `[workbench] Your last turn was stopped by an interrupt (message ${id}). That request is cancelled: ` +
    'don\'t continue or redo it unless asked again.'
  for (const how of ['replied', 'typed'] as const) {
    const w = await busyTurn(id, 'Half of it', how === 'replied' ? { from: 'hermes', role: 'agent' } : {})
    const notes: string[] = []
    w.lane.sessions!.synthetic = async input => { notes.push(String(input.text)); return {} }
    if (how === 'replied') await replyTool(w.lane, async () => ({ ok: true, out: 'sent' })).execute({ text: 'On it' }, { sessionID: 'ses_root' })
    hostStop(w)
    stopReqs(w, rq(w, 'aaaaaaaaaaaaaab2', { session: 'ses_root' }))
    await w.lane.poll()
    await flush()
    if (how === 'typed') await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'never mind' } })
    await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
    expect([how, notes]).toEqual([how, [acked]])
    if (how === 'typed') expect(answersOf(w)).toEqual(['chat interrupt aaaaaaaaaaaaaab2 stopped --thread opencode:ses_root @ses_root'])
  }
})

// the stop note's third review, 2026-12-05: a turn no message of the chat's opened (a prompt typed in
// the TUI) was stopped with no line, and resumed; a user's message settled during the stop was
// forgotten at an unrelated end while the stop still waited, and kept past a stop answered idle
test('wb chat interrupt: a stopped turn with no message of the chat\'s gets the line naming none, and what a prompt typed during the stop settled is kept for that stop alone', async () => {
  const bare = '[workbench] Your last turn was stopped by an interrupt. That request is cancelled: don\'t continue or redo it unless asked again.'
  const w = world()
  const notes: string[] = []
  w.lane.sessions!.synthetic = async input => { notes.push(String(input.text)); return {} }
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'refactor the parser' } })
  w.mine()
  await ev(w, 's', 'execution.started')
  hostStop(w)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaab3', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(notes).toEqual([bare])

  const id = '1800000000000-abc123'
  const acked = `[workbench] Your last turn was stopped by an interrupt (message ${id}). That request is cancelled: ` +
    'don\'t continue or redo it unless asked again.'
  const v = await busyTurn(id)
  const said: string[] = []
  v.lane.sessions!.synthetic = async input => { said.push(String(input.text)); return {} }
  hostStop(v)
  stopReqs(v, rq(v, 'aaaaaaaaaaaaaab4', { session: 'ses_root' }))
  await v.lane.poll()
  await flush()
  await v.lane.typed({ sessionID: 'ses_root', prompt: { text: 'never mind' } })
  await ev(v, 'late', 'execution.succeeded')                             // an end that takes no stop
  await ev(v, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(said).toEqual([acked])

  const u = await busyTurn(id)
  const told: string[] = []
  u.lane.sessions!.synthetic = async input => { told.push(String(input.text)); return {} }
  const host = hostStop(u, 'hold')
  stopReqs(u, rq(u, 'aaaaaaaaaaaaaab5', { session: 'ses_root' }))
  await u.lane.poll()
  await flush()
  await u.lane.typed({ sessionID: 'ses_root', prompt: { text: 'never mind' } })
  await host.settle({ interrupted: false })                              // nothing stopped: answered idle
  expect(u.lane.settledAtStop.size).toBe(0)
  await ev(u, 'x', 'execution.succeeded')
  expect(told).toEqual([])
})

test('wb chat interrupt for an idle session answers idle once OpenCode says nothing ran, and keeps no stop', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  const host = hostStop(w, false)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaaa2', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([{ sessionID: 'ses_root', resume: false }])
  expect(answersOf(w)).toEqual(['chat interrupt aaaaaaaaaaaaaaa2 idle --thread opencode:ses_root @ses_root'])
  expect(w.lane.stops.size).toBe(0)
})

test('wb chat interrupt is read with the web chat off too: the CLI needs no server, and the request sat unread', async () => {
  // wb chat interrupt's seventeenth review, 2026-12-05: poll returned at the chat-off gate before
  // reading requests, and wb said "no answer yet" while OpenCode's turn ran on
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  w.answers['chat url --json'] = { ok: true, out: '{"state": "off"}' }
  w.tick(CHECK_MS + 1)
  const host = hostStop(w, false)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaaa9', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(w.lane.on).toBe(false)
  expect(host.calls).toEqual([{ sessionID: 'ses_root', resume: false }])
  expect(answersOf(w)).toEqual(['chat interrupt aaaaaaaaaaaaaaa9 idle --thread opencode:ses_root @ses_root'])
})

test('a turn whose started event the plugin never saw (begun before its feed, or queued behind a slow turn end) is still stopped', async () => {
  // running/busy came only from the events: such a turn was answered idle and never stopped (the second review, 2026-12-05)
  const id = '1800000000000-abc123'
  const w = world({ 'open.json': waiting(message(id, 'status?')) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.poll()
  await ev(w, 'd', 'inbox.delivered', 'ses_root', { inboxID: inboxId(id) })
  expect(w.lane.busy).toBe(false)                                        // no execution.started seen
  const host = hostStop(w)
  stopReqs(w, rq(w, 'aaaaaaaaaaaaaaa3', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([{ sessionID: 'ses_root', resume: false }])
  expect(w.lane.stops.get('ses_root')?.[0]?.accepted).toBe(true)
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(answersOf(w)).toEqual([`chat interrupt aaaaaaaaaaaaaaa3 stopped --to ${id} --thread opencode:ses_root @ses_root`])
  expect(w.lane.owed.size).toBe(0)
})

test('a request for a host pid not this server\'s, or for a thread stood by, does nothing; this server\'s pid or none acts', async () => {
  // an older server that once registered the thread, or a stood-by one, must never act (the second review)
  const w = world()
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'one' } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'two' } })
  w.mine()
  const host = hostStop(w, false)
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_two', agent: 'build' } })
  expect(w.lane.threads.get('ses_two')).toBe('standby')
  stopReqs(w, rq(w, 'iiiiiiiiiiiiii01', { thread: 'opencode:ses_two' }),
    rq(w, 'iiiiiiiiiiiiii02', { thread: 'opencode:ses_root', pid: 999 }), rq(w, 'iiiiiiiiiiiiii03', { session: 'ses_root', pid: 999 }))
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([])
  stopReqs(w, rq(w, 'iiiiiiiiiiiiii04', { thread: 'opencode:ses_root', pid: 4242 }), rq(w, 'iiiiiiiiiiiiii05', { session: 'ses_root', pid: null }))
  await w.lane.poll()
  await flush()
  expect(answersOf(w)).toEqual([
    'chat interrupt iiiiiiiiiiiiii04 idle --thread opencode:ses_root @ses_root',
    'chat interrupt iiiiiiiiiiiiii05 idle --thread opencode:ses_root @ses_root',
  ])
})

test('a refused wb chat interrupt answer is warned of once a load, and the turn still ends', async () => {
  const id = '1800000000000-abc123'
  const w = await busyTurn(id)
  const warned: string[] = []
  ;(w.lane.deps as { warn?: (k: string, m: string) => void }).warn = (k, m) => { warned.push(`${k}: ${m}`) }
  w.answers['chat interrupt'] = { ok: false, out: 'Traceback\nwb: no such request' }
  hostStop(w)
  stopReqs(w, rq(w, 'jjjjjjjjjjjjjjj1', { session: 'ses_root' }), rq(w, 'jjjjjjjjjjjjjjj2', { session: 'ses_root' }))
  await w.lane.poll()
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(answersOf(w).length).toBe(2)
  expect(warned).toEqual(['chat-interrupt: wb chat interrupt failed: wb: no such request'])
  expect(w.said().includes(`chat ended ${id} --by ses_root`)).toBe(true)
})

test('a debt holding an earlier turn\'s answer awaiting its retry is not dropped by a stop: it is posted as ever, and not among the ids wb is told', async () => {
  const id = '1800000000000-abc123', other = '1800000000001-abc124'
  const w = await busyTurn(id)
  w.lane.owed.set(other, { session: 'ses_root', sender: 'hermes', answer: 'Earlier.' }) // its post failed last turn
  hostStop(w)
  stopReqs(w, rq(w, 'kkkkkkkkkkkkkkk1', { session: 'ses_root' }))
  await w.lane.poll()
  w.calls.length = 0
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(w.said().slice(0, 2)).toEqual([
    `chat interrupt kkkkkkkkkkkkkkk1 stopped --to ${id} --thread opencode:ses_root`,
    `chat reply --turn-answer --if-owed --text=Earlier. --to=${other}`,
  ])
  expect(w.said().some(s => s.includes('Half of it'))).toBe(false)
})

test('a stop whose end never came is gone after a minute: its requests left unanswered, a new request stops again', async () => {
  const w = await busyTurn('1800000000000-abc123')
  const host = hostStop(w)
  stopReqs(w, rq(w, 'lllllllllllllll1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  w.tick(61_000)
  stopReqs(w, rq(w, 'lllllllllllllll2', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(host.calls.length).toBe(2)
  expect(w.lane.stops.get('ses_root')?.[0]?.rids).toEqual(['lllllllllllllll2'])
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(answersOf(w)).toEqual(['chat interrupt lllllllllllllll2 stopped --to 1800000000000-abc123 --thread opencode:ses_root @ses_root'])
})

test('a request naming a thread is matched on the thread alone; another session, a stale request, a repeated id or another server\'s claim does nothing', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  const host = hostStop(w)
  await ev(w, 's', 'execution.started')
  // another conversation's Stop names this listening session's key too: never this one's (the review)
  stopReqs(w, rq(w, 'bbbbbbbbbbbbbbb1', { thread: 'opencode:ses_other', session: 'ses_root' }),
    rq(w, 'bbbbbbbbbbbbbbb2', { thread: 'claude:abc', session: 'ses_root' }),
    rq(w, 'bbbbbbbbbbbbbbb3', { session: 'ses_other' }), rq(w, 'bbbbbbbbbbbbbbb4', { session: 'ses_child' }),
    rq(w, 'bbbbbbbbbbbbbbb5', {}), rq(w, 'bbbbbbbbbbbbbbb6', { session: 'ses_root' }, 31_000)) // the last older than 30 s
  await w.lane.poll()
  w.files['listener.json'] = JSON.stringify({ session: 'ses_root', tool: 'opencode', pid: 999 }) // another server's claim
  stopReqs(w, rq(w, 'bbbbbbbbbbbbbbb7', { session: 'ses_root' }))
  await w.lane.poll()
  w.files['interrupt.json'] = JSON.stringify({ id: 'bbbbbbbbbbbbbbb9', ts: w.now() / 1000, session: 'ses_root' }) // version 1's shape
  w.mine()
  await w.lane.poll()
  expect(host.calls).toEqual([])
  expect(answersOf(w)).toEqual([])
  stopReqs(w, rq(w, 'bbbbbbbbbbbbbbb8', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  await ev(w, 's2', 'execution.started')
  await w.lane.poll()                                                    // the answered id again: never a second stop
  expect(host.calls.length).toBe(1)
  expect(answersOf(w)).toEqual(['chat interrupt bbbbbbbbbbbbbbb8 stopped --thread opencode:ses_root @ses_root'])
})

test('every live request in the list is read: one by thread id stops a conversation registered here that does not listen, another answers idle', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'one' } })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'two' } })
  w.mine()
  expect(w.lane.listening).toBe('ses_root')
  const host = hostStop(w, true, ['ses_root'])
  await ev(w, 's', 'execution.started', 'ses_two')
  stopReqs(w, rq(w, 'ccccccccccccccc1', { session: 'ses_root' }), rq(w, 'ccccccccccccccc2', { thread: 'opencode:ses_two' }))
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([{ sessionID: 'ses_root', resume: false }, { sessionID: 'ses_two', resume: false }])
  await ev(w, 'x', 'execution.interrupted', 'ses_two', { reason: 'user' })
  expect(answersOf(w)).toEqual([
    'chat interrupt ccccccccccccccc1 idle --thread opencode:ses_root @ses_root',
    'chat interrupt ccccccccccccccc2 stopped --thread opencode:ses_two @ses_two',
  ])
})

test('a second request for a session already stopping joins the stop: no second interrupt, and each is answered stopped with the dropped ids', async () => {
  const id = '1800000000000-abc123'
  const w = await busyTurn(id)
  const host = hostStop(w, 'hold')
  const first = rq(w, 'ddddddddddddddd1', { session: 'ses_root' })
  stopReqs(w, first)
  await w.lane.poll()
  stopReqs(w, first, rq(w, 'ddddddddddddddd2', { thread: 'opencode:ses_root' }))
  await w.lane.poll()
  expect(host.calls.length).toBe(1)
  expect(w.lane.stops.get('ses_root')?.[0]?.rids).toEqual(['ddddddddddddddd1', 'ddddddddddddddd2'])
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  await host.settle({ interrupted: true })
  expect(answersOf(w)).toEqual([
    `chat interrupt ddddddddddddddd1 stopped --to ${id} --thread opencode:ses_root @ses_root`,
    `chat interrupt ddddddddddddddd2 stopped --to ${id} --thread opencode:ses_root @ses_root`, // wb replies once
  ])
})

test('a stop the host refuses or could not make answers every request idle and clears the stop, the turn going on as before', async () => {
  for (const no of [{ interrupted: false }, new Error('gone')]) {
    const id = '1800000000000-abc123'
    const w = await busyTurn(id, 'All done.')
    const host = hostStop(w, 'hold')
    const first = rq(w, 'eeeeeeeeeeeeeee1', { session: 'ses_root' })
    stopReqs(w, first)
    await w.lane.poll()
    stopReqs(w, first, rq(w, 'eeeeeeeeeeeeeee2', { session: 'ses_root' }))
    await w.lane.poll()
    await host.settle(no)
    expect(answersOf(w)).toEqual([
      'chat interrupt eeeeeeeeeeeeeee1 idle --thread opencode:ses_root @ses_root',
      'chat interrupt eeeeeeeeeeeeeee2 idle --thread opencode:ses_root @ses_root',
    ])
    expect(w.lane.stops.size).toBe(0)
    await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })  // the user's own Escape later
    expect(w.said().includes(`chat reply --turn-answer --if-owed --text=All done. --to=${id}`)).toBe(true) // as before
    expect(answersOf(w).length).toBe(2)
  }
})

test('the turn ending as stopped before the call resolves, as an Escape racing ours, is answered stopped and never idle after', async () => {
  // an Escape racing ours dropped the debts and then answered idle (the review)
  const id = '1800000000000-abc123'
  const w = await busyTurn(id)
  const host = hostStop(w, 'hold')
  stopReqs(w, rq(w, 'fffffffffffffff1', { session: 'ses_root' }))
  await w.lane.poll()
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  await host.settle({ interrupted: false })
  expect(answersOf(w)).toEqual([`chat interrupt fffffffffffffff1 stopped --to ${id} --thread opencode:ses_root @ses_root`])
})

test('a turn that finishes on its own while a stop is pending posts its real answer and ends as usual; OpenCode saying nothing ran answers idle', async () => {
  const id = '1800000000000-abc123'
  const w = await busyTurn(id, 'All green.')
  const host = hostStop(w, 'hold')
  stopReqs(w, rq(w, 'ggggggggggggggg1', { session: 'ses_root' }))
  await w.lane.poll()
  w.calls.length = 0
  await ev(w, 'x', 'execution.succeeded')
  expect(w.lane.stops.has('ses_root')).toBe(true)                       // only an interrupted end takes it
  await host.settle({ interrupted: false })
  expect(w.said()).toEqual([
    `chat reply --turn-answer --if-owed --text=All green. --to=${id}`,
    `chat ended ${id} --by ses_root`,
    'chat listener ses_root --pid 4242',
    'chat interrupt ggggggggggggggg1 idle --thread opencode:ses_root',
  ])
  expect(w.lane.stops.size).toBe(0)
})

test('the previous turn\'s late succeeded end never takes the stop meant for the turn it stopped (review round 3)', async () => {
  // the feed hands events over one at a time behind the poll: turn A's end still queued, B starts,
  // the Stop stops B, A's end answered idle and cleared the stop, and B's interrupted end posted its
  // partial answer (2026-12-05)
  const id = '1800000000000-abc123'
  const w = await busyTurn(id, 'A said this.')                           // turn A, its end still queued
  const host = hostStop(w)                                               // B runs: OpenCode stops it
  stopReqs(w, rq(w, 'nnnnnnnnnnnnnnn1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(host.calls.length).toBe(1)
  w.calls.length = 0
  await ev(w, 'xa', 'execution.succeeded')                               // A's late end: its answer as ever
  expect(answersOf(w)).toEqual([])
  expect(w.said().includes(`chat reply --turn-answer --if-owed --text=A said this. --to=${id}`)).toBe(true)
  const late = '1800000000002-abc125'                                    // B took another message, and said half
  w.lane.owed.set(late, { session: 'ses_root', sender: 'user', answer: '' })
  await ev(w, 'sb', 'execution.started')
  await ev(w, 'tb', 'text.ended', 'ses_root', { assistantMessageID: 'mb', text: 'B half' })
  await ev(w, 'xb', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(answersOf(w)).toEqual([`chat interrupt nnnnnnnnnnnnnnn1 stopped --to ${late} --thread opencode:ses_root @ses_root`])
  expect(w.said().some(s => s.includes('B half'))).toBe(false)
  expect(w.lane.stops.size).toBe(0)
})

test('a server whose session domain has no interrupt answers no wb chat interrupt request, so wb says the plugin may be older', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  expect(w.lane.sessions!.interrupt).toBeUndefined()
  stopReqs(w, rq(w, 'hhhhhhhhhhhhhhh1', { session: 'ses_root' }))
  await w.lane.poll()
  await ev(w, 's', 'execution.started')
  stopReqs(w, rq(w, 'hhhhhhhhhhhhhhh2', { thread: 'opencode:ses_root' }))
  await w.lane.poll()
  expect(answersOf(w)).toEqual([])
})

test('a turn ending a minute after a stop that never took effect is no stop of ours: its answer posted as ever, no answer to the long-gone request', async () => {
  const id = '1800000000000-abc123'
  const w = await busyTurn(id, 'All done.')
  hostStop(w)
  stopReqs(w, rq(w, 'mmmmmmmmmmmmmmm1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  w.tick(61_000)
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })  // the user's own Escape, much later
  expect(answersOf(w)).toEqual([])
  expect(w.said().includes(`chat reply --turn-answer --if-owed --text=All done. --to=${id}`)).toBe(true)
  expect(w.lane.stops.size).toBe(0)
})

test('a message delivered into the session while its stopped turn\'s answer is on its way waits for its own turn: never given that turn\'s text or its turn end (review round 4)', async () => {
  // several feeds hand events over at once: B's delivery landed during the await, went into A's
  // turn, and was given A's partial text and `chat ended A B` (2026-12-05)
  const a = '1800000000000-abc123', b = '1800000000003-abc126'
  const w = await busyTurn(a)
  hostStop(w)
  // handed over before the Stop: a delivery while a stop is under way waits for its end (the stop note's first review, 2026-12-05)
  w.files['open.json'] = waiting(message(b, 'and this?'))
  await w.lane.poll()                                                    // B handed to OpenCode
  stopReqs(w, rq(w, 'ooooooooooooooo1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  const deps = w.lane.deps as { run: Run }, run = deps.run
  deps.run = async (args, opts) => {
    if (args[1] === 'interrupt') await ev(w, 'db', 'inbox.delivered', 'ses_root', { inboxID: inboxId(b) }) // another feed, meanwhile
    return run(args, opts)
  }
  w.calls.length = 0
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  deps.run = run
  expect(w.said().filter(s => !s.startsWith('chat ack') && !s.startsWith('chat listener'))).toEqual([
    `chat interrupt ooooooooooooooo1 stopped --to ${a} --thread opencode:ses_root`,
    `chat ended ${a} --by ses_root`,
  ])
  expect([...w.lane.owed.keys()]).toEqual([b])
  w.calls.length = 0
  await ev(w, 's2', 'execution.started')
  await ev(w, 't2', 'text.ended', 'ses_root', { assistantMessageID: 'm2', text: 'B answered.' })
  await ev(w, 'x2', 'execution.succeeded')
  expect(w.said().filter(s => !s.startsWith('chat listener'))).toEqual([`chat reply --turn-answer --if-owed --text=B answered. --to=${b}`, `chat ended ${b} --by ses_root`])
})

test('a request after a stop was accepted asks OpenCode again: a newer turn running is stopped in a stop queued behind, nothing running joins the first (review round 4)', async () => {
  // it joined without asking, so a turn begun while the stopped one's end was on its way ran on,
  // answered `stopped` (2026-12-05)
  for (const newer of [true, false]) {
    const id = '1800000000000-abc123'
    const w = await busyTurn(id)
    const results = [true, newer], calls: unknown[] = []
    w.lane.sessions!.interrupt = async input => { calls.push(input); return { interrupted: results.shift()! } }
    stopReqs(w, rq(w, 'ppppppppppppppp1', { session: 'ses_root' }))
    await w.lane.poll()
    await flush()
    stopReqs(w, rq(w, 'ppppppppppppppp2', { thread: 'opencode:ses_root' }))
    await w.lane.poll()
    await flush()
    expect(calls).toEqual([{ sessionID: 'ses_root', resume: false }, { sessionID: 'ses_root', resume: false }])
    expect(w.lane.stops.get('ses_root')?.map(s => s.rids)).toEqual(newer ? [['ppppppppppppppp1'], ['ppppppppppppppp2']]
      : [['ppppppppppppppp1', 'ppppppppppppppp2']])
    await ev(w, 'xa', 'execution.interrupted', 'ses_root', { reason: 'user' }) // A's end: the oldest stop
    expect(answersOf(w)).toEqual([`chat interrupt ppppppppppppppp1 stopped --to ${id} --thread opencode:ses_root @ses_root`,
      ...(newer ? [] : [`chat interrupt ppppppppppppppp2 stopped --to ${id} --thread opencode:ses_root @ses_root`])])
    await ev(w, 'sb', 'execution.started')
    await ev(w, 'tb', 'text.ended', 'ses_root', { assistantMessageID: 'mb', text: 'B half' })
    await ev(w, 'xb', 'execution.interrupted', 'ses_root', { reason: 'user' }) // B's end: its own stop, if it had one
    expect(answersOf(w).at(-1)).toBe(`chat interrupt ppppppppppppppp2 stopped${newer ? '' : ` --to ${id}`} --thread opencode:ses_root @ses_root`)
    expect(answersOf(w).length).toBe(2)
    expect(w.lane.stops.size).toBe(0)
  }
})

test('the user\'s own Escape on the turn before, its end still queued, never takes the stop of the turn the Stop stopped after it (review round 6)', async () => {
  // A's interrupted end was still in the feed as B began and the Stop stopped B: A's end took B's
  // stop, wb was told `stopped` with A's debts, and B's end posted its partial answer (2026-12-05)
  const a = '1800000000000-abc123', b = '1800000000004-abc127'
  const w = await busyTurn(a, 'A half')
  const escaped = w.now()                                                // the user's Escape ends A: its event waits in the feed
  w.tick(1_000)                                                          // B begins at once, and the Stop comes
  hostStop(w)
  stopReqs(w, rq(w, 'qqqqqqqqqqqqqqq1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  w.calls.length = 0
  await w.lane.event({ id: 'xa', type: 'session.execution.interrupted', created: escaped, data: { sessionID: 'ses_root', reason: 'user' } })
  expect(answersOf(w)).toEqual([])                                       // A's end: the user's Escape, as ever
  expect(w.said().includes(`chat reply --turn-answer --if-owed --text=A half --to=${a}`)).toBe(true)
  expect(w.lane.stops.get('ses_root')?.length).toBe(1)
  await ev(w, 'sb', 'execution.started')
  w.lane.owed.set(b, { session: 'ses_root', sender: 'user', answer: '' }) // B took a message, and said half
  await ev(w, 'tb', 'text.ended', 'ses_root', { assistantMessageID: 'mb', text: 'B half' })
  w.tick(500)
  await w.lane.event({ id: 'xb', type: 'session.execution.interrupted', created: w.now(), data: { sessionID: 'ses_root', reason: 'user' } })
  expect(answersOf(w)).toEqual([`chat interrupt qqqqqqqqqqqqqqq1 stopped --to ${b} --thread opencode:ses_root @ses_root`])
  expect(w.said().some(s => s.includes('B half'))).toBe(false)
  expect(w.lane.stops.size).toBe(0)
})

test('a Stop pressed as the turn ended on its own never stops the next turn, begun after it: it answers idle, or joins a stop on its way (review round 7)', async () => {
  // the still-fresh request was read after the next execution (a parked inbox item) began, and
  // session.interrupt stopped a turn begun after Stop was pressed (2026-12-05)
  const id = '1800000000000-abc123'
  const w = await busyTurn(id, 'All done.')
  const host = hostStop(w)
  const pressed = rq(w, 'rrrrrrrrrrrrrrr1', { session: 'ses_root' })       // Stop pressed as A ends on its own
  await ev(w, 'xa', 'execution.succeeded')
  w.tick(1_000)
  await w.lane.event({ id: 'sb', type: 'session.execution.started', created: w.now(), data: { sessionID: 'ses_root' } }) // B begins
  stopReqs(w, pressed)
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([])
  expect(answersOf(w)).toEqual(['chat interrupt rrrrrrrrrrrrrrr1 idle --thread opencode:ses_root @ses_root'])
  // a Stop pressed after B began stops it; one made before B, read while B's stop is on its way, joins it
  stopReqs(w, rq(w, 'rrrrrrrrrrrrrrr2', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(host.calls.length).toBe(1)
  stopReqs(w, rq(w, 'rrrrrrrrrrrrrrr3', { session: 'ses_root' }, 2_000))
  await w.lane.poll()
  await flush()
  expect(host.calls.length).toBe(1)
  expect(w.lane.stops.get('ses_root')?.map(s => s.rids)).toEqual([['rrrrrrrrrrrrrrr2', 'rrrrrrrrrrrrrrr3']])
})

test('a Stop pressed as the turn ended on its own never stops the next turn whose started event still waits behind that slow turn end (review round 9)', async () => {
  // A's end awaited its wb calls, B's started event queued behind it, the poll read the request
  // with A's start the newest known, and session.interrupt stopped B (2026-12-05)
  const id = '1800000000000-abc123'
  const w = await busyTurn(id, 'All done.')
  const host = hostStop(w)
  const pressed = rq(w, 'sssssssssssssss1', { session: 'ses_root' })     // Stop pressed during A, at T
  w.tick(50)
  const deps = w.lane.deps as { run: Run }, run = deps.run
  let release = () => {}
  const held = new Promise<void>(go => { release = go })
  deps.run = async (args, opts) => { if (args[1] === 'reply') await held; return run(args, opts) } // A's end is slow
  const ending = w.lane.event({ id: 'xa', type: 'session.execution.succeeded', created: w.now(), data: { sessionID: 'ses_root' } })
  w.tick(10)                                                             // B begins: its started event waits behind A's end
  stopReqs(w, pressed)
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([])
  expect(answersOf(w)).toEqual(['chat interrupt sssssssssssssss1 idle --thread opencode:ses_root @ses_root'])
  release()
  await ending
  deps.run = run
  await w.lane.event({ id: 'sb', type: 'session.execution.started', created: w.now() - 5, data: { sessionID: 'ses_root' } })
  stopReqs(w, rq(w, 'sssssssssssssss2', { session: 'ses_root' }))      // a Stop pressed during B stops it
  await w.lane.poll()
  await flush()
  expect(host.calls).toEqual([{ sessionID: 'ses_root', resume: false }])
})

test('a web message parked in OpenCode at a Stop starts its own turn at the stopped turn\'s end: sent again under its inbox id, after the stop\'s answer (review round 10)', async () => {
  // `resume: false` left it parked: it never ran, its claim was renewed forever, its sender's wait never ended (2026-12-05)
  const a = '1800000000000-abc123', p = '1800000000005-abc128'
  const w = await busyTurn(a)
  hostStop(w)
  // handed over before the Stop: a delivery while a stop is under way waits for its end (the stop note's first review, 2026-12-05)
  w.files['open.json'] = waiting({ id: p, ts: 1_800_000_005, from: 'hermes', role: 'agent', text: 'one more thing' })
  await w.lane.poll()                                                    // an agent's, handed over into the running turn, parked behind it
  stopReqs(w, rq(w, 'ttttttttttttttt1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  expect(w.prompts.length).toBe(2)
  const parked = w.prompts[1]
  const order: string[] = []
  const prompt = w.lane.sessions!.prompt
  w.lane.sessions!.prompt = async input => { order.push(`prompt ${String(input.id)}`); return prompt(input) }
  const deps = w.lane.deps as { run: Run }, run = deps.run
  deps.run = async (args, opts) => { if (args[1] === 'interrupt') order.push('answer'); return run(args, opts) }
  await ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(order).toEqual(['answer', `prompt ${inboxId(p)}`])
  expect(w.prompts.at(-1)).toEqual(parked)                               // the same admission: OpenCode wakes for it
  // delivered at its own turn: a receipt of its own turn, never `into` the stopped one
  await ev(w, 'sp', 'execution.started')
  await ev(w, 'dp', 'inbox.delivered', 'ses_root', { inboxID: inboxId(p) })
  expect(w.lane.inflight.size).toBe(0)
  expect(w.said().includes(`chat ack ${p} --by ses_root --how now`)).toBe(true)
  // a turn the user ends with Escape, no stop of ours, wakes nothing
  w.files['open.json'] = waiting(message('1800000000006-abc129', 'later', { ts: 1_800_000_006 }))
  await w.lane.poll()
  const n = w.prompts.length
  await ev(w, 'x2', 'execution.interrupted', 'ses_root', { reason: 'user' })
  expect(w.prompts.length).toBe(n)
})

test('a message steered into the stopped turn whose receipt still runs on another feed is among the ids wb is told, after its receipt; a receipt begun after the end is not waited for (review round 10)', async () => {
  // its owed entry came only after the receipt's await: the interrupted end left it out of `--to`, owed after the Interrupted reply (2026-12-05)
  const a = '1800000000000-abc123', b = '1800000000007-abc12a', c = '1800000000008-abc12b'
  const w = await busyTurn(a)
  hostStop(w)
  // handed over before the Stop: a delivery while a stop is under way waits for its end (the stop note's first review, 2026-12-05)
  w.files['open.json'] = waiting(message(b, 'b', { ts: 1_800_000_007 }), message(c, 'c', { ts: 1_800_000_008 }))
  await w.lane.poll()
  stopReqs(w, rq(w, 'uuuuuuuuuuuuuuu1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  const deps = w.lane.deps as { run: Run }, run = deps.run
  const held = new Map<string, () => void>(), order: string[] = []
  deps.run = async (args, opts) => {
    if (args[1] === 'ack') await new Promise<void>(go => held.set(String(args[2]), go))
    if (args[1] === 'ack') order.push(`ack ${args[2]}`)
    if (args[1] === 'interrupt') order.push(`answer ${args.filter(x => x.startsWith('18')).join(' ')}`)
    return run(args, opts)
  }
  const receipt = ev(w, 'db', 'inbox.delivered', 'ses_root', { inboxID: inboxId(b) }) // its receipt held on one feed
  let over = false
  const ending = ev(w, 'x', 'execution.interrupted', 'ses_root', { reason: 'user' }).then(() => { over = true })
  void ev(w, 'dc', 'inbox.delivered', 'ses_root', { inboxID: inboxId(c) })  // begun after the end: its own turn's
  await flush()
  expect(order).toEqual([])                                              // the answer waits for b's receipt
  held.get(b)!()
  await receipt
  await ending
  expect(over).toBe(true)                                                // never waits for c's
  expect(order).toEqual([`ack ${b}`, `answer ${a} ${b}`])
  expect([...w.lane.owed.keys()]).toEqual([c])
  held.get(c)!()
})

// The driver's model and effort set through wb (chat/driver.json, 2026-12-05): each conversation
// here takes its setting as its session's next model selection, between turns
type Ref = { providerID: string; id: string; variant?: string }
function driverWorld(opts: { thread?: boolean } = {}) {
  const w = world()
  if (opts.thread === false) w.answers['chat thread'] = { ok: false, out: 'an older wb' }
  // wb's record of the thread names this server (`wb chat thread --pid 4242`)
  else w.files['threads.jsonl'] = JSON.stringify({ kind: 'open', thread: 'opencode:ses_root', session: 'ses_root', pid: 4242, ts: 1 }) + '\n'
  const switched: { sessionID: string; model: Ref }[] = []
  const warned: string[] = []
  w.lane.sessions!.switchModel = async input => { switched.push(input); modelOf(w, input.sessionID, input.model) }
  ;(w.lane.deps as { warn?: (k: string, m: string) => void }).warn = (_k, m) => { warned.push(m) }
  const set = (where: 'threads' | 'sessions', key: string, s: Record<string, unknown>) => {
    const doc = JSON.parse(w.files['driver.json'] ?? '{}')
    doc[where] = { ...doc[where], [key]: { by: 'you', ts: 1_800_000_000, ...s } }
    w.files['driver.json'] = JSON.stringify(doc)
  }
  // a prompt typed in ses_root and its turn over: typed() marks the root in an execution before
  // any await (the driver's third review, 2026-12-05), and its end event clears it
  const typedOver = async (text: string) => {
    await w.lane.typed({ sessionID: 'ses_root', prompt: { text } })
    w.lane.executing.delete('ses_root')
  }
  return { w, switched, warned, set, typedOver }
}
const modelOf = (w: ReturnType<typeof world>, sid: string, model: Ref) => { (w.sessions[sid] as Record<string, unknown>).model = model }

test('a driver setting for a conversation registered here is its session\'s model and effort from its next turn: never mid-turn, once per setting', async () => {
  const { w, switched, set } = driverWorld()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  await ev(w, 's', 'execution.started')
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'high' })
  await w.lane.poll()
  expect(switched).toEqual([])                                           // the running turn keeps its model
  await ev(w, 'x', 'execution.succeeded')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'high' } }])
  await w.lane.poll()
  expect(switched.length).toBe(1)                                        // once
  set('threads', 'opencode:ses_root', { model: null, effort: 'low', ts: 1_800_000_001 }) // an effort alone: on the session's model
  await w.lane.poll()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'low' } })
  set('threads', 'opencode:ses_root', { model: 'p/other', effort: null, ts: 1_800_000_002 }) // a model alone: its own effort
  await w.lane.poll()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'other' } })
  set('threads', 'opencode:ses_root', { model: null, effort: null, ts: 1_800_000_003 }) // unset: the session's own choice
  set('threads', 'opencode:ses_two', { model: 'p/x' })                  // a conversation not registered here
  await w.lane.poll()
  expect(switched.length).toBe(3)
})

test('a session with no thread registered here takes no setting, a listener key\'s row included; a root takes only its thread\'s row, and one it already runs changes nothing (the driver\'s fourteenth review, 2026-12-05)', async () => {
  // a setting kept by listener key came back over an older thread row when the claim moved, unasked:
  // settings live only on a registered conversation's row
  const { w, switched, set, typedOver } = driverWorld({ thread: false })
  await typedOver('go')
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm', variant: 'high' })
  w.mine()
  set('sessions', 'ses_root', { model: 'p/m', effort: 'low' })
  await w.lane.check(true)
  await w.lane.driver()
  expect(switched).toEqual([])
  const t = driverWorld()                                                // registered: its thread's row, never the key's newer one
  await t.typedOver('go')
  t.w.mine()
  modelOf(t.w, 'ses_root', { providerID: 'p', id: 'm' })
  t.set('threads', 'opencode:ses_root', { model: 'p/old', ts: 1_800_000_001 })
  t.set('sessions', 'ses_root', { model: 'p/new', effort: 'high', ts: 1_800_000_002 })
  await t.w.lane.driver()
  expect(t.switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'old' } }])
  t.set('threads', 'opencode:ses_root', { model: 'p/old', effort: null, ts: 1_800_000_003 }) // already so
  await t.w.lane.driver()
  expect(t.switched.length).toBe(1)
})

test('a typed prompt whose record shows an execution begun since keeps its mark, one ended in the same millisecond included (the driver\'s fourteenth review, 2026-12-05)', async () => {
  // the thirteenth review dropped the mark once the record's end was TYPED_STALE_MS old, and a
  // successor stamped in the millisecond its predecessor ended (busy === idle, no prompt hook) was
  // switched mid-turn
  for (const after of [0, 10]) {
    const { w, switched, set } = driverWorld()
    await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
    w.mine()
    modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
    const typedAt = w.now()
    ;(w.sessions.ses_root as Record<string, unknown>).time = { created: 1, busy: typedAt + 10, idle: typedAt + 10 + after }
    set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
    w.tick(TYPED_STALE_MS)
    await w.lane.driver()
    w.tick(TYPED_STALE_MS)
    await w.lane.driver()
    expect(switched).toEqual([])
    expect(w.lane.executing.has('ses_root')).toBe(true)
  }
})

test('a driver model OpenCode can\'t run is said once and the conversation goes back to what it ran on; a ref no OpenCode id is said and never applied', async () => {
  const { w, switched, warned, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm', variant: 'high' })
  set('threads', 'opencode:ses_root', { model: 'nonsense', effort: null })
  await w.lane.driver()
  expect(switched).toEqual([])
  expect(warned).toEqual(["nonsense isn't an OpenCode model (provider/id): the conversation stays on p/m"])
  set('threads', 'opencode:ses_root', { model: 'p/gone', effort: 'max', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'gone', variant: 'max' } }])
  await ev(w, 's', 'execution.started')
  await w.lane.event({ id: 'f', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Variant unavailable for p/gone: max' } } })
  await flush()
  expect(warned.at(-1)).toBe("OpenCode can't run p/gone#max (Variant unavailable for p/gone: max): the conversation is back on p/m#high")
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'm', variant: 'high' } })
  await w.lane.driver()
  expect(switched.length).toBe(2)                                        // never applied again until it changes
  // another failure (the provider's) after a setting that ran is no refusal
  set('threads', 'opencode:ses_root', { model: 'p/fine', effort: null, ts: 1_800_000_002 })
  await w.lane.driver()
  await ev(w, 's2', 'execution.started')
  await w.lane.event({ id: 'f2', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'provider.auth', message: 'no key' } } })
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'fine' } })
  expect(warned.length).toBe(2)
  // a setting that ran once is OpenCode's from then: a later failure on it reverts nothing
  set('threads', 'opencode:ses_root', { model: 'p/ok', effort: null, ts: 1_800_000_004 })
  await ev(w, 'x2', 'execution.succeeded')
  await flush()
  await ev(w, 's3', 'execution.started')
  await ev(w, 'x3', 'execution.succeeded')                               // p/ok ran
  await ev(w, 's4', 'execution.started')
  await w.lane.event({ id: 'f4', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/ok' } } })
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'ok' } })
  expect(warned.length).toBe(2)
  // OpenCode refusing the switch itself is said too
  w.lane.sessions!.switchModel = async () => { throw new Error('session busy') }
  set('threads', 'opencode:ses_root', { model: 'p/again', effort: null, ts: 1_800_000_003 })
  await w.lane.driver()
  expect(warned.at(-1)).toBe('OpenCode refused p/again: session busy')
})

test('an OpenCode without session.switchModel applies no driver setting', async () => {
  const { w, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  delete w.lane.sessions!.switchModel
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  await w.lane.driver()
  expect(w.lane.driverDone.size).toBe(0)
})

test('a turn that ends on its own posts its answer only after the receipts begun before its end (review round 18)', async () => {
  // a reply posted before its message's receipt read as still owed for hours, and the model was
  // told to answer an agent it had answered (2026-12-05)
  const a = '1800000000000-abc123', b = '1800000000007-abc12a'
  for (const end of ['execution.succeeded', 'execution.interrupted']) {
    const w = await busyTurn(a)
    w.files['open.json'] = waiting(message(b, 'b', { ts: 1_800_000_007 }))
    await w.lane.poll()
    const deps = w.lane.deps as { run: Run }, run = deps.run
    let go = () => {}
    const order: string[] = []
    deps.run = async (args, opts) => {
      if (args[1] === 'ack' && args[2] === b) { await new Promise<void>(r => { go = r }); order.push('ack') }
      if (args[1] === 'reply') order.push('reply')
      return run(args, opts)
    }
    const receipt = ev(w, 'db', 'inbox.delivered', 'ses_root', { inboxID: inboxId(b) }) // held on one feed
    const ending = ev(w, 'x', end, 'ses_root', end === 'execution.interrupted' ? { reason: 'user' } : {})
    await flush()
    expect(order).toEqual([])                                            // the answer waits for b's receipt
    go()
    await receipt
    await ending
    expect(order).toEqual(['ack', 'reply'])
  }
})

test('a stop whose interrupted end was lost ends with the next Stop\'s, and both are answered (review round 19)', async () => {
  // the lost one took the newer Stop's end, which went unanswered and lingered to take a later
  // turn's end (2026-12-05)
  const id = '1800000000000-abc123', b = '1800000000020-abc199'
  const w = await busyTurn(id)
  hostStop(w)
  stopReqs(w, rq(w, 'zzzzzzzzzzzzzzz1', { session: 'ses_root' }))
  await w.lane.poll(); await flush()
  w.tick(10_000)                                                         // T1's interrupted end never comes
  await w.lane.event({ id: 's2', type: 'session.execution.started', created: w.now(), data: { sessionID: 'ses_root' } })
  w.lane.owed.set(b, { session: 'ses_root', sender: 'user', answer: '' })
  w.tick(1_000)
  stopReqs(w, rq(w, 'zzzzzzzzzzzzzzz2', { session: 'ses_root' }))
  await w.lane.poll(); await flush()
  expect(w.lane.stops.get('ses_root')?.length).toBe(2)
  w.tick(500)
  await w.lane.event({ id: 'x2', type: 'session.execution.interrupted', created: w.now(), data: { sessionID: 'ses_root', reason: 'user' } })
  const said = answersOf(w)
  expect(said.some(a => a.startsWith('chat interrupt zzzzzzzzzzzzzzz1 stopped'))).toBe(true)
  expect(said.some(a => a.startsWith('chat interrupt zzzzzzzzzzzzzzz2 stopped'))).toBe(true)
  expect(w.lane.stops.has('ses_root')).toBe(false)
})

test('a Stop OpenCode refuses in the settlement window answers idle and still starts a web message parked there (review round 13)', async () => {
  // 2.4.1 refuses an interrupt between the turn's fiber exiting and its settle, and drops the
  // pending wake with it: a steer admitted after the drain's last look stayed parked forever (2026-12-05)
  const a = '1800000000000-abc123', p = '1800000000009-abc12c'
  const w = await busyTurn(a)
  const host = hostStop(w, 'hold')
  // handed over before the Stop: a delivery while a stop is under way waits for its end (the stop note's first review, 2026-12-05)
  w.files['open.json'] = waiting(message(p, 'one more', { ts: 1_800_000_009 }))
  await w.lane.poll()                                                    // handed over, parked
  stopReqs(w, rq(w, 'vvvvvvvvvvvvvvv1', { session: 'ses_root' }))
  await w.lane.poll()
  const parked = w.prompts.at(-1)
  const n = w.prompts.length
  await host.settle({ interrupted: false })
  expect(answersOf(w)).toEqual(['chat interrupt vvvvvvvvvvvvvvv1 idle --thread opencode:ses_root @ses_root'])
  expect(w.prompts.length).toBe(n + 1)
  expect(w.prompts.at(-1)).toEqual(parked)                               // the same admission: OpenCode wakes for it
  // nothing parked: a refused Stop sends nothing again
  const b = await busyTurn(a)
  const hb = hostStop(b, 'hold')
  stopReqs(b, rq(b, 'vvvvvvvvvvvvvvv2', { session: 'ses_root' }))
  await b.lane.poll()
  const m = b.prompts.length
  await hb.settle(new Error('gone'))
  expect(b.prompts.length).toBe(m)
})

test('a driver setting is applied with the web chat off too: wb driver --model from a terminal needs no server (the driver review)', async () => {
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  w.answers['chat url --json'] = { ok: true, out: '{"state": "off"}' }
  await w.lane.check(true)
  expect(w.lane.on).toBe(false)
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  await w.lane.poll()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('a thread\'s driver setting is applied only while wb\'s record names this server: never during another OpenCode server\'s turns (the driver review)', async () => {
  // a root registered here once and opened since in another server on the same store was switched
  // during that server's turns, which this one never sees (2026-12-05)
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  const row = (r: Record<string, unknown>) => { w.files['threads.jsonl'] += JSON.stringify({ thread: 'opencode:ses_root', session: 'ses_root', ts: 2, ...r }) + '\n'; w.grow() }
  row({ kind: 'dispatch' })                                               // wb runs it: no host, not this server
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  await w.lane.driver()
  expect(switched).toEqual([])
  row({ kind: 'attach', pid: 5151 })                                      // another server hosts it now
  await w.lane.driver()
  expect(switched).toEqual([])
  row({ kind: 'attach', pid: 4242 })                                      // back here
  row({ kind: 'standby', pid: 4242 })                                     // ... and stood by
  await w.lane.driver()
  expect(switched).toEqual([])
  row({ kind: 'open', pid: 4242 })                                        // on here again: it takes the setting then
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('a conversation wb took back is never this host\'s: wb\'s own service switch is no /models pick, its turn\'s refusal sends no switch, and a later pass forgets what was applied (the driver\'s eighteenth review, 2026-12-06)', async () => {
  // the plugin runs in the background service wb runs a dispatched conversation on: after wb took it
  // back (a `dispatch` row), its service turn's switch to S2 was reported as the user's pick over S
  // and a "Model unavailable" there switched wb's conversation back (2026-12-06)
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
  const applied = w.lane.driverSet.get('ses_root')
  w.files['threads.jsonl'] += JSON.stringify({ kind: 'dispatch', thread: 'opencode:ses_root', session: 'ses_root', ts: 2 }) + '\n'
  w.grow()
  expect(w.lane.hostsThread('opencode:ses_root')).toBe(false)
  const reports = () => w.calls.filter(c => c.args[1] === 'thread' && c.args.includes('--set-ts'))
  w.tick(5_000)
  await w.lane.event({ id: 'm1', type: 'session.model.selected', created: w.now(), data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'two' } } })
  expect(reports()).toEqual([])
  expect(w.lane.driverSet.get('ses_root')).toEqual(applied)
  w.lane.driverReport('ses_root')                                         // nor any report of it
  expect(reports()).toEqual([])
  await ev(w, 's', 'execution.started')
  await w.lane.event({ id: 'f', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/two' } } })
  await flush()
  expect(switched.length).toBe(1)                                         // wb's turn: no switch back from here
  expect(reports()).toEqual([])
  w.lane.executing.delete('ses_root')
  w.lane.driverTried.set('ses_root', { ref: 'p/big', ts: 1_800_000_001, refused: 'p/big' })
  await w.lane.driver()
  expect([w.lane.driverSet.has('ses_root'), w.lane.driverMeta.has('ses_root'), w.lane.driverTried.has('ses_root'),
    w.lane.driverDone.has('ses_root')]).toEqual([false, false, false, false])
})

// the conversation left for Build on this same server: wb's record names this pid, stood by
const standBy = async (w: ReturnType<typeof world>) => {
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent: 'build' } })
  w.sessions.ses_root!.agent = 'build'
  w.files['threads.jsonl'] += JSON.stringify({ kind: 'standby', thread: 'opencode:ses_root', session: 'ses_root', pid: 4242, ts: 2 }) + '\n'
  w.grow()
}

test('a /models pick made while stood by on this server stands: recorded as refused, and the setting never switched back in once the conversation registers again (the driver\'s nineteenth review, 2026-12-06)', async () => {
  // the eighteenth review's guard read this server's own standby as a takeover: the pick in Build
  // was dropped, a poll forgot the setting was applied, and the turn back in Workbench ended with
  // a switch to the setting over the user's pick (2026-12-06)
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
  await standBy(w)
  expect(w.lane.threads.get('ses_root')).toBe('standby')
  await w.lane.driver()                                                   // a poll while stood by
  w.tick(5_000)
  await w.lane.event({ id: 'm1', type: 'session.model.selected', created: w.now(), data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'other' } } })
  modelOf(w, 'ses_root', { providerID: 'p', id: 'other' })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/other', refused: 'p/big' })
  expect(w.said().includes('chat thread --model p/other --effort  --set-ts 1800000001 --refused p/big --thread opencode:ses_root --pid 4242')).toBe(true)
  w.sessions.ses_root!.agent = 'workbench'                                // back in Workbench: registered again
  w.files['threads.jsonl'] += JSON.stringify({ kind: 'open', thread: 'opencode:ses_root', session: 'ses_root', pid: 4242, ts: 3 }) + '\n'
  w.grow()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'back' } })
  expect(w.lane.threads.get('ses_root')).toBe('on')
  await ev(w, 's', 'execution.started')
  await ev(w, 'x', 'execution.succeeded')
  await flush()
  expect(switched.length).toBe(1)                                         // the pick stands
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/other', refused: 'p/big' })
})

test('a setting OpenCode can\'t run, refused by a turn while stood by on this server, goes back to the model before it and is reported refused (the driver\'s nineteenth review, 2026-12-06)', async () => {
  // the eighteenth review's guard dropped the way back at this server's own standby: no switch
  // back, no refusal, and the session stayed on the unrunnable model, read as applied (2026-12-06)
  const { w, switched, warned, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/gone', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'gone' } }])
  await standBy(w)
  await w.lane.driver()                                                   // a poll while stood by
  await ev(w, 's', 'execution.started')
  await w.lane.event({ id: 'f', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/gone' } } })
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'm' } })
  expect(warned.at(-1)).toBe("OpenCode can't run p/gone (Model unavailable: p/gone): the conversation is back on p/m")
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/m', refused: 'p/gone' })
  expect(w.said().includes('chat thread --model p/m --effort  --set-ts 1800000001 --refused p/gone --thread opencode:ses_root --pid 4242')).toBe(true)
})

test('the setting a session was switched to, or already ran, is kept for the beat\'s set_ts; cleared, it goes; refused, it says so beside the model the session went back to (the driver\'s second review, 2026-12-05)', async () => {
  const { w, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'high', ts: 1_800_000_001.5 })
  await w.lane.driver()
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001.5, model: 'p/big', variant: 'high' })
  set('threads', 'opencode:ses_root', { model: 'p/big#high', effort: null, ts: 1_800_000_002 }) // already so: still the setting's
  await w.lane.driver()
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_002, model: 'p/big', variant: 'high' })
  set('threads', 'opencode:ses_root', { model: null, effort: null, ts: 1_800_000_003 })        // unset: its own choice
  await w.lane.driver()
  expect(w.lane.driverSet.has('ses_root')).toBe(false)
  set('threads', 'opencode:ses_root', { model: 'p/gone', effort: null, ts: 1_800_000_004 })
  await w.lane.driver()
  expect(w.lane.driverSet.get('ses_root')?.ts).toBe(1_800_000_004)
  await ev(w, 's', 'execution.started')
  await w.lane.event({ id: 'f', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/gone' } } })
  // back on what it ran on, which the beat reports with the setting's ts: wb said p/gone ran next (2026-12-05)
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_004, model: 'p/m', refused: 'p/gone' })
  set('threads', 'opencode:ses_root', { model: 'nonsense', effort: null, ts: 1_800_000_005 })  // no OpenCode ref: refused too
  await w.lane.driver()
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_005, model: 'p/m', refused: 'nonsense' })
  w.lane.sessions!.switchModel = async () => { throw new Error('session busy') }          // the switch refused: too
  set('threads', 'opencode:ses_root', { model: 'p/again', effort: 'low', ts: 1_800_000_006 })
  await w.lane.driver()
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_006, model: 'p/m', refused: 'p/again' })
  set('threads', 'opencode:ses_root', { model: null, effort: null, ts: 1_800_000_007 })   // a new setting: gone
  await w.lane.driver()
  expect(w.lane.driverSet.has('ses_root')).toBe(false)
})

test('a model then an effort set between two turns goes back to the model before both when OpenCode can\'t run it (the driver\'s second review, 2026-12-05)', async () => {
  // the effort's switch took the unrun model as the way back, and the session stayed on a model
  // OpenCode can't run, every turn failing (2026-12-05)
  const { w, switched, warned, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/new', effort: null, ts: 1_800_000_001 })
  await w.lane.driver()
  set('threads', 'opencode:ses_root', { model: 'p/new', effort: 'high', ts: 1_800_000_002 })
  await w.lane.driver()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'new', variant: 'high' } })
  set('threads', 'opencode:ses_root', { model: 'p/new#high', effort: null, ts: 1_800_000_003 }) // already so: the way back stays
  await w.lane.driver()
  await ev(w, 's', 'execution.started')
  await w.lane.event({ id: 'f', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/new' } } })
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'm' } })
  expect(warned.at(-1)).toBe("OpenCode can't run p/new#high (Model unavailable: p/new): the conversation is back on p/m")
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_003, model: 'p/m', refused: 'p/new#high' })
})

for (const end of ['execution.interrupted', 'execution.failed'] as const) {
  test(`after a setting ran on a turn that ended ${end}, a next setting OpenCode can't run goes back to the setting that ran, never the model before it (the driver's tenth review, 2026-12-05)`, async () => {
    // only a succeeded turn cleared the way back: the session reverted to p/m, a model the user
    // had already moved away from, and wb reported it as what runs next (2026-12-05)
    const { w, switched, warned, set, typedOver } = driverWorld()
    await typedOver('go')
    w.mine()
    modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
    set('threads', 'opencode:ses_root', { model: 'p/big', effort: null, ts: 1_800_000_001 })
    await w.lane.driver()
    expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } })
    await ev(w, 's1', 'execution.started')
    if (end === 'execution.interrupted') await ev(w, 'i1', 'execution.interrupted')
    else await w.lane.event({ id: 'f1', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'rate limited' } } })
    await flush()
    set('threads', 'opencode:ses_root', { model: 'p/gone', effort: null, ts: 1_800_000_002 })
    await w.lane.driver()
    expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'gone' } })
    await ev(w, 's2', 'execution.started')
    await w.lane.event({ id: 'f2', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/gone' } } })
    await flush()
    expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } })
    expect(warned.at(-1)).toBe("OpenCode can't run p/gone (Model unavailable: p/gone): the conversation is back on p/big")
    expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_002, model: 'p/big', refused: 'p/gone' })
  })
}

test('a turn failing on a setting switched to keeps a later setting\'s refusal and stamp: only the model that runs goes back (the driver\'s eleventh review, 2026-12-05)', async () => {
  // the failure recorded the earlier setting's ts over the later refused one's, and wb read the
  // later setting as not yet run, reporting its refused model as what runs next (2026-12-05)
  const { w, switched, warned, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: null, ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } })
  set('threads', 'opencode:ses_root', { model: 'bgi', effort: null, ts: 1_800_000_002 })   // refused before any switch
  await w.lane.driver()
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_002, model: 'p/big', refused: 'bgi' })
  await ev(w, 's', 'execution.started')
  await w.lane.event({ id: 'f', type: 'session.execution.failed', data: { sessionID: 'ses_root', error: { type: 'unknown', message: 'Model unavailable: p/big' } } })
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'm' } })
  expect(warned.at(-1)).toBe("OpenCode can't run p/big (Model unavailable: p/big): the conversation is back on p/m")
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_002, model: 'p/m', refused: 'bgi' })
  expect(w.said().filter(c => c.startsWith('chat thread --model')).at(-1))   // told to wb
    .toBe('chat thread --model p/m --effort  --set-ts 1800000002 --refused bgi --thread opencode:ses_root --pid 4242')
})

test('a root wb\'s record gives to another OpenCode server is registered here again at its next prompt, and no listener key\'s setting applies here meanwhile (the driver\'s second and fourteenth reviews, 2026-12-05)', async () => {
  // a second TUI's server took the thread and closed; back in the first, a prompt never registered
  // it again (2026-12-05). The fourteenth review: nothing by listener key applies, as wb writes none
  const { w, switched, set, typedOver } = driverWorld()
  const registered = () => w.said().filter(c => c.startsWith('chat thread --pid 4242')).length
  await typedOver('go')
  await typedOver('again')
  expect(registered()).toBe(1)                                           // hosted here: once
  const row = (r: Record<string, unknown>) => { w.files['threads.jsonl'] += JSON.stringify({ thread: 'opencode:ses_root', session: 'ses_root', ts: 2, ...r }) + '\n'; w.grow() }
  row({ kind: 'attach', pid: 5151 })
  w.mine()
  set('sessions', 'ses_root', { model: 'p/big' })
  await w.lane.driver()
  expect(switched).toEqual([])
  await typedOver('back')
  expect(registered()).toBe(2)
  row({ kind: 'close', pid: 5151 })                                      // closed in wb: left so
  await typedOver('still')
  expect(registered()).toBe(2)
})

test('a setting made during a new server\'s first turn waits for its end, its started event published before the feed began (the driver\'s third review, 2026-12-05)', async () => {
  // the feed starts at the first prompt's hold(), after OpenCode published that turn's started
  // event: the root was never in `executing`, and the poll switched the model mid-turn (2026-12-05)
  const { w, switched, set } = driverWorld()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'a long task' } }) // no started event seen
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  await w.lane.poll()
  expect(switched).toEqual([])                                           // the running turn keeps its model
  await ev(w, 'x', 'execution.succeeded')                                // the feed is live by its end
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('a /models pick after a setting is reported with the setting\'s ts as refused, never the setting as what runs next; the setting picked again is the setting\'s (the driver\'s third review, 2026-12-05)', async () => {
  // the plugin applies a setting once, so the pick stands, yet wb said the setting until the next
  // POST (2026-12-05)
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'high', ts: 1_800_000_001 })
  await w.lane.driver()
  const at = w.now()
  // the plugin's own switch, published before it returned: no pick
  await w.lane.event({ id: 'm0', type: 'session.model.selected', created: at, data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'other' } } })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/big', variant: 'high' })
  w.tick(5_000)
  await w.lane.event({ id: 'm1', type: 'session.model.selected', created: w.now(), data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'other' } } })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/other', refused: 'p/big' })
  await w.lane.driver()
  expect(switched.length).toBe(1)                                        // the pick stands
  // a variant cycled on the setting's model is a pick too
  await w.lane.event({ id: 'm2', type: 'session.model.selected', created: w.now() + 1, data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'low' } } })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/big', variant: 'low', refused: 'p/big' })
  // the setting picked again: the setting's once more
  await w.lane.event({ id: 'm3', type: 'session.model.selected', created: w.now() + 2, data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'high' } } })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/big', variant: 'high' })
  // a setting OpenCode refused keeps its own report
  set('threads', 'opencode:ses_root', { model: 'nonsense', ts: 1_800_000_002 })
  await w.lane.driver()
  await w.lane.event({ id: 'm4', type: 'session.model.selected', created: w.now() + 3, data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'x' } } })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_002, model: 'p/big', variant: 'high', refused: 'nonsense' })
})

test('a driver model or variant OpenCode doesn\'t list here is refused before any switch: the TUI would refuse every prompt on it (the driver\'s third review, 2026-12-05)', async () => {
  // switched to a typo, the TUI's submit said "Model unavailable" and sent nothing, so no turn failed
  // to revert it, and wb said the typo ran next (2026-12-05)
  const { w, switched, warned, set, typedOver } = driverWorld()
  const listed = [{ providerID: 'p', id: 'm', variants: [] }, { providerID: 'p', id: 'big', variants: [{ id: 'high' }] }]
  let fails = false
  // each instance's list is its location's: the session's directory picks it
  ;(w.sessions.ses_root as Record<string, unknown>).location = { directory: '/repo' }
  w.lane.catalogs.push({ dir: '/elsewhere', list: { list: async () => ({ data: [] }) } }, { dir: '/repo', list: { list: async () => {
    if (fails) throw new Error('no list')
    return { data: listed }
  } } })
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'anthropic/claude-sonet', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([])
  expect(warned.at(-1)).toBe("anthropic/claude-sonet isn't a model OpenCode offers here: the conversation stays on p/m")
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/m', refused: 'anthropic/claude-sonet' })
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'max', ts: 1_800_000_002 })
  await w.lane.driver()
  expect(switched).toEqual([])
  expect(warned.at(-1)).toBe('p/big has no variant max: the conversation stays on p/m')
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'high', ts: 1_800_000_003 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'high' } }])
  fails = true                                                           // no list to tell: the switch goes ahead
  set('threads', 'opencode:ses_root', { model: 'p/new', ts: 1_800_000_004 })
  await w.lane.driver()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'new' } })
})

// ses_two registered here as a thread, not the listener, wb's record naming this server
const secondThread = (w: ReturnType<typeof world>) => {
  w.lane.threads.set('ses_two', 'on')
  w.files['threads.jsonl'] += JSON.stringify({ kind: 'open', thread: 'opencode:ses_two', session: 'ses_two', pid: 4242, ts: 1 }) + '\n'
  w.grow()
}

test('a turn of a registered thread that isn\'t the listener, begun with no typed prompt, is never switched mid-turn: its started event alone marks it (the driver\'s fourth review, 2026-12-05)', async () => {
  // a message addressed() delivers to a background thread, or a turn a web delivery wakes, never
  // passes through typed(): started() is its only mark, and nothing tested it (2026-12-05)
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  secondThread(w)
  modelOf(w, 'ses_two', { providerID: 'p', id: 'm' })
  await ev(w, 's2', 'execution.started', 'ses_two')
  set('threads', 'opencode:ses_two', { model: 'p/big' })
  await w.lane.poll()
  expect(switched).toEqual([])                                           // the running turn keeps its model
  await ev(w, 'x2', 'execution.succeeded', 'ses_two')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_two', model: { providerID: 'p', id: 'big' } }])
})

test('a turn that ends while another conversation\'s setting is being applied takes its own setting then, never at the next poll (the driver\'s fourth review, 2026-12-05)', async () => {
  // driver() returned at once while a pass ran: the end's call was lost, and the setting waited for
  // the next poll, a turn late if the next turn began first (2026-12-05)
  const { w, switched, set } = driverWorld()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  secondThread(w)
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  modelOf(w, 'ses_two', { providerID: 'p', id: 'm' })
  await ev(w, 's', 'execution.started')
  let release = () => {}
  const gate = new Promise<void>(r => { release = r })
  const sessions = w.lane.sessions!, switchModel = sessions.switchModel!
  sessions.switchModel = async input => { if (input.sessionID === 'ses_two') await gate; return switchModel(input) }
  set('threads', 'opencode:ses_root', { model: 'p/big' })
  set('threads', 'opencode:ses_two', { model: 'p/big' })
  const driving = w.lane.driver()                                        // ses_root skipped, mid-turn; ses_two's switch held
  await flush()
  await ev(w, 'x', 'execution.succeeded')                                // ses_root's turn ends during it
  release()
  await driving
  await flush()
  expect(switched.map(s => s.sessionID).sort()).toEqual(['ses_root', 'ses_two'])
})

test('while another server holds the root\'s thread, neither its thread row nor a listener key\'s applies here (the driver\'s fifth and fourteenth reviews, 2026-12-05)', async () => {
  // a root registered here with a setting by thread, then attached in another server: the fifth review
  // applied the key's newer setting here; the fourteenth has none by key, and the thread's row is the
  // server's that hosts it
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/a', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'a' } }])
  w.files['threads.jsonl'] += JSON.stringify({ kind: 'attach', thread: 'opencode:ses_root', session: 'ses_root', pid: 5151, ts: 2 }) + '\n'
  w.grow()
  set('threads', 'opencode:ses_root', { model: 'p/b', ts: 1_800_000_002 })
  set('sessions', 'ses_root', { model: 'p/c', ts: 1_800_000_003 })
  await w.lane.driver()
  expect(switched.length).toBe(1)
})

test('a setting refused or picked over is kept by wb, and after a restart it is never applied again over the pick (the driver\'s fifth review, 2026-12-05)', async () => {
  // only memory kept the decision: a restart or plugin reload switched to the setting again at the
  // first turn's end, silently reverting the user's /models pick (2026-12-05)
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched.length).toBe(1)
  w.tick(5_000)
  await w.lane.event({ id: 'm1', type: 'session.model.selected', created: w.now(), data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'other' } } })
  modelOf(w, 'ses_root', { providerID: 'p', id: 'other' })
  const report = 'chat thread --model p/other --effort  --set-ts 1800000001 --refused p/big --thread opencode:ses_root --pid 4242'
  expect(w.said().includes(report)).toBe(true)                           // the pick, told to wb
  // wb keeps it (chat/driver-ran.json); the plugin restarts, its memory gone
  w.files['driver-ran.json'] = JSON.stringify({ 'opencode:ses_root': { model: 'p/other', set_ts: 1_800_000_001, refused: 'p/big', ts: 1 } })
  for (const m of [w.lane.driverDone, w.lane.driverSet, w.lane.driverMeta, w.lane.driverTried]) m.clear()
  await w.lane.driver()
  expect(switched.length).toBe(1)                                        // the pick stands
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_001, model: 'p/other', refused: 'p/big' })
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_002 }) // a new setting: applied
  await w.lane.driver()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } })
  set('threads', 'opencode:ses_root', { model: 'nonsense', ts: 1_800_000_003 }) // a refusal is told too
  await w.lane.driver()
  expect(w.said().at(-1)).toBe('chat thread --model p/big --effort  --set-ts 1800000003 --refused nonsense --thread opencode:ses_root --pid 4242')
})

test('a /models pick stands until the next setting, an effort set alone too, which tries the set model again (the driver\'s ninth review, 2026-12-05)', async () => {
  // one rule on every host: wb alone kept a refusal past an effort change (driver.json's
  // `model_ts`) while the hosts tried the model again; the next POST tries it again, everywhere
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  w.tick(5_000)
  await w.lane.event({ id: 'm1', type: 'session.model.selected', created: w.now(), data: { sessionID: 'ses_root', model: { providerID: 'p', id: 'other' } } })
  modelOf(w, 'ses_root', { providerID: 'p', id: 'other' })
  await w.lane.driver()
  expect(switched.length).toBe(1)                                        // the same setting: the pick stands
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'high', ts: 1_800_000_002 }) // an effort set alone
  await w.lane.driver()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'high' } })
  expect(w.lane.driverSet.get('ses_root')).toEqual({ ts: 1_800_000_002, model: 'p/big', variant: 'high' })
})

test('a delivery\'s prompt marks its session in an execution, and a turn begun while a setting is looked up keeps its model (the driver\'s fifth review, 2026-12-05)', async () => {
  // a web or agent message's started event waited in the feed behind a slow turn end, and a setting
  // made meanwhile switched that turn halfway through; so did one begun during driverApply's awaits
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  secondThread(w)
  modelOf(w, 'ses_two', { providerID: 'p', id: 'm' })
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: '[web chat] hi' }, metadata: { source: SOURCE, chat: 'x' } })
  set('threads', 'opencode:ses_two', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([])                                           // its started event not yet seen
  await ev(w, 'x2', 'execution.succeeded', 'ses_two')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_two', model: { providerID: 'p', id: 'big' } }])
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  const sessions = w.lane.sessions!, get = sessions.get
  let typing = true
  sessions.get = async input => {                                        // a prompt typed during the lookup
    if (input.sessionID === 'ses_root' && typing) { typing = false; void w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'more' } }) }
    return get(input)
  }
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_002 })
  await w.lane.driver()
  expect(switched.length).toBe(1)                                        // the new turn keeps its model
  sessions.get = get
  await ev(w, 'x', 'execution.succeeded')
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } })
})

test('the turn a stopped end wakes for a parked message is in an execution at once, and a setting made during the rest of that end waits for it (the driver\'s sixth review, 2026-12-05)', async () => {
  // OpenCode wakes it without the prompt hook (the message already admitted), its started event
  // waited behind the end's wb calls, and a setting made meanwhile switched it halfway through
  const a = '1800000000000-abc123', p = '1800000000010-abc12d'
  const w = await busyTurn(a)
  w.files['threads.jsonl'] = JSON.stringify({ kind: 'open', thread: 'opencode:ses_root', session: 'ses_root', pid: 4242, ts: 1 }) + '\n'
  w.grow()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  const switched: unknown[] = []
  w.lane.sessions!.switchModel = async input => { switched.push(input); modelOf(w, input.sessionID, input.model) }
  hostStop(w)
  // handed over before the Stop: a delivery while a stop is under way waits for its end (the stop note's first review, 2026-12-05)
  w.files['open.json'] = waiting(message(p, 'one more', { ts: 1_800_000_010 }))
  await w.lane.poll()                                                    // parked behind the stopping turn
  stopReqs(w, rq(w, 'wwwwwwwwwwwwwww1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  const deps = w.lane.deps as { run: Run }, run = deps.run
  let made = false
  deps.run = async (args, opts) => {                                     // the poll, after the wake, during the end
    if (!made && w.prompts.filter(q => q.id === inboxId(p)).length === 2) { // its delivery, then the wake
      made = true
      w.files['driver.json'] = JSON.stringify({ threads: { 'opencode:ses_root': { by: 'you', ts: 1_800_000_001, model: 'p/big' } } })
      await w.lane.driver()
    }
    return run(args, opts)
  }
  await w.lane.event({ id: 'x', type: 'session.execution.interrupted', created: w.now(), data: { sessionID: 'ses_root', reason: 'user' } })
  deps.run = run
  expect(made).toBe(true)
  expect(switched).toEqual([])                                           // the woken turn keeps its model
  expect(w.lane.executing.has('ses_root')).toBe(true)
  await ev(w, 's2', 'execution.started')
  await ev(w, 'x2', 'execution.succeeded')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
  // nothing parked after all (delivered meanwhile, or gone): no mark left behind
  const v = await busyTurn(a)
  hostStop(v)
  v.files['open.json'] = waiting(message(p, 'one more', { ts: 1_800_000_010 }))
  await v.lane.poll()
  stopReqs(v, rq(v, 'wwwwwwwwwwwwwww1', { session: 'ses_root' }))
  await v.lane.poll()
  await flush()
  v.lane.sessions!.prompt = async () => { throw new Error('not parked') }
  await v.lane.event({ id: 'x', type: 'session.execution.interrupted', created: v.now(), data: { sessionID: 'ses_root', reason: 'user' } })
  expect(v.lane.executing.has('ses_root')).toBe(false)
})

test('a setting waits while OpenCode\'s own record has the session in an execution whose started event the feed hasn\'t handed over, read again just before the switch (the driver\'s sixth review, 2026-12-05)', async () => {
  // an Escape with a steer pending, or a late doorbell, starts a successor no prompt hook marks;
  // its started event waited behind the slow end before it, and the setting switched it after its first step
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  const time = (busy: number, idle: number) => { (w.sessions.ses_root as Record<string, unknown>).time = { created: 1, busy, idle } }
  time(2_000, 1_000)                                                     // a successor running, unseen
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([])
  time(2_000, 3_000)                                                     // idle at the first lookup
  const sessions = w.lane.sessions!, get = sessions.get
  let looked = 0
  sessions.get = async input => {                                        // the successor starts during the awaits
    if (input.sessionID === 'ses_root' && ++looked === 2) time(4_000, 3_000)
    return get(input)
  }
  await w.lane.driver()
  expect(looked).toBe(2)
  expect(switched).toEqual([])                                           // read again: it keeps its model
  sessions.get = get
  time(4_000, 5_000)                                                     // its end
  await ev(w, 'x', 'execution.succeeded')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('a setting waits while OpenCode\'s record has the session started in the millisecond its last turn ended, a successor the feed hasn\'t handed over, and applies when the feed saw that execution start and end then (the driver\'s seventh review, 2026-12-05)', async () => {
  // a successor (an Escape with a steer pending, a doorbell during cleanup) is often stamped in the
  // millisecond its predecessor ended, so busy === idle while it runs, and `busy > idle` switched it
  // after its first step; an empty wake starts and ends in one millisecond too, and must not wait forever
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  const time = (busy: number, idle: number) => { (w.sessions.ses_root as Record<string, unknown>).time = { created: 1, busy, idle } }
  const at = (id: string, type: string, created: number) =>
    w.lane.event({ id, type: `session.${type}`, created, data: { sessionID: 'ses_root' } })
  time(1_000, 500)
  await at('s', 'execution.started', 1_000)
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([])                                           // its turn runs
  time(2_000, 2_000)                                                     // it ended at 2000, its successor began at 2000
  await at('x', 'execution.succeeded', 2_000)
  await flush()
  await w.lane.driver()
  expect(switched).toEqual([])                                           // the successor keeps its model
  time(2_000, 3_000)
  await at('x2', 'execution.succeeded', 3_000)                           // the successor's end
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
  // an empty wake: the feed hands over its start and its end, both in one millisecond
  set('threads', 'opencode:ses_root', { model: 'p/big', effort: 'high', ts: 1_800_000_002 })
  time(4_000, 3_000)
  await at('s3', 'execution.started', 4_000)
  time(4_000, 4_000)
  await at('x3', 'execution.succeeded', 4_000)
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', model: { providerID: 'p', id: 'big', variant: 'high' } })
})

test('a successor started in the millisecond its predecessor ended keeps its model when its started event arrives during the last read before the switch (the driver\'s eighth review, 2026-12-05)', async () => {
  // its start and the end before it share a millisecond, so busy === idle, and the running check took the
  // predecessor's end for its own: an empty wake, switched while it ran
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  const time = (busy: number, idle: number) => { (w.sessions.ses_root as Record<string, unknown>).time = { created: 1, busy, idle } }
  const at = (id: string, type: string, created: number) =>
    w.lane.event({ id, type: `session.${type}`, created, data: { sessionID: 'ses_root' } })
  time(1_000, 500)
  await at('s', 'execution.started', 1_000)
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([])                                           // its turn runs
  time(2_000, 2_000)                                                     // it ended at 2000, its successor begins at 2000
  await at('x', 'execution.succeeded', 2_000)
  await flush()
  const sessions = w.lane.sessions!, get = sessions.get
  let looked = 0, fired = false
  sessions.get = async input => {                                        // the successor's start, during the last read
    if (input.sessionID === 'ses_root' && ++looked === 2 && !fired) { fired = true; await at('s2', 'execution.started', 2_000) }
    return get(input)
  }
  await w.lane.driver()
  expect(fired).toBe(true)
  expect(w.lane.executing.has('ses_root')).toBe(true)
  expect(switched).toEqual([])                                           // it keeps its model
  sessions.get = get
  time(2_000, 3_000)
  await at('x2', 'execution.succeeded', 3_000)                           // its own end
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('after a restart a setting applies to a session whose last execution started and ended in one millisecond, never held back a turn (the driver\'s eighth review, 2026-12-05)', async () => {
  // the feed's starts and ends are memory: a fresh plugin knew neither, and counted equal times running for good
  const { w, switched, set, typedOver } = driverWorld()
  await typedOver('go')
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  ;(w.sessions.ses_root as Record<string, unknown>).time = { created: 1, busy: 2_000, idle: 2_000 }
  w.lane.startedAt.clear()
  w.lane.endedAt.clear()
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
})

test('a Stop made before the plugin wakes a parked message is the ended turn\'s and never stops the woken one; one made after the wake stops it (review round 14)', async () => {
  // a request made between the stopped turn's end and the wake read as newer than every known
  // start or end, and stopped the woken turn, its started event still queued (2026-12-05)
  const a = '1800000000000-abc123', p = '1800000000010-abc12d'
  const w = await busyTurn(a)
  const host = hostStop(w)
  // handed over before the Stop: a delivery while a stop is under way waits for its end (the stop note's first review, 2026-12-05)
  w.files['open.json'] = waiting(message(p, 'one more', { ts: 1_800_000_010 }))
  await w.lane.poll()                                                    // parked behind the stopping turn
  stopReqs(w, rq(w, 'wwwwwwwwwwwwwww1', { session: 'ses_root' }))
  await w.lane.poll()
  await flush()
  const deps = w.lane.deps as { run: Run }, run = deps.run
  deps.run = async (args, opts) => { if (args[1] === 'interrupt') w.tick(500); return run(args, opts) } // the end's answer takes a moment
  await w.lane.event({ id: 'x', type: 'session.execution.interrupted', created: w.now(), data: { sessionID: 'ses_root', reason: 'user' } })
  deps.run = run
  expect(w.prompts.at(-1)?.id).toBe(inboxId(p))                          // woken
  stopReqs(w, rq(w, 'wwwwwwwwwwwwwww2', { session: 'ses_root' }, 250))   // made after A's end, before the wake
  await w.lane.poll()
  await flush()
  expect(host.calls.length).toBe(1)
  expect(answersOf(w).at(-1)).toBe('chat interrupt wwwwwwwwwwwwwww2 idle --thread opencode:ses_root @ses_root')
  w.tick(100)
  stopReqs(w, rq(w, 'wwwwwwwwwwwwwww3', { session: 'ses_root' }))        // made after the wake: stops B
  await w.lane.poll()
  await flush()
  expect(host.calls.length).toBe(2)
})

// A conversation's controls (chat/control.json, 2026-12-05): POST /api/compact and /api/mode asked
// of the conversation here, matched as an interrupt's request, answered with `wb chat control`
test('a compaction asked of the listening session is queued behind its turn, its instructions kept for the compaction, and each request answered once', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')                               // the typed turn over: idle (a typed prompt runs until its end)
  w.mine()
  const compacted: unknown[] = []
  w.lane.sessions!.compact = async input => { compacted.push(input) }
  const ask = (id: string, extra: Record<string, unknown>, to: StopTo = { session: 'ses_root' }) => {
    w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, id, to), ...extra }] })
  }
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => `${c.args.join(' ')} @${c.session}`)
  ask('cccccccccccccc01', { kind: 'compact', instructions: 'keep the plan' })
  await w.lane.poll()
  await flush()
  await w.lane.poll()                                                    // the same request: once
  await flush()
  expect(compacted).toEqual([{ sessionID: 'ses_root', delivery: 'queue' }])
  expect(controls()).toEqual(['chat control cccccccccccccc01 now @ses_root'])
  expect(compactAsks().get('ses_root')).toEqual({ text: 'keep the plan', started: false })
  compactAsks().delete('ses_root')
  await ev(w, 's', 'execution.started')
  ask('cccccccccccccc02', { kind: 'compact' })
  await w.lane.poll()
  await flush()
  expect(controls().at(-1)).toBe('chat control cccccccccccccc02 next_turn @ses_root')
  ask('cccccccccccccc03', { kind: 'compact' }, { session: 'ses_other' })  // another conversation's: never
  await w.lane.poll()
  await flush()
  expect(controls().length).toBe(2)
})

// the batch's first review, 2026-12-05: a request read at 4.5 s was carried out after wb's 5 s
// wait had withdrawn it and told the client no host answered
test('a control past CONTROL_STALE_S is never carried out: wb has stopped waiting for its answer', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  const switched: unknown[] = []
  w.lane.sessions!.switchAgent = async input => { switched.push(input) }
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))
  w.files['control.json'] = JSON.stringify({ requests: [
    { ...rq(w, 'eeeeeeeeeeeeee01', { session: 'ses_root' }, CONTROL_STALE_S * 1000 + 500), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(switched).toEqual([])
  expect(controls()).toEqual([])
  w.files['control.json'] = JSON.stringify({ requests: [
    { ...rq(w, 'eeeeeeeeeeeeee02', { session: 'ses_root' }, CONTROL_STALE_S * 1000 - 500), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(controls()).toEqual(['eeeeeeeeeeeeee02 switched'])
})

test('a mode asked of the session switches its agent, and a server that can\'t is refused with its why', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')                               // idle: a mode asked mid-turn waits for its end
  w.mine()
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'dddddddddddddd01', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(controls()).toEqual(['dddddddddddddd01 refused --why this OpenCode can\'t switch a session\'s agent from a plugin'])
  const switched: unknown[] = []
  w.lane.sessions!.switchAgent = async input => { switched.push(input) }
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'dddddddddddddd02', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', agent: 'plan' }])
  expect(controls().at(-1)).toBe('dddddddddddddd02 switched')
})

test('a typed prompt that never started a turn holds a mode or a compaction back only briefly: once its mark is stale a mode switches at once and a compaction is answered now, with no driver setting (the batch\'s tenth review, 2026-12-05)', async () => {
  // only driverApply dropped a stale mark: after a prompt OpenCode refused before admission (an
  // oversized attachment, a skill mention gone) a mode asked was answered `switched` and held for a
  // later turn's end, that turn run on the old agent, and a compaction OpenCode ran at once was
  // answered `next_turn`
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'see @huge.bin' } })
  w.mine()
  const switched: unknown[] = [], compacted: unknown[] = []
  w.lane.sessions!.switchAgent = async input => { switched.push(input) }
  w.lane.sessions!.compact = async input => { compacted.push(input) }
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))
  const ask = async (id: string, extra: Record<string, unknown>) => {
    w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, id, { session: 'ses_root' }), ...extra }] })
    await w.lane.poll()
    await flush()
  }
  await ask('ffffffffffffff01', { kind: 'mode', mode: 'plan' })
  expect(controls()).toEqual(['ffffffffffffff01 switched'])
  expect(switched).toEqual([])                                           // a start may still be on its way
  w.tick(TYPED_STALE_MS)
  await w.lane.poll()                                                    // none came: the pending switch, before any turn
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', agent: 'plan' }])
  expect(w.lane.executing.has('ses_root')).toBe(false)
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'see @huge.bin' } })
  w.tick(TYPED_STALE_MS)
  await ask('ffffffffffffff02', { kind: 'compact' })
  expect(controls().at(-1)).toBe('ffffffffffffff02 now')
  expect(compacted).toEqual([{ sessionID: 'ses_root', delivery: 'queue' }])
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'see @huge.bin' } })
  w.tick(TYPED_STALE_MS)
  await ask('ffffffffffffff03', { kind: 'mode', mode: 'workbench' })
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_root', agent: 'workbench' })
  expect(w.lane.modePending.has('ses_root')).toBe(false)
})

// the batch's second review, 2026-12-05: a thread registered after its turn began never reported
// that turn (upkeep.ts reports through this)
test('the lane says when it begins hosting a session: its claim taken, its thread registered, each once', async () => {
  const w = world()
  const said: string[] = []
  const hook = (sid: string) => { said.push(sid) }
  hostedHooks().add(hook)
  try {
    await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
    w.mine()
    await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'more' } })
    expect(said).toEqual(['ses_root', 'ses_root'])                      // the claim, then the thread
    w.answers['chat listener'] = { ok: false, out: 'wb: another listener holds it' }
    await w.lane.typed({ sessionID: 'ses_two', prompt: { text: 'hi' } }) // no claim: its thread alone
    expect(said).toEqual(['ses_root', 'ses_root', 'ses_two'])
  } finally {
    hostedHooks().delete(hook)
  }
})

// the batch's second review, 2026-12-05: a program's POST /api/mode to plan stood its own conversation
// by (session.agent.selected, #1695): its messages waited, every GET answered 404 no_thread, and its
// token may not switch back to Workbench
test('a mode the chat itself switched keeps the conversation the chat\'s on that agent, and a switch made in the terminal stands it by as ever', async () => {
  const u = '1800000000000-aaaaaa', v = '1800000000001-bbbbbb'
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  // OpenCode publishes the switch's event before switchAgent resolves
  w.lane.sessions!.switchAgent = async ({ sessionID, agent }) => {
    w.sessions[sessionID]!.agent = agent
    await w.lane.event({ type: 'session.agent.selected', data: { sessionID, agent } })
  }
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'dddddddddddddd03', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  await w.lane.poll()
  expect(w.said().filter(c => c.includes('--standby') || c.includes('--drop'))).toEqual([])
  expect([w.lane.threads.get('ses_root'), w.lane.holding, w.lane.hosts('ses_root')]).toEqual(['on', true, true])
  // its messages go in on plan, the listener's and one sent to the thread, and the turn's answer is posted
  w.files['open.json'] = waiting(message(u, 'what next?'), message(v, 'and then?', { thread: 'opencode:ses_root' }))
  await w.lane.poll()
  expect(w.prompts.map(p => p.sessionID)).toEqual(['ses_root', 'ses_root'])
  for (const id of [u, v]) await w.lane.event({ id: `d${id}`, type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  await ev(w, 's1', 'execution.started')
  await ev(w, 't1', 'text.ended', 'ses_root', { assistantMessageID: 'msg_1', text: 'A plan.' })
  await ev(w, 'x1', 'execution.succeeded')
  expect(w.said().includes(`chat reply --turn-answer --if-owed --text=A plan. --to=${u} --to=${v}`)).toBe(true)
  // the user types there on plan: still the chat's
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'looks good' } })
  await w.lane.poll()
  expect([w.lane.threads.get('ses_root'), w.lane.holding, w.lane.mode]).toEqual(['on', true, true])
  // a switch made in the terminal, to Build: stood by, the claim let go (#1695)
  w.calls.length = 0
  w.sessions.ses_root!.agent = 'build'
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent: 'build' } })
  await w.lane.poll()
  expect(w.said().filter(c => c.includes('--standby') || c.includes('--drop'))).toEqual(['chat thread --standby --pid 4242', 'chat listener --drop --pid 4242'])
  expect(w.lane.chatAgent.has('ses_root')).toBe(false)
})

// the batch's eighth review, 2026-12-05: chatAgent lived in memory only, so after OpenCode restarted
// (or the plugin reloaded) a session the chat had switched to plan, its TUI resumed on plan, was
// never registered again: its messages waited and every GET answered 404 until the user went back
// to Workbench in the terminal
test('a mode the chat switched survives a restart: the next prompt typed on that agent registers the thread again and its messages go in', async () => {
  const u = '1800000000000-cccccc'
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  w.lane.sessions!.switchAgent = async ({ sessionID, agent }) => {
    w.sessions[sessionID]!.agent = agent
    await w.lane.event({ type: 'session.agent.selected', data: { sessionID, agent } })
  }
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'dddddddddddddd09', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(w.calls.filter(c => c.args.includes('--chat-mode')).map(c => [c.args.join(' '), c.session]))
    .toEqual([['chat thread --chat-mode plan --pid 4242', 'ses_root']])
  // wb kept it (chat.host_report); a new lane, as after a restart, the session still on plan
  const kept = { threads: { 'opencode:ses_root': { mode: 'plan', chat_mode: 'plan' } }, sessions: {} }
  const r = world({ 'hosts.json': JSON.stringify(kept) })
  r.sessions.ses_root!.agent = 'plan'
  await r.lane.typed({ sessionID: 'ses_root', prompt: { text: 'carry on' } })
  r.mine()
  expect([r.lane.threads.get('ses_root'), r.lane.mode, r.said().includes('chat thread --pid 4242')]).toEqual(['on', true, true])
  r.files['open.json'] = waiting(message(u, 'and then?', { thread: 'opencode:ses_root' }))
  await r.lane.poll()
  expect(r.prompts.map(p => p.sessionID)).toEqual(['ses_root'])
  // a switch made in that terminal forgets it, on disk too
  r.calls.length = 0
  r.sessions.ses_root!.agent = 'build'
  await r.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent: 'build' } })
  expect(r.said().filter(c => c.includes('--chat-mode') || c.includes('--standby')))
    .toEqual(['chat thread --chat-mode  --pid 4242', 'chat thread --standby --pid 4242'])
  // and the chat's switch back to Workbench clears it as well
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'dddddddddddddd10', { session: 'ses_root' }), kind: 'mode', mode: 'workbench' }] })
  await w.lane.poll()
  await flush()
  expect(w.calls.filter(c => c.args.includes('--chat-mode')).map(c => c.args.join(' ')).at(-1)).toBe('chat thread --chat-mode  --pid 4242')
})

// the batch's ninth review, 2026-12-05: after a restart nothing listened, so the session.agent.selected
// of the terminal's switch away from the chat's kept agent never reached selected(): the record stayed,
// and the user's own later switch back to that agent handed the conversation to the web chat
test('after a restart a prompt typed on another agent than the chat\'s kept switch forgets it, and a later prompt on that agent stands by', async () => {
  const kept = { threads: { 'opencode:ses_root': { mode: 'plan', chat_mode: 'plan' } }, sessions: {} }
  const r = world({ 'hosts.json': JSON.stringify(kept) })
  r.sessions.ses_root!.agent = 'build'
  await r.lane.typed({ sessionID: 'ses_root', prompt: { text: 'work' } })
  expect(r.said().filter(c => c.includes('--chat-mode'))).toEqual(['chat thread --chat-mode  --pid 4242'])
  expect(r.lane.chatAgent.has('ses_root')).toBe(false)
  r.sessions.ses_root!.agent = 'plan'
  await r.lane.typed({ sessionID: 'ses_root', prompt: { text: 'now plan' } })
  expect([r.lane.holding, r.lane.mode, r.said().some(c => c.startsWith('chat listener ses_root')), r.said().includes('chat thread --pid 4242')])
    .toEqual([false, false, false, false])
})

// the batch's third review, 2026-12-05: OpenCode's compact commits a staged revert before it
// compacts, so a client's (or an agent token's) POST /api/compact threw away the user's /undo
test('a compaction asked of a session with an undo staged is refused and never run', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  const compacted: unknown[] = []
  w.lane.sessions!.compact = async input => { compacted.push(input) }
  w.sessions.ses_root!.revert = { messageID: 'msg_1' }
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'ffffffffffffff01', { session: 'ses_root' }), kind: 'compact' }] })
  await w.lane.poll()
  await flush()
  expect(compacted).toEqual([])
  expect(controls()).toEqual(['ffffffffffffff01 refused --why an undo is staged in its terminal: redo it, or send a prompt there, first'])
})

// the batch's third review, 2026-12-05: the plugin compacted or switched first and answered after,
// so an answer wb refused (its asker gone: 409 no_answer) still left the compaction run, the mode switched
test('a control wb no longer takes the answer of is never carried out: nothing compacted, no agent switched', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  const done: unknown[] = []
  w.lane.sessions!.compact = async input => { done.push(input) }
  w.lane.sessions!.switchAgent = async input => { done.push(input) }
  w.answers['chat control'] = { ok: false, out: 'wb: gggggggggggggg01 is no request asked now' }
  w.files['control.json'] = JSON.stringify({ requests: [
    { ...rq(w, 'gggggggggggggg01', { session: 'ses_root' }), kind: 'compact', instructions: 'keep it' },
    { ...rq(w, 'gggggggggggggg02', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  await flush()
  expect(w.calls.filter(c => c.args[1] === 'control').length).toBe(2)   // both answered, both refused
  expect(done).toEqual([])
  expect(compactAsks().has('ses_root')).toBe(false)
  expect(w.lane.chatAgent.has('ses_root')).toBe(false)
})

// the batch's third review, 2026-12-05: OpenCode reads the agent at every step, so a switch made at
// once changed a running turn's rights and tools halfway through, where wb said "from the next prompt"
test('a mode asked mid-turn is answered at once and switched only at that turn\'s end; a switch made in the terminal meanwhile stands', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await ev(w, 's1', 'execution.started')
  const switched: unknown[] = []
  w.lane.sessions!.switchAgent = async input => { switched.push(input) }
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'hhhhhhhhhhhhhh01', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(controls()).toEqual(['hhhhhhhhhhhhhh01 switched'])
  expect(switched).toEqual([])                                           // the running turn keeps its agent
  await w.lane.poll()
  await flush()
  expect(switched).toEqual([])
  await ev(w, 'x1', 'execution.succeeded')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', agent: 'plan' }])
  // again mid-turn, and the user switches in the terminal before it ends: theirs stands
  await ev(w, 's2', 'execution.started')
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'hhhhhhhhhhhhhh02', { session: 'ses_root' }), kind: 'mode', mode: 'build' }] })
  await w.lane.poll()
  await flush()
  await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent: 'workbench' } })
  await ev(w, 'x2', 'execution.succeeded')
  await flush()
  expect(switched.length).toBe(1)
})

// the batch's third review, 2026-12-05: two mode requests in one poll set chatAgent to the second
// before the first's event came, which then read as a terminal's switch and stood the conversation by
test('two modes asked in one poll switch in order and keep the conversation the chat\'s', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  const switched: string[] = []
  // each switch's event reaches the lane later, through the feed; the first switch is slow to land
  w.lane.sessions!.switchAgent = async ({ sessionID, agent }) => {
    if (agent === 'plan') await new Promise(r => setTimeout(() => r(undefined), 5))
    switched.push(agent)
    w.sessions[sessionID]!.agent = agent
    setTimeout(() => { void w.lane.event({ type: 'session.agent.selected', data: { sessionID, agent } }) }, 0)
  }
  w.files['control.json'] = JSON.stringify({ requests: [
    { ...rq(w, 'iiiiiiiiiiiiii01', { session: 'ses_root' }), kind: 'mode', mode: 'plan' },
    { ...rq(w, 'iiiiiiiiiiiiii02', { session: 'ses_root' }), kind: 'mode', mode: 'build' }] })
  await w.lane.poll()
  await new Promise(r => setTimeout(() => r(undefined), 20))
  for (let i = 0; i < 10; i++) await flush()
  await w.lane.poll()
  expect(switched).toEqual(['plan', 'build'])
  expect(w.said().filter(c => c.includes('--standby') || c.includes('--drop'))).toEqual([])
  expect([w.lane.threads.get('ses_root'), w.lane.mode, w.lane.chatAgent.get('ses_root')]).toEqual(['on', true, 'build'])
})

// the batch's fourth review, 2026-12-05: OpenCode publishes nothing for a switch to the agent the
// session is on, so that request's mark stayed, and a terminal's switch back to that agent within
// CHAT_SWITCH_MS read as the chat's: the conversation went back to the chat against the terminal
test('a mode asked for the agent the session is on leaves no mark: a terminal switch away and back to it stands the conversation by', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  w.lane.sessions!.switchAgent = async ({ sessionID, agent }) => {
    if (w.sessions[sessionID]!.agent === agent) return                  // core session.ts: no event
    w.sessions[sessionID]!.agent = agent
    await w.lane.event({ type: 'session.agent.selected', data: { sessionID, agent } })
  }
  for (const id of ['jjjjjjjjjjjjjj01', 'jjjjjjjjjjjjjj02']) {           // plan, then plan again
    w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, id, { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
    await w.lane.poll()
    await flush()
  }
  expect(w.lane.chatSwitches.has('ses_root')).toBe(false)
  // the terminal: to build, then back to plan, each as the next prompt goes
  for (const agent of ['build', 'plan']) {
    w.sessions.ses_root!.agent = agent
    await w.lane.event({ type: 'session.agent.selected', data: { sessionID: 'ses_root', agent } })
  }
  expect([w.lane.mode, w.lane.threads.get('ses_root'), w.lane.chatAgent.has('ses_root')]).toEqual([false, 'standby', false])
})

// the batch's fourth review, 2026-12-05: a mode waiting for a turn's end was switched at that end even
// when OpenCode had started the next execution by itself (a parked item's wake), or switched at once
// on a turn begun before the feed subscribed, and that turn's later steps ran on the new agent
test('a mode is never switched while the session runs by its own record: it waits for that execution\'s end', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  const switched: unknown[] = []
  w.lane.sessions!.switchAgent = async input => { switched.push(input) }
  // a turn the feed never saw start: idle to the lane, running by the session's times
  w.sessions.ses_root!.time = { busy: w.now(), idle: w.now() - 5_000 }
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'kkkkkkkkkkkkkk01', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(switched).toEqual([])
  expect(w.lane.modePending.get('ses_root')).toBe('plan')
  // it ends, and the next execution has begun already: still waiting
  w.sessions.ses_root!.time = { busy: w.now() + 2, idle: w.now() + 1 }
  await ev(w, 'x1', 'execution.succeeded')
  await flush()
  expect(switched).toEqual([])
  // that one ends: switched
  w.sessions.ses_root!.time = { busy: w.now() + 2, idle: w.now() + 3 }
  await ev(w, 'x2', 'execution.succeeded')
  await flush()
  expect(switched).toEqual([{ sessionID: 'ses_root', agent: 'plan' }])
})

// the batch's fourth review, 2026-12-05: OpenCode gives each step its own message, and a step that
// fails writes no text, so the turn's text was an earlier step's preamble: posted as the answer, the
// agent's wait came back done, and nobody was told the turn hit its usage limit
test('a turn that fails a step after its text posts the error rows, never that earlier step\'s text as its answer', async () => {
  const a = '1800000000001-bbbbbb'
  const w = world({ 'open.json': waiting({ id: a, ts: 1_800_000_001, from: 'hermes', role: 'agent', text: 'fix the tests' }) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await ev(w, 's', 'execution.started')
  await w.lane.poll()
  await w.lane.event({ id: 'd', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(a) } })
  await ev(w, 'p1', 'step.started', 'ses_root', { assistantMessageID: 'm1' })
  await ev(w, 't1', 'text.ended', 'ses_root', { assistantMessageID: 'm1', text: "I'll run the tests first." })
  await ev(w, 'p2', 'step.started', 'ses_root', { assistantMessageID: 'm2' })
  await ev(w, 'x', 'execution.failed', 'ses_root', { error: { type: 'provider.quota', message: 'quota exceeded', status: 429 } })
  const posts = w.said().filter(s => s.startsWith('chat reply'))
  expect(posts).toEqual([`chat reply --error usage_limit --text=quota exceeded --retry manual --to=${a}`])
  expect(w.lane.owed.size).toBe(0)
  // the failing step's own text is its answer, as ever
  const b = '1800000000002-cccccc'
  w.files['open.json'] = waiting({ id: b, ts: 1_800_000_002, from: 'hermes', role: 'agent', text: 'and now?' })
  await ev(w, 's2', 'execution.started')
  await w.lane.poll()
  await w.lane.event({ id: 'd2', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(b) } })
  await ev(w, 'p3', 'step.started', 'ses_root', { assistantMessageID: 'm3' })
  await ev(w, 't3', 'text.ended', 'ses_root', { assistantMessageID: 'm3', text: 'Nothing left.' })
  await ev(w, 'x2', 'execution.failed', 'ses_root', { error: { type: 'provider.quota', message: 'quota exceeded', status: 429 } })
  expect(w.said().filter(s => s.startsWith('chat reply')).slice(1)).toEqual([`chat reply --turn-answer --if-owed --text=Nothing left. --to=${b}`])
  // an error row that didn't go leaves the debt owed, the preamble never its answer
  const c = '1800000000003-dddddd'
  w.files['open.json'] = waiting({ id: c, ts: 1_800_000_003, from: 'hermes', role: 'agent', text: 'again?' })
  w.answers['chat reply --error'] = { ok: false, out: 'wb: no server' }
  await ev(w, 's3', 'execution.started')
  await w.lane.poll()
  await w.lane.event({ id: 'd3', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(c) } })
  await ev(w, 'p4', 'step.started', 'ses_root', { assistantMessageID: 'm4' })
  await ev(w, 't4', 'text.ended', 'ses_root', { assistantMessageID: 'm4', text: 'Looking.' })
  await ev(w, 'p5', 'step.started', 'ses_root', { assistantMessageID: 'm5' })
  await ev(w, 'x3', 'execution.failed', 'ses_root', { error: { type: 'provider.quota', message: 'quota exceeded', status: 429 } })
  expect(w.said().filter(s => s.startsWith('chat reply --turn-answer')).length).toBe(1)
  expect(w.lane.owed.has(c)).toBe(true)
})

// the batch's fifth review, 2026-12-05: the turn's end queued the pending agent it read then, behind a
// newer mode still waiting for wb's answer, so the older switch ran last and the session ended on it,
// the client told the newer
test('a mode asked while an older one waits for the turn\'s end wins, even when the turn ends during its answer', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  const switched: string[] = []
  w.lane.sessions!.switchAgent = async ({ sessionID, agent }) => { switched.push(agent); w.sessions[sessionID]!.agent = agent }
  const ask = (id: string, mode: string) => {
    w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, id, { session: 'ses_root' }), kind: 'mode', mode }] })
  }
  ask('llllllllllllll01', 'plan')
  await w.lane.poll()
  await flush()
  expect(w.lane.modePending.get('ses_root')).toBe('plan')
  // build's answer is slow: the turn ends while wb takes it, and a poll comes meanwhile
  const deps = w.lane.deps as { run: Run }, run = deps.run
  let release = () => {}
  const held = new Promise<void>(r => { release = r })
  deps.run = async (args, opts) => { if (args[1] === 'control' && args[2] === 'llllllllllllll02') await held; return run(args, opts) }
  ask('llllllllllllll02', 'build')
  await w.lane.poll()
  await flush()
  await ev(w, 'x1', 'execution.succeeded')
  await w.lane.poll()
  await flush()
  release()
  for (let i = 0; i < 10; i++) await flush()
  deps.run = run
  await w.lane.poll()
  for (let i = 0; i < 5; i++) await flush()
  expect(switched).toEqual(['build'])
  expect([w.sessions.ses_root!.agent, w.lane.chatAgent.get('ses_root'), w.lane.modePending.has('ses_root')]).toEqual(['build', 'build', false])
})

// the batch's fifth review, 2026-12-05: an auto compaction that fails before the next step
// (OpenCode's runner/llm.ts) publishes no step.started, so the preamble of the step that ended on
// its tool calls went as the turn's answer and no error row went
test('a turn whose step ended on tool calls and then failed before the next step posts the error rows, never that step\'s text', async () => {
  const a = '1800000000001-bbbbbb'
  const w = world({ 'open.json': waiting({ id: a, ts: 1_800_000_001, from: 'hermes', role: 'agent', text: 'fix the tests' }) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await ev(w, 's', 'execution.started')
  await w.lane.poll()
  await w.lane.event({ id: 'd', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(a) } })
  await ev(w, 'p1', 'step.started', 'ses_root', { assistantMessageID: 'm1' })
  await ev(w, 't1', 'text.ended', 'ses_root', { assistantMessageID: 'm1', text: "I'll run the tests first." })
  await ev(w, 'e1', 'step.ended', 'ses_root', { assistantMessageID: 'm1', finish: 'tool-calls' })
  await ev(w, 'c1', 'compaction.started', 'ses_root', { reason: 'auto' })
  await ev(w, 'c2', 'compaction.failed', 'ses_root', { reason: 'auto', error: { type: 'provider.quota', message: 'quota exceeded' } })
  await ev(w, 'x', 'execution.failed', 'ses_root', { error: { type: 'provider.quota', message: 'quota exceeded', status: 429 } })
  expect(w.said().filter(s => s.startsWith('chat reply'))).toEqual([`chat reply --error usage_limit --text=quota exceeded --retry manual --to=${a}`])
  // a step that ended on its own (stop) said the answer: it stays the answer
  const b = '1800000000002-cccccc'
  w.files['open.json'] = waiting({ id: b, ts: 1_800_000_002, from: 'hermes', role: 'agent', text: 'and now?' })
  await ev(w, 's2', 'execution.started')
  await w.lane.poll()
  await w.lane.event({ id: 'd2', type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(b) } })
  await ev(w, 'p2', 'step.started', 'ses_root', { assistantMessageID: 'm2' })
  await ev(w, 't2', 'text.ended', 'ses_root', { assistantMessageID: 'm2', text: 'Nothing left.' })
  await ev(w, 'e2', 'step.ended', 'ses_root', { assistantMessageID: 'm2', finish: 'stop' })
  await ev(w, 'x2', 'execution.failed', 'ses_root', { error: { type: 'provider.quota', message: 'quota exceeded', status: 429 } })
  expect(w.said().filter(s => s.startsWith('chat reply')).slice(1)).toEqual([`chat reply --turn-answer --if-owed --text=Nothing left. --to=${b}`])
})

// the batch's fifth review, 2026-12-05: a running execution OpenCode started by itself, its started
// event not yet handled, was answered `now` though the compaction waited behind it
test('a compaction asked while the session runs by its own record, unseen by the feed, is answered next_turn', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  w.lane.sessions!.compact = async () => {}
  w.sessions.ses_root!.time = { busy: w.now(), idle: w.now() - 5_000 }
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'mmmmmmmmmmmmmm01', { session: 'ses_root' }), kind: 'compact' }] })
  await w.lane.poll()
  await flush()
  expect(w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))).toEqual(['mmmmmmmmmmmmmm01 next_turn'])
})

// the batch's sixth review, 2026-12-05: the merged running() reads equal times as running unless the
// feed saw that execution start and end then, and the mode and the compaction never passed the feed's
// record, so after an empty wake a mode waited for the next real turn (which ran on the old agent)
// and an idle session's compaction was answered next_turn
test('after an empty wake, its start and end in one millisecond, a mode switches at once and a compaction is answered now; equal times whose end the feed saw with no start then keep the mode waiting and the compaction for the next turn', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  await ev(w, 'x0', 'execution.succeeded')
  w.mine()
  const switched: string[] = []
  w.lane.sessions!.switchAgent = async input => { switched.push(input.agent) }
  w.lane.sessions!.compact = async () => {}
  const at = (id: string, type: string, created: number) =>
    w.lane.event({ id, type: `session.${type}`, created, data: { sessionID: 'ses_root' } })
  const controls = () => w.calls.filter(c => c.args[1] === 'control').map(c => c.args.slice(2).join(' '))
  const ask = (id: string, req: Record<string, unknown>) => {
    w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, id, { session: 'ses_root' }), ...req }] })
  }
  // equal times, an end seen then and no start: a successor stamped in its predecessor's millisecond,
  // so it waits (a record the feed never saw is idle: the driver's eighth review, 2026-12-05)
  w.sessions.ses_root!.time = { busy: 3_000, idle: 3_000 }
  await at('x2', 'execution.succeeded', 3_000)
  ask('nnnnnnnnnnnnnn01', { kind: 'mode', mode: 'build' })
  await w.lane.poll()
  await flush()
  expect(switched).toEqual([])
  expect(w.lane.modePending.get('ses_root')).toBe('build')
  // and a compaction asked then waits for it too: without the feed's record these equal times read
  // idle, answered now (the batch's seventh review, 2026-12-05: no test held the compaction's half)
  ask('nnnnnnnnnnnnnn04', { kind: 'compact' })
  await w.lane.poll()
  await flush()
  expect(controls().at(-1)).toBe('nnnnnnnnnnnnnn04 next_turn')
  w.lane.modePending.delete('ses_root')
  // an empty wake: the feed hands over its start and its end, both at 4000
  w.sessions.ses_root!.time = { busy: 4_000, idle: 3_000 }
  await at('s1', 'execution.started', 4_000)
  w.sessions.ses_root!.time = { busy: 4_000, idle: 4_000 }
  await at('x1', 'execution.succeeded', 4_000)
  await flush()
  ask('nnnnnnnnnnnnnn02', { kind: 'mode', mode: 'plan' })
  await w.lane.poll()
  await flush()
  expect(switched).toEqual(['plan'])
  expect(w.lane.modePending.has('ses_root')).toBe(false)
  ask('nnnnnnnnnnnnnn03', { kind: 'compact' })
  await w.lane.poll()
  await flush()
  expect(controls().at(-1)).toBe('nnnnnnnnnnnnnn03 now')
})

// the batch's seventh review, 2026-12-05: modeApply decided by running() alone after its read, and a
// successor stamped in its predecessor's millisecond, its started event handed over during that
// read, has equal times that running() leaves to `executing`: switched while it ran
test('a pending mode waits for a successor started in the millisecond its predecessor ended, whose started event arrives during the read before the switch', async () => {
  const w = world()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  const switched: string[] = []
  w.lane.sessions!.switchAgent = async ({ sessionID, agent }) => { switched.push(agent); w.sessions[sessionID]!.agent = agent }
  const time = (busy: number, idle: number) => { w.sessions.ses_root!.time = { busy, idle } }
  const at = (id: string, type: string, created: number) =>
    w.lane.event({ id, type: `session.${type}`, created, data: { sessionID: 'ses_root' } })
  time(1_000, 500)
  await at('s', 'execution.started', 1_000)
  w.files['control.json'] = JSON.stringify({ requests: [{ ...rq(w, 'oooooooooooooo01', { session: 'ses_root' }), kind: 'mode', mode: 'plan' }] })
  await w.lane.poll()
  await flush()
  expect(w.lane.modePending.get('ses_root')).toBe('plan')            // its turn runs
  time(2_000, 2_000)                                                   // it ended at 2000, its successor began at 2000
  await at('x', 'execution.succeeded', 2_000)
  for (let i = 0; i < 5; i++) await flush()
  expect(switched).toEqual([])
  const sessions = w.lane.sessions!, get = sessions.get
  let fired = false
  sessions.get = async input => {                                      // the successor's start, during modeApply's read
    if (input.sessionID === 'ses_root' && !fired && !w.lane.modePending.has('ses_root')) { fired = true; await at('s2', 'execution.started', 2_000) }
    return get(input)
  }
  await w.lane.poll()
  for (let i = 0; i < 5; i++) await flush()
  expect(fired).toBe(true)
  expect(w.lane.executing.has('ses_root')).toBe(true)
  expect(switched).toEqual([])                                         // the successor keeps its agent
  expect(w.lane.modePending.get('ses_root')).toBe('plan')
  sessions.get = get
  time(2_000, 3_000)
  await at('x2', 'execution.succeeded', 3_000)                         // its own end
  for (let i = 0; i < 5; i++) await flush()
  expect(switched).toEqual(['plan'])
})

// A turn that failed tells its senders (2026-12-05): the usage limit left an agent's messages owed
// for good, the turn's answer empty
test('a failed execution posts an error row in Claude Code\'s words to each sender it held, and no turn answer after', async () => {
  const u = '1800000000000-aaaaaa', a = '1800000000001-bbbbbb'
  const w = world({ 'open.json': waiting(message(u, 'hi'), { id: a, ts: 1_800_000_001, from: 'hermes', role: 'agent', text: 'sum' }) })
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'go' } })
  w.mine()
  await w.lane.event({ id: 's', type: 'session.execution.started', data: { sessionID: 'ses_root' } })
  await w.lane.poll()
  for (const id of [u, a]) await w.lane.event({ id: `d${id}`, type: 'session.inbox.delivered', data: { sessionID: 'ses_root', inboxID: inboxId(id) } })
  // OpenCode 2.4's SessionError (the batch's first review, 2026-12-05): its own type, and the
  // provider's wait as retryAfterMs, the row's reset
  await w.lane.event({ id: 'x', type: 'session.execution.failed', data: { sessionID: 'ses_root',
    error: { type: 'provider.quota', message: 'You exceeded your current quota,\n  check your plan', status: 429, retryAfterMs: 60_000 } } })
  const posts = w.said().filter(s => s.startsWith('chat reply'))
  const resets = String(Math.round(w.now() / 1000) + 60)
  expect(posts).toEqual([
    `chat reply --error usage_limit --text=You exceeded your current quota, check your plan --retry manual --resets-at ${resets} --to=${u}`,
    `chat reply --error usage_limit --text=You exceeded your current quota, check your plan --retry manual --resets-at ${resets} --to=${a}`])
  expect(w.lane.owed.size).toBe(0)
  await w.lane.event({ id: 's2', type: 'session.execution.started', data: { sessionID: 'ses_root' } })
  await w.lane.event({ id: 't', type: 'session.text.ended', data: { sessionID: 'ses_root', assistantMessageID: 'm', text: 'Done.' } })
  await w.lane.event({ id: 'x2', type: 'session.execution.succeeded', data: { sessionID: 'ses_root' } })
  expect(w.said().filter(s => s.startsWith('chat reply')).length).toBe(2)   // settled: nothing more
})

// the batch's first review, 2026-12-05: OpenCode 2.4 sends `{type, message, status?,
// retryAfterMs?}` (schema/src/session-error.ts), never 1.x's `{name, data: {statusCode}}`, and every
// failure read `unknown`
test('OpenCode\'s errors read in Claude Code\'s words', () => {
  const code = (e: unknown) => errorCode(e).code
  expect([
    code({ type: 'provider.rate-limit', message: 'slow down' }),                           // a stream's: no status
    code({ type: 'provider.rate-limit', message: 'slow down', status: 429 }),
    code({ type: 'provider.quota', message: 'quota exceeded', status: 429 }),
    code({ type: 'provider.free-limit', message: 'Free usage limit reached.' }),
    code({ type: 'provider.go-limit', message: 'OpenCode Go usage limit reached.' }),
    code({ type: 'provider.budget-limit', message: 'Workspace usage limit reached.' }),
    code({ type: 'provider.model-budget-limit', message: 'spend limit' }),
    code({ type: 'provider.chatgpt-limit', message: 'ChatGPT usage limit reached.' }),
    code({ type: 'provider.chatgpt-workspace-limit', message: 'admin set it' }),
    code({ type: 'provider.quota', message: 'Your credit balance is too low', status: 400 }),
    code({ type: 'provider.quota', message: 'pay up', status: 402 }),
    code({ type: 'provider.auth', message: 'no key' }),                                    // Integration.AuthorizationError: no status
    code({ type: 'output-limit', message: 'still truncated' }),
    code({ type: 'provider.internal', message: 'oops', status: 500 }),
    code({ type: 'provider.internal', message: 'Overloaded', status: 529 }),
    code({ type: 'provider.invalid-request', message: 'bad', status: 400 }),
    code({ type: 'provider.no-route', message: 'no such model' }),
    code({ type: 'provider.transport', message: 'bad gateway', status: 502 }),             // by its status
    code({ type: 'provider.timeout', message: 'timed out' }),
    code({ type: 'unknown', message: 'who knows' }),
  ]).toEqual(['rate_limit', 'rate_limit', 'usage_limit', 'usage_limit', 'usage_limit', 'usage_limit', 'usage_limit',
    'usage_limit', 'usage_limit', 'billing_error', 'billing_error', 'authentication_failed', 'max_output_tokens',
    'server_error', 'overloaded', 'invalid_request', 'model_not_found', 'server_error', 'unknown', 'unknown'])
  // an older OpenCode's shape still read by its status and name
  expect([
    code({ name: 'APIError', data: { message: 'slow down', statusCode: 429 } }),
    code({ name: 'ProviderAuthError', data: { providerID: 'p', message: 'no key' } }),
    code({ name: 'MessageOutputLengthError', data: {} }),
    code('who knows'),
  ]).toEqual(['rate_limit', 'authentication_failed', 'max_output_tokens', 'unknown'])
  expect(errorCode({ type: 'provider.internal', message: '', status: 500 }).text).toBe("OpenCode couldn't finish the turn (server_error).")
  expect(errorCode({ type: 'provider.rate-limit', message: 'wait', retryAfterMs: 30_000 }, 1_800_000_000_000).resetsAt).toBe(1_800_000_030)
  expect(errorCode({ type: 'provider.rate-limit', message: 'wait' }).resetsAt).toBeUndefined()
  expect(errorCode({ type: 'provider.auth', message: 'no key', retryAfterMs: 30_000 }).resetsAt).toBeUndefined()
})

test('a typed prompt that fails before any execution starts holds a setting back only briefly: OpenCode\'s record showing none begun since, its mark goes and the setting applies before the next turn (the driver\'s twelfth review, 2026-12-05)', async () => {
  // OpenCode's prompt hook fires before the attachments and skill mentions that can still fail the
  // prompt ("Failed to send prompt"): no started or ended event ever came, the mark stayed, and the
  // retyped prompt ran its whole turn on the old model while wb said the setting (2026-12-05)
  const { w, switched, set } = driverWorld()
  await w.lane.typed({ sessionID: 'ses_root', prompt: { text: 'see @huge.bin' } })
  w.mine()
  modelOf(w, 'ses_root', { providerID: 'p', id: 'm' })
  const time = (busy: number, idle: number) => { (w.sessions.ses_root as Record<string, unknown>).time = { created: 1, busy, idle } }
  const typedAt = w.now()
  time(typedAt - 9_000, typedAt - 8_000)                                 // its last turn, long over
  set('threads', 'opencode:ses_root', { model: 'p/big', ts: 1_800_000_001 })
  await w.lane.driver()
  expect(switched).toEqual([])                                           // a start may still be on its way
  w.tick(TYPED_STALE_MS)
  time(typedAt + 10, typedAt - 8_000)                                    // an execution begun since, not yet on the feed
  await w.lane.driver()
  expect(switched).toEqual([])
  time(typedAt + 10, typedAt + 20)                                       // begun and ended since, its end not yet on the feed
  await w.lane.driver()
  expect(switched).toEqual([])
  time(typedAt - 9_000, typedAt - 8_000)                                 // none begun since: the prompt failed
  await w.lane.driver()
  expect(switched).toEqual([{ sessionID: 'ses_root', model: { providerID: 'p', id: 'big' } }])
  expect(w.lane.executing.has('ses_root')).toBe(false)
  // a turn whose started event came is never a failed prompt, however old and whatever the record
  // says: a delivery's prompt into a thread that isn't the listener (no `busy` to hold it)
  secondThread(w)
  modelOf(w, 'ses_two', { providerID: 'p', id: 'm' })
  await w.lane.typed({ sessionID: 'ses_two', prompt: { text: `${WEB} hi` }, metadata: { source: SOURCE } })
  await ev(w, 's2', 'execution.started', 'ses_two')
  w.tick(TYPED_STALE_MS)
  set('threads', 'opencode:ses_two', { model: 'p/big', ts: 1_800_000_002 })
  await w.lane.driver()
  expect(switched.length).toBe(1)
  await ev(w, 'x2', 'execution.succeeded', 'ses_two')
  await flush()
  expect(switched.at(-1)).toEqual({ sessionID: 'ses_two', model: { providerID: 'p', id: 'big' } })
})
