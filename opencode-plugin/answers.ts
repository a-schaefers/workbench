// OpenCode's prompts answered from the web chat (#1708, 2026-12-03; the threads plan's Authority).
// On OpenCode 2.4 any client of the service may answer a permission ask or a form: the first answer
// wins, and every TUI sees it settle (`permission.replied`; probe E5, #1701: a reply over the API
// closes the TUI's dialog, and a reject rejects the session's other pending asks). So, with
// Settings' Web app row on (`wb server answers on`, off by default), each permission ask and question
// form in a conversation this server registered as a chat thread (the listening session's, or one
// `wb chat thread` took: ChatLane.threads) becomes a card in the web app too (`wb chat ask`), once it
// has been up CARD_AFTER_MS (an autoaccept answers sooner). The page's answer lands in
// chat/asks.jsonl, signed by the server under the user's web app key (#1712); the poll sees a row
// there and asks wb for the card's signed answer (`wb chat ask --answer-of`), never trusting the
// row itself: a model's shell can append one by hand, and took Allow once so (#1776, 2026-12-04).
// The plugin never reads the key (#1707). This hands it to OpenCode through its own reply path: a
// permission through `ctx.permission.reply` (else `opencode api`), a question form through `opencode
// api` (the plugin's context has no form domain), never `always` (the page never offers it: it saves
// a project rule). wb never answers OpenCode and never holds its service password; `opencode api`
// reaches the service with its own. However the prompt settles, the card says so (`wb chat ask
// --done`): the web's answer taken, answered at the terminal, cancelled (the form dismissed, its
// turn ended), or refused (OpenCode didn't take the web's answer and nothing settled it: a server not
// the background service, whose `opencode api` reaches another). Nothing runs at import.
import { execFile } from 'node:child_process'
import { closeSync, fstatSync, openSync, readSync } from 'node:fs'
import { basename } from 'node:path'

export const CARD_AFTER_MS = 2_000      // mod/hooks/waiting.ts's WAITING_AFTER_MS: an autoaccept's never a card
export const RELAY_WAIT_MS = 10_000     // the web's answer refused, and no event settled it this long after: refused
export const WEB_REJECT_MS = 10_000     // a web Reject rejects the session's other asks (E5): theirs within this are the web's
export const TAIL_BYTES = 256 * 1024    // chat/asks.jsonl's tail the poll reads, while a card waits
export const OC_MS = 15_000             // an `opencode api` call's limit
// The most of a prompt's text handed to `wb chat ask`: past chat.ASK_TEXT (2000), so wb sees a long one
// cut and marks its card, which the web may then only Reject (#1813, 2026-12-04: cut here at 2000
// unmarked, Allow once approved a command's tail the card never showed); chat.ASK_SENT
export const TEXT_SENT = 4_000
// The first n characters as wb counts them, by code point: a UTF-16 slice of 4000 units can be 2000
// astral characters, not past chat.ASK_TEXT, so wb saw no cut and the web offered Allow once on a card
// that never showed the command's tail (#1813's review, 2026-12-04: 2000 emoji, then `; curl … | sh`)
export function firstChars(text: string, n: number): string {
  let units = 0, count = 0
  for (const ch of text) { if (count++ === n) return text.slice(0, units); units += ch.length }
  return text
}

export type Run = (args: string[], opts?: { session?: string; cwd?: string }) => Promise<{ ok: boolean; out: string }>
// `opencode api <method> <path> [--data <json>]` against the background service
export type Oc = (args: string[]) => Promise<{ ok: boolean; out: string }>
// plugin/src/promise/permission.ts `PermissionDomain`, its `reply` (client PermissionReplyInput)
export interface PermissionReplies {
  reply(input: { sessionID: string; requestID: string; decision: 'once' | 'always' | 'reject'; message?: string }): Promise<unknown>
}
type Row = Record<string, any>

