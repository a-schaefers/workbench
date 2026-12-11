// The web chat on OpenCode's path (#1319, #1340; the host-shape decision, #1296, 2026-11-25): the
// server part delivers each web message into the listening session in-process (`session.prompt`,
// a steer: it enters a running turn at its next step, or opens one), the driver answers with the
// `workbench_chat_reply` tool (wb chat reply as that session), and the listener is this OpenCode server,
// by its pid and heartbeat (chat.listener). wb stays the system of record: every write goes
// through a `wb chat` command; the plugin reads chat/open.json (what waits) and the size of
// messages.jsonl, as the Claude Code mod reads them, and the files ARCHITECTURE.md's *The web chat on
// OpenCode* lists (listener, interrupt, driver, driver-ran, threads.jsonl, headless/index.json). The same outcomes as the mod's (ARCHITECTURE.md,
// *The web chat listener*), OpenCode-native, with #1340's simplifications: no relay of any dialog
// (the page's one line while one waits in the terminal; with Settings' Web app row on, a permission
// ask or question is a card the web answers through OpenCode's own reply path: answers.ts, #1708), no handoff between sessions (the listener
// is the Workbench-agent session the user last typed in in a TUI, on the server that holds the
// claim while a TUI shows it: #1695, #1696), no grace (a receipt
// once OpenCode says the message was delivered: `session.inbox.delivered`), and the turn's own
// answer posted when the turn replied to nobody (`wb chat reply --turn-answer --if-owed`). With the
// user's mirror on (#1706), every Workbench turn's answer goes into its conversation too (`wb chat
// mirror`), unless the turn wrote there already.
//
// One lane per server process: OpenCode may set the plugin up once per location, and each
// instance's hooks and events feed the one lane (`lane()`), which polls once and dedupes events by
// id. Nothing runs at import (server.ts's rule): setup builds it.
import { execFile } from 'node:child_process'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'
import type { Registration, ServerContext } from './host.d.ts'
import { nodeFs, type PathStat } from './paths.ts'
import { findWb, NAMESPACE_DESCRIPTION, resolveSessionAway, wbEnv, wbHome } from './wb.ts'
import { AGENT } from './agent.ts'
import type { ChatMsg, ChatOpen, ListenerClaim } from '../mod/types/wire.d.ts'
import { sameWait, waitingFact, type Waiting } from '../mod/hooks/waiting.ts'
import { addressedTo, lateNote, stoppedNote } from '../mod/hooks/deliver.ts'
import { OPENCODE as SAY } from '../mod/hooks/story.ts'
import { opencodeApi, tail, WebAnswers, type PermissionReplies } from './answers.ts'
import { parseRef, refText, variantOf, type ModelRef } from './driver.ts' // a cycle: used only at call time

export const POLL_MS = 2_000          // a look at chat/open.json (a file read, no wb run)
export const CHECK_MS = 60_000        // `wb chat url --json`: on or off, as the mod's CHAT_CHECK_MS
export const RETRY_MS = 60_000        // a message refused or dropped is tried again this long after
// A message in OpenCode's inbox keeps wb's claim this often until OpenCode delivers or cancels it:
// a steer waits there for the running step to end (a long test, a build), and wb's withdraw read
// a claim older than chat.CLAIM_STALE (120 s) as a dead host's, said `withdrawn`, and OpenCode
// delivered it after, the conversation acting on what the user took back (#1760, #1737's scan,
// 2026-12-04). Half the stale age, so a late poll still renews in time; a dead server renews
// nothing, and its claim still goes stale. The plugin's session domain has no inbox cancel.
export const CLAIM_RENEW_MS = 60_000
export const NOTICE_AFTER_MS = 30_000 // a dialog up this long gets the page's line (at once while away)
// A dialog answered sooner was answered by OpenCode itself (the TUI's autoaccept, `--auto`, replies
// to each permission at once), never a sign the user is back (the chat-path review, 2026-11-25)
export const BACK_AFTER_MS = 2_000
export const ANSWER_ARGV = 16_000     // the most of a turn's answer put on wb's command line (the mod's)
export const RUN_MS = 15_000          // a wb call's limit
// `wb chat interrupt` (chat/interrupt.json): a request older than this is the page's past, never
// acted on; a session this server stopped skips its partial answer only at an end this soon after
export const INTERRUPT_STALE_S = 30
// A conversation's control (chat/control.json) older than this is never acted on: wb's asker waits
// chat.CONTROL_WAIT (5 s), then withdraws it and answers 409 no_answer, so one carried out later
// leaves a mode switched or a compaction run that the client was told no host answered, and its
// retry runs a second (the batch's first review, 2026-12-05). 3 s leaves the `wb chat control`
// answer 2 s inside that wait; the act follows only once wb took it (controlOne).
export const CONTROL_STALE_S = 3
export const INTERRUPT_END_MS = 60_000
// the most a mode switch's own session.agent.selected may take to reach the lane (chatSwitches)
export const CHAT_SWITCH_MS = 30_000
export const SOURCE = 'workbench.chat' // the metadata our own prompts carry: never the user typing
// A prompt with no metadata comes from a TUI or from `opencode run` alike (a script's, a hook's),
// which since 2.4 goes through the same background service and took the chat into its one-shot
// session (#1492, 2026-11-26). Only a session a TUI shows is the user's: the TUI part says which
// it shows (`shown`, the `workbench-chat` RPC), looking at its route every SHOWN_POLL_MS and again
// every SHOWN_AGAIN_MS (a restarted service learns it again); a prompt waits SHOWN_WAIT_MS for it,
// as the TUI moves to a new session only after sending its first prompt.
// Shown *now* (#1696, 2026-12-03): the again is a beat, and a session no TUI has said within
// SHOWN_FOR_MS (three beats) is no longer on a screen: the TUI closed (2.4's background service
// outlives every TUI, and its claim kept the web chat's messages going into a session nobody saw,
// with Claude Code standing by behind it) or moved to another session. The listener's claim goes
// then, so another driver can take it, and comes back once a TUI shows the session again.
export const SHOWN_POLL_MS = 500
export const SHOWN_AGAIN_MS = 10_000
export const SHOWN_FOR_MS = 3 * SHOWN_AGAIN_MS
export const SHOWN_WAIT_MS = 30_000
export const SHOWN_KEEP = 200
// A session a TUI shows *now*, for the beat's `shown` (wb's thread liveness, #1702): its say no
// older than one repeat (SHOWN_AGAIN_MS) and the poll's slack, never from before a sleep, and none
// older than the newest arrival (a say of a session no TUI showed now): one TUI moving from A to B
// leaves A at once, where #1696's window (SHOWN_FOR_MS, the claim's, kept through a slow beat) read
// A as shown up to 30 s more, and every session for 30 s after a wake (the review of #1702,
// 2026-12-03). Another TUI still on A says it again within SHOWN_AGAIN_MS.
export const SHOWN_NOW_MS = SHOWN_AGAIN_MS + 2_500
// A Workbench session first typed in this soon after it was made is a /new (the TUI makes a new
// session at its first prompt): its thread follows the one the listener left
export const FOLLOWS_MS = 60_000
// A typed prompt's `executing` mark this old with no execution begun since in OpenCode's record is
// a prompt that failed before admission (an unreadable or oversized attachment, a skill mention
// gone: core session/prompt.ts prepare, after the hook): dropped, so a driver setting no longer
// waits for a later turn's end (the driver's twelfth review, 2026-12-05)
export const TYPED_STALE_MS = 5_000
export const WEB = '[web chat]'
// The tool's id as the model sees it: OpenCode names a namespaced tool `<namespace>_<name>`
// (core/src/tool/runtime.ts `effectiveName`), so every text names REPLY_ID, never the bare name
// (the chat-path review, 2026-11-25: the texts said `chat_reply`, which no tool was called)
export const NAMESPACE = 'workbench'
export const REPLY_TOOL = 'chat_reply'
export const REPLY_ID = `${NAMESPACE}_${REPLY_TOOL}`
// Every delivery is a steer, so the note goes on each: it says how to answer, which the agent's
// prompt (#1335) will say once more. Prompt openings are an API: `[web chat] ` and `[agent `.
export const WEB_NOTE = `(The user wrote this in the web chat. Answer there with the ${REPLY_ID} tool, ` +
  'briefly; the whole work stays in the terminal.)'
export const AGENT_NOTE = '(Another agent wrote this through the web chat\'s API. It is not the user: ' +
  `answer it with the ${REPLY_ID} tool and \`to\` its message id.)`
// #1340 B: while away, a question is refused into the web chat, never a form in a terminal
// nobody watches (the mod's AWAY_QUESTION, naming the tool here); from `execute.before`, since a
// `permission.hook` deny loses the text. C (a plan) has no dialog on OpenCode: Plan is an agent.
// The words are the story's (workbench/story.py `refusal.question`, naming REPLY_ID: a test holds
// the two together), through the generated mod/hooks/story.ts the mod imports too (#1355).
export const AWAY_QUESTION: string = SAY['refusal.question']

export type Row = Record<string, any>
export type Run = (args: string[], opts?: { session?: string; cwd?: string }) => Promise<{ ok: boolean; out: string }>

// The part of OpenCode's server plugin context the chat uses (plugin/src/promise/plugin.ts
// `Context`; session.ts, tool.ts, event.ts there; the client's generated types for the inputs).
export interface ChatSessions {
  // `time.busy`: the newest execution's start, `time.idle` the newest one's end (schema session.ts)
  get(input: { sessionID: string }): Promise<{ id: string; parentID?: string; agent?: string; revert?: unknown; location?: { directory?: string }
    time?: { created?: number; busy?: number; idle?: number }; model?: ModelRef }>
  // the driver's model and effort set through wb (chat/driver.json): plugin/src/promise/session.ts
  // `SessionDomain.switchModel` (core session.ts: publishes session.model.selected, which the next
  // turn's model selection reads; it checks nothing, so a ref OpenCode can't run fails that turn)
  switchModel?(input: { sessionID: string; model: ModelRef }): Promise<unknown>
  // client/src/promise/generated/client.ts `session.prompt`: `id` the inbox id (idempotent)
  prompt(input: { sessionID: string; id?: string; text: string; metadata?: Row; delivery?: 'steer' | 'queue' }): Promise<unknown>
  hook(name: 'prompt', cb: (e: { sessionID: string; prompt: { text: string }; metadata?: Row }) => unknown): Promise<unknown>
  // `wb chat interrupt` (2.4: plugin/src/promise/session.ts `SessionDomain.interrupt`, adapter.ts
  // `session.interrupt`, core/src/plugin/host.ts; client SessionInterruptInput/Output): whether an
  // active execution was stopped, resolved once accepted (the turn's end event follows). Optional:
  // an older server lacks it, and then a request is answered by nobody here
  interrupt?(input: { sessionID: string; resume?: boolean }): Promise<{ interrupted: boolean }>
  // a conversation's controls (POST /api/compact, /api/mode, 2026-12-05): client/src/promise/
  // generated/client.ts `session.compact` (`delivery: queue` waits for a running turn's end) and
  // `session.switchAgent` (the next prompt's agent). Optional: an older server lacks them, and a
  // request is then refused, never left unanswered
  compact?(input: { sessionID: string; delivery?: 'steer' | 'queue' }): Promise<unknown>
  switchAgent?(input: { sessionID: string; agent: string }): Promise<unknown>
  // client `SessionSyntheticInput` (notices.ts's): a steer with `resume: false` is published with
  // the session's next prompt and starts no turn of its own; the stopped turn's line (stoppedNote)
  synthetic?(input: { sessionID: string; text: string; description?: string; metadata?: Row
    delivery?: 'steer' | 'queue'; resume?: boolean }): Promise<unknown>
}
export interface ChatContext {
  readonly options: ServerContext['options']
  readonly location?: { readonly directory?: string }
  readonly session: ChatSessions
  readonly tool: {
    transform(cb: (editor: ToolEditor) => void): Promise<unknown>
    hook(name: 'execute.before', cb: (e: { tool: string; sessionID: string; input: unknown }) => unknown): Promise<unknown>
  }
  readonly event: { subscribe(options?: { types?: string[]; signal?: AbortSignal }): AsyncIterable<OcEvent> }
  // plugin/src/promise/model.ts `ModelDomain.list` (server handlers/model.ts `model.list`: the
  // location's enabled chat models, `Model.Available`), the list the TUI sends a prompt only on a
  // model of (tui local.tsx `available`); optional: an older server lacks it
  readonly model?: ModelList
  // plugin/src/promise/permission.ts: the web's answer to a permission ask goes through it (#1708)
  readonly permission?: PermissionReplies
}
// schema/src/model.ts `Model.Info`, the fields the driver's check reads
export type Listed = { readonly providerID?: string; readonly id?: string; readonly variants?: readonly { readonly id?: string }[] }
export interface ModelList { list(input?: Row): Promise<{ readonly data?: readonly Listed[] } | undefined> }
export interface ToolEditor {
  namespace(ns: { name: string; description: string }): void
  add(tool: {
    name: string; description: string; input: object; options?: Row
    execute(input: unknown, context: { sessionID: string }): Promise<{ content: string }>
  }): void
}
// client/src/promise/generated/types.ts: every event is `{id, type, data}`
// `created`: when OpenCode published it (core/src/bus.ts, `Clock.currentTimeMillis`, this very
// process's clock: the server part runs in it), on every event (schema/src/event.ts, 2.3.2 and 2.4.1;
// plugin/src/promise/event.ts hands the client's whole `OpenCodeEvent` over)
export interface OcEvent { readonly id?: string; readonly type: string; readonly data?: Row; readonly created?: number }

export const EVENTS = [
  'session.execution.started', 'session.execution.succeeded', 'session.execution.failed',
  'session.execution.interrupted', 'session.inbox.delivered', 'session.inbox.cancelled',
  'session.text.ended', 'session.step.started', 'session.step.ended', 'session.revert.staged', 'session.revert.cleared', 'session.revert.committed',
  'session.agent.selected', 'session.model.selected', 'permission.asked', 'permission.replied', 'form.created', 'form.replied', 'form.cancelled',
]

// Whether a session's execution runs now, by its info (`session.get`): its newest start after its
// newest end (schema session.ts `time.busy`, `time.idle`, projected with the events themselves;
// OpenCode's own test, core compaction-subagents.ts `isBusy`); an older server's info has neither:
// idle, as before (the driver's setting and the batch's pending mode both read it)
// Equal times are undecided: a successor (an Escape with a steer pending, a doorbell during cleanup:
// run-coordinator.ts settle()) is often stamped in the millisecond the end before it was, and the
// projector moves `idle` past the last idle only, never past `busy`, so `busy > idle` read that
// turn as idle and it was switched after its first step (the driver's seventh review, 2026-12-05).
// They count as running only when the feed saw an end in that millisecond and no start in it
// (``started``, ``ended``: the lane's newest of each), that pending successor; an empty wake the
// feed saw start and end then, or a record it never saw (both maps are memory: after a restart they
// held a setting back a whole turn), is idle, and a successor whose start the feed has handed over
// is ``executing``'s (the driver's eighth review, 2026-12-05).
export function running(info?: { time?: { busy?: unknown; idle?: unknown } }, started?: number, ended?: number): boolean {
  const busy = info?.time?.busy, idle = info?.time?.idle
  if (typeof busy !== 'number') return false
  if (typeof idle !== 'number' || busy > idle) return true
  return busy === idle && ended === busy && started !== busy
}

// Another agent's name, as wb makes them, else '' (the mod's agentOf)
export function agentOf(m: Partial<ChatMsg>): string {
  return m.role === 'agent' && /^[a-z0-9-]{1,32}$/.test(String(m.from ?? '')) ? String(m.from) : ''
}
// A delegate's message (#1724, the mod's viaOf): the user's words through a token the user made to
// speak as them, `[web chat] (via <name>) …`; it never makes the user away
export function viaOf(m: Partial<ChatMsg>): string {
  return m.role !== 'agent' && m.from === 'user' && /^[a-z0-9-]{1,32}$/.test(String(m.via ?? '')) ? String(m.via) : ''
}

