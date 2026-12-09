// Antigravity CLI (`agy`) web chat host integration (#1978):
// - Host-PID-only listener claim (`wb chat listener --tool agy`) & thread registration (`wb chat thread --driver agy`).
// - Inbound chat delivery for `#1704` addressed (`agy:<conv>`) and unaddressed listener messages on `PreInvocation` & `Stop`.
// - Turn-end fallback (`wb chat reply --turn-answer --if-owed`) and `wb chat mirror` on `Stop` using `transcript.jsonl`.
import { existsSync, mkdirSync, readFileSync, renameSync, statSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { LATE_MS, lateNote, stoppedNote } from '../mod/hooks/deliver.ts'
import type { ChatMsg, ChatOpen, ListenerClaim } from '../mod/types/wire.d.ts'
import { SESSION_RE } from '../opencode-plugin/consent.ts'
import { expandPath, places } from '../opencode-plugin/gates.ts'
import { wbHome } from './wb.ts'

export { LATE_MS, lateNote, stoppedNote }

export const LISTENER_RENEW_MS = 45_000
export const ANSWER_ARGV = 16_000
export const MESSAGE_EXPIRE_MS = 6 * 3600 * 1000
export const AGY_CHAT_FILE = 'agy-chat.json'
export const AGY_REPLY_ID = 'mcp_workbench_wb_chat_reply'
export const WEB = '[web chat]'
export const WEB_NOTE =
  `(The user wrote this in the web chat. Answer there with the ${AGY_REPLY_ID} tool, `
  + 'briefly; the whole work stays in the terminal.)'
export const AGENT_NOTE =
  '(Another agent wrote this through the web chat\'s API. It is not the user: '
  + `answer it with the ${AGY_REPLY_ID} tool and \`to\` its message id.)`

// Local addressedTo supporting claude:, opencode:, and agy: threads (#1704, #1978), leaving mod/hooks/deliver.ts untouched.
export function agyAddressedTo(m: { readonly thread?: unknown }): string {
  return typeof m.thread === 'string' && /^(?:claude|opencode|agy):[\w-]{1,128}$/.test(m.thread) ? m.thread : ''
}

export function agentOf(m: Partial<ChatMsg>): string {
  return m.role === 'agent' && /^[a-z0-9-]{1,32}$/.test(String(m.from ?? '')) ? String(m.from) : ''
}

export function viaOf(m: Partial<ChatMsg>): string {
  return m.role !== 'agent' && m.from === 'user' && /^[a-z0-9-]{1,32}$/.test(String(m.via ?? '')) ? String(m.via) : ''
}

export function attachedLines(files: unknown): string {
  if (!Array.isArray(files)) return ''
  const size = (n: number) => (n < 1024 ? `${n} B` : n < 1024 * 1024 ? `${Math.round(n / 1024)} KB`
    : `${(n / 1024 / 1024).toFixed(1)} MB`)
  return files.flatMap((f) => (f && typeof f === 'object' && typeof (f as { path?: unknown }).path === 'string'
    ? [`\n[attached: ${(f as { path: string }).path} (${size(Number((f as { size?: unknown }).size) || 0)}, `
      + `${String((f as { type?: unknown }).type || 'unknown type')})]`]
    : [])).join('')
}

export function chatPrompt(m: Partial<ChatMsg>, late = ''): string {
  const agent = m.role === 'agent'
  const head = agent ? `[agent ${agentOf(m) || 'unknown'}]` : viaOf(m) ? `${WEB} (via ${viaOf(m)})` : WEB
  const a = m.about && typeof m.about === 'object' ? m.about as Record<string, unknown> : null
  const about = !a ? ''
    : a.audio ? `(keeps take ${Number(a.n)} of the shortlist: ${String(a.path ?? a.name ?? '')}) `
    : a.images && a.n != null ? `(keeps image ${Number(a.n)} of the shortlist: ${String(a.path ?? a.name ?? '')}) `
    : a.images ? `(about the shortlist's images: ${(Array.isArray(a.paths) ? a.paths : []).map(String).join(', ')}) `
    : a.n == null ? `(about task ${String(a.task)}) `
    : `(about ${String(a.task)}, step ${Number(a.step)}, screenshots ${Number(a.n)}) `
  const said = agent ? String(m.text ?? '').split(/\r\n|[\r\n\u2028\u2029]/).join('\n  ') : String(m.text ?? '')
  return `[workbench-chat] ${head} ${late}${about}${said}${attachedLines(m.files)}`
    + (agent ? `\n[message ${String(m.id ?? '')}: answer with ${AGY_REPLY_ID}, to ${String(m.id ?? '')}]` : '')
    + `\n\n${agent ? AGENT_NOTE : WEB_NOTE}`
}

export interface AgyChatConv {
  readonly thread?: string
  /** `thread` was read back from `wb chat thread`'s line, never the `agy:<conversation>` fallback (#2041) */
  readonly threadParsed?: boolean
  readonly cwd?: string
  readonly hostPid?: number
  readonly owedIds?: readonly string[]
  readonly repliedExplicitly?: boolean
  readonly turnStartStep?: number
  readonly messagesSize?: number
  readonly transcriptPath?: string
  readonly updatedAt?: number
}

export interface AgyChatState {
  readonly active?: {
    readonly conversationId: string
    readonly cwd: string
    readonly hostPid: number
    readonly updatedAt: number
  }
  readonly conversations: Record<string, AgyChatConv>
}

export interface ChatRan {
  readonly code: number
  readonly out: string
  readonly err?: string
}

export type ChatRun = (
  args: readonly string[],
  opts: { readonly session: string; readonly cwd?: string; readonly input?: string; readonly timeout?: number },
) => Promise<ChatRan>

export interface ChatDeps {
  readonly env: Record<string, string | undefined>
  readonly home: string
  readonly cwd: string
  readonly hostPid?: number
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly size: (path: string) => number
  readonly writeAtomic: (path: string, content: string) => void
  readonly run: ChatRun
}

const isObj = (v: unknown): v is Record<string, unknown> => !!v && typeof v === 'object' && !Array.isArray(v)

const json = <T extends object = Record<string, unknown>>(text: string | undefined): Partial<T> => {
  try {
    const v = JSON.parse(text ?? '')
    return isObj(v) ? v as Partial<T> : {}
  } catch {
    return {}
  }
}

function defaultRead(path: string): string | undefined {
  try { return readFileSync(path, 'utf8') } catch { return undefined }
}

function defaultSize(path: string): number {
  return statSync(path, { throwIfNoEntry: false })?.size ?? 0
}

function defaultWriteAtomic(path: string, content: string): void {
  mkdirSync(dirname(path), { recursive: true })
  const tmp = `${path}.tmp.${process.pid}.${Date.now()}.${Math.random().toString(36).slice(2)}`
  writeFileSync(tmp, content, 'utf8')
  renameSync(tmp, path)
}

export function chatStatePath(home: string): string {
  return join(home, AGY_CHAT_FILE)
}

export function readChatState(home: string, read: (p: string) => string | undefined = defaultRead): AgyChatState {
  const raw = json<{ active?: unknown; conversations?: unknown }>(read(chatStatePath(home)))
  let active: AgyChatState['active']
  if (isObj(raw.active) && typeof raw.active.conversationId === 'string' && typeof raw.active.hostPid === 'number') {
    active = {
      conversationId: raw.active.conversationId,
      cwd: typeof raw.active.cwd === 'string' ? raw.active.cwd : '',
      hostPid: raw.active.hostPid,
      updatedAt: typeof raw.active.updatedAt === 'number' ? raw.active.updatedAt : 0,
    }
  }
  const conversations: Record<string, AgyChatConv> = {}
  if (isObj(raw.conversations)) {
    for (const [k, v] of Object.entries(raw.conversations)) {
      if (!isObj(v)) continue
      conversations[k] = {
        thread: typeof v.thread === 'string' ? v.thread : undefined,
        threadParsed: v.threadParsed === true,
        cwd: typeof v.cwd === 'string' ? v.cwd : undefined,
        hostPid: typeof v.hostPid === 'number' ? v.hostPid : undefined,
        owedIds: Array.isArray(v.owedIds) ? v.owedIds.map(String).filter(Boolean) : undefined,
        repliedExplicitly: v.repliedExplicitly === true,
        turnStartStep: typeof v.turnStartStep === 'number' ? v.turnStartStep : undefined,
        messagesSize: typeof v.messagesSize === 'number' ? v.messagesSize : undefined,
        transcriptPath: typeof v.transcriptPath === 'string' ? v.transcriptPath : undefined,
        updatedAt: typeof v.updatedAt === 'number' ? v.updatedAt : undefined,
      }
    }
  }
  return { ...(active ? { active } : {}), conversations }
}

export function writeChatState(
  home: string,
  state: AgyChatState,
  writeAtomic: (p: string, content: string) => void = defaultWriteAtomic,
): void {
  writeAtomic(chatStatePath(home), JSON.stringify(state, null, 2) + '\n')
}

export function updateChatConv(
  home: string,
  conversationId: string,
  patch: (prev: AgyChatConv) => AgyChatConv,
  opts?: {
    readonly read?: (p: string) => string | undefined
    readonly writeAtomic?: (p: string, content: string) => void
    readonly active?: AgyChatState['active'] | null
  },
): void {
  const read = opts?.read ?? defaultRead
  const writeAtomic = opts?.writeAtomic ?? defaultWriteAtomic
  const cur = readChatState(home, read)
  const prev = cur.conversations[conversationId] ?? {}
  const nextConv = patch(prev)
  const nextConvs = { ...cur.conversations, [conversationId]: nextConv }
  const nextActive = opts?.active === null ? undefined : (opts?.active ?? cur.active)
  writeChatState(home, { ...(nextActive ? { active: nextActive } : {}), conversations: nextConvs }, writeAtomic)
}

export function markExplicitReply(
  home: string,
  conversationId: string,
  opts?: { readonly read?: (p: string) => string | undefined; readonly writeAtomic?: (p: string, content: string) => void },
): void {
  if (!SESSION_RE.test(conversationId)) return
  updateChatConv(home, conversationId, (prev) => ({ ...prev, repliedExplicitly: true }), opts)
}

export function isChatOn(home: string, read: (p: string) => string | undefined = defaultRead): boolean {
  const doc = json<{ on?: unknown; v?: unknown }>(read(join(home, 'chat', 'switch.json')))
  if (Object.keys(doc).length === 0) return true
  if (doc.on === false) {
    if (doc.v === undefined && !existsSync(join(home, 'chat', 'port.json'))) return true
    return false
  }
  return true
}

export function isMirrorOn(
  home: string,
  env: Record<string, string | undefined>,
  cwd: string,
  read: (p: string) => string | undefined = defaultRead,
): boolean {
  const confPath = env.WB_CHAT_CONFIG?.trim()
    ? expandPath(env.WB_CHAT_CONFIG.trim(), env, cwd)
    : join(dirname(places(env, cwd).routes), 'chat.json')
  if (json<{ mirror?: unknown }>(read(confPath)).mirror === true) return true
  return json<{ mirror?: unknown }>(read(join(home, 'chat', 'chat.json'))).mirror === true
}

export function isModeActive(
  home: string,
  conversationId: string,
  read: (p: string) => string | undefined = defaultRead,
): boolean {
  const raw = json<{ modes?: unknown }>(read(join(home, 'agy-modes.json')))
  if (!isObj(raw.modes)) return false
  return typeof raw.modes[conversationId] === 'number' && Number.isFinite(raw.modes[conversationId])
}

export function latestStepIndex(transcriptContent: string | undefined): number {
  if (!transcriptContent) return -1
  let max = -1
  for (const line of transcriptContent.split('\n')) {
    const trimmed = line.trim()
    if (!trimmed) continue
    try {
      const row = JSON.parse(trimmed) as { step_index?: unknown }
      if (isObj(row) && typeof row.step_index === 'number' && row.step_index > max) {
        max = row.step_index
      }
    } catch { /* ignore torn line */ }
  }
  return max
}

export function latestAssistantText(transcriptContent: string | undefined, afterStep?: number): string {
  if (!transcriptContent) return ''
  let latest = ''
  for (const line of transcriptContent.split('\n')) {
    const trimmed = line.trim()
    if (!trimmed) continue
    try {
      const row = JSON.parse(trimmed) as Record<string, unknown>
      if (!isObj(row)) continue
      const isModel = row.source === 'MODEL' || row.type === 'PLANNER_RESPONSE' || row.role === 'assistant'
      if (!isModel) continue
      if (afterStep !== undefined && typeof row.step_index === 'number' && row.step_index <= afterStep) continue
      const text = typeof row.content === 'string' ? row.content : typeof row.text === 'string' ? row.text : ''
      if (text.trim()) latest = text.trim()
    } catch { /* ignore torn line */ }
  }
  return latest.slice(0, ANSWER_ARGV)
}

// `wb chat thread`'s last line, as `mod/hooks/register.tsx`'s THREAD_SAID reads it: an attach of a
// headless conversation (`agy -r <conv>`) names its thread `agy:<placeholder>`, never `agy:<conv>` (#2041)
const THREAD_SAID = /^(agy:[\w-]+) (?:open|alias|attach|same)$/

export function parseRegisteredThread(out: string, conversationId: string): { thread: string; matched: boolean } {
  const lines = out.split(/\r?\n/)
  for (let i = lines.length - 1; i >= 0; i--) {
    const m = THREAD_SAID.exec((lines[i] ?? '').trim())
    if (m) return { thread: m[1]!, matched: true }
  }
  return { thread: `agy:${conversationId}`, matched: false }
}

// The thread the conversation registered as: what the last registration parsed, else its own id
export function threadIdFor(
  home: string,
  conversationId: string,
  read: (path: string) => string | undefined = defaultRead,
): string {
  const thread = readChatState(home, read).conversations[conversationId]?.thread
  return thread && /^agy:[\w-]+$/.test(thread) ? thread : `agy:${conversationId}`
}

export async function syncHostRegistration(
  conversationId: string,
  busy: boolean,
  d: ChatDeps,
): Promise<boolean> {
  if (!d.hostPid || d.hostPid <= 0 || !SESSION_RE.test(conversationId)) return false
  const state = readChatState(d.home, d.read)
  const prev = state.conversations[conversationId]
  const fallback = `agy:${conversationId}`
  // a cached `agy:<conv>` that no `wb chat thread` line confirmed is the old hardcoded guess: registered
  // again, once, to heal it (#2041)
  const needsThread = !prev?.thread || (prev.thread === fallback && !prev.threadParsed) || prev.hostPid !== d.hostPid
  let thread = prev?.thread
  let threadParsed = prev?.threadParsed ?? false
  if (needsThread) {
    const reg = await d.run(
      ['chat', 'thread', '--driver', 'agy', '--session', conversationId, '--pid', String(d.hostPid), '--cwd', d.cwd],
      { session: conversationId, cwd: d.cwd },
    )
    if (reg.code === 0) {
      const parsed = parseRegisteredThread(reg.out, conversationId)
      thread = parsed.thread
      threadParsed = parsed.matched
    }
  }

  let listens = false
  if (isChatOn(d.home, d.read)) {
    const args = [
      'chat', 'listener', conversationId,
      '--pid', String(d.hostPid),
      '--tool', 'agy',
      ...(busy ? ['--busy'] : []),
      '--cwd', d.cwd,
    ]
    const res = await d.run(args, { session: conversationId, cwd: d.cwd })
    listens = res.code === 0
  }

  updateChatConv(
    d.home,
    conversationId,
    (p) => ({
      ...p,
      thread: thread ?? p.thread,
      threadParsed: needsThread ? threadParsed : p.threadParsed ?? threadParsed,
      hostPid: d.hostPid,
      cwd: d.cwd,
      updatedAt: d.now(),
    }),
    {
      read: d.read,
      writeAtomic: d.writeAtomic,
      active: { conversationId, cwd: d.cwd, hostPid: d.hostPid, updatedAt: d.now() },
    },
  )
  return listens
}

export async function quitHostChat(conversationId: string, d: ChatDeps): Promise<void> {
  if (!SESSION_RE.test(conversationId)) return
  if (d.hostPid && d.hostPid > 0) {
    await d.run(
      ['chat', 'thread', '--standby', '--driver', 'agy', '--session', conversationId, '--pid', String(d.hostPid)],
      { session: conversationId, cwd: d.cwd },
    ).catch(() => {})
    await d.run(
      ['chat', 'listener', '--drop', '--pid', String(d.hostPid), '--tool', 'agy'],
      { session: conversationId, cwd: d.cwd },
    ).catch(() => {})
  }
  const cur = readChatState(d.home, d.read)
  if (!(conversationId in cur.conversations) && cur.active?.conversationId !== conversationId) return
  const conversations = { ...cur.conversations }
  delete conversations[conversationId]
  const active = cur.active?.conversationId === conversationId ? undefined : cur.active
  writeChatState(d.home, { ...(active ? { active } : {}), conversations }, d.writeAtomic)
}

export function recordTurnBoundary(
  conversationId: string,
  transcriptPath: string | undefined,
  d: ChatDeps,
): void {
  if (!SESSION_RE.test(conversationId)) return
  const state = readChatState(d.home, d.read)
  const conv = state.conversations[conversationId]
  const mirror = isMirrorOn(d.home, d.env, d.cwd, d.read)
  if (!conv && !transcriptPath && !mirror && !d.hostPid) return
  const turnStartStep = transcriptPath ? latestStepIndex(d.read(transcriptPath)) : conv?.turnStartStep
  const messagesSize = d.size(join(d.home, 'chat', 'messages.jsonl'))
  updateChatConv(
    d.home,
    conversationId,
    (p) => ({
      ...p,
      ...(turnStartStep !== undefined ? { turnStartStep } : {}),
      messagesSize,
      ...(transcriptPath ? { transcriptPath } : {}),
      updatedAt: d.now(),
    }),
    { read: d.read, writeAtomic: d.writeAtomic },
  )
}

export async function deliverInboundChat(
  conversationId: string,
  opts: { readonly howDefault: 'now' | 'into'; readonly hasUserInput?: boolean; readonly transcriptPath?: string },
  d: ChatDeps,
): Promise<{ readonly prompts: readonly string[]; readonly claimedIds: readonly string[]; readonly userTexts: readonly string[] }> {
  if (!SESSION_RE.test(conversationId) || !isChatOn(d.home, d.read)) {
    return { prompts: [], claimedIds: [], userTexts: [] }
  }
  const openRaw = json<ChatOpen>(d.read(join(d.home, 'chat', 'open.json')))
  if (!isObj(openRaw.messages)) return { prompts: [], claimedIds: [], userTexts: [] }
  const lst = json<ListenerClaim>(d.read(join(d.home, 'chat', 'listener.json')))
  const holdsListener = !!d.hostPid && d.hostPid > 0
    && lst.tool === 'agy' && lst.pid === d.hostPid && lst.session === conversationId
  const nowMs = d.now()
  const rows = Object.values(openRaw.messages as Record<string, unknown>)
    .filter((r): r is ChatMsg => isObj(r) && typeof r.id === 'string'
      && !(Number(r.ts ?? 0) > 0 && nowMs - Number(r.ts ?? 0) * 1000 > MESSAGE_EXPIRE_MS))
    .sort((a, b) => Number(a.ts ?? 0) - Number(b.ts ?? 0))

  const threadId = threadIdFor(d.home, conversationId, d.read)
  const prompts: string[] = []
  const claimedIds: string[] = []
  const userTexts: string[] = []

  for (const m of rows) {
    const to = agyAddressedTo(m)
    const match = to === threadId || (to === '' && holdsListener)
    if (!match) continue

    const claim = await d.run(
      ['chat', 'claim', m.id, '--by', conversationId, '--thread', threadId],
      { session: conversationId, cwd: d.cwd },
    )
    if (claim.code !== 0) continue

    const agent = agentOf(m)
    const via = viaOf(m)
    const how = agent && opts.howDefault === 'into' && opts.hasUserInput ? 'into' : 'now'
    const awayFlag = !agent && !via ? ['--away'] : []
    await d.run(
      ['chat', 'ack', m.id, '--by', conversationId, '--how', how, '--thread', threadId, ...awayFlag],
      { session: conversationId, cwd: d.cwd },
    )
    claimedIds.push(m.id)
    prompts.push(chatPrompt(m, lateNote(m.ts, nowMs)))
    if (m.role !== 'agent') userTexts.push(String(m.text ?? ''))
  }

  if (claimedIds.length > 0) {
    const tPath = opts.transcriptPath
    const turnStartStep = tPath ? latestStepIndex(d.read(tPath)) : undefined
    const messagesSize = d.size(join(d.home, 'chat', 'messages.jsonl'))
    updateChatConv(
      d.home,
      conversationId,
      (p) => {
        const merged = [...new Set([...(p.owedIds ?? []), ...claimedIds])]
        return {
          ...p,
          thread: p.thread ?? threadId,
          owedIds: merged,
          repliedExplicitly: false,
          ...(turnStartStep !== undefined ? { turnStartStep } : {}),
          messagesSize,
          ...(tPath ? { transcriptPath: tPath } : {}),
          updatedAt: nowMs,
        }
      },
      { read: d.read, writeAtomic: d.writeAtomic },
    )
  }

  return { prompts, claimedIds, userTexts }
}

// `agy`'s `terminationReason` as a `wb chat reply --error` code `chat.failed_reply` takes (its
// ERROR_CODE_RE): a failed turn's owed message settles as its error row, never by a later turn (#2023)
export function normalizeStopErrorCode(reason: string | undefined): string {
  const raw = String(reason ?? '').trim().toLowerCase().replace(/[^a-z0-9_]+/g, '_').replace(/^[^a-z]+/, '').replace(/_+$/, '').slice(0, 40)
  return /^[a-z][a-z0-9_]{0,39}$/.test(raw) ? raw : 'error'
}

export async function finishTurnChat(
  conversationId: string,
  transcriptPath: string | undefined,
  d: ChatDeps,
  opts?: { readonly normalEnd?: boolean; readonly terminationReason?: string },
): Promise<void> {
  if (!SESSION_RE.test(conversationId)) return
  const state = readChatState(d.home, d.read)
  const conv = state.conversations[conversationId]
  const owedIds = conv?.owedIds ?? []
  const threadId = conv?.thread && /^agy:[\w-]+$/.test(conv.thread) ? conv.thread : `agy:${conversationId}`

  if (!(opts?.normalEnd ?? true)) {
    // A turn that failed (`ERROR`, `MAX_INVOCATIONS`, `USER_CANCELED`) answers nothing: its owed
    // messages get an error row (unless it replied to them already) and `wb chat ended`, so no
    // wait hangs and no later turn's answer is delivered as theirs (#2023). Nothing is mirrored.
    if (!owedIds.length) return
    const retry = owedIds.map((id) => `--to=${id}`)
    if (!conv?.repliedExplicitly) {
      const label = String(opts?.terminationReason ?? '').trim().replace(/[\r\n]+/g, ' ') || 'ERROR'
      const errText = `Antigravity turn ended (${label})`.slice(0, 500)
      await d.run(
        ['chat', 'reply', '--error', normalizeStopErrorCode(opts?.terminationReason), `--text=${errText}`, '--retry', 'manual',
          '--thread', threadId, ...retry],
        { session: conversationId, cwd: d.cwd },
      ).catch(() => {})
    }
    await d.run(
      ['chat', 'ended', ...owedIds, '--by', conversationId, '--thread', threadId],
      { session: conversationId, cwd: d.cwd },
    ).catch(() => {})
    updateChatConv(
      d.home,
      conversationId,
      (p) => ({ ...p, owedIds: [], repliedExplicitly: false, updatedAt: d.now() }),
      { read: d.read, writeAtomic: d.writeAtomic },
    )
    return
  }

  const mirror = isMirrorOn(d.home, d.env, d.cwd, d.read)
  if (!owedIds.length && !mirror) return

  const tPath = transcriptPath || conv?.transcriptPath || ''
  const answer = tPath ? latestAssistantText(d.read(tPath), conv?.turnStartStep) : ''

  if (owedIds.length > 0) {
    if (answer) {
      const textArgs = answer.length <= ANSWER_ARGV ? [`--text=${answer}`] : ['--message', '-']
      await d.run(
        ['chat', 'reply', '--thread', threadId, '--turn-answer', '--if-owed', ...textArgs,
          ...owedIds.map((id) => `--to=${id}`)],
        { session: conversationId, cwd: d.cwd, input: answer.length <= ANSWER_ARGV ? undefined : answer },
      ).catch(() => {})
    }
    await d.run(
      ['chat', 'ended', ...owedIds, '--by', conversationId, '--thread', threadId],
      { session: conversationId, cwd: d.cwd },
    ).catch(() => {})
    updateChatConv(
      d.home,
      conversationId,
      (p) => ({ ...p, owedIds: [], repliedExplicitly: false, updatedAt: d.now() }),
      { read: d.read, writeAtomic: d.writeAtomic },
    )
    return
  }

  if (answer && mirror) {
    const after = typeof conv?.messagesSize === 'number' && conv.messagesSize >= 0 ? conv.messagesSize : 0
    await d.run(
      ['chat', 'mirror', `--text=${answer}`, '--after', String(after), '--thread', threadId],
      { session: conversationId, cwd: d.cwd },
    ).catch(() => {})
  }
}

export interface ListenerLifecycleOpts {
  readonly env: Record<string, string | undefined>
  readonly hostPid?: number
  readonly run: ChatRun
  readonly read?: (path: string) => string | undefined
  readonly renewMs?: number
}

export function startListenerLifecycle(opts: ListenerLifecycleOpts): {
  readonly renewOnce: () => Promise<void>
  readonly stop: () => Promise<void>
} {
  const hostPid = opts.hostPid
  // a headless `agy -p` turn is no host to hold the listener for, and its stdio EOF must never
  // run `wb chat listener --drop`, which would release the user's live conversation (#2022)
  if (opts.env.WB_TASK || opts.env.WB_HEADLESS || opts.env.WB_SCHEDULE || !hostPid || hostPid <= 0) {
    return { renewOnce: async () => {}, stop: async () => {} }
  }
  const read = opts.read ?? defaultRead
  const home = wbHome(opts.env)
  let stopped = false

  const renewOnce = async () => {
    if (stopped) return
    const state = readChatState(home, read)
    const active = state.active
    if (!active || active.hostPid !== hostPid || !SESSION_RE.test(active.conversationId)) return
    if (!isModeActive(home, active.conversationId, read) || !isChatOn(home, read)) return
    await opts.run(
      ['chat', 'listener', active.conversationId, '--pid', String(hostPid), '--tool', 'agy',
        ...(active.cwd ? ['--cwd', active.cwd] : [])],
      { session: active.conversationId, cwd: active.cwd || undefined, timeout: 4_000 },
    ).catch(() => {})
  }

  const timer = setInterval(() => { void renewOnce() }, opts.renewMs ?? LISTENER_RENEW_MS)
  ;(timer as { unref?: () => void } | null | undefined)?.unref?.()

  const stop = async () => {
    if (stopped) return
    stopped = true
    clearInterval(timer)
    await opts.run(
      ['chat', 'listener', '--drop', '--pid', String(hostPid), '--tool', 'agy'],
      { session: '', timeout: 2_000 },
    ).catch(() => {})
  }

  return { renewOnce, stop }
}