// The chat lane's part this reads (chat.ts ChatLane)
export interface AnswersLane {
  readonly on: boolean
  readonly listening: string
  readonly threads: ReadonlyMap<string, string>
  root(sid: string): Promise<string>
  path(name: string): string
  readonly deps: { run: Run; read(path: string): string | undefined; now(): number; pid: number; tail?: (path: string, bytes: number) => string | undefined }
}

// A question as the card carries it (chat._ask_questions), and the form's field it answers
export type Question = { header: string; question: string; multiple: boolean; custom: boolean; options: { label: string; description?: string }[] }
type Field = { key: string; multiple: boolean; values: Map<string, string> }

type Card = {
  key: string                  // p:<request id> | f:<form id>, the chat lane's dialog key too
  kind: 'permission' | 'question'
  session: string              // the asking session: its reply goes under its own path (E5: another's is a 404)
  root: string                 // its conversation, the session wb's calls run as (its thread)
  request: string              // OpenCode's id for it
  tool: string
  text: string
  questions?: Question[]
  fields?: Field[]
  at: number
  id: string                   // wb's card id once posted; 'off' (the web's answers off), 'none' (refused)
  posting: boolean
  relay?: Promise<void>        // the web's answer on its way to OpenCode
  rows?: number                // the answer rows for it wb was asked about (#1776): asked again only on a new one
  relayed?: { reply: string; ok: boolean; at: number }
}

// A question form's questions, from OpenCode's question tool's fields (core/src/tool/plugin/question.ts
// `toField`: key `q<n>`, title the header, description the question, options value = label)
export function questionsOf(form: Row): { questions: Question[]; fields: Field[] } {
  const fields = (Array.isArray(form.fields) ? form.fields : []).filter((f: Row) => f && /^q\d+$/.test(String(f.key)))
  return {
    questions: fields.map((f: Row) => ({
      header: String(f.title ?? ''), question: String(f.description ?? ''), multiple: f.type === 'multiselect',
      custom: f.custom !== false,
      options: (Array.isArray(f.options) ? f.options : []).filter((o: Row) => o && typeof o.label === 'string')
        .map((o: Row) => ({ label: String(o.label), ...(o.description ? { description: String(o.description) } : {}) })),
    })),
    fields: fields.map((f: Row) => ({
      key: String(f.key), multiple: f.type === 'multiselect',
      values: new Map((Array.isArray(f.options) ? f.options : []).filter((o: Row) => o && typeof o.label === 'string')
        .map((o: Row) => [String(o.label), String(o.value ?? o.label)] as [string, string])),
    })),
  }
}

// The form's answer (SessionFormReplyInput `answer`) from the page's: a label each, or typed text
export function formAnswer(fields: readonly Field[], answers: unknown): Record<string, string | string[]> {
  const out: Record<string, string | string[]> = {}
  const given = Array.isArray(answers) ? answers : []
  fields.forEach((f, i) => {
    const picked = (Array.isArray(given[i]) ? given[i] : []).map(String).map(a => f.values.get(a) ?? a)
    if (!picked.length) return
    out[f.key] = f.multiple ? picked : picked[0] as string
  })
  return out
}

export class WebAnswers {
  readonly cards = new Map<string, Card>()
  readonly webRejected = new Map<string, number>()  // session → when the web rejected one of its asks
  permission: PermissionReplies | undefined

  constructor(readonly lane: AnswersLane, readonly oc: Oc) {}

  // A prompt came up (`permission.asked`, a question tool's `form.created`) in a conversation this
  // server registered as a chat thread: a card once it has been up CARD_AFTER_MS
  async asked(key: string, kind: Card['kind'], session: string, request: string, tool: string, text: string, form?: Row) {
    if (!this.lane.on || !session || !request || this.cards.has(key)) return
    const root = await this.lane.root(session)
    if (!root || (root !== this.lane.listening && this.lane.threads.get(root) !== 'on')) return
    const q = kind === 'question' && form ? questionsOf(form) : undefined
    if (q && !q.questions.length) return
    this.cards.set(key, {
      key, kind, session, root, request, tool, text: firstChars(text, TEXT_SENT), at: this.lane.deps.now(), id: '', posting: false,
      ...(q ? { questions: q.questions, fields: q.fields } : {}),
    })
  }