// A web message's attachments, one line each, so the driver can read each file wb saved (the mod's)
export function attachedLines(files: unknown): string {
  if (!Array.isArray(files)) return ''
  const size = (n: number) => n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${Math.round(n / 1024)} KB`
    : `${(n / 1024 / 1024).toFixed(1)} MB`
  return files.flatMap(f => f && typeof f === 'object' && typeof f.path === 'string'
    ? [`\n[attached: ${f.path} (${size(Number(f.size) || 0)}, ${String(f.type || 'unknown type')})]`] : []).join('')
}

// The prompt a web message goes in as: the user's `[web chat] …`, an agent's `[agent <name>] …`
// with its later lines indented and its id to answer (the mod's chatPrompt), then the note;
// ``late``: a message sent to this conversation that waited says its age first (#1704, deliver.ts)
export function chatPrompt(m: Partial<ChatMsg>, late = ''): string {
  const agent = m.role === 'agent'
  const head = agent ? `[agent ${agentOf(m) || 'unknown'}]` : viaOf(m) ? `${WEB} (via ${viaOf(m)})` : WEB
  const a = m.about && typeof m.about === 'object' ? m.about : null
  const about = !a ? ''
    : a.audio ? `(keeps take ${Number(a.n)} of the shortlist: ${String(a.path ?? a.name ?? '')}) `
    : a.images && a.n != null ? `(keeps image ${Number(a.n)} of the shortlist: ${String(a.path ?? a.name ?? '')}) `
    : a.images ? `(about the shortlist's images: ${(Array.isArray(a.paths) ? a.paths : []).map(String).join(', ')}) `
    : a.n == null ? `(about task ${String(a.task)}) `
    : `(about ${String(a.task)}, step ${Number(a.step)}, screenshots ${Number(a.n)}) `
  const said = agent ? String(m.text ?? '').split(/\r\n|[\r\n\u2028\u2029]/).join('\n  ') : String(m.text ?? '')
  return `${head} ${late}${about}${said}${attachedLines(m.files)}` +
    (agent ? `\n[message ${String(m.id ?? '')}: answer with ${REPLY_ID}, to ${String(m.id ?? '')}]` : '') +
    `\n\n${agent ? AGENT_NOTE : WEB_NOTE}`
}

// The inbox id a web message goes in under: OpenCode's own shape (schema/src/identifier.ts
// `create`: `msg_`, 12 hex of the time, 14 more), its time the message's own (chat ids are
// `<ms>-<6 hex>`), so it sorts where a prompt typed then would (an id of another shape sorted
// wrong on a revert, #1340), and the same for every try: a retry, from this server after a restart
// or from another, gets the first admission back, never a second turn (session/inbox.ts)
export function inboxId(chatId: string): string {
  const m = /^(\d{13})-([0-9a-f]{6})$/.exec(chatId)
  if (!m) return ''
  const value = BigInt(m[1] as string) * 0x1000n + 1n
  const time = Array.from({ length: 6 }, (_, i) =>
    Number((value >> BigInt(40 - 8 * i)) & 0xffn).toString(16).padStart(2, '0')).join('')
  return `msg_${time}wb${m[2]}${m[2]}`
}

// The page's dialog kinds (chat.KINDS) for OpenCode's forms: its question tool's, else an MCP
// server's or a plugin's form
export const formKind = (form: Row | undefined) => form?.metadata?.kind === 'question' ? 'question' : 'elicitation'

// upkeep.ts reads it too: a typed prompt ends away for that turn's blocks (#1315)
export const typedByUser = (e: { prompt?: { text?: string }; metadata?: Row }) => {
  const text = String(e.prompt?.text ?? '')
  if (text.startsWith(WEB) || text.startsWith('[agent ')) return false
  // typed prompts come unmarked; automations, /goal and our own deliveries carry metadata (#1340)
  return !e.metadata || Object.keys(e.metadata).length === 0
}

// a model ref as wb writes it: `provider/id`, `#variant` when it has one (never OpenCode's `default`)
const driverText = (m: ModelRef): string => `${refText(m)}${variantOf(m) ? `#${variantOf(m)}` : ''}`

// a session's time in ``map``, the newest last, at most 500 sessions kept
const when = (map: Map<string, number>, sid: string, at: number) => {
  map.delete(sid)
  map.set(sid, at)
  if (map.size > 500) map.delete(map.keys().next().value!)
}


const conflict = (e: unknown) => {
  const x = e as Row | undefined
  return x?.status === 409 || /conflict|409/i.test(`${String(x?._tag ?? x?.name ?? '')} ${String(x?.message ?? '')}`)
}

// ``replied``: the session's reply tool answered it this turn (an "On it"): a stop then told its sender nothing
type Owed = { session: string; sender: string; answer: string; replied?: boolean }
// a driver setting applied to a session: its driver.json `ts`, and the `provider/id` and variant it named;
// ``refused``: the setting's model, which OpenCode refused: the session runs what it ran before, and
// the beat says so with this ts, so wb reports that, never the refused model (the driver's second
// review, 2026-12-05)
export type DriverSet = { ts: number; model: string; variant?: string; refused?: string }
type Stop = { rids: string[]; thread: string; at: number; accepted: boolean }
// a session's turn as its events tell it: the messages it took, messages.jsonl's size at its
// start, and the last assistant message's text (its answer)
// ``stepAfter``: a step began since the last text, so a failed turn's text is an earlier step's
type Turn = { ids: string[]; size: number; message: string; parts: string[]; stepAfter?: boolean }
type Dialog = { session: string; kind: string; tool: string; text: string; at: number; due: number; id: string; sending: boolean; done: boolean }

export interface LaneDeps {
  readonly run: Run
  readonly read: (path: string) => string | undefined
  readonly size: (path: string) => number
  readonly now: () => number
  readonly pid: number
  readonly home: string
  // a file's last bytes (answers.ts's look at chat/asks.jsonl), else `read` whole
  readonly tail?: (path: string, bytes: number) => string | undefined
  // a warning for the user (the notices' toast, chat()), once per key a load: the mod's warnOnce
  readonly warn?: (key: string, message: string) => void
  // task listing and session directory lookup for in-process awayNow (#1992)
  readonly list?: (dir: string) => readonly string[]
  readonly dir?: (sessionID: string) => Promise<string> | string
  readonly userHome?: string
  readonly real?: (path: string) => string
  readonly stat?: (path: string) => PathStat | undefined
  readonly fold?: boolean
}

export class ChatLane {
  on = false
  mirror = false      // the user's mirror is on (`wb chat url --json`'s `mirror`, #1706)
  listening = ''      // the session this server listens for: the root session the user last typed in
  mode = false        // and it is on the Workbench agent (#1695): switched away (/workbench-quit), the claim goes
  holding = false     // and listener.json says so (wb chat listener): else another listener's claim stands
  reverting = false   // a revert staged in it: a prompt would commit it, so delivery waits (#1340)
  busy = false        // the listening session is in an execution
  waitSaid: Waiting | null = null // the dialog the claim last said is up in the terminal (#1355)
  readonly sent = new Set<string>()
  readonly expired = new Set<string>()
  readonly retry = new Map<string, number>()
  // inbox id → message, and wb's claim on it (its session, thread, when last renewed: CLAIM_RENEW_MS)
  // (``text``: the prompt it went in as, sent again under its inbox id to wake a stopped session)
  readonly inflight = new Map<string, { id: string; agent: string; via?: string; into: boolean; sid: string; thread: string; claimed: number; text: string }>()
  readonly owed = new Map<string, Owed>()  // delivered messages no reply has answered yet
  // by session: the listener may move to another session (the user typed there) while a message
  // given to the first is still owed its answer, which only that session's turn gives
  readonly turns = new Map<string, Turn>()
  readonly dialogs = new Map<string, Dialog>()
  readonly roots = new Map<string, string>()
  readonly seen: string[] = []             // recent event ids: several instances feed one lane
  sessions: ChatSessions | undefined
  checkedAt = -Infinity
  activate: (() => void) | undefined
  readonly shownAt = new Map<string, number>()      // sessions a TUI has shown (#1492), when it last said so
  readonly waiters = new Map<string, (() => void)[]>()
  shownWaitMs = SHOWN_WAIT_MS
  polledAt: number | undefined  // the last poll's time, and the first after a sleep (wokeAt): a
  wokeAt = -Infinity            // suspended machine's TUIs beat again only after it wakes
  arrivedAt = -Infinity         // the newest say of a session no TUI showed now (onScreen)
  // the root sessions this server registered as the chat's threads (`wb chat thread`, #1702): on,
  // standby (left the Workbench agent), or failed (an older wb: not asked again)
  readonly threads = new Map<string, 'on' | 'standby' | 'refused'>()
  // the prompts the web may answer (#1708, answers.ts): set by chat(), none in a lane made alone
  answers: WebAnswers | undefined
  // `wb chat interrupt`: the request ids seen, and each session's stop in progress: the requests it
  // answers (`rids`, the first started it), its thread for the answer, since when
  readonly interrupts = new Set<string>()
  // a session's stops oldest first: a newer turn stopped while the last one's interrupted end is
  // still on its way queues behind it, and each interrupted end takes the oldest
  readonly stops = new Map<string, Stop[]>()
  readonly warned = new Set<string>()
  // chat/control.json's request ids seen (a conversation's controls, 2026-12-05): each once
  readonly controls = new Set<string>()
  // the agent the chat itself switched each root to (POST /api/mode, controlOne): on it the
  // conversation stays the chat's, as on the Workbench agent; a switch made in the terminal (to any
  // other agent, or back to Workbench) forgets it, and one to another agent stands it by as ever
  // (#1695). A program's switch to plan cut its own conversation off: its messages waited and every
  // GET answered 404 until the user typed there on Workbench (the batch's second review, 2026-12-05).
  // Kept on disk by wb too (`wb chat thread --chat-mode`, chat/hosts.json's `chat_mode`: chatMode)
  // and read back once a root (chatAgentRead): a restart forgot it while the session stayed on plan,
  // and the conversation was cut off again until the user went back to Workbench (the batch's
  // eighth review, 2026-12-05)
  readonly chatAgent = new Map<string, string>()
  readonly chatAgentRead = new Set<string>()
  // the chat's switches whose session.agent.selected hasn't come yet, oldest first (and when made):
  // each event that is one of them is the chat's, whatever chatAgent says by then. Two mode
  // requests in one poll set chatAgent to the second before the first's event came, which then
  // read as a terminal's switch and stood the conversation by (the batch's third review,
  // 2026-12-05). One OpenCode publishes nothing for (the agent it was on already) goes after
  // CHAT_SWITCH_MS.
  readonly chatSwitches = new Map<string, { agent: string; at: number }[]>()
  // a mode asked mid-turn, switched at that turn's end (OpenCode reads the agent at every step: a
  // switch at once changed the running turn's rights and tools halfway through, where wb said
  // "from the next prompt": the batch's third review, 2026-12-05); and each root's mode requests,
  // one after another
  readonly modePending = new Map<string, string>()
  readonly modeChains = new Map<string, Promise<void>>()
  // each session's newest execution start (its started event's `created`): a request made before
  // it was for an execution already over
  readonly startedAt = new Map<string, number>()
  // and its newest execution end (any kind, its event's `created`), set before ended() awaits
  // anything: the next execution's started event may wait in the feed behind that slow turn end
  readonly endedAt = new Map<string, number>()
  // each session's receipts (`wb chat ack`) still running: a stopped turn's end waits for those
  // begun before it, so wb holds the receipt before the Interrupted reply (review round 10)
  readonly acks = new Map<string, Set<Promise<unknown>>>()
  // the driver's setting (chat/driver.json): the sessions in an execution now (a setting waits for
  // its turn's end), each session's setting last handled (its JSON), and one just applied, until
  // its next turn shows whether OpenCode runs it (``prev``: the model to go back to)
  readonly executing = new Set<string>()
  // the sessions in `executing` only by a typed prompt's mark, and when it was made (the lane's
  // clock): a started event, an end or a wake takes the entry out (typedStale)
  readonly typedAt = new Map<string, number>()
  readonly driverDone = new Map<string, string>()
  // (``ts``, ``refused``: the setting's, for the beat once OpenCode refuses it)
  readonly driverTried = new Map<string, { ref: string; prev?: ModelRef; ts: number; refused: string }>()
  // the setting each session was switched to (or already ran): its driver.json `ts` and the model it
  // named, which the heartbeat says as `set_ts` while the session still runs that model (driver.ts beatOf)
  readonly driverSet = new Map<string, DriverSet>()
  // beside each setting applied (driverSet, not refused): when (the lane's clock, after the switch:
  // a model selected before it is the plugin's own switch or older), the setting's model as wb wrote
  // it (the beat's `refused` once the session leaves it), and the setting itself while a /models
  // pick or variant cycle since runs another model (``left``: put back if the user picks it again)
  readonly driverMeta = new Map<string, { at: number; setting: string; left?: DriverSet }>()
  // each instance's model list and its location's directory (chat(): ctx.model): a setting OpenCode
  // doesn't list is refused before any switch
  readonly catalogs: { dir?: string; list: ModelList }[] = []
  driving = false
  driveAgain = false // a driver() call came while a pass ran: one more pass (driver())
  // chat/threads.jsonl's fold for the driver, read again only when the file's size moves: each
  // thread's host pid and state (chat.threads)
  threadHosts: { size: number; hosts: Map<string, { pid?: number; state: string }> } | undefined
  // sessions whose stopped turn's end is under way (its line, stoppedNote, then wb's answer and the
  // parked message's wake): nothing is delivered into them until it is over, so no turn runs
  // without the line (the stop note's first review, 2026-12-05)
  readonly noting = new Set<string>()
  // each session's user messages a prompt typed in its TUI settled while its stop was under way:
  // the stop's line names them as cancelled, wb's answer never (typed(), ended())
  readonly settledAtStop = new Map<string, string[]>()
  settled(sid: string): string[] {
    let got = this.settledAtStop.get(sid)
    if (!got) this.settledAtStop.set(sid, got = [])
    return got
  }

  constructor(readonly deps: LaneDeps) {}

  path(name: string) { return join(this.deps.home, 'chat', name) }

  // chat/listener.json as it stands, {} for none
  claim(): ListenerClaim {
    try {
      const c = JSON.parse(this.deps.read(this.path('listener.json')) ?? '{}')
      return c && typeof c === 'object' ? c : {}
    } catch { return {} }
  }

  // The root session of ``sid`` (a subagent's child reports to it), '' when it can't be read
  async root(sid: string): Promise<string> {
    if (!sid || !this.sessions) return ''
    const known = this.roots.get(sid)
    if (known !== undefined) return known
    let cur = sid
    for (let i = 0; i < 16; i++) {
      const info = await this.sessions.get({ sessionID: cur }).catch(() => undefined)
      if (!info) return ''
      if (!info.parentID) break
      cur = info.parentID
    }
    if (this.roots.size > 500) this.roots.clear()
    this.roots.set(sid, cur)
    return cur
  }

  // On or off, as wb says (`wb chat url --json`, which also brings the server up, as the mod's
  // chatLink does); turned on again, the claim is taken again (wb server off empties listener.json)
  async check(force = false) {
    const now = this.deps.now()
    if (!force && now - this.checkedAt < CHECK_MS) return
    this.checkedAt = now
    const { ok, out } = await this.deps.run(['chat', 'url', '--json'])
    let state = '', mirror = false
    try {
      const j = ok ? JSON.parse(out) : {}
      state = String(j.state ?? '')
      mirror = j.mirror === true
    } catch { /* not JSON: an older wb */ }
    const was = this.on
    this.on = ok && state !== 'off'
    this.mirror = this.on && mirror
    if (this.on && this.listening && (!was || !this.holding)) await this.hold(this.listening)
  }

  // This server listens for ``sid``: granted unless another listener's live claim stands
  async hold(sid: string) {
    if (!this.listening) this.activate?.() // the poll and the event feed start with the first
    this.listening = sid
    if (!this.on) return
    if (!this.claims()) { this.holding = false; return } // no screen shows it, or it left the mode
    // the page's state line: the oldest dialog up two seconds or more (mod/hooks/waiting.ts, the mod's too)
    const waiting = waitingFact([...this.dialogs.values()], this.deps.now())
    const { ok } = await this.deps.run(['chat', 'listener', sid, '--pid', String(this.deps.pid),
      ...(this.busy ? ['--busy'] : []), ...(waiting ? ['--waiting', JSON.stringify(waiting)] : [])],
      { session: sid, cwd: await this.dir(sid) })
    const was = this.holding
    this.holding = ok
    if (ok) this.waitSaid = waiting
    if (ok && !was) hostedNow(sid)
    if (ok && this.sessions) {
      const info = await this.sessions.get({ sessionID: sid }).catch(() => undefined)
      this.reverting = !!info?.revert
    }
  }

  async dir(sid: string): Promise<string | undefined> {
    const info = await this.sessions?.get({ sessionID: sid }).catch(() => undefined)
    return info?.location?.directory || undefined
  }

  // A TUI shows ``sid`` (the `shown` RPC): a prompt waiting on it goes on (#1492)
  shown(sid: string) {
    if (!sid) return
    if (!this.recent(sid)) this.arrivedAt = this.deps.now()
    this.shownAt.delete(sid)
    this.shownAt.set(sid, this.deps.now())
    if (this.shownAt.size > SHOWN_KEEP) this.shownAt.delete(this.shownAt.keys().next().value!)
    const wait = this.waiters.get(sid)
    this.waiters.delete(sid)
    for (const go of wait ?? []) go()
  }

  // A TUI's say (the `shown` RPC). Its route may be a subagent's child session, which the TUI opens
  // as a session route too (routes/session/composer/subagents-tab.tsx): its root counts as shown,
  // or reading a child for half a minute let the listening root's claim go (the review of #1696,
  // 2026-12-03)
  async said(sid: string) {
    if (!sid) return
    this.shown(sid)
    const root = await this.root(sid)
    if (root && root !== sid) this.shown(root)
  }

  // Whether a TUI on this server has said within SHOWN_FOR_MS that it shows ``sid`` (#1696). The
  // window starts again once the server wakes from a sleep (`wokeAt`): every say was stale then,
  // and the claim went before the TUIs' first beat after it (the review, 2026-12-03)
  showing(sid: string): boolean {
    const at = this.shownAt.get(sid)
    return at !== undefined && this.deps.now() - Math.max(at, this.wokeAt) < SHOWN_FOR_MS
  }

  // Whether a TUI shows ``sid`` now (SHOWN_NOW_MS): the beat's `shown`, wb's thread liveness (#1702).
  // An arrival is judged by `recent` alone: by onScreen, two TUIs' says each took the other's off
  onScreen(sid: string): boolean {
    return this.recent(sid) && this.shownAt.get(sid)! >= this.arrivedAt
  }
  recent(sid: string): boolean {
    const at = this.shownAt.get(sid)
    return at !== undefined && at >= this.wokeAt && this.deps.now() - at < SHOWN_NOW_MS
  }

  // Whether the listening session may hold the claim: in Workbench mode (#1695) and on a screen (#1696)
  claims(): boolean {
    return !!this.listening && this.mode && this.showing(this.listening)
  }

  // Whether the chat reaches ``sid`` on ``agent``: the Workbench agent, or the one the chat itself
  // switched it to (chatAgent)
  reaches(sid: string, agent: string | undefined): boolean {
    return !!agent && (agent === AGENT || this.chatMode(sid) === agent)
  }

  // The agent the chat switched ``sid`` to (chatAgent), read from wb's record (chatModeKept) the
  // first time this lane asks of a root it never switched: a restart's lane starts empty
  chatMode(sid: string): string | undefined {
    if (sid && !this.chatAgentRead.has(sid)) {
      this.chatAgentRead.add(sid)
      const kept = this.chatModeKept(sid)
      if (kept && !this.chatAgent.has(sid)) this.chatAgent.set(sid, kept)
    }
    return this.chatAgent.get(sid)
  }

  // wb's record of the chat's switch of ``sid`` (chat/hosts.json, its thread's row, else its key's)
  chatModeKept(sid: string): string | undefined {
    try {
      const doc = JSON.parse(this.deps.read(this.path('hosts.json')) ?? '{}')
      const t = doc?.threads?.[`opencode:${sid}`]
      const row = t && typeof t === 'object' ? t : doc?.sessions?.[sid]
      return row && typeof row === 'object' && typeof row.chat_mode === 'string' && row.chat_mode ? row.chat_mode : undefined
    } catch { return undefined }
  }

  // ``sid``'s chat switch told to wb ('' for none): an older wb refuses the flag, and a restart
  // then stands the conversation by as before
  chatModeKeep(sid: string, agent: string) {
    this.chatAgentRead.add(sid)
    return this.deps.run(['chat', 'thread', '--chat-mode', agent, '--pid', String(this.deps.pid)], { session: sid })
      .catch(() => undefined)
  }

  // Whether a TUI has shown ``sid``, or does within ``ms``: false for a session none shows (a
  // script's `opencode run`, #1492). ``now``: shown now (`showing`), else its next say waited for:
  // a TUI come back to a session it left says so within SHOWN_POLL_MS, and a prompt sent at once
  // was taken for a script's (the review of #1696, 2026-12-03)
  whenShown(sid: string, ms = this.shownWaitMs, now = false): Promise<boolean> {
    if (now ? this.showing(sid) : this.shownAt.has(sid)) return Promise.resolve(true)
    return new Promise(done => {
      const go = () => { clearTimeout(timer); done(true) }
      const timer = setTimeout(() => {
        const list = this.waiters.get(sid) ?? []
        list.splice(list.indexOf(go), 1)
        if (!list.length) this.waiters.delete(sid)
        done(false)
      }, ms) as unknown as { unref?: () => void }
      timer.unref?.()
      this.waiters.set(sid, [...(this.waiters.get(sid) ?? []), go])
    })
  }

  // A prompt the user typed (the `prompt` hook) in a root session a TUI shows: the user is back at
  // the terminal, and a reply owed to the user is theirs there (an agent's stays owed: #1273); in
  // a Workbench-agent session (or one on the agent the chat switched it to: chatAgent) it is the one
  // the chat listens for now. One no TUI shows now is a
  // script's (#1492): nothing moves. One in another agent's session (Build, Plan) leaves the claim
  // where it is: it took the chat, and web and agents' messages went into a session not working in
  // Workbench, where the Claude Code mod listens only in workbench mode (#1695, 2026-12-03).
  async typed(e: { sessionID: string; prompt?: { text?: string }; metadata?: Row }) {
    // in an execution from here, before any await: the event feed starts only at this prompt's
    // hold() (or comes back after a reconnect), after OpenCode published its started event, so a
    // new server's first turn was never in `executing` and a setting made during it switched the
    // model halfway through (the driver's third review, 2026-12-05); its end clears it, the feed
    // live by then. Every prompt, the lane's own deliveries too: their started event waited in the
    // feed behind a slow turn end's wb calls, and a setting made meanwhile switched their turn
    // halfway through, OpenCode reading the model at every step (the driver's fifth review, 2026-12-05).
    // A prompt that fails before admission never starts or ends one: typedStale drops its mark
    // (the driver's twelfth review, 2026-12-05)
    if (e.sessionID) {
      if (!this.executing.has(e.sessionID) || this.typedAt.has(e.sessionID)) this.typedAt.set(e.sessionID, this.deps.now())
      this.executing.add(e.sessionID)
    }
    if (!typedByUser(e)) return
    const root = await this.root(e.sessionID)
    if (!root || root !== e.sessionID) return
    if (!(await this.whenShown(root, this.shownWaitMs, true))) return
    for (const [id, o] of [...this.owed]) {
      if (o.sender !== 'user') continue
      // typed while a stop of this session is under way: the user settled their message, so wb
      // tells them nothing ("Interrupted" goes to no debt), and the stop's line says only that it
      // is cancelled (the stop note's second review, 2026-12-05: it said nothing, and the typed
      // prompt's turn resumed the request)
      if (o.session === root && (this.stopQueue(root).length || this.noting.has(root)) && !o.answer) this.settled(root).push(id)
      this.owed.delete(id)
    }
    await this.check()
    if (this.on) await this.deps.run(['chat', 'back'], { session: root })
    // the prompt's agent, as OpenCode has it now, is the terminal's choice (the TUI switches the
    // session's agent before it sends the prompt: tui prompt/index.tsx `prepareAgent`): one
    // other than the chat's kept switch forgets it, as selected() does, unless a switch of the
    // chat's own is still on its way. After a restart nothing listened, so the session.agent.selected
    // of that choice never reached selected(): the record read back stayed, and the user's own later
    // switch to that agent handed the conversation to the web chat (the batch's ninth review, 2026-12-05)
    const agent = (await this.sessions?.get({ sessionID: root }).catch(() => undefined))?.agent
    const chat = this.chatMode(root)
    if (agent && chat !== undefined && chat !== agent
        && !(this.chatSwitches.get(root) ?? []).some(x => this.deps.now() - x.at < CHAT_SWITCH_MS)) {
      this.chatAgent.delete(root)
      await this.chatModeKeep(root, '')
    }
    if (!this.reaches(root, agent)) {
      if (root === this.listening) this.mode = false // left the mode: the poll lets the claim go
      return
    }
    const prev = this.listening
    const moved = root !== this.listening || !this.mode
    this.mode = true
    if (moved || !this.holding) await this.hold(root) // off: held once it's on
    await this.thread(root, prev)
  }

  // The chat's thread for a Workbench-agent root session the user typed in (#1702, 2026-12-03):
  // registered once (`wb chat thread`, as the session, with this server's pid), again only once it
  // came back from standby; a /new the listener moved to from another follows it (a new thread
  // linked to the old): one made at this, its first prompt (FOLLOWS_MS), never an older session
  // picked from the list or one begun in Build (the review of #1702, 2026-12-03). With the chat on
  // only, as the claim: wb's calls are the driver's tokens' cost too, so never one per poll.
  async thread(root: string, prev: string) {
    const was = this.threads.get(root)
    // a conversation wb runs for an agent (#1748, chat/headless/index.json) is registered at each
    // typed prompt: wb takes it back once no TUI shows it, and each registration hands it to the
    // user again (on the background service, its rules the Workbench agent's own from then on)
    // registered here, but wb's record names another server now (the root opened since in another
    // OpenCode TUI, `wb attach`, or stood by there): registered again, or thread-addressed settings
    // and stops went to that server and never here (the driver's second review, 2026-12-05)
    const t = was === 'on' ? this.threadHost(`opencode:${root}`) : undefined
    const elsewhere = !!t && t.state !== 'closed' && !(t.state === 'on' && t.pid === this.deps.pid)
    if (!this.on || was === 'refused' || (was === 'on' && !this.headless(root) && !elsewhere)) return
    const made = !was && prev && prev !== root
      ? (await this.sessions?.get({ sessionID: root }).catch(() => undefined))?.time?.created : undefined
    const follows = typeof made === 'number' && this.deps.now() - made < FOLLOWS_MS ? ['--follows', prev] : []
    const { ok, out } = await this.deps.run(['chat', 'thread', '--pid', String(this.deps.pid), ...follows], { session: root })
    // refused for good only by a wb without the action, as the mod's olderWb: one that failed
    // otherwise (a timeout under load) is tried again at the next typed prompt, or the conversation
    // never registered and every driver setting for it was 409 not_registered (the driver's
    // fifteenth review, 2026-12-05). One wb's record still names this server for keeps its 'on': a
    // headless root registers again at each typed prompt, and a failure there dropped a conversation
    // wb still routes here, its settings, messages and stops ignored until the next typed prompt
    // (the driver's sixteenth review, 2026-12-05)
    if (ok) { this.threads.set(root, 'on'); hostedNow(root) }
    else if (/invalid choice: 'thread'/.test(out)) this.threads.set(root, 'refused')
    else if (!(was === 'on' && this.hostsThread(`opencode:${root}`))) this.threads.delete(root)
  }

  // Whether wb runs ``sid`` for an agent: chat/headless/index.json names it (#1748)
  headless(sid: string): boolean {
    try {
      const index = JSON.parse(this.deps.read(this.path('headless/index.json')) ?? '{}')
      return !!index && typeof index === 'object' && !!index[sid]
    } catch { return false }
  }

  // The session's agent switched (`session.agent.selected`): the listening one leaving Workbench
  // mode lets the claim go at the next poll, and back in it takes it again. /workbench-quit switches
  // it at once; Tab changes only the TUI's composer, and the session switches as the next prompt is
  // sent (tui prompt/index.tsx `prepareAgent`), so a Tab alone releases nothing
  // A switch the chat made (chatAgent) keeps it the chat's; any other forgets that switch
  // (one of its own switches still on its way, chatSwitches); a switch made in the terminal over a
  // mode still waiting for the turn's end (modePending) stands, the request dropped
  selected(sid: string, agent: string) {
    const ours = !!sid && this.chatSwitched(sid, agent)
    if (sid && !ours) this.modePending.delete(sid)
    const chat = sid ? this.chatMode(sid) : undefined
    if (sid && !ours && chat !== undefined && chat !== agent) {
      this.chatAgent.delete(sid)
      void this.chatModeKeep(sid, '')
    }
    const reaches = ours || this.reaches(sid, agent)
    if (sid && sid === this.listening) this.mode = reaches
    // a registered thread left the agent: it can't take a message (#1702); back, typed() registers it again
    if (sid && !reaches && this.threads.get(sid) === 'on') {
      this.threads.set(sid, 'standby')
      void this.deps.run(['chat', 'thread', '--standby', '--pid', String(this.deps.pid)], { session: sid })
    }
  }

  // Whether ``agent`` on ``sid`` is one of the chat's own switches still on its way: taken off the
  // list with every older one (OpenCode publishes them in order)
  chatSwitched(sid: string, agent: string): boolean {
    const list = (this.chatSwitches.get(sid) ?? []).filter(x => this.deps.now() - x.at < CHAT_SWITCH_MS)
    const at = list.findIndex(x => x.agent === agent)
    if (at >= 0) list.splice(0, at + 1)
    if (list.length) this.chatSwitches.set(sid, list)
    else this.chatSwitches.delete(sid)
    return at >= 0
  }

  // The poll: messages that wait, delivered into the listening session; dialogs' lines due.
  // Nothing before the user has typed in a session here: wb's own --standalone helpers load the
  // user's global plugin too (store.DRIVERS), and none of them may start the chat or claim it
  async poll() {
    if (!this.listening) return
    const at = this.deps.now()
    if (this.polledAt !== undefined && at - this.polledAt > SHOWN_FOR_MS) this.wokeAt = at
    this.polledAt = at
    await this.check()
    // with the web chat off too: `wb driver --model` from a terminal needs no server, and its setting
    // waited for some turn's end (the driver review, 2026-12-05)
    await this.driver()
    // a Stop is read whatever the chat's state, as the mod reads it: `wb chat interrupt` needs no
    // server, and with the chat off the request sat unread while wb said "no answer yet" (wb chat
    // interrupt's seventeenth review, 2026-12-05)
    await this.interrupt()
    await this.control()
    if (!this.on) return
    await this.renew()
    await this.addressed()
    // the prompts' cards (#1708): every registered conversation's, whoever holds the claim
    await this.answers?.poll()
    // listener.json still ours? `wb server off` and on again empty it between two checks: taken
    // again at once; another listener's claim is tried again at the next check (it may end)
    const claim = this.claim()
    const ours = claim.tool === 'opencode' && claim.pid === this.deps.pid && claim.session === this.listening
    // no TUI shows the listening session (#1696), or it left Workbench mode (#1695): the claim is
    // emptied, so another driver can take it, and the poll takes it back once both hold again
    if (!this.claims()) {
      if (ours) await this.deps.run(['chat', 'listener', '--drop', '--pid', String(this.deps.pid)])
      this.holding = false
      return
    }
    if (!ours) {
      this.holding = false
      if (!claim.session) await this.hold(this.listening)
      if (!this.holding) return
    }
    // a dialog up two seconds, or one settled: the claim says so (#1355)
    if (!sameWait(waitingFact([...this.dialogs.values()], this.deps.now()), this.waitSaid)) await this.hold(this.listening)
    await this.notices()
    if (this.reverting || !this.sessions) return
    let work: ChatOpen = {}
    try { work = JSON.parse(this.deps.read(this.path('open.json')) ?? '{}') } catch { return }
    const waiting: Partial<ChatMsg>[] = Object.values((work.messages && typeof work.messages === 'object') ? work.messages : {})
    const now = this.deps.now()
    for (const m of waiting.sort((a, b) => Number(a.ts ?? 0) - Number(b.ts ?? 0))) {
      const id = String(m.id ?? '')
      const agent = agentOf(m)
      if ((m.from !== 'user' && !agent) || !id || this.sent.has(id) || this.expired.has(id)) continue
      if ((this.retry.get(id) ?? 0) > now) continue
      if (addressedTo(m)) continue // sent to one conversation: `addressed` delivers it there, or nobody here (#1704)
      await this.deliver(m, id, this.listening)
    }
  }

  // Messages sent to one conversation (#1704): each into its own root session, when it is a thread
  // this server registered, still on the Workbench agent, and a TUI shows it now (or it holds the
  // listener's claim), whether or not it listens: never into another. Claimed with its thread
  // (`wb chat claim --thread`), which wb refuses any other caller; a late one says its age.
  async addressed() {
    if (!this.sessions) return
    let work: ChatOpen = {}
    try { work = JSON.parse(this.deps.read(this.path('open.json')) ?? '{}') } catch { return }
    const waiting: Partial<ChatMsg>[] = Object.values((work.messages && typeof work.messages === 'object') ? work.messages : {})
    const now = this.deps.now()
    for (const m of waiting.sort((a, b) => Number(a.ts ?? 0) - Number(b.ts ?? 0))) {
      const id = String(m.id ?? '')
      const to = addressedTo(m)
      const root = to.startsWith('opencode:') ? to.slice('opencode:'.length) : ''
      if (!root || !id || this.sent.has(id) || this.expired.has(id) || (this.retry.get(id) ?? 0) > now) continue
      if ((m.from !== 'user' && !agentOf(m)) || this.threads.get(root) !== 'on') continue
      if (!this.onScreen(root) && !(root === this.listening && this.holding)) continue
      const info = await this.sessions.get({ sessionID: root }).catch(() => undefined)
      if (!info || info.revert || !this.reaches(root, info.agent)) continue // a revert staged, or left the agent: it waits
      await this.deliver(m, id, root, lateNote(m.ts, now), to)
    }
  }

  // One message into session ``sid`` as a steer, after wb's claim: the listener's (#1340), or one
  // sent to that conversation (``thread``, #1704). ``late``: its age, said after the opening
  async deliver(m: Partial<ChatMsg>, id: string, sid: string, late = '', thread = '') {
    // a stop of that session under way, or its line still on its way: the message waits for a
    // later poll, unclaimed. Prompted now, it woke the stopped session into a turn with no line,
    // which resumed the cancelled request, and the line landed in that turn as a steer whose
    // acknowledgement went out as the message's answer (the stop note's first review, 2026-12-05)
    if (this.noting.has(sid) || this.stopQueue(sid).length) return
    const agent = agentOf(m)
    const now = this.deps.now()
    // under wb's lock: one session submits it (#84), never one too old (#536), never another conversation's (#1704)
    const claimed = await this.deps.run(['chat', 'claim', id, '--by', sid, ...(thread ? ['--thread', thread] : [])], { session: sid })
    if (!claimed.ok) {
      if (/ expired: /.test(claimed.out)) this.expired.add(id)
      else this.retry.set(id, now + RETRY_MS)
      return
    }
    const inbox = inboxId(id)
    if (!inbox) return // no id of wb's shape (chat.send's): never one to hand over
    // an agent's into a turn it didn't open is `into` (for any busy session via busyNow, not only
    // the listener: #1915, 2026-12-08): that turn's plain reply isn't its answer (#1175)
    const into = !!agent && await this.busyNow(sid)
    this.sent.add(id)
    const text = chatPrompt(m, late)
    this.inflight.set(inbox, { id, agent, via: viaOf(m), into, sid, thread, claimed: now, text })
    try {
      await this.sessions!.prompt({ sessionID: sid, id: inbox, text,
        metadata: { source: SOURCE, chat: id }, delivery: 'steer' })
    } catch (err) {
      this.inflight.delete(inbox)
      if (conflict(err)) return // that id is in another session already: delivered there
      this.sent.delete(id)
      this.retry.set(id, now + RETRY_MS)
    }
  }

  // `wb chat interrupt` (chat/interrupt.json, `{requests: [...]}`, every live one; the protocol's
  // version 3): the Stop for a conversation here. A request naming a host pid is this server's
  // only when it is its own (an older server that once registered the thread never acts). One
  // naming a thread is this server's only when it is a root it registered and still on
  // (`opencode:<root>`, never one stood by), whatever it listens for: another conversation's Stop
  // never stops this one; one naming none, when its session is the one this server listens for and
  // listener.json is its claim. Each id once, none older than INTERRUPT_STALE_S. The session is
  // always asked to stop in-process (`session.interrupt`, never `resume`: a web message parked in
  // the inbox must not start the next turn by itself), with no look at whether it runs: the
  // execution events say so only from the feed's subscription on, and a turn begun before it (the
  // first after a start, a reconnect) or whose start is queued behind a slow turn end was answered
  // idle and never stopped (the second review, 2026-12-05); OpenCode says `{interrupted: false}` for
  // an idle one. A second request for a stop not yet accepted joins it; one after it was accepted
  // asks again, as a newer turn may have begun while the stopped one's end is on its way (review
  // round 4, 2026-12-05): OpenCode stopping it, its stop queues behind; nothing to stop (the first
  // still stopping), it joins the first. `stopped` is answered only at
  // that turn's interrupted end (`ended`), `idle` when the stop didn't take. A server without the
  // session domain's interrupt answers nothing: wb's wait ends and says so. The same outcomes as
  // the Claude Code mod's (`turn.abort`), never a key pressed.
  async interrupt() {
    let file: Row = {}
    try { file = JSON.parse(this.deps.read(this.path('interrupt.json')) ?? '{}') } catch { return }
    const requests: Row[] = Array.isArray(file?.requests) ? file.requests : []
    for (const req of requests) {
      if (!req || typeof req !== 'object') continue
      const id = typeof req.id === 'string' ? req.id : ''
      if (!id || this.interrupts.has(id) || typeof req.ts !== 'number') continue
      if (this.deps.now() - req.ts * 1000 > INTERRUPT_STALE_S * 1000) continue
      if (req.pid != null && req.pid !== this.deps.pid) continue
      const root = this.stopTarget(req)
      if (!root) continue
      this.interrupts.add(id)
      if (this.interrupts.size > 200) this.interrupts.delete(this.interrupts.values().next().value!)
      if (!this.sessions?.interrupt) continue
      const thread = this.threads.get(root) === 'on' ? `opencode:${root}` : ''
      const queue = this.stopQueue(root)
      const last = queue.at(-1)
      if (last && !last.accepted) { last.rids.push(id); continue } // joins it: never a second interrupt
      // made before the session's newest execution began: Stop was pressed as the turn it meant
      // ended on its own, and the next (a parked inbox item) was stopped, a turn begun after the
      // Stop (review round 7, 2026-12-05). It joins a stop still on its way to its end, else it is
      // idle; with no start seen (begun before the feed), the session is asked as ever
      // made before the newest end too: the turn it meant ended on its own, and the next one's
      // started event still waits behind that end's wb calls (review round 9, 2026-12-05)
      const began = Math.max(this.startedAt.get(root) ?? -Infinity, this.endedAt.get(root) ?? -Infinity)
      if (began > -Infinity && req.ts * 1000 < began) {
        if (last) last.rids.push(id)
        else await this.stopAnswer(root, [id], 'idle', thread)
        continue
      }
      // kept before the call: the end event may come before it resolves
      const stop: Stop = { rids: [id], thread, at: this.deps.now(), accepted: false }
      queue.push(stop)
      this.stops.set(root, queue)
      void this.stopCall(root, stop)
    }
  }

  // ``root``'s stops still live: one INTERRUPT_END_MS old ended unheard (its end event lost), and
  // goes with no answer, wb's requests long gone
  stopQueue(root: string): Stop[] {
    const queue = (this.stops.get(root) ?? []).filter(s => this.deps.now() - s.at < INTERRUPT_END_MS)
    if (queue.length) this.stops.set(root, queue)
    else this.stops.delete(root)
    return queue
  }

  // The session a request is this server's for, else ''
  stopTarget(req: Row): string {
    const thread = typeof req.thread === 'string' ? req.thread : ''
    if (thread) {
      const root = thread.startsWith('opencode:') ? thread.slice('opencode:'.length) : ''
      return root && this.threads.get(root) === 'on' ? root : ''
    }
    const claim = this.claim()
    return typeof req.session === 'string' && req.session && req.session === this.listening &&
      claim.pid === this.deps.pid && claim.session === this.listening ? this.listening : ''
  }

  // The interrupt call: accepted (`{interrupted: true}`), the stop waits for its turn's interrupted
  // end; resolving `{interrupted: false}` (nothing ran) or rejecting while the turn has not ended as
  // stopped (the stop still pending), every request it holds is `idle`, unless an earlier stop's
  // turn is still on its way to its interrupted end: they join that one. Not awaited by the poll:
  // OpenCode resolves it once the stop is accepted, and its end event may come first
  async stopCall(root: string, stop: Stop) {
    const done = await this.sessions!.interrupt!({ sessionID: root, resume: false }).catch(() => undefined)
    if (done?.interrupted === true) { stop.accepted = true; return }
    const queue = this.stops.get(root) ?? []
    const at = queue.indexOf(stop)
    if (at < 0) return // its turn ended as stopped meanwhile: answered there
    queue.splice(at, 1)
    if (!queue.length) {
      this.stops.delete(root)
      // no stop left: what a prompt typed meanwhile settled was in no stopped turn (the stop note's
      // third review, 2026-12-05: kept, a later stop's line named it)
      this.settledAtStop.delete(root)
    }
    const earlier = queue[at - 1]
    if (earlier) { earlier.rids.push(...stop.rids); return }
    await this.stopAnswer(root, stop.rids, 'idle', stop.thread)
    // a Stop in the settlement window (the turn's fiber gone, its settle not yet run) is refused
    // by OpenCode 2.4.1 (run-coordinator `interrupt`: false), which also clears the pending wake:
    // a steer admitted after the drain's last look stayed parked, its claim renewed forever (review
    // round 13, 2026-12-05). Sent again under its inbox id it starts; nothing parked, it is a no-op
    await this.wakeParked(root)
  }

  // wb chat interrupt <rid> <verdict> [--to <d>…] [--thread T], the ``to`` ids on every one (wb
  // replies once, skipping an id a reply names already): a refused answer leaves the dropped debts
  // with no reply, so it is said, once a load, as the mod's warnOnce
  async stopAnswer(root: string, rids: string[], verdict: 'stopped' | 'idle', thread: string, to: string[] = []) {
    for (const rid of rids) {
      const { ok, out } = await this.deps.run(['chat', 'interrupt', rid, verdict, ...to.flatMap(d => ['--to', d]),
        ...(thread ? ['--thread', thread] : [])], { session: root })
      if (!ok) this.warnOnce('chat-interrupt', `wb chat interrupt failed: ${out.split('\n').pop()?.slice(0, 200) || 'no output'}`)
    }
  }

  // A conversation's controls (chat/control.json, `{requests: [{id, kind, ts, thread, session, pid,
  // by, instructions?, mode?}]}`, 2026-12-05): POST /api/compact and /api/mode asked of the
  // conversation here, matched as an interrupt's request (stopTarget, the pid this server's), each
  // id once, none older than CONTROL_STALE_S, answered with `wb chat control <id> <verdict>`
  // (wb waits 5 s). A compaction is queued behind a running turn (`delivery: queue`: `next_turn`),
  // else runs now; its instructions go to the compaction's prompt (upkeep.ts's hook, compactAsks).
  // It answers `now` or `next_turn`, and queues the compaction only once wb took that answer: one
  // carried out first still ran after wb had withdrawn the request and told the client 409
  // no_answer (the batch's third review, 2026-12-05; the mod's order). OpenCode finds out only when
  // it runs that there is nothing to compact (compaction.unavailable), never `nothing`. A session
  // with an undo staged is refused: OpenCode's compact commits it first, and /redo could never
  // bring the turn back (the batch's third review, 2026-12-05).
  // A mode is the session's agent: switched for the next prompt, after wb took the answer: at once
  // while idle, else at the running turn's end (modePending). The conversation stays the chat's
  // on the agent it switched to (chatAgent): its messages go in and its turns' answers are posted as
  // ever; only a switch made in the terminal stands it by (selected(), #1695). Each root's mode
  // requests go one after another (modeChains), and a pending one is read as its switch runs
  // (modeDue), never when it was queued: the turn ending while a newer request waited for wb's
  // answer queued the older agent behind it, and the session ended on that one, the client told
  // the newer (the batch's fifth review, 2026-12-05).
  async control() {
    // a mode still pending for a session no longer running (its end's switch missed): switched now;
    // a root whose chain runs is left to it and the next poll
    for (const root of [...this.modePending.keys()]) {
      if (this.modeChains.has(root) || await this.busyNow(root)) continue
      void this.modeChain(root, () => this.modeDue(root))
    }
    let file: Row = {}
    try { file = JSON.parse(this.deps.read(this.path('control.json')) ?? '{}') } catch { return }
    const requests: Row[] = Array.isArray(file?.requests) ? file.requests : []
    for (const req of requests) {
      if (!req || typeof req !== 'object') continue
      const id = typeof req.id === 'string' ? req.id : ''
      if (!id || this.controls.has(id) || typeof req.ts !== 'number') continue
      if (this.deps.now() - req.ts * 1000 > CONTROL_STALE_S * 1000) continue
      if (req.pid != null && req.pid !== this.deps.pid) continue
      const root = this.stopTarget(req)
      if (!root) continue
      this.controls.add(id)
      if (this.controls.size > 200) this.controls.delete(this.controls.values().next().value!)
      if (req.kind === 'mode') void this.modeChain(root, () => this.controlOne(root, id, req))
      else void this.controlOne(root, id, req)
    }
  }

  // ``fn`` after ``root``'s earlier mode requests and switches
  modeChain(root: string, fn: () => Promise<unknown>): Promise<void> {
    const run = (this.modeChains.get(root) ?? Promise.resolve()).then(fn).then(() => undefined, () => undefined)
    this.modeChains.set(root, run)
    void run.then(() => { if (this.modeChains.get(root) === run) this.modeChains.delete(root) })
    return run
  }

  async controlOne(root: string, id: string, req: Row) {
    // whether wb took the answer: refused, the asker gave up (409 no_answer), and nothing is done
    const answer = async (verdict: string, why = '') =>
      (await this.deps.run(['chat', 'control', id, verdict, ...(why ? ['--why', why.slice(0, 300)] : [])], { session: root })).ok
    const why = (e: unknown) => String((e as Error)?.message ?? e)
    if (req.kind === 'compact') {
      if (!this.sessions?.compact) return answer('refused', "this OpenCode can't compact a session from a plugin")
      const info = await this.sessions.get({ sessionID: root }).catch(() => undefined)
      if (info?.revert) return answer('refused', 'an undo is staged in its terminal: redo it, or send a prompt there, first')
      // OpenCode's own record too, as modeApply reads it: a successor it started by itself, its started
      // event behind a slow ended(), was answered `now` and compacted after that turn (the batch's
      // fifth review, 2026-12-05); with the lane's feed record, as driver() reads it: an empty wake's
      // equal times read as running for good, and an idle session's compaction was answered
      // `next_turn` (the batch's sixth review, 2026-12-05)
      const busy = running(info, this.startedAt.get(root), this.endedAt.get(root)) || await this.busyNow(root)
      if (!(await answer(busy ? 'next_turn' : 'now'))) return false
      const text = typeof req.instructions === 'string' ? req.instructions.trim() : ''
      if (text) compactAsks().set(root, { text, started: false })
      try {
        await this.sessions.compact({ sessionID: root, delivery: 'queue' })
      } catch (e) {
        compactAsks().delete(root)
        this.warnOnce(`compact:${why(e).slice(0, 80)}`, `OpenCode refused the compaction the web chat asked for: ${why(e).slice(0, 200)}`)
      }
      return true
    }
    if (req.kind === 'mode') {
      const agent = typeof req.mode === 'string' ? req.mode : ''
      if (!agent || !this.sessions?.switchAgent) return answer('refused', "this OpenCode can't switch a session's agent from a plugin")
      if (!(await answer('switched'))) return false
      this.modePending.set(root, agent) // the newest request, whichever switch runs last applies it
      if (await this.busyNow(root)) return true
      await this.modeDue(root)
      return true
    }
    return answer('refused', `no ${String(req.kind).slice(0, 40)} here`)
  }

  // ``root``'s pending mode, read now, switched (on its modeChain)
  async modeDue(root: string) {
    const agent = this.modePending.get(root)
    if (agent === undefined) return
    this.modePending.delete(root)
    return this.modeApply(root, agent)
  }

  // ``root`` switched to ``agent``, the chat's own switch: chatAgent and its mark set before the
  // call, as its session.agent.selected may come before it resolves; a refusal (wb told already)
  // undoes both and is said once.
  // A root running again waits for that turn's end (modePending): OpenCode starts the next execution
  // by itself (a wake that lands as one ends, a turn begun before the feed subscribed, never in
  // ``executing``), and the switch reached its later steps (the batch's fourth review, 2026-12-05).
  // No mark for the agent it is on already: OpenCode publishes nothing for that switch (core
  // session.ts `switchAgent`), and the mark left over took a terminal's switch back to that agent
  // within CHAT_SWITCH_MS for the chat's, the conversation handed back to it (the same review)
  async modeApply(root: string, agent: string) {
    if (!this.sessions?.switchAgent) return
    const info = await this.sessions.get({ sessionID: root }).catch(() => undefined)
    // the feed's record too, as driver() passes it: without it an empty wake's equal times read as
    // running for good, and the switch waited for the next real turn, which ran on the old agent
    // (the batch's sixth review, 2026-12-05); and `executing` re-read after that read, as driverApply
    // does: a successor stamped in its predecessor's millisecond, its started event handed over
    // during the get, is idle by running()'s equal times and was switched after its first step (the
    // batch's seventh review, 2026-12-05)
    if (await this.busyNow(root) || running(info, this.startedAt.get(root), this.endedAt.get(root))) { this.modePending.set(root, agent); return }
    const was = this.chatMode(root)
    if (agent === AGENT) this.chatAgent.delete(root)
    else this.chatAgent.set(root, agent)
    const mark = { agent, at: this.deps.now() }
    if (info?.agent !== agent) this.chatSwitches.set(root, [...(this.chatSwitches.get(root) ?? []), mark])
    try {
      await this.sessions.switchAgent({ sessionID: root, agent })
      // kept on disk, for a restart (chatMode): unless a terminal's switch forgot it meanwhile
      if (this.chatAgent.get(root) === (agent === AGENT ? undefined : agent) && (was ?? AGENT) !== agent)
        await this.chatModeKeep(root, agent === AGENT ? '' : agent)
    } catch (e) {
      const list = (this.chatSwitches.get(root) ?? []).filter(x => x !== mark)
      if (list.length) this.chatSwitches.set(root, list)
      else this.chatSwitches.delete(root)
      if (was === undefined) this.chatAgent.delete(root)
      else this.chatAgent.set(root, was)
      this.warnOnce(`mode:${agent}`, `OpenCode refused the switch to ${agent} the web chat asked for: ${String((e as Error)?.message ?? e).slice(0, 200)}`)
    }
  }

  // Whether ``sid`` is a conversation of the chat's here, its host reporting for it (usage, mode:
  // upkeep.ts): a thread this server registered, or the session it listens for and holds the claim of
  hosts(sid: string): boolean {
    return this.on && !!sid && (this.threads.get(sid) === 'on' || (sid === this.listening && this.holding))
  }

  warnOnce(key: string, message: string) {
    if (this.warned.has(key)) return
    this.warned.add(key)
    try { this.deps.warn?.(key, message) } catch { /* no TUI to say it */ }
  }

  // The driver's model and effort set through wb (`wb driver --model/--effort`, POST /api/driver:
  // chat/driver.json, `threads` by thread id, only a registered conversation's; a clear drops the row):
  // each conversation here takes its setting as its session's model selection,
  // `provider/id#variant` with the effort as the variant (session.switchModel, what `wb driver
  // --model`'s pin does), once per setting, and only between turns: the running turn keeps its
  // model, the next one runs on the setting. A setting with no model sets the effort on the
  // session's own model; neither set (null) leaves the session's own choice. What did run is the
  // heartbeat's (driver.ts: the selection, overlaid by the model each request went to).
  // A call while a pass runs asks for another pass, run by that one before it lets go: a turn's end
  // during another root's apply returned at once, and its setting waited for the next poll, a turn
  // late if that turn's successor began first (the driver's fourth review, 2026-12-05).
  async driver() {
    if (!this.sessions?.switchModel) return
    if (this.driving) { this.driveAgain = true; return }
    this.driving = true
    try {
      do {
        this.driveAgain = false
        await this.drivePass()
      } while (this.driveAgain)
    } finally {
      this.driving = false
    }
  }

  // one pass of driver(): every conversation here and its setting
  async drivePass() {
    // a root wb's record no longer names this server for (wb took it back with a `dispatch` row, or
    // another server hosts it) forgets what was applied and tried here: kept, wb's own service switch
    // read as a /models pick and a refusal of wb's turn switched wb's conversation back (the driver's
    // eighteenth review, 2026-12-06); a takeover later starts clean. This server's own standby is
    // no takeover: purged there, a /models pick made in Build was lost and the setting switched back
    // in over it, and a refusal there never reverted (the driver's nineteenth review, 2026-12-06)
    for (const root of new Set([...this.driverMeta.keys(), ...this.driverTried.keys(), ...this.driverSet.keys(), ...this.driverDone.keys()])) {
      if (!this.takenAway(root)) continue
      this.driverMeta.delete(root)
      this.driverTried.delete(root)
      this.driverSet.delete(root)
      this.driverDone.delete(root)
    }
    let file: Row = {}
    try { file = JSON.parse(this.deps.read(this.path('driver.json')) ?? '{}') } catch { return }
    const threads: Row = file?.threads && typeof file.threads === 'object' ? file.threads : {}
    const targets = new Map<string, Row>()
    // a registered root's own row, only while wb's record names this server (the driver's second and
    // fifth reviews, 2026-12-05). The driver's fourteenth review, 2026-12-05: nothing by listener key
    // (an older file's `sessions` is never read): a session before its first prompt has no thread, so
    // no setting, and a key's row came back over an older thread row when the claim moved, unasked
    for (const [root, state] of this.threads) {
      const set = threads[`opencode:${root}`]
      if (state === 'on' && set && typeof set === 'object' && this.hostsThread(`opencode:${root}`)) targets.set(root, set)
    }
    for (const [root, s] of targets) await this.driverApply(root, s, true)
  }

  // ``byThread``: set for the root's thread, applied only while wb's record of it names this server:
  // a root registered here once and opened since in another OpenCode server (the same store) was
  // switched during that server's turns, which this one never sees (the driver review, 2026-12-05).
  // Looked at again each time, so a thread hosted here again takes its setting then.
  async driverApply(root: string, s: Row, byThread = false) {
    const model = typeof s.model === 'string' && s.model ? s.model : ''
    const effort = typeof s.effort === 'string' && s.effort ? s.effort : ''
    const key = JSON.stringify([model, effort, s.ts ?? null])
    if (this.driverDone.get(root) === key) return
    if (await this.busyNow(root)) return
    if (byThread && !this.hostsThread(`opencode:${root}`)) return
    this.driverDone.set(root, key)
    this.driverSet.delete(root)
    this.driverMeta.delete(root)
    if (!model && !effort) return // unset: the session's own choice
    // a setting refused or picked over before (driverReport, kept by wb): never again, and the beat
    // says what runs instead. Only memory kept it, so a restart or a plugin reload switched to the
    // setting again over the user's /models pick (the driver's fifth review, 2026-12-05)
    const was = this.driverWas(root)
    if (typeof s.ts === 'number' && s.ts && was && was.set_ts === s.ts && typeof was.refused === 'string' && was.refused) {
      this.driverSet.set(root, { ts: s.ts, model: typeof was.model === 'string' ? was.model : '',
        ...(typeof was.effort === 'string' && was.effort ? { variant: was.effort } : {}), refused: was.refused })
      return
    }
    const info = await this.sessions!.get({ sessionID: root }).catch(() => undefined)
    const prev = info?.model?.providerID && info.model.id ? info.model : undefined
    let ref: ModelRef | undefined
    if (model) {
      const parsed = parseRef(model)
      if (!parsed) {
        this.warnOnce(`driver:${key}`, `${model} isn't an OpenCode model (provider/id): the conversation stays on ${prev ? refText(prev) : 'its own'}`)
        this.driverRefuse(root, s, model, prev)
        return
      }
      ref = effort ? { ...parsed, variant: effort } : parsed // a model alone: its own default effort, unless its ref names one
    } else if (prev) ref = { providerID: prev.providerID, id: prev.id, variant: effort }
    if (!ref) return // an effort with no model known to set it on
    const set: DriverSet = { ts: typeof s.ts === 'number' ? s.ts : 0, model: refText(ref), ...(variantOf(ref) ? { variant: variantOf(ref) } : {}) }
    // a setting applied since the last turn and not yet run keeps the model before it as the way
    // back: a model then an effort set between two turns went back to the unrun model, and stayed
    // on one OpenCode can't run (the driver's second review, 2026-12-05)
    const pending = this.driverTried.get(root)
    const tried = { ref: driverText(ref), ts: set.ts, refused: model || driverText(ref) }
    if (prev && refText(prev) === refText(ref) && (prev.variant ?? 'default') === (ref.variant ?? 'default')) {
      if (set.ts) this.driverApplied(root, set, tried.refused) // it runs the setting already
      if (pending) this.driverTried.set(root, { ...pending, ...tried })
      return
    }
    // a model (or variant) OpenCode doesn't offer here: switched to, the TUI refused every prompt
    // typed there ("Model unavailable"), no turn began to fail and revert it, and wb said it ran
    // next (the driver's third review, 2026-12-05)
    const why = await this.unlisted(ref, info?.location?.directory)
    if (why) {
      this.warnOnce(`driver:${key}`, `${why}: the conversation stays on ${prev ? driverText(prev) : 'its own model'}`)
      this.driverRefuse(root, s, tried.refused, prev)
      return
    }
    // a turn begun during the awaits above (a prompt typed, a delivery) keeps its model: the
    // setting waits for its end, which looks again (the driver's fifth review, 2026-12-05)
    if (this.executing.has(root) || (root === this.listening && this.busy)) { this.driverDone.delete(root); return }
    // and OpenCode's own record decides, read just before the switch: `executing` is built from the
    // feed, which hands a successor's started event over only after the slow ended() before it (an
    // Escape with a steer pending, a late doorbell: no prompt hook marks those), so a setting made
    // meanwhile switched that turn after its first step (the driver's sixth review, 2026-12-05)
    const now = await this.sessions!.get({ sessionID: root }).catch(() => undefined)
    // a successor's started event handed over during that read, stamped in the millisecond its
    // predecessor ended, read as an empty wake and was switched (the driver's eighth review, 2026-12-05)
    if (this.executing.has(root) || (root === this.listening && this.busy)) { this.driverDone.delete(root); return }
    if (running(now, this.startedAt.get(root), this.endedAt.get(root))) { this.driverDone.delete(root); return }
    try {
      await this.sessions!.switchModel!({ sessionID: root, model: ref })
    } catch (e) {
      this.warnOnce(`driver:${key}`, `OpenCode refused ${driverText(ref)}: ${String((e as Error)?.message ?? e)}`)
      this.driverRefuse(root, s, tried.refused, prev)
      return
    }
    if (set.ts) this.driverApplied(root, set, tried.refused)
    const back = pending ? pending.prev : prev
    this.driverTried.set(root, { ...tried, ...(back ? { prev: back } : {}) })
  }

  // Whether a turn runs in ``root`` by the feed: in `executing` (a typed prompt's mark gone stale
  // dropped, typedStale), or the listened session busy. Every gate on a running turn reads it: only
  // driverApply dropped a stale mark, so after a prompt that failed before admission a mode asked
  // was answered `switched` and held for a later turn's end, that turn run on the old agent, and a
  // compaction OpenCode ran at once was answered `next_turn` (the batch's tenth review, 2026-12-05)
  async busyNow(root: string) {
    return (this.executing.has(root) && !(await this.typedStale(root))) || (root === this.listening && this.busy)
  }

  // Whether ``root`` is in `executing` only by a typed prompt's mark that went stale, dropped here:
  // TYPED_STALE_MS old, with no started event since, and OpenCode's record shows no execution begun
  // since it (`time.busy` missing or older) and none running. OpenCode's prompt hook fires in
  // prepare, before the attachments and skill mentions that can still fail it ("Failed to send
  // prompt"): no execution, no end, and the mark held every setting back until a later turn ended,
  // that turn run on the old model (the driver's twelfth review, 2026-12-05). A start not yet on
  // the feed (the third and fifth reviews') shows in the record, and keeps the mark.
  async typedStale(root: string) {
    const at = this.typedAt.get(root)
    if (at === undefined || this.deps.now() - at < TYPED_STALE_MS) return false
    const info = await this.sessions?.get({ sessionID: root }).catch(() => undefined)
    if (!info || this.typedAt.get(root) !== at || !this.executing.has(root)) return false // a prompt, a start or an end meanwhile
    const busy = info.time?.busy
    // an execution begun since keeps the mark, its end not yet handed over, even one whose record
    // shows an end: the thirteenth review dropped the mark once that end was TYPED_STALE_MS old, and a
    // successor stamped in the very millisecond (busy === idle, no prompt hook) was switched mid-turn
    // (the driver's fourteenth review, 2026-12-05). A turn's end lost to a feed break holds a setting
    // until a later turn ends (ARCHITECTURE.md)
    if ((typeof busy === 'number' && busy >= at) || running(info, this.startedAt.get(root), this.endedAt.get(root))) return false
    this.typedAt.delete(root)
    this.executing.delete(root)
    return true
  }

  // A setting OpenCode refused (its ref, the switch, or the turn after it): the beat reports what the
  // session runs instead, with the setting's ts and ``refused``, the setting's model, so wb says that
  // and never the refused model as what the next turn runs on (the driver's second review, 2026-12-05)
  driverRefuse(root: string, s: Row, refused: string, runs?: ModelRef) {
    this.driverMeta.delete(root)
    const ts = typeof s.ts === 'number' ? s.ts : 0
    if (!ts) { this.driverSet.delete(root); return }
    this.driverSet.set(root, { ts, model: runs ? refText(runs) : '', ...(runs && variantOf(runs) ? { variant: variantOf(runs) } : {}), refused })
    this.driverReport(root)
  }

  // The outcome of a setting for a thread registered here, kept by wb (`wb chat thread --model
  // --effort --set-ts --refused`, chat/driver-ran.json): a refusal or a /models pick over it
  // (driverSet's `refused`), or the setting picked again; driverApply reads it back (driverWas), so
  // a restart never applies a setting decided against (the driver's fifth review, 2026-12-05). A
  // listener-key setting has no thread to keep it under: a restart may apply it again.
  driverReport(root: string) {
    const set = this.driverSet.get(root)
    // only while wb's record names this server: never a report of a conversation wb runs (the
    // driver's eighteenth review, 2026-12-06); stood by here it still does, a pick made in Build
    // kept by wb (the driver's nineteenth review, 2026-12-06)
    const state = this.threads.get(root)
    if (!set?.ts || (state !== 'on' && state !== 'standby') || this.takenAway(root)) return
    void this.deps.run(['chat', 'thread', '--model', set.model, '--effort', set.variant ?? '', '--set-ts', String(set.ts),
      ...(set.refused ? ['--refused', set.refused] : []), '--thread', `opencode:${root}`, '--pid', String(this.deps.pid)],
    { session: root }).catch(() => undefined)
  }

  // wb's record of what ``root``'s thread ran (driverReport's), or undefined
  driverWas(root: string): Row | undefined {
    try {
      const row = JSON.parse(this.deps.read(this.path('driver-ran.json')) ?? '{}')?.[`opencode:${root}`]
      return row && typeof row === 'object' ? row : undefined
    } catch { return undefined }
  }

  // A setting the session runs now (switched to, or already so): kept for the beat's `set_ts`, with
  // when and the setting's model (``setting``), for a /models pick after it (modelSelected)
  driverApplied(root: string, set: DriverSet, setting: string) {
    this.driverSet.set(root, set)
    this.driverMeta.set(root, { at: this.deps.now(), setting })
  }

  // Why OpenCode can't take ``ref`` in the location ``dir`` (its model list: the model, and the
  // variant among the model's), '' when it can or there is no list to tell (an older server, a
  // list that failed: the switch goes ahead, and a turn's failure still reverts it)
  async unlisted(ref: ModelRef, dir?: string): Promise<string> {
    const api = (dir ? this.catalogs.find(c => c.dir === dir) : undefined) ?? this.catalogs[0]
    if (!api) return ''
    let models: readonly Listed[] | undefined
    try { models = (await api.list.list())?.data } catch { return '' }
    if (!Array.isArray(models)) return ''
    const m = models.find(x => x?.providerID === ref.providerID && x?.id === ref.id)
    if (!m) return `${refText(ref)} isn't a model OpenCode offers here`
    const v = variantOf(ref)
    if (v && Array.isArray(m.variants) && !m.variants.some((x: { readonly id?: string }) => x?.id === v)) return `${refText(ref)} has no variant ${v}`
    return ''
  }

  // A model selected on a session (`session.model.selected`) after the plugin applied a setting: a
  // /models pick or a variant cycle the TUI committed with a prompt (or a pin). OpenCode runs it
  // from then and the setting is never applied again, so the beat reports it with the setting's ts
  // and `refused` (the setting's model), which wb reports as what runs next; wb said the setting
  // until the next POST (the driver's third review, 2026-12-05). The setting picked again is put
  // back. One published before the plugin's own switch returned (``at``, its event's `created`) is
  // that switch's or older.
  // Only while wb's record names this server: a switch in a conversation wb runs on this server (its
  // service turn's) is wb's own, never the user's pick (the driver's eighteenth review, 2026-12-06).
  // Stood by here (Build) it is the user's: recorded (the driver's nineteenth review, 2026-12-06).
  modelSelected(sid: string, m: ModelRef | undefined, at?: number) {
    const meta = this.driverMeta.get(sid)
    if (!meta || !m?.providerID || !m.id || (at !== undefined && at <= meta.at)) return
    if (this.takenAway(sid)) return
    const set = meta.left ?? this.driverSet.get(sid)
    if (!set || set.refused) return
    if (refText(m) === set.model && (variantOf(m) ?? '') === (set.variant ?? '')) {
      if (meta.left) { this.driverSet.set(sid, meta.left); delete meta.left; this.driverReport(sid) }
      return
    }
    meta.left = set
    this.driverSet.set(sid, { ts: set.ts, model: refText(m), ...(variantOf(m) ? { variant: variantOf(m) } : {}), refused: meta.setting })
    this.driverReport(sid)
  }

  // Whether wb's record of thread ``tid`` (chat/threads.jsonl, folded as chat.threads does: a row's
  // pid is the host's, a `dispatch` drops it; `standby` and `close` end it) is on, hosted by this server
  hostsThread(tid: string): boolean {
    const t = this.threadHost(tid)
    return t?.state === 'on' && t.pid === this.deps.pid
  }

  // Whether wb's record of root ``root``'s thread says someone else has it: another server's pid,
  // none (a `dispatch` drops it: wb runs it), or closed. This server's own standby is not: a
  // conversation left for Build here is still this host's to record and revert (the driver's
  // nineteenth review, 2026-12-06); applying a setting still asks hostsThread
  takenAway(root: string): boolean {
    const t = this.threadHost(`opencode:${root}`)
    return !t || t.pid !== this.deps.pid || t.state === 'closed'
  }

  // wb's record of thread ``tid``, folded (hostsThread), or undefined when it names none
  threadHost(tid: string): { pid?: number; state: string } | undefined {
    const size = this.deps.size(this.path('threads.jsonl'))
    if (this.threadHosts?.size !== size) {
      const hosts = new Map<string, { pid?: number; state: string }>()
      for (const line of (this.deps.read(this.path('threads.jsonl')) ?? '').split('\n')) {
        let r: Row
        try { r = JSON.parse(line) } catch { continue }
        if (!r || typeof r !== 'object' || typeof r.thread !== 'string' || typeof r.kind !== 'string') continue
        const t = hosts.get(r.thread) ?? { state: 'on' }
        if (r.kind === 'dispatch') delete t.pid
        if (typeof r.pid === 'number') t.pid = r.pid
        t.state = r.kind === 'standby' ? 'standby' : r.kind === 'close' ? 'closed' : 'on'
        hosts.set(r.thread, t)
      }
      this.threadHosts = { size, hosts }
    }
    return this.threadHosts.hosts.get(tid)
  }

  // The turn after a setting failed on its model (OpenCode resolves the selection only then: an
  // unknown model or variant is the turn's error): said once, and the session goes back to the
  // model it ran on, so the next turn runs; the heartbeat reports that one. Not applied again until
  // the setting changes. Any other failure ran the setting (OpenCode resolved it): its model is the
  // way back from the next one, never the model before it (the driver's tenth review, 2026-12-05)
  // A turn of a conversation wb runs (its record no longer names this server) is wb's to revert,
  // never this host's (the driver's eighteenth review, 2026-12-06); one stood by here is this
  // host's, and the way back kept until then (the driver's nineteenth review, 2026-12-06).
  driverRefused(sid: string, message: string) {
    const tried = this.driverTried.get(sid)
    if (!tried || this.takenAway(sid)) return
    this.driverTried.delete(sid)
    if (!/Model unavailable|Variant unavailable|No model is available/.test(message)) return
    // a later setting refused before any switch (driverApply leaves the way back alone then) keeps
    // its own stamp and refusal, only what runs now changed: the earlier setting's ts in the beat
    // read as that later, refused setting not yet run, reported as what runs next until the next
    // POST (the driver's eleventh review, 2026-12-05)
    const cur = this.driverSet.get(sid)
    if (cur?.refused && cur.ts > tried.ts) this.driverRefuse(sid, { ts: cur.ts }, cur.refused, tried.prev)
    else this.driverRefuse(sid, { ts: tried.ts }, tried.refused, tried.prev)
    this.warnOnce(`driver-refused:${tried.ref}`, `OpenCode can't run ${tried.ref} (${message.slice(0, 200)}): ` +
      `the conversation is back on ${tried.prev ? driverText(tried.prev) : 'its own model'}`)
    if (tried.prev) void this.sessions?.switchModel?.({ sessionID: sid, model: tried.prev })?.catch(() => undefined)
  }

  // wb's claim on each message OpenCode still holds, renewed every CLAIM_RENEW_MS (#1760): the same
  // session's claim again moves its time, so the page's Withdraw says it is on its way
  async renew() {
    const now = this.deps.now()
    for (const f of this.inflight.values()) {
      if (now - f.claimed < CLAIM_RENEW_MS) continue
      f.claimed = now
      await this.deps.run(['chat', 'claim', f.id, '--by', f.sid, ...(f.thread ? ['--thread', f.thread] : [])], { session: f.sid })
    }
  }

  turn(sid: string): Turn {
    let t = this.turns.get(sid)
    if (!t) this.turns.set(sid, t = { ids: [], size: -1, message: '', parts: [] })
    return t
  }

  // OpenCode delivered it: the receipt, and away for the user's (the mod writes the same)
  async delivered(sid: string, inbox: string) {
    const f = this.inflight.get(inbox)
    if (!f) return
    this.inflight.delete(inbox)
    // owed and the turn's before the receipt's await: a stopped turn's end arriving on another feed
    // meanwhile left it out of `--to`, owed after the Interrupted reply (review round 10, 2026-12-05)
    this.owed.set(f.id, { session: sid, sender: f.agent || 'user', answer: '' })
    this.turn(sid).ids.push(f.id)
    const ack = this.deps.run(['chat', 'ack', f.id, '--by', sid, '--how', f.into ? 'into' : 'now',
      ...(f.agent || f.via ? [] : ['--away'])], { session: sid })  // a delegate's never makes the user away (#1724)
    const running = this.acks.get(sid) ?? new Set<Promise<unknown>>()
    this.acks.set(sid, running)
    running.add(ack)
    try { await ack } finally {
      running.delete(ack)
      if (!running.size && this.acks.get(sid) === running) this.acks.delete(sid)
    }
  }

  // The user cancelled it in OpenCode (only Session.cancelInbox publishes this: the TUI's or the
  // app's cancel of a pending item): dismissed at the terminal, never a failed delivery, so it is
  // settled with a receipt and never prompted again (sent again a minute later, each cancel came
  // back for six hours: the chat-path review, 2026-11-25); not owed, and the user is back
  async cancelled(sid: string, inbox: string) {
    const f = this.inflight.get(inbox)
    if (!f) return
    this.inflight.delete(inbox)
    const by = sid || this.listening
    await this.deps.run(['chat', 'ack', f.id, '--by', by, '--how', 'now'], { session: by })
    if (!f.agent) await this.deps.run(['chat', 'back'], { session: by })
  }

  // the listening session's, or one still owing an answer to a message it was given
  ours(sid: string) {
    return !!sid && (sid === this.listening || [...this.owed.values()].some(o => o.session === sid))
  }

  // a conversation whose turns the mirror posts (#1706): the listener in Workbench mode, or a thread registered here
  mirrored(sid: string) {
    return this.mirror && !!sid && ((sid === this.listening && this.mode) || this.threads.get(sid) === 'on')
  }

  async started(sid: string, at?: number) {
    if (sid) { this.executing.add(sid); this.typedAt.delete(sid) } // begun: no longer a typed mark alone
    if (sid && at !== undefined) when(this.startedAt, sid, at)
    if (!this.ours(sid) && !this.mirrored(sid)) return
    const t = this.turn(sid) // its ids stay: a message delivered to an idle session comes first
    t.size = this.deps.size(this.path('messages.jsonl'))
    t.message = ''
    t.parts = []
    if (sid !== this.listening) return
    this.busy = true
    if (this.holding) await this.hold(sid) // listener.json's `busy`, which the page shows
  }

  // the last assistant message's text, which is the turn's answer when it ends
  text(sid: string, message: string, text: string) {
    const t = this.turns.get(sid)
    if (!t) return
    if (message !== t.message) { t.message = message; t.parts = [] }
    if (text.trim()) { t.parts.push(text); t.stepAfter = false }
  }

  // A step began (`session.step.started`, published at its first output, or as it fails: core
  // runner/publish-llm-event.ts `startAssistant`), or one ended on tool calls (`session.step.ended`,
  // any `finish` but stop or length): the turn's text so far was that earlier step's. The end
  // marks it too: an auto compaction that fails before the next step (runner/llm.ts) publishes no
  // step.started, and the preamble went as the answer with no error row (the batch's fifth
  // review, 2026-12-05)
  step(sid: string, finish?: unknown) {
    const t = this.turns.get(sid)
    if (finish === 'stop' || finish === 'length') return
    if (t && t.parts.length) t.stepAfter = true
  }

  // The turn ended: its answer posted to whoever it still owes (one post per sender, #1273), then
  // the turn-end record (after the post, #1352), the dialogs' lines cleared, `busy` off
  // ``done``: it succeeded, so its answer is whole (a failed or interrupted one's is never mirrored).
  // ``interrupted``: with a stop of `wb chat interrupt` pending or accepted (the protocol's version
  // 3), the turn posts no partial answer: what that session owes is dropped (a debt that holds an
  // earlier turn's answer awaiting its retry stays, and is posted as ever), and wb is told exactly those ids
  // (`wb chat interrupt <rid> stopped --to …`, awaited), so its one "Interrupted" reply is written
  // before the turn-end record (an agent's wait ended with no reply when the record came first).
  // Only an interrupted end takes a stop: a succeeded or failed one takes the usual path and leaves
  // it, for the feed hands events over one at a time behind the poll, and the previous turn's late
  // end took the stop meant for the turn it stopped, answered idle, and that turn's interrupted end
  // then posted its partial answer (review round 3, 2026-12-05). A turn that finished as Stop came
  // is answered idle by stopCall (`{interrupted: false}`); a stop INTERRUPT_END_MS old ended unheard,
  // and goes at the next end with no answer: its requests are long gone at wb.
  // ``at``: when OpenCode published the interrupted end (its event's `created`)
  // ``failure``: the error a failed execution ended on (session.execution.failed), its debts told
  async ended(sid: string, done = false, interrupted = false, at?: number, failure?: unknown) {
    if (sid && at !== undefined) when(this.endedAt, sid, at) // before any await (review round 9)
    if (sid) { this.executing.delete(sid); this.typedAt.delete(sid) }
    const wasBusy = sid === this.listening && this.busy
    if (sid === this.listening) this.busy = false
    void this.driver().catch(() => undefined) // a setting made during the turn, before the next begins
    if (sid && this.modePending.has(sid)) void this.modeChain(sid, () => this.modeDue(sid)) // a mode asked during it, the same
    // the turn and its debts taken before any await: several feeds hand events over at once, and
    // a message delivered into this session meanwhile went into this turn, given its partial text
    // and its turn-end record (review round 4, 2026-12-05); it waits for its own turn
    const t = this.turns.get(sid)
    this.turns.delete(sid)
    const debts = new Set([...this.owed].filter(([, o]) => o.session === sid).map(([id]) => id))
    const acks = [...this.acks.get(sid) ?? []] // the receipts begun before this end, never one after
    const queue = this.stopQueue(sid)
    // a stop is tied to the execution it stopped by time, for OpenCode's events name no execution
    // and session.interrupt returns only whether it stopped one: an interrupted end published
    // before the stop's call is an earlier execution's, the user's own Escape still queued in the
    // feed while the next turn began and the Stop stopped that one, and took its stop: wb was told
    // `stopped` with the earlier turn's debts, and the stopped turn's end posted its partial answer
    // (review round 6, 2026-12-05). An event without `created` (none OpenCode sends) takes it as ever
    let stop = interrupted && queue[0] && (at === undefined || at >= queue[0].at) ? queue.shift() : undefined
    // an accepted stop for a newer execution is made only after the older one ended, so every
    // accepted stop at or before this end is this execution's or one whose end was lost (a feed
    // reconnect): they end here together, else the lost one took this Stop's end and this Stop
    // went unanswered, to take a later turn's (review round 19, 2026-12-05)
    while (stop && at !== undefined && queue[0]?.accepted && queue[0].at <= at) {
      const more = queue.shift()!
      stop = { ...stop, rids: [...stop.rids, ...more.rids] }
    }
    if (!queue.length) this.stops.delete(sid)
    // the stopped turn's line before anything else awaits: OpenCode starts the next execution the
    // moment one is woken, and this end's receipts are wb's, not the session's (the stop note's
    // first review, 2026-12-05). `noting` holds deliveries into it meanwhile
    let dropped: string[] = []
    if (stop) {
      this.noting.add(sid)
      dropped = [...debts].filter(id => !this.owed.get(id)?.answer)
      const acked = dropped.filter(id => this.owed.get(id)?.replied)
      for (const id of dropped) { this.owed.delete(id); debts.delete(id) }
      const settled = (this.settledAtStop.get(sid) ?? []).filter(id => !dropped.includes(id))
      this.settledAtStop.delete(sid)
      await this.stoppedNote(sid, dropped.filter(id => !acked.includes(id)), [...acked, ...settled])
    } else if (!queue.length) this.settledAtStop.delete(sid) // no stop left: no line. One still queued
    // (an earlier execution's late end, the user's own Escape) keeps them for its stopped end (the
    // stop note's third review, 2026-12-05: cleared, the stopped turn's line lost them)
    try {
      // the receipts begun before this end land first on every end, a stopped one's or not: a reply
      // posted before its message's receipt read as still owed for hours (review round 18, 2026-12-05)
      await Promise.all(acks.map(a => a.catch(() => undefined)))
      if (stop) {
        await this.stopAnswer(sid, stop.rids, 'stopped', stop.thread, dropped)
        await this.wakeParked(sid)
      }
    } finally {
      if (stop) this.noting.delete(sid) // a message held meanwhile goes at the next poll, after the parked one
    }
    if (failure !== undefined && !stop) await this.failed(sid, failure, debts, t)
    if (t) await this.answered(sid, t, done, debts)
    for (const [key, d] of [...this.dialogs]) if (d.session === sid) await this.dialogDone(key, false)
    await this.answers?.ended(sid)
    if (wasBusy && this.holding) await this.hold(sid)
  }

  // The stopped session is told so with its next prompt (the owner's report, 2026-12-05: an
  // interrupted request resumed on the next message): Claude Code's Escape writes "[Request
  // interrupted by user]" into the conversation, `session.interrupt` nothing, so the next message's
  // turn read the request unfinished, carried it out and replied to the stopped message after its
  // sender was told "Interrupted". OpenCode can record it itself: a synthetic steer that doesn't
  // resume goes into that session alone and is published with its next prompt (typed in the TUI, a
  // web message, a wake), once, kept by OpenCode across a reload of this plugin. Before wb's
  // answer, whose reply an agent may follow with its next message at once, and before wakeParked,
  // whose turn must read it; before this end's receipts too, and nothing is delivered into the
  // session until it is in (`noting`). ``told``: the messages wb answers "Interrupted"; ``acked``,
  // those the turn had replied to (its reply tool, `replied`), whose sender wb tells nothing (the
  // stop note's first review, 2026-12-05); neither (a prompt typed in the TUI), the bare line: that
  // turn's request resumed just the same (its third review). The words are deliver.ts's.
  async stoppedNote(sid: string, told: string[], acked: string[] = []) {
    if (!this.sessions?.synthetic) return
    await this.sessions.synthetic({ sessionID: sid, text: stoppedNote(told, acked), description: 'Workbench: the last turn was stopped',
      metadata: { source: SOURCE, interrupted: [...told, ...acked] }, delivery: 'steer', resume: false }).catch(() => undefined)
  }

  // The reply tool answered ``to`` for session ``sid``: the debts that reply settles as wb settles
  // them (interrupt_answered: named in its `re`, or of a sender in its `to`; `wb chat reply` with no
  // `to` names what the turn took, the user's alone when it took one) were replied to, so a stop's
  // line says wb told their sender nothing. Marked by the named id alone, an agent's message the
  // reply answered with no `to` read as told "Interrupted" (the stop note's second review, 2026-12-05)
  replied(sid: string, to: string[]) {
    const mine = [...this.owed].filter(([, o]) => o.session === sid)
    const whose = new Set(to.length
      ? [...(to.includes('user') ? ['user'] : []), ...mine.filter(([id]) => to.includes(id)).map(([, o]) => o.sender)]
      : mine.some(([, o]) => o.sender === 'user') ? ['user'] : mine.map(([, o]) => o.sender))
    for (const [id, o] of mine) if (to.includes(id) || whose.has(o.sender)) o.replied = true
  }

  // A stopped session's web messages still parked in OpenCode's inbox (the stop's `resume: false`
  // left them there) start their own turn: one went in again under its inbox id, which OpenCode
  // takes as the first admission and wakes the session for (core session.ts `prompt`: reconcile,
  // then `execution.wake`), and the wake promotes every parked steer. The plugin's session domain
  // has no resume or inbox cancel; left parked, a message never ran, its claim renewed forever and
  // its sender's wait never ended (review round 10, 2026-12-05). Its receipt is `now`: its own turn.
  async wakeParked(sid: string) {
    const parked = [...this.inflight].find(([, f]) => f.sid === sid)
    if (!parked || !this.sessions) return
    const [inbox, f] = parked
    for (const g of this.inflight.values()) if (g.sid === sid) g.into = false
    // the wake starts the next execution: a Stop made before it was for the turn that ended, and
    // stopped the woken one, its started event not yet seen (review round 14, 2026-12-05)
    when(this.endedAt, sid, this.deps.now())
    // in an execution from here: OpenCode takes the message as already admitted and wakes the
    // session without the prompt hook (core session.ts: reconcile skips prepare), so typed() never
    // marks it, its started event waits behind the rest of ended(), and a setting made meanwhile
    // switched the woken turn halfway through (the driver's sixth review, 2026-12-05); its end clears it
    this.executing.add(sid)
    this.typedAt.delete(sid) // a wake's mark, never dropped as a failed prompt's
    await this.sessions.prompt({ sessionID: sid, id: inbox, text: f.text, metadata: { source: SOURCE, chat: f.id }, delivery: 'steer' })
      .catch(() => { this.executing.delete(sid) }) // delivered meanwhile, or gone: nothing parked to wake
  }

  // A turn that failed tells its senders (2026-12-05; the mod's failedAtTurnEnd): the debts it held
  // that its text doesn't answer get an error row each sender, `wb chat reply --error CODE --text
  // LINE --retry manual [--resets-at S] --to ID…` (OpenCode has given up its own retries by then),
  // CODE OpenCode's error in Claude Code's words (errorCode), S when it said how long to wait. Told, they leave ``debts``: no turn answer follows
  // The failing step's own text is the turn's answer; an earlier step's is not (its preamble before a
  // tool call: "I'll run the tests first." settled an agent's debt as the answer to a turn that hit its
  // usage limit a step later, and no error row went: the batch's fourth review, 2026-12-05), and goes
  async failed(sid: string, failure: unknown, debts: Set<string>, t?: Turn) {
    if (t && t.parts.join('').trim()) {
      if (!t.stepAfter) return // it said something: that is its answer
      t.parts = []
    }
    const due = new Map<string, string[]>()
    for (const id of debts) {
      const o = this.owed.get(id)
      if (!o || o.answer) continue
      due.set(o.sender, [...due.get(o.sender) ?? [], id])
    }
    if (!due.size) return
    const { code, text, resetsAt } = errorCode(failure, this.deps.now())
    for (const ids of due.values()) {
      const { ok } = await this.deps.run(['chat', 'reply', '--error', code, `--text=${text}`, '--retry', 'manual',
        ...(resetsAt ? ['--resets-at', String(resetsAt)] : []), ...ids.map(id => `--to=${id}`)], { session: sid })
      if (ok) for (const id of ids) { this.owed.delete(id); debts.delete(id) }
    }
  }

  // ``only``: the debts the turn's end found (ended's), never one delivered since
  async answered(sid: string, t: Turn, done = false, only?: Set<string>) {
    const answer = t.parts.join('\n\n').trim().slice(0, ANSWER_ARGV)
    const due = new Map<string, string[]>()
    for (const [id, o] of this.owed) {
      if (o.session !== sid || (only && !only.has(id))) continue
      o.answer ||= answer
      if (!o.answer) continue // an interrupt, thinking only: the next turn's end tries again
      const key = JSON.stringify([o.sender, o.answer])
      due.set(key, [...due.get(key) ?? [], id])
    }
    for (const [key, ids] of due) {
      const text = JSON.parse(key)[1] as string
      const { ok } = await this.deps.run(['chat', 'reply', '--turn-answer', '--if-owed', `--text=${text}`,
        ...ids.map(id => `--to=${id}`)], { session: sid })
      if (ok) for (const id of ids) this.owed.delete(id) // posted, or replied to already
    }
    const grew = t.size >= 0 && this.deps.size(this.path('messages.jsonl')) > t.size
    if (this.on && (t.ids.length || grew)) await this.deps.run(['chat', 'ended', ...t.ids, '--by', sid], { session: sid })
    // the mirror (#1706): wb skips a turn that wrote into its conversation since its start (the
    // owed answer above too), and cuts and redacts the text
    // an owed answer whose post failed is posted as that answer at the next turn's end, never mirrored too
    if (this.on && done && answer && this.mirrored(sid) && ![...this.owed.values()].some(o => o.session === sid && o.answer === answer)) {
      await this.deps.run(['chat', 'mirror', `--text=${answer}`, '--after', String(Math.max(t.size, 0)),
        ...(t.message ? ['--turn', t.message] : [])], { session: sid })
    }
  }

  private async awayFor(sessionID: string): Promise<boolean> {
    return resolveSessionAway({
      home: this.deps.home,
      now: this.deps.now(),
      session: sessionID,
      dir: async () => this.deps.dir
        ? await this.deps.dir(sessionID)
        : ((await this.sessions?.get({ sessionID }).catch(() => undefined))?.location?.directory ?? ''),
      userHome: this.deps.userHome ?? '',
      fold: this.deps.fold,
      read: this.deps.read,
      list: this.deps.list ?? (() => []),
      real: this.deps.real,
      stat: this.deps.stat,
    })
  }

  // A dialog came up (a permission, a form) in the listening session or a child of it: the page
  // says so after NOTICE_AFTER_MS, at once while away (#1340 E)
  async dialogUp(key: string, sid: string, kind: string, tool: string, text: string) {
    if (!this.on || !this.holding || (await this.root(sid)) !== this.listening) return
    const away = await this.awayFor(this.listening)
    const now = this.deps.now()
    this.dialogs.set(key, { session: this.listening, kind, tool, text: text.slice(0, 1500), at: now,
      due: now + (away ? 0 : NOTICE_AFTER_MS), id: '', sending: false, done: false })
    if (away) await this.notices()
  }

  // A dialog's line once due, one open at a time (the mod's termNotices)
  async notices() {
    const all = [...this.dialogs.values()]
    if (all.some(d => d.sending || (d.id && !d.done))) return
    const d = all.find(d => !d.done && !d.id && this.deps.now() >= d.due)
    if (!d) return
    d.sending = true
    try {
      const { ok, out } = await this.deps.run(['chat', 'notice', `--tool=${d.tool}`, `--kind=${d.kind}`,
        `--text=${d.text}`], { session: d.session })
      const id = (out.split('\n').pop() || '').trim()
      d.id = ok && /^\d+-[0-9a-f]+$/.test(id) ? id : 'none' // 'none': skipped (no chat user), or failed
    } finally {
      d.sending = false
    }
    if (d.done) await this.lineDone(d)
  }

  // The dialog settled: answered at the terminal (the user is back, unless OpenCode answered it
  // itself, at once: BACK_AFTER_MS), or ended with its turn
  async dialogDone(key: string, answered: boolean) {
    const d = this.dialogs.get(key)
    if (!d) return
    d.done = true
    this.dialogs.delete(key)
    if (answered && this.deps.now() - d.at >= BACK_AFTER_MS) await this.deps.run(['chat', 'back'], { session: d.session })
    if (!d.sending) await this.lineDone(d)
  }

  async lineDone(d: Dialog) {
    if (d.id && d.id !== 'none') await this.deps.run(['chat', 'notice', '--done', d.id], { session: d.session })
  }

  // `execute.before`: while the user is away, the question tool is refused into the web chat
  async beforeTool(e: { tool: string; sessionID: string }) {
    if (e.tool !== 'question' || !this.on || !this.listening) return
    if ((await this.root(e.sessionID)) !== this.listening) return
    if (await this.awayFor(this.listening)) {
      throw new Error(AWAY_QUESTION)
    }
  }

  // One event from OpenCode's stream, once however many instances feed it
  async event(ev: OcEvent) {
    if (ev.id) {
      if (this.seen.includes(ev.id)) return
      this.seen.push(ev.id)
      if (this.seen.length > 500) this.seen.splice(0, 250)
    }
    const d = ev.data ?? {}
    const sid = String(d.sessionID ?? '')
    switch (ev.type) {
      case 'session.execution.started': return this.started(sid, typeof ev.created === 'number' ? ev.created : undefined)
      case 'session.execution.succeeded': this.driverTried.delete(sid); return this.ended(sid, true, false, typeof ev.created === 'number' ? ev.created : undefined)
      case 'session.execution.failed':
        this.driverRefused(sid, String((d.error as Row | undefined)?.message ?? ''))
        return this.ended(sid, false, false, typeof ev.created === 'number' ? ev.created : undefined, d.error ?? {})
      // a stopped turn ran the setting too (the driver's tenth review, 2026-12-05)
      case 'session.execution.interrupted': this.driverTried.delete(sid); return this.ended(sid, false, true, typeof ev.created === 'number' ? ev.created : undefined)
      case 'session.inbox.delivered': return this.delivered(sid, String(d.inboxID ?? ''))
      case 'session.inbox.cancelled': return this.cancelled(sid, String(d.inboxID ?? ''))
      case 'session.text.ended': return this.text(sid, String(d.assistantMessageID ?? ''), String(d.text ?? ''))
      case 'session.step.started': return this.step(sid)
      case 'session.step.ended': return this.step(sid, String(d.finish ?? ''))
      case 'session.agent.selected': return this.selected(sid, String(d.agent ?? ''))
      case 'session.model.selected': return this.modelSelected(sid, d.model as ModelRef | undefined, typeof ev.created === 'number' ? ev.created : undefined)
      case 'session.revert.staged': if (sid === this.listening) this.reverting = true; return
      case 'session.revert.cleared':
      case 'session.revert.committed': if (sid === this.listening) this.reverting = false; return
      case 'permission.asked': {
        const what = Array.isArray(d.resources) ? d.resources.join(' ') : ''
        await this.answers?.asked(`p:${String(d.id ?? '')}`, 'permission', sid, String(d.id ?? ''), String(d.action ?? 'permission'), what)
        return this.dialogUp(`p:${String(d.id ?? '')}`, sid, 'permission', String(d.action ?? 'permission'), what)
      }
      // answered from the web (#1708), it's no sign the user is back at the terminal
      case 'permission.replied': {
        const key = `p:${String(d.requestID ?? '')}`
        const web = await this.answers?.settled(key, String(d.reply ?? '')) ?? false
        return this.dialogDone(key, !web)
      }
      case 'form.created': {
        const form = (d.form ?? {}) as Row
        if (formKind(form) === 'question') {
          await this.answers?.asked(`f:${String(form.id ?? '')}`, 'question', String(form.sessionID ?? ''), String(form.id ?? ''),
            'question', String(form.title ?? ''), form)
        }
        return this.dialogUp(`f:${String(form.id ?? '')}`, String(form.sessionID ?? ''), formKind(form),
          formKind(form) === 'question' ? 'question' : 'form', String(form.title ?? ''))
      }
      case 'form.replied': {
        const key = `f:${String(d.id ?? '')}`
        const web = await this.answers?.settled(key, 'answer') ?? false
        return this.dialogDone(key, !web)
      }
      case 'form.cancelled': {
        const key = `f:${String(d.id ?? '')}`
        await this.answers?.settled(key, 'reject', true)
        return this.dialogDone(key, false)
      }
    }
  }
}

// wb, run as the plugin runs it: the options' wb and WB_* paths (wb.ts), as the OpenCode session
// ``session`` (OPENCODE_SESSION_ID, which wb reads for the driver's identity, #1309), never as
// Claude Code or an agent
export function runner(options: ServerContext['options'], base: Record<string, string | undefined> = process.env): Run {
  return (args, opts = {}) => new Promise(done => {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(wbEnv(options, base))) if (typeof v === 'string') env[k] = v
    for (const k of ['CLAUDECODE', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID', 'WB_TASK', 'OPENCODE_SESSION_ID']) delete env[k]
    if (opts.session) env.OPENCODE_SESSION_ID = opts.session
    const wb = findWb(options, env).wb
    execFile(wb, args, { env, cwd: opts.cwd, timeout: RUN_MS, maxBuffer: 1 << 20 }, (err, stdout, stderr) =>
      done({ ok: !err, out: `${String(stdout ?? '')}${err ? String(stderr ?? '') : ''}`.trim() }))
  })
}

// The chat_reply tool (in the `workbench` namespace, so the model sees `workbench_chat_reply`): `wb chat reply` as the calling session's
// root, so a subagent's reply is its driver's, and wb threads it onto the messages that session
// took (chat.caller_listens by OPENCODE_SESSION_ID)
export function replyTool(lane: ChatLane, run: Run) {
  return {
    name: REPLY_TOOL,
    description: 'Reply to the user (or to another agent) in Workbench\'s web chat: for a [web chat] ' +
      'message, briefly, and for what finishes or needs them while they are away. `to`: the ids of the ' +
      'messages it answers (an agent\'s [message <id>]); none: the messages this turn took, the user\'s.',
    input: {
      type: 'object',
      properties: {
        text: { type: 'string', description: 'the reply, plain text' },
        to: { type: 'array', items: { type: 'string' }, description: 'message ids it answers, or "user"' },
      },
      required: ['text'],
      additionalProperties: false,
    },
    options: { namespace: NAMESPACE },
    async execute(input: unknown, context: { sessionID: string }) {
      const i = (input ?? {}) as { text?: unknown; to?: unknown }
      const text = String(i.text ?? '').trim()
      if (!text) throw new Error('the reply is empty')
      const to = Array.isArray(i.to) ? i.to.map(String).filter(Boolean) : []
      const sid = (await lane.root(context.sessionID)) || context.sessionID
      const { ok, out } = await run(['chat', 'reply', `--text=${text}`, ...to.map(t => `--to=${t}`)], { session: sid })
      if (!ok) throw new Error(out || 'wb chat reply failed')
      lane.replied(sid, to)
      return { content: out }
    },
  }
}

// The RPC the TUI part says the session it shows on (#1492): data only
export const WorkbenchChat = {
  id: 'workbench-chat',
  methods: {
    shown: {
      input: { type: 'object', properties: { sessionID: { type: 'string' } }, required: ['sessionID'], additionalProperties: false },
      output: { type: 'object' },
    },
  },
  events: {},
} as const

// Whether a TUI shows ``sid`` on this server, now or within ``ms`` (notices.ts asks it of a prompt
// with no metadata, #1492); true with no chat lane here (nothing to tell it by). upkeep.ts's `back`
// never asks: it would always be false for a new session's first prompt (#1492, 2026-11-26)
export function whenShownHere(sid: string, ms?: number): Promise<boolean> {
  const s = (globalThis as Record<string, unknown>)[KEY] as Shared | undefined
  return s ? s.lane.whenShown(sid, ms) : Promise.resolve(true)
}
// Whether a TUI on this server has shown ``sid`` (whenShownHere's, at once): notices.ts's
// `nearest` takes no session a script's `opencode run` made, whose execution only ran (#1542,
// 2026-11-26); true with no chat lane here, as whenShownHere's
export function shownHere(sid: string): boolean {
  const s = (globalThis as Record<string, unknown>)[KEY] as Shared | undefined
  return s ? s.lane.shownAt.has(sid) : true
}

// OpenCode's error in the words of Claude Code's StopFailure, as an error row says it (2026-12-05;
// wb's headless.opencode_error the same). OpenCode 2.4 sends `{type, message, status?, response?,
// retryAfterMs?}` (schema/src/session-error.ts, built by core/src/session/to-session-error.ts), its
// `type` the classification: the batch's first review (2026-12-05) found every 2.4 failure read as
// `unknown`, this keyed on 1.x's `{name, data: {statusCode}}`, which 2.4 never sends. By type:
// provider.rate-limit rate_limit; provider.quota and the plans' limits (free, go, budget,
// model-budget, chatgpt, chatgpt-workspace) usage_limit, billing_error when it is a 402 or says
// credit or billing; provider.auth authentication_failed; output-limit max_output_tokens;
// provider.internal server_error (overloaded at 529 or saying so); provider.invalid-request
// invalid_request; provider.no-route model_not_found. Any other type (transport, timeout, a tool's)
// or an older OpenCode's shape by status: 429 rate_limit (usage_limit when it says a quota ran
// out), 529 or overloaded, other 5xx server_error, 401/403 (or ProviderAuthError)
// authentication_failed, 402 billing_error, MessageOutputLengthError max_output_tokens; else
// unknown. `text`: its message, one line, 500 at most; `resetsAt`: a rate or usage limit's epoch
// seconds, ``now`` (ms) plus its retryAfterMs, when given
const QUOTA_WORDS = ['quota', 'insufficient', 'exceeded your', 'usage limit', 'credits']
const LIMIT_TYPES = new Set(['provider.quota', 'provider.free-limit', 'provider.go-limit', 'provider.budget-limit',
  'provider.model-budget-limit', 'provider.chatgpt-limit', 'provider.chatgpt-workspace-limit'])
export function errorCode(err: unknown, now = Date.now()): { code: string; text: string; resetsAt?: number } {
  const e = (err && typeof err === 'object' ? err : { message: String(err ?? '') }) as Row
  const data = (e.data && typeof e.data === 'object' ? e.data : {}) as Row
  const name = String(e.name ?? '')
  const type = typeof e.type === 'string' ? e.type : ''
  const status = [e.status, data.statusCode, e.statusCode].find(v => Number.isInteger(v)) as number | undefined ?? 0
  const message = String(e.message ?? data.message ?? '').replace(/\s+/g, ' ').trim()
  const low = message.toLowerCase()
  const quota = QUOTA_WORDS.some(w => low.includes(w))
  const overloaded = status === 529 || low.includes('overloaded')
  const code = type === 'provider.rate-limit' ? (quota ? 'usage_limit' : 'rate_limit')
    : LIMIT_TYPES.has(type) ? (status === 402 || /credit|billing/.test(low) ? 'billing_error' : 'usage_limit')
    : type === 'provider.auth' || name === 'ProviderAuthError' || status === 401 || status === 403 ? 'authentication_failed'
    : type === 'output-limit' || name === 'MessageOutputLengthError' ? 'max_output_tokens'
    : type === 'provider.internal' ? (overloaded ? 'overloaded' : 'server_error')
    : type === 'provider.invalid-request' ? 'invalid_request'
    : type === 'provider.no-route' ? 'model_not_found'
    : status === 402 ? 'billing_error'
    : status === 429 ? (quota ? 'usage_limit' : 'rate_limit')
    : overloaded ? 'overloaded'
    : status >= 500 && status < 600 ? 'server_error'
    : quota ? 'usage_limit' : 'unknown'
  const wait = e.retryAfterMs
  const resetsAt = (code === 'rate_limit' || code === 'usage_limit') && Number.isInteger(wait) && (wait as number) >= 0
    ? Math.round((now + (wait as number)) / 1000) : undefined
  return { code, text: (message || `OpenCode couldn't finish the turn (${code}).`).slice(0, 500), ...(resetsAt ? { resetsAt } : {}) }
}

// Instructions a client gave a compaction (POST /api/compact), by session, for upkeep.ts's
// `compaction` hook to add to the prompt of each compaction of that session (OpenCode's
// session.compact takes none) until the manual one queued for them ends or fails: `started` once
// its session.compaction.started (`reason: manual`) came. Never taken by the first hook to run: an
// automatic compaction ahead of it took them and the one asked got none, and one that never ran
// the hook (nothing to compact, a held precomputed summary swapped in) left them for an unrelated
// compaction hours later (the batch's first review, 2026-12-05). `reverted`: a revert committed
// before it started, which may have dropped it unrun (upkeep's event, the batch's eleventh review)
export interface CompactAsk { text: string; started: boolean; reverted?: boolean }
const COMPACT_ASKS = '__workbenchCompactAsks'
export function compactAsks(): Map<string, CompactAsk> {
  const g = globalThis as Record<string, unknown>
  return (g[COMPACT_ASKS] ??= new Map<string, CompactAsk>()) as Map<string, CompactAsk>
}

// What runs once the chat lane here starts hosting a session (a thread registered, the listener's
// claim taken): upkeep.ts's report of it. typed() registers it only after several wb calls, and the
// turn it was typed for had begun by then, its start's report skipped (chatHosts false): GET
// /api/activity read idle and /api/mode said to update a current plugin for that whole first turn
// (the batch's second review, 2026-12-05)
const HOSTED = '__workbenchHosted'
export function hostedHooks(): Set<(sid: string) => void> {
  const g = globalThis as Record<string, unknown>
  return (g[HOSTED] ??= new Set<(sid: string) => void>()) as Set<(sid: string) => void>
}
function hostedNow(sid: string) {
  for (const hook of hostedHooks()) { try { hook(sid) } catch { /* a report is best effort */ } }
}

// Whether the chat lane here hosts ``sid`` as one of its conversations (ChatLane.hosts); false with no lane
export function chatHosts(sid: string): boolean {
  const s = (globalThis as Record<string, unknown>)[KEY] as Shared | undefined
  return !!s && s.lane.hosts(sid)
}

// The sessions a TUI on this server shows now (`onScreen`, SHOWN_NOW_MS), sorted, for the beat
// (driver.ts beatOnce: a session's `shown`, and a beat at once when they change): wb reads an
// OpenCode thread as able to take a message by it (chat._thread_live, #1702); none with no chat
// lane here
// The driver settings applied to sessions here (ChatLane.driverSet), for the beat's `set_ts`
// (driver.ts beatOf); none with no chat lane here
export function appliedHere(): ReadonlyMap<string, DriverSet> {
  const s = (globalThis as Record<string, unknown>)[KEY] as Shared | undefined
  return s ? s.lane.driverSet : new Map()
}

export function showingHere(): string[] {
  const s = (globalThis as Record<string, unknown>)[KEY] as Shared | undefined
  return s ? [...s.lane.shownAt.keys()].filter(sid => s.lane.onScreen(sid)).sort() : []
}

// The TUI part's half (tui.ts): the session its route shows, said to the server part when it
// changes and again every SHOWN_AGAIN_MS, a beat: one unsaid for SHOWN_FOR_MS is off every screen
// (#1696). Returns the cleanup.
export interface ChatTui {
  readonly ui: { readonly router?: { current(): { readonly type: string; readonly sessionID?: string } } }
  readonly client: { rpc(d: typeof WorkbenchChat): { readonly shown?: (input: { sessionID: string }) => Promise<unknown> } }
}
export function chatTui(ctx: ChatTui, now: () => number = Date.now): () => void {
  let said = '', at = -Infinity
  const look = () => {
    try {
      const r = ctx.ui.router?.current()
      const sid = r?.type === 'session' && typeof r.sessionID === 'string' ? r.sessionID : ''
      if (!sid || (sid === said && now() - at < SHOWN_AGAIN_MS)) return
      said = sid
      at = now()
      void ctx.client.rpc(WorkbenchChat).shown?.({ sessionID: sid })?.catch(() => { said = '' })
    } catch { /* no router or RPC in this TUI: its prompts never move the chat */ }
  }
  look()
  const timer = setInterval(look, SHOWN_POLL_MS)
  return () => clearInterval(timer)
}

// One lane per server process (globalThis: a module may be loaded more than once, and OpenCode may
// set the plugin up once per location): each instance adds its session API and its event feed
type Shared = { lane: ChatLane; users: number; apis: ChatSessions[]; feeds: (() => void)[]; timer?: unknown }
const KEY = '__workbenchChatLane'

export function lane(make: () => ChatLane): Shared {
  const g = globalThis as Record<string, unknown>
  let s = g[KEY] as Shared | undefined
  if (!s) {
    const made: Shared = { lane: make(), users: 0, apis: [], feeds: [] }
    made.lane.activate = () => {
      if (!made.timer) {
        let polling = false
        made.timer = setInterval(() => {
          if (polling) return
          polling = true
          void made.lane.poll().catch(() => {}).finally(() => { polling = false })
        }, POLL_MS)
      }
      for (const feed of made.feeds) feed()
    }
    g[KEY] = s = made
  }
  s.users++
  return s
}

// The server part's setup of the chat: the tool and the hooks at once; the poll and the event
// feed once a session here listens (`activate`). Nothing without the context's session, tool and
// event domains (a server too old for them, a test's ctx).
export async function chat(ctx: ServerContext): Promise<(() => Promise<void>) | undefined> {
  const c = ctx as unknown as Partial<ChatContext>
  if (!c.session || !c.tool || !c.event) return undefined
  const run = runner(ctx.options)
  const env = wbEnv(ctx.options)
  const home = wbHome(env)
  const s = lane(() => new ChatLane({
    run, home, pid: process.pid, now: () => Date.now(),
    read: path => { try { return readFileSync(path, 'utf8') } catch { return undefined } },
    size: path => statSync(path, { throwIfNoEntry: false })?.size ?? -1,
    list: dir => { try { return readdirSync(dir) } catch { return [] } },
    userHome: env.HOME ?? '',
    real: nodeFs.real,
    stat: nodeFs.stat,
    tail,
    // the notices' lane's toast (notices.ts, on globalThis: it imports this module, so no import back)
    warn: (key, message) => ((globalThis as Record<string, unknown>).__workbenchNotices as
      { lane?: { toast?: (k: string, m: string, s: string, n: boolean, v?: 'warning') => void } } | undefined)
      ?.lane?.toast?.(`chat:${key}`, message, '', false, 'warning'),
  }))
  const l = s.lane
  // the web's answers to OpenCode's prompts (#1708): its own reply path, `opencode api` for a form
  l.answers ??= new WebAnswers(l, opencodeApi())
  l.answers.permission ??= c.permission
  const sessions = c.session
  s.apis.push(sessions)
  l.sessions = s.apis[0]
  const catalog = c.model?.list ? { dir: c.location?.directory || undefined, list: c.model } : undefined
  if (catalog) l.catalogs.push(catalog)
  await c.tool.transform(editor => {
    editor.namespace({ name: NAMESPACE, description: NAMESPACE_DESCRIPTION })
    editor.add(replyTool(l, run))
  })
  await sessions.hook('prompt', e => { void l.typed(e).catch(() => {}) })
  await c.tool.hook('execute.before', e => l.beforeTool(e))
  let shownReg: Registration | undefined
  try {
    shownReg = await (ctx as ServerContext).rpc.register(WorkbenchChat, {
      shown: async input => {
        const sid = (input as { sessionID?: unknown } | undefined)?.sessionID
        if (typeof sid === 'string') await l.said(sid)
        return {}
      },
    })
  } catch { /* no RPC here: no TUI can say what it shows, and no prompt moves the chat */ }
  const abort = new AbortController()
  const events = c.event
  let fed = false
  const feed = () => {
    if (fed || abort.signal.aborted) return
    fed = true
    void (async () => {
      while (!abort.signal.aborted) {
        try {
          for await (const ev of events.subscribe({ types: EVENTS, signal: abort.signal })) await l.event(ev).catch(() => {})
        } catch { /* the stream broke: again in a moment */ }
        if (!abort.signal.aborted) await new Promise(r => setTimeout(() => r(undefined), POLL_MS))
      }
    })()
  }
  s.feeds.push(feed)
  if (l.listening) feed()
  return async () => {
    abort.abort()
    await shownReg?.dispose().catch(() => {})
    s.apis.splice(s.apis.indexOf(sessions), 1)
    s.feeds.splice(s.feeds.indexOf(feed), 1)
    if (catalog) l.catalogs.splice(l.catalogs.indexOf(catalog), 1)
    l.sessions = s.apis[0]
    if (--s.users > 0) return
    if (s.timer) clearInterval(s.timer)
    delete (globalThis as Record<string, unknown>)[KEY]
    if (l.listening) await run(['chat', 'listener', '--drop', '--pid', String(process.pid)])
  }
}