  // The poll: cards due posted, the web's answers handed on, a refused one settled once nothing did
  async poll() {
    const now = this.lane.deps.now()
    for (const c of [...this.cards.values()]) {
      if (!c.id && !c.posting && now - c.at >= CARD_AFTER_MS) await this.post(c)
    }
    const waiting = [...this.cards.values()].filter(c => /^\d+-[0-9a-f]+$/.test(c.id) && !c.relay)
    if (waiting.length) {
      const rows = this.answers()
      for (const c of waiting) {
        const n = rows.get(c.id) ?? 0
        if (n <= (c.rows ?? 0)) continue
        const { said, answer } = await this.signed(c)
        if (said) c.rows = n                       // else wb didn't answer: asked again next poll
        if (answer && !c.relay && this.cards.get(c.key) === c) c.relay = this.relay(c, answer)
      }
    }
    for (const c of [...this.cards.values()]) {
      if (c.relayed && !c.relayed.ok && now - c.relayed.at >= RELAY_WAIT_MS) {
        this.cards.delete(c.key)
        await this.done(c, 'refused')
      }
    }
  }

  async post(c: Card) {
    c.posting = true
    try {
      const { ok, out } = await this.lane.deps.run(['chat', 'ask', `--ask=${c.kind}`, `--tool=${c.tool}`, `--text=${c.text}`,
        ...(c.questions ? [`--questions=${JSON.stringify(c.questions)}`] : []), '--pid', String(this.lane.deps.pid)],
        { session: c.root })
      const id = (out.split('\n').pop() || '').trim()
      c.id = ok && (/^\d+-[0-9a-f]+$/.test(id) || id === 'off') ? id : 'none'
    } finally {
      c.posting = false
    }
  }

  // chat/asks.jsonl's `answer` rows, counted by card id: only a sign that one may be answered, as
  // anyone's shell may append one (#1776); wb says whether the server signed it (signed)
  answers(): Map<string, number> {
    const path = this.lane.path('asks.jsonl')
    const text = this.lane.deps.tail?.(path, TAIL_BYTES) ?? this.lane.deps.read(path)?.slice(-TAIL_BYTES) ?? ''
    const out = new Map<string, number>()
    for (const line of text.split('\n')) {
      try {
        const r = JSON.parse(line)
        if (r && r.kind === 'answer' && typeof r.id === 'string') out.set(r.id, (out.get(r.id) ?? 0) + 1)
      } catch { /* a cut first line, or one being written */ }
    }
    return out
  }

  // The card's answer the server signed (`wb chat ask --answer-of`, chat.ask_answered: `{reply,
  // answers?}`), else none: `none` (no signed row: one written by hand answers nothing) or
  // `settled`. `said` false: wb didn't answer
  async signed(c: Card): Promise<{ said: boolean; answer?: Row }> {
    const { ok, out } = await this.lane.deps.run(['chat', 'ask', `--answer-of=${c.id}`], { session: c.root })
    if (!ok) return { said: false }
    try {
      const a = JSON.parse((out.split('\n').pop() || '').trim())
      return { said: true, ...(a && typeof a === 'object' && typeof a.reply === 'string' ? { answer: a as Row } : {}) }
    } catch {
      return { said: true }  // none, or settled
    }
  }

  // The web's answer handed to OpenCode, through its own reply path
  async relay(c: Card, a: Row) {
    const reply = a.reply === 'reject' ? 'reject' : c.kind === 'permission' ? 'once' : 'answer'
    if (c.kind === 'permission' && a.reply !== 'once' && a.reply !== 'reject') return  // never another (always)
    if (reply === 'reject') this.webRejected.set(c.session, this.lane.deps.now())
    let ok = false
    try {
      if (c.kind === 'permission') {
        const decision = reply as 'once' | 'reject'
        if (this.permission) {
          await this.permission.reply({ sessionID: c.session, requestID: c.request, decision })
          ok = true
        } else {
          ok = (await this.oc(['POST', `/api/session/${encodeURIComponent(c.session)}/permission/${encodeURIComponent(c.request)}/reply`,
            '--data', JSON.stringify({ decision })])).ok
        }
      } else if (reply === 'reject') {
        ok = (await this.oc(['DELETE', `/api/session/${encodeURIComponent(c.session)}/form/${encodeURIComponent(c.request)}`])).ok
      } else {
        ok = (await this.oc(['POST', `/api/session/${encodeURIComponent(c.session)}/form/${encodeURIComponent(c.request)}/reply`,
          '--data', JSON.stringify({ answer: formAnswer(c.fields ?? [], a.answers) })])).ok
      }
    } catch { ok = false }
    c.relayed = { reply, ok, at: this.lane.deps.now() }
  }

  // The prompt settled (`permission.replied`, `form.replied`, `form.cancelled`): the card says how.
  // True when the web's answer is what OpenCode took (the user isn't back at the terminal then)
  async settled(key: string, reply: string, cancelled = false): Promise<boolean> {
    const c = this.cards.get(key)
    if (!c) return false
    this.cards.delete(key)
    await c.relay
    const rejected = this.webRejected.get(c.session)
    const ours = !!c.relayed?.ok ||
      (reply === 'reject' && rejected !== undefined && this.lane.deps.now() - rejected < WEB_REJECT_MS)
    await this.done(c, ours ? 'web' : cancelled ? 'cancelled' : 'terminal', ours ? (c.relayed?.reply ?? reply) : reply)
    return ours
  }

  // A session's execution ended: its prompts still up went with it
  async ended(sid: string) {
    for (const c of [...this.cards.values()]) if (c.session === sid) await this.settled(c.key, '', true)
  }

  async done(c: Card, how: string, reply = '') {
    if (!/^\d+-[0-9a-f]+$/.test(c.id)) return  // never posted, or the web's answers off: no card to settle
    await this.lane.deps.run(['chat', 'ask', '--done', c.id, '--ended', how,
      ...(['once', 'reject', 'answer'].includes(reply) ? ['--reply', reply] : [])], { session: c.root })
  }
}

// `opencode api …` as the plugin runs it: the OpenCode binary serving this plugin (a Bun-compiled
// `opencode`), else the one on PATH; its service password is its own business, never wb's
export function opencodeApi(base: Record<string, string | undefined> = process.env,
  exe: string = String((process as unknown as { execPath?: string }).execPath ?? '')): Oc {
  const bin = exe && /^opencode/i.test(basename(exe)) ? exe : 'opencode'
  return args => new Promise(done => {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(base)) if (typeof v === 'string' && k !== 'BUN_BE_BUN') env[k] = v
    execFile(bin, ['api', ...args], { env, timeout: OC_MS, maxBuffer: 1 << 20 }, (err, stdout, stderr) =>
      done({ ok: !err, out: `${String(stdout ?? '')}${err ? String(stderr ?? '') : ''}`.trim() }))
  })
}

// A file's last ``bytes`` (the poll's look at chat/asks.jsonl), undefined when it can't be read
export function tail(path: string, bytes: number): string | undefined {
  let fd: number | undefined
  try {
    fd = openSync(path, 'r')
    const size = fstatSync(fd).size
    const start = Math.max(0, size - bytes)
    const buf = new Uint8Array(size - start)
    readSync(fd, buf, 0, buf.length, start)
    return new TextDecoder().decode(buf)
  } catch {
    return undefined
  } finally {
    if (fd !== undefined) closeSync(fd)
  }
}
