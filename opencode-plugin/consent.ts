// The consent gates on OpenCode's path (#1314; the host-shape decision on #1296, 2026-11-25): a
// change only the user may make goes through a typed tool that asks them in a session form, never
// through a permission ask (OpenCode's autoaccept answers those, never a form:
// tui/src/routes/session/index.tsx), and wb, the system of record, checks the yes the form wrote.
//
// - The tools, in the `workbench` namespace (the model sees `workbench_<name>`): `route` (wb route),
//   `start` (wb start), `settings_set` (wb settings set) and `patch_send` (wb patch send). Each runs
//   wb's own dry run first (`wb route --dry-run --json`, `--start`, `wb settings set … --dry-run
//   --json`), as the mod does; only a gated change asks: a GPU pin, a show, a start on a GPU model
//   or a Settings row no role needs runs at once. A send always asks, showing its title and body.
// - The form. A server plugin can't create one (2.4.1's promise Context has no form API), so the
//   server part picks the form's id, is subscribed to `form.replied` and `form.cancelled` from its
//   setup on, and emits the RPC event `ask`; each TUI attached (consent-tui.ts) creates the form
//   in the session with that id (a second TUI's create is a conflict: one form) and calls the RPC
//   method `shown`. No `shown` within SHOWN_MS (no TUI: `opencode run`, the web app alone) fails
//   closed: nothing changes, and the refusal says why. The form's answer is `form.replied`'s, from
//   OpenCode's own bus.
// - The yes. On Allow the plugin writes the approval wb checks (store.take_approval) as
//   `$WB_HOME/<stem>.<session>.json` (route-ok.ses_x.json, send-ok.ses_x.json: store.approval_name),
//   never the mod's shared file, so one driver's yes is never spent by the other's call (#1363),
//   then runs the call as that session (OPENCODE_SESSION_ID: wb reads its identity from it, #1309).
// - The gates (gates.ts) on OpenCode's permission hook: a gated shell command is denied with the
//   tool to use; an edit or a shell write of routes.json or an approval file is denied for every
//   agent; an edit in a task's worktree meets the coding gate, whose "Ask me first" asks with the
//   same form. execute.before refuses an edit of commands.json that lifts a repo's local_only.
// - Sends upstream beside wb patch send (upstream.ts, #1296's row 14): a gh write, a git push or a
//   GitHub MCP write aimed at workbench upstream asks in the same form, from execute.before.
//
// Nothing runs at import (server.ts's rule): setup builds it. The kernel (mod/hooks/core.ts, the
// membrane: gateOf, codingGate) is imported at setup and may be missing beside a copy of this
// directory alone: then the shell gate is wb's own refusal, and an edit in a task's worktree under
// "Ask me first" or "Only when I say" is refused, never let through unasked.
import { execFile } from 'node:child_process'
import { existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, renameSync, statSync, writeFileSync } from 'node:fs'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'
import type { ServerContext } from './host.d.ts'
import {
  APPROVAL_OWN, CHAT_KEY_OWN, NO_FORM, NOT_EDITED, NOT_SENT, ONLY, ROUTES_EDIT, SEND_ALWAYS, SEND_ASK, UPSTREAM_AWAY, allowances, codingMode, editedText, guarded, lineCommands,
  localOnlyPatchRefusal, localOnlyRefusal, patchFiles, patchLines, places, postingMode, shellRefusal, taskOfPath, UPSTREAM_OWN, upstreamFile, upstreamMode, wordPath,
  AGENTS_FILE, TOKENS_DIR, chatKeyFile, chatKeyUse, chatPort, expandPath, type Classify, type Coding, type Env, type Places,
} from './gates.ts'
import { findWb, NAMESPACE_DESCRIPTION, wbEnv } from './wb.ts'
import { OPENCODE as SAY } from '../mod/hooks/story.ts'
import { dirOfSession, sessionRoots, START_INPUT, startCall } from './tools.ts'
import { simpleWords } from './words.ts'
// the words the forms' answers leave, beside the refusals' (gates.ts): still exported from here
export { NO_FORM, NOT_SENT, SEND_ASK }

export const NAMESPACE = 'workbench'
export const SHOWN_MS = 10_000    // a TUI shows the form this soon, or none is attached: fail closed
export const DRY_MS = 60_000      // a dry run's limit (the mod's)
export const RUN_MS = 120_000     // a wb call's
export const SEND_MS = 600_000    // wb patch send's: a fork, a push and a pull request
export const BODY_LINES = 20      // the body's lines the send's form shows (the mod's)
export const FRESH_S = 120        // what wb takes an approval for (routes.ROUTE_OK_SECS, patches.SEND_OK_SECS)
export const SESSION_RE = /^[\w-]{1,128}$/  // store.SESSION_RE: an id wb takes, and a file name
export const UPSTREAM = 'a-schaefers/workbench'

export type Row = Record<string, unknown>

// --- the RPC contract between the server part and the TUIs (JSON Schema; data only)
const STR = { type: 'string' } as const
export const Consent = {
  id: 'workbench-consent',
  methods: {
    // a TUI made the form (or found it made): the server part waits for its answer from here
    shown: {
      input: { type: 'object', properties: { formID: STR }, required: ['formID'], additionalProperties: false },
      output: { type: 'object', properties: { ok: { type: 'boolean' } }, required: ['ok'], additionalProperties: false },
    },
  },
  events: {
    ask: {
      schema: {
        type: 'object',
        properties: { sessionID: STR, formID: STR, title: STR, question: STR, yes: STR, no: STR, always: STR },
        required: ['sessionID', 'formID', 'title', 'question', 'yes', 'no'],
        additionalProperties: false,
      },
    },
    // the ask is over unanswered (no TUI in time, the call stopped): a late TUI's form goes
    close: {
      schema: {
        type: 'object', properties: { sessionID: STR, formID: STR, message: STR },
        required: ['sessionID', 'formID', 'message'], additionalProperties: false,
      },
    },
  },
} as const

export interface Ask {
  readonly sessionID: string
  readonly formID: string
  readonly title: string
  readonly question: string
  readonly yes: string
  readonly no: string
  readonly always?: string  // the third answer, "…, and don't ask again" (#1720): absent, two answers
}

// The form's one field: the question (its description, as OpenCode's question tool puts one), and
// the answers as options, no free text: yes, no, and with `always` the way to stop the ask (#1720)
export const ANSWER = 'answer'
export function formFields(a: Pick<Ask, 'question' | 'yes' | 'no' | 'always'>) {
  return [{
    key: ANSWER, type: 'string' as const, description: a.question, required: true, custom: false,
    options: [{ value: 'yes', label: a.yes }, { value: 'no', label: a.no },
      ...(a.always ? [{ value: 'always', label: a.always }] : [])],
  }]
}

// --- the part of OpenCode's server plugin context this uses (plugin/src/promise/plugin.ts
// `Context`: rpc.ts, event.ts, tool.ts, permission.ts, session.ts there)
export interface OcEvent { readonly type: string; readonly data?: Row }
export interface ConsentContext {
  readonly options: ServerContext['options']
  readonly location?: { readonly directory?: string }
  readonly rpc: {
    register(definition: typeof Consent, handlers: { shown: (input: unknown) => Promise<unknown> }):
      Promise<{ dispose(): Promise<void>; events: { emit(name: string, data: Row): Promise<void> } }>
  }
  readonly event: { subscribe(options?: { types?: string[] }): AsyncIterable<OcEvent> }
  readonly session: { get(input: { sessionID: string }): Promise<{ location?: { directory?: string }; subpath?: string; parentID?: string }> }
  readonly tool: {
    transform(cb: (editor: ToolEditor) => void): Promise<unknown>
    hook(name: 'execute.before', cb: (e: Before) => unknown): Promise<unknown>
  }
  readonly permission: { hook(name: 'evaluate', cb: (e: Evaluation) => unknown): Promise<unknown> }
}
export interface ToolEditor {
  namespace(ns: { name: string; description: string }): void
  add(tool: {
    name: string; description: string; input: object; options?: Row
    execute(input: unknown, context: { sessionID: string; signal?: AbortSignal }): Promise<{ content: string }>
  }): void
}
// plugin/src/promise/permission.ts `PermissionEvaluation`: `effect` and `message` are the hook's to set
export interface Evaluation {
  readonly sessionID: string
  readonly action: string
  readonly resources: ReadonlyArray<string>
  readonly metadata?: Row
  readonly source?: { readonly type?: string; readonly id?: string }  // the tool call that asks
  effect: string
  message?: string
}
// plugin/src/promise/tool.ts's `execute.before`: `id`, the call's (a permission's `source.id`)
export interface Before {
  readonly tool: string; readonly sessionID: string; readonly id?: string; readonly input: unknown
  readonly info?: { readonly name?: string; readonly options?: { readonly namespace?: string } } // the tool's (an MCP server's namespace)
}
// a shell call execute.before saw: its line and its workdir, for the permission hook's walk
interface ShellCall { readonly session: string; readonly command: string; readonly workdir: string }
export const CALLS_KEPT = 64

// --- asking: one form per gated call
export type Answer = 'yes' | 'no' | 'none' | 'always'
type Waiter = { shown: (ok: boolean) => void; answer: (a: Answer) => void; sessionID: string }

// The forms waiting, one map per server process (globalThis, as chat.ts's and notices.ts's lanes):
// OpenCode's background service sets the plugin up once per location, and the TUI's `shown` and the
// bus's reply landed on another location's instance than the one that asked, so every form failed
// closed with "no OpenCode window is open" (#1486, 2026-11-26). Any instance's `shown` and reply now
// reach any instance's form: ids are unique, a reply still checks its session, resolving twice is
// nothing, and an instance's dispose leaves the map (each ask takes out only its own form).
const WAITING = '__workbenchConsentWaiting'
export function waiters(): Map<string, Waiter> {
  const g = globalThis as Record<string, unknown>
  return (g[WAITING] ??= new Map<string, Waiter>()) as Map<string, Waiter>
}

export class Asker {
  private waiting = waiters()
  constructor(private emit: (name: 'ask' | 'close', data: Row) => Promise<void>, private shownMs = SHOWN_MS) {}

  // the TUI's `shown`
  shown(formID: string): boolean {
    const w = this.waiting.get(formID)
    w?.shown(true)
    return !!w
  }

  // form.replied / form.cancelled, from OpenCode's bus
  event(ev: OcEvent): void {
    const id = String(ev.data?.id ?? '')
    const w = this.waiting.get(id)
    if (!w || String(ev.data?.sessionID ?? '') !== w.sessionID) return
    if (ev.type === 'form.replied') {
      const answer = (ev.data?.answer as Row | undefined)?.[ANSWER]
      w.answer(answer === 'yes' ? 'yes' : answer === 'always' ? 'always' : 'no')
    } else if (ev.type === 'form.cancelled') w.answer('no')
  }

  // The user's answer in a form of the session: `none` when no TUI showed it in time (nothing
  // asked them: the caller fails closed), `no` on their no, a dismissal or the call stopped
  async ask(sessionID: string, q: { title: string; question: string; yes: string; no: string; always?: string },
            signal?: AbortSignal): Promise<Answer> {
    const formID = `frm_workbench${Date.now().toString(36)}${Math.random().toString(36).slice(2, 10)}`
    let shown!: (ok: boolean) => void, answer!: (a: Answer) => void
    const isShown = new Promise<boolean>(r => { shown = r })
    const answered = new Promise<Answer>(r => { answer = r })
    this.waiting.set(formID, { shown, answer, sessionID })
    const close = (message: string) => this.emit('close', { sessionID, formID, message }).catch(() => {})
    const stop = new Promise<'stopped'>(r => {
      if (signal?.aborted) r('stopped')
      signal?.addEventListener?.('abort', () => r('stopped'))
    })
    try {
      try {
        await this.emit('ask', { sessionID, formID, ...q })
      } catch {
        return 'none'
      }
      let timer: unknown
      const late = new Promise<boolean>(r => { timer = setTimeout(() => r(false), this.shownMs) })
      const got = await Promise.race([isShown, late, stop])
      clearTimeout(timer)
      if (got !== true) {
        await close(got === 'stopped' ? 'the call was stopped' : 'no answer: nothing was changed')
        return got === 'stopped' ? 'no' : 'none'
      }
      const a = await Promise.race([answered, stop])
      if (a === 'stopped') {
        await close('the call was stopped')
        return 'no'
      }
      return a
    } finally {
      this.waiting.delete(formID)
    }
  }
}

// --- running wb, as the session that asked (OPENCODE_SESSION_ID), in its directory
export interface Ran { readonly code: number; readonly out: string; readonly err: string }
export type Run = (args: string[], opts: { session: string; cwd?: string; timeout?: number; input?: string }) => Promise<Ran>

export function runner(options: ServerContext['options'], base: Env = process.env): Run {
  return (args, opts) => new Promise(done => {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(wbEnv(options, base))) if (typeof v === 'string') env[k] = v
    // never Claude Code's, nor an agent's: the call is this session's, and wb gates it as its
    for (const k of ['CLAUDECODE', 'CLAUDE_PID', 'CLAUDE_CODE_SESSION_ID', 'WB_TASK']) delete env[k]
    env.OPENCODE_SESSION_ID = opts.session
    const child = execFile(findWb(options, env).wb, args,
      { env, cwd: opts.cwd, timeout: opts.timeout ?? RUN_MS, maxBuffer: 1 << 22 },
      (e, stdout, stderr) => done({
        code: e ? (typeof e.code === 'number' ? e.code : 1) : 0, out: String(stdout ?? ''),
        err: String(stderr ?? '') || (e && typeof e.code !== 'number' ? String(e.message) : ''),
      }))
    // a typed start's spec (`--spec -`, tools.ts), else closed
    ;(child.stdin as { end(data?: string): void } | null | undefined)?.end(opts.input ?? '')
  })
}

// The approval wb takes for this session's call (store.approval_name: `<stem>.<session>.json`),
// written whole (a temporary file renamed over it), `at` now
export function writeApproval(home: string, name: 'route-ok.json' | 'send-ok.json' | 'upstream-ok.json', session: string,
                              approval: Row, now = Date.now()): string {
  if (!SESSION_RE.test(session)) throw new Error(`workbench: not changed: ${session} is no session id wb takes`)
  const file = join(home, name.replace(/\.json$/, `.${session}.json`))
  mkdirSync(home, { recursive: true })
  const tmp = `${file}.${Math.random().toString(36).slice(2)}.tmp`
  writeFileSync(tmp, JSON.stringify({ ...approval, at: now / 1000 }))
  renameSync(tmp, file)
  return file
}

// --- the words the model reads after a form
export const NOT_CHANGED = 'workbench: not changed: the user did not approve it in the form. Tell them it was ' +
  'not changed; ask again only if they ask for it.'
export const CANT_SHOW = (why: string) => `workbench: not sent: the form can't show what it sends (${why}). ` +
  'Name the body file and the title as they are, so the user sees both.'

const quoted = (w: string) => /^[\w@%+=:,./-]+$/.test(w) ? w : `'${w.replace(/'/g, `'\\''`)}'`
const line = (args: ReadonlyArray<string>) => args.map(quoted).join(' ')
const said = (r: Ran) => (r.out + (r.code ? r.err : '')).trim() || (r.code ? `exit ${r.code}` : 'done')

// wb's answer to the model: its output, or for a refusal an error with it (the call failed)
function answer(r: Ran): { content: string } {
  if (r.code) throw new Error(said(r))
  return { content: said(r) }
}

// a dry run's gated change, or null (a GPU pin, nothing gated, or wb refuses it: the real call says
// why); with wb's own Asking first verdict (`ask`, its `why`) and `topics` when it gives them
export interface Gated { change: string; approval: Row; ask?: boolean; gate?: boolean; why?: string; asks?: string; topics?: string[] }
export function gatedChange(r: Ran): Gated | null {
  if (r.code) return null
  try {
    const q = JSON.parse(r.out)
    if (!((q?.gate || q?.ask) && typeof q.change === 'string' && q.change && q.approval && typeof q.approval === 'object')) return null
    const ask = typeof q.ask === 'boolean' ? q.ask : typeof q.gate === 'boolean' ? q.gate : undefined
    const why = typeof q.why === 'string' ? q.why : typeof q.asks === 'string' ? q.asks : undefined
    return { change: q.change, approval: q.approval,
      ...(ask !== undefined ? { ask } : {}),
      ...(typeof q.gate === 'boolean' ? { gate: q.gate } : {}),
      ...(why !== undefined ? { why } : {}),
      ...(typeof q.asks === 'string' ? { asks: q.asks } : {}),
      ...(Array.isArray(q.topics) && q.topics.length ? { topics: q.topics.map(String) } : {}) }
  } catch {
    return null
  }
}

export const ROUTE_ASK = { yes: 'Allow', no: "Don't" }
// every remaining ask offers the way to stop it (#1720): the user's line in How you work
export const ALLOW_ALWAYS = "Allow, and don't ask again"

// --- Asking first (#1720, the owner, 2026-12-03: never more annoying than a default Claude Code
// session): `wb studio asks --json`, every topic's {ask, why}, the one verdict every gate reads
// (studio.asks). null when wb can't say (an older wb): the gates then ask as before
export type Verdicts = Record<string, { ask: boolean; why: string }>
export function parseVerdicts(out: string): Verdicts | null {
  try {
    const doc = JSON.parse(out)
    return doc && typeof doc === 'object' && Object.values(doc).every((v: any) => typeof v?.ask === 'boolean') ? doc : null
  } catch {
    return null
  }
}
// Whether the user is asked before ``topics`` (any of them), the ones that ask, and whether wb said
// (`known`: no "don't ask again" otherwise). wb's own `ask` on the dry run, when it gives one, wins
// (its verdict holds the change's cost, the paid limit). Asked by wb's alone, no topic's verdict
// asking (a request over the user's paid limit), nothing is known to stop: "don't ask again" would
// write no line, and a `never ask: spend` would waive the limit they set (the hosts' review, 2026-12-03)
export function askedFor(all: Verdicts | null, topics: string[], q?: Pick<Gated, 'ask' | 'gate'>): { ask: boolean; topics: string[]; known: boolean } {
  const got = all ? topics.filter(t => all[t]) : []
  const qAsk = typeof q?.ask === 'boolean' ? q.ask : typeof q?.gate === 'boolean' ? q.gate : undefined
  const ask = qAsk !== undefined ? qAsk : !got.length || got.some(t => all![t]!.ask)
  const asking = got.filter(t => all![t]!.ask)
  return { ask, topics: asking, known: got.length > 0 && (!ask || asking.length > 0) }
}
// A dry run's topics: wb's own, else a start's spending (an API model), a route's and a role's
// Settings row roles
export const topicsOf = (dry: ReadonlyArray<string>, q: Pick<Gated, 'topics'>) =>
  q.topics ?? (dry.includes('--start') ? ['spend'] : ['roles'])
// While the user is away, nothing asked waits on them (#1720): one line in the web chat, and the
// driver goes on with the rest
export const WAITING_YES = (what: string) => `workbench: not done: the user is away, and they asked to be asked ` +
  `first about this (Asking first), so nothing waits on it: "${what}". The web chat has the line already; go on ` +
  'with the rest of the work, and ask again once they are back at the terminal.'
export const CONSENT_WAITING: string = SAY['refusal.consent']  // the story's (#1355), the mod's words
// "don't ask me about this again": `wb studio ask <topic> never`, the click quoted
export async function neverAsk(d: Pick<Deps, 'run'>, owner: string, topics: string[], label: string, about: string): Promise<string> {
  const said: string[] = []
  for (const t of topics) {
    const r = await d.run(['studio', 'ask', t, 'never', `--said=${label}, in the workbench form: ${about}`], { session: owner, timeout: RUN_MS })
    said.push(r.code ? `not remembered: ${(r.out + r.err).trim()}` : r.out.trim().split('\n')[0] ?? '')
  }
  return said.filter(Boolean).join('\n')
}

export interface Deps {
  readonly run: Run
  // git in a directory (the send's personal-patch line): its stdout, '' when it fails
  readonly git: (args: string[], cwd: string) => Promise<string>
  readonly asker: Pick<Asker, 'ask'>
  readonly home: () => string
  readonly dir: (session: string) => Promise<string>
  // the session wb runs the call as, and whose approval it takes: the root (tools.ts sessionRoots,
  // #1477); the form still shows in the session that asked
  readonly root?: (session: string) => Promise<string>
  readonly read: (path: string) => string | undefined
  readonly now?: () => number
  // Posting to GitHub's mode in upstream.json (gates.ts upstreamMode), the file's alone: the send
  // reads it as wb does, with Asking first's `github` verdict over it (postingMode, #1763)
  readonly mode?: () => string
  // Asking first's verdicts (`wb studio asks --json` as the session), null when wb can't say
  readonly asks?: (session: string) => Promise<Verdicts | null>
  // whether the user is away (wb's chat.away for the session), and the web chat's one line then
  readonly away?: (session: string) => Promise<boolean>
  readonly chat?: (session: string, text: string) => Promise<void>
}

// One gated wb call: its dry run, and on a gated change Asking first's verdict (#1720): not asked,
// it runs at once and wb's change line is the answer; asked, the form (or, the user away, one line
// in the web chat and a refusal that waits on nothing), the approval, the call
async function gated(d: Deps, session: string, signal: AbortSignal | undefined, dry: string[] | null,
                     real: string[], what: string, timeout = RUN_MS, input?: string): Promise<{ content: string }> {
  const cwd = await d.dir(session)
  const owner = d.root ? await d.root(session) : session
  const q = dry && gatedChange(await d.run(dry, { session: owner, cwd, timeout: DRY_MS }))
  let remember = ''
  if (q) {
    const v = askedFor(d.asks ? await d.asks(owner) : null, topicsOf(dry!, q), q)
    if (!v.ask) return answer(await d.run(real, { session: owner, cwd, timeout, input }))
    if (d.away && await d.away(owner)) {
      await d.chat?.(owner, `${CONSENT_WAITING} ${q.change}`)
      throw new Error(WAITING_YES(q.change))
    }
    const a = await d.asker.ask(session, { title: 'Workbench', question: q.change, ...ROUTE_ASK,
      ...(v.known ? { always: ALLOW_ALWAYS } : {}) }, signal)
    if (a === 'none') throw new Error(NO_FORM(what, `wb ${line(real)}`))
    if (a === 'no') throw new Error(NOT_CHANGED)
    writeApproval(d.home(), 'route-ok.json', owner, q.approval, d.now?.())
    if (a === 'always') remember = await neverAsk(d, owner, v.topics, ALLOW_ALWAYS, q.change)
  }
  const done = answer(await d.run(real, { session: owner, cwd, timeout, input }))
  return remember ? { content: `${done.content}\n${remember}` } : done
}

const argsOf = (input: unknown): string[] => {
  const a = (input as Row | undefined)?.args
  return Array.isArray(a) ? a.map(String) : []
}
const ARGS = (what: string) => ({
  type: 'object',
  properties: { args: { type: 'array', items: { type: 'string' }, description: what } },
  required: ['args'],
  additionalProperties: false,
})

export function tools(d: Deps) {
  const opts = { namespace: NAMESPACE, codemode: false }
  return [
    {
      name: 'route',
      description: 'Show or change the roles (wb route): which model each kind of work goes to, the day cap, ' +
        'the Agents switch. Change a role only when the user asks; their words are the yes. A change applies at ' +
        'once and wb says it in one line, unless the user asked to be asked first (`wb studio asks`): then a ' +
        'form asks them, and it applies only on their yes.',
      input: ARGS('wb route\'s arguments, as on its command line (none: show the roles)'),
      options: opts,
      execute: async (input: unknown, ctx: { sessionID: string; signal?: AbortSignal }) => {
        const args = argsOf(input)
        return gated(d, ctx.sessionID, ctx.signal, ['route', '--dry-run', '--json', ...args], ['route', ...args],
          'not changed')
      },
    },
    {
      name: 'start',
      description: 'Start a delegated task (wb start): the spec, the repo, the role and the acceptance test ' +
        'by name, any other flag in `args`. It returns at once; a detached runner does the work. On an API ' +
        'model it asks the user in a form first only when they asked to be asked about spending (`wb studio ' +
        'asks`); otherwise it starts at once.',
      input: START_INPUT,
      options: opts,
      execute: async (input: unknown, ctx: { sessionID: string; signal?: AbortSignal }) => {
        // the typed fields (tools.ts, #1335), the spec on stdin; `{args}` alone is the argv as it is
        const { args, stdin } = startCall(input)
        // any abbreviation of --model (wb start's parser takes one), as the kernel's `start` gate
        const dry = args.some(a => a.startsWith('--m')) ? ['route', '--dry-run', '--json', '--start', ...args] : null
        return gated(d, ctx.sessionID, ctx.signal, dry, ['start', ...args], 'not started', RUN_MS, stdin)
      },
    },
    {
      name: 'settings_set',
      description: 'Set one Settings row (wb settings set <key> <value>), when the user asks. A row that changes ' +
        'a role asks the user in a form first only when they asked to be asked (`wb studio asks`); the others ' +
        'apply at once. busy and undo-<role> need the user\'s words (`said`); a role\'s rows take them.',
      input: {
        type: 'object',
        properties: {
          key: { type: 'string' }, value: { type: 'string' },
          // #1733's second review: busy and an Undo run on the user's words, which this tool couldn't pass
          said: { type: 'string', description: 'the user\'s words asking for it (wb settings set --said)' },
        },
        required: ['key', 'value'], additionalProperties: false,
      },
      options: opts,
      execute: async (input: unknown, ctx: { sessionID: string; signal?: AbortSignal }) => {
        const key = String((input as Row)?.key ?? ''), value = String((input as Row)?.value ?? '')
        const said = (input as Row)?.said
        const words = typeof said === 'string' && said.trim() ? ['--said', said] : []
        return gated(d, ctx.sessionID, ctx.signal, ['settings', 'set', key, value, ...words, '--dry-run', '--json'],
          ['settings', 'set', key, value, ...words], 'not changed')
      },
    },
    {
      name: 'patch_send',
      description: 'Send a patch wb patch upstream prepared to GitHub (wb patch send): a fork, a push and a ' +
        'pull request, public. It shows the user the title and the body and sends only on their yes.',
      input: {
        type: 'object',
        properties: {
          slug: { type: 'string' }, title: { type: 'string' },
          body_file: { type: 'string', description: 'the pull request\'s body, a file filled in from the template' },
          draft: { type: 'boolean' }, anyway: { type: 'boolean' },
        },
        required: ['slug', 'title', 'body_file'], additionalProperties: false,
      },
      options: opts,
      execute: async (input: unknown, ctx: { sessionID: string; signal?: AbortSignal }) =>
        send(d, ctx.sessionID, (input ?? {}) as Row, ctx.signal),
    },
  ]
}

// Posting to GitHub's mode for a send, as wb reads it: the file's, Asking first's `github` verdict over it
async function sendMode(d: Pick<Deps, 'mode' | 'asks'>, session: string): Promise<string> {
  const m = d.mode ? d.mode() : 'ask'
  if (m === 'never' || !d.asks) return m
  return postingMode(m, (await d.asks(session).catch(() => null))?.github?.ask ?? null)
}

async function send(d: Deps, session: string, input: Row, signal?: AbortSignal): Promise<{ content: string }> {
  const slug = String(input.slug ?? ''), title = String(input.title ?? '')
  const draft = !!input.draft, anyway = !!input.anyway
  const cwd = await d.dir(session)
  const raw = String(input.body_file ?? '')
  if (!slug || !title || !raw) throw new Error(CANT_SHOW(!slug ? 'no slug' : !title ? 'no title' : 'no body file'))
  const file = isAbsolute(raw) ? raw : resolve(cwd, raw)
  const body = d.read(file)
  if (body === undefined) throw new Error(CANT_SHOW(`can't read ${file}`))
  const real = ['patch', 'send', slug, '--title', title, '--body-file', file, ...(draft ? ['--draft'] : []),
    ...(anyway ? ['--anyway'] : [])]
  const lines = body.split('\n')
  const shown = lines.slice(0, BODY_LINES).join('\n') + (lines.length > BODY_LINES ? '\n…' : '')
  // Posting to GitHub (upstream.py): only `ask` asks per send; otherwise wb patch send queues it
  // (daily), keeps it local (never) or sends it (auto) by itself, never a form mid-work. The mode as
  // wb reads it (upstream.effective_mode): the file's alone sent an "always ask: github" line over
  // Automatic to wb with no form, and wb refused it, asking nobody (#1763, 2026-12-04)
  const owner0 = d.root ? await d.root(session) : session
  if (d.mode && await sendMode(d, owner0) !== 'ask') return answer(await d.run(real, { session: owner0, cwd, timeout: SEND_MS }))
  const upstream = upstreamOf(d.read(join(d.home(), 'patches.json')))
  const mine = /^[a-z0-9][a-z0-9-]*$/.test(slug) && await personal(d, join(d.home(), 'upstream', slug))
  const question = `The driver wants to send this to GitHub (${upstream}), publicly: wb ${line(real)}\n\n` +
    `${mine ? 'A personal patch: a commit\'s Scope trailer is me.\n\n' : ''}Title: ${title}\n\nBody:\n${shown}\n\nSend it?`
  // away, no form nobody watches (#1720): the outbox's way, as the mod's askToSend
  if (d.away && await d.away(owner0)) throw new Error(UPSTREAM_AWAY)
  const a = await d.asker.ask(session, { title: 'Workbench', question, ...SEND_ASK, always: SEND_ALWAYS }, signal)
  if (a === 'none') throw new Error(NO_FORM('not sent', `wb ${line(real)}`))
  if (a === 'no') throw new Error(NOT_SENT)
  const owner = d.root ? await d.root(session) : session
  writeApproval(d.home(), 'send-ok.json', owner,
    { slug, title, body_file: file, body, draft, anyway }, d.now?.())
  // "don't ask again": the user's "never ask: github" (Posting to GitHub's Automatic), after the yes
  const remember = a === 'always' ? await neverAsk(d, owner, ['github'], SEND_ALWAYS, `wb patch send ${slug}: ${title}`) : ''
  const done = answer(await d.run(real, { session: owner, cwd, timeout: SEND_MS }))
  return remember ? { content: `${done.content}\n${remember}` } : done
}

// patches.json's upstream (wb patch's), else this repository's home
export function upstreamOf(text: string | undefined): string {
  try {
    const up = JSON.parse(text ?? '').upstream
    return typeof up === 'string' && up.trim() ? up.trim() : UPSTREAM
  } catch {
    return UPSTREAM
  }
}

// A personal patch (a commit's `Scope: me` trailer, which wb patch send refused unless --anyway
// before #1322): said in the question, as the mod's `personal` says it, from the worktree's commits
// no remote-tracking ref has; without git's answer, no line
async function personal(d: Deps, wt: string): Promise<boolean> {
  const out = await d.git(['log', '--format=%(trailers:key=Scope,valueonly,separator=%x2C)', 'HEAD', '--not',
    '--remotes', '--'], wt)
  return out.split(/[\n,]/).some(x => x.trim().toLowerCase() === 'me')
}

// --- the gates on OpenCode's permission hook and execute.before

export interface GateDeps {
  readonly places: () => Places
  readonly dir: (session: string) => Promise<string>
  readonly read: (path: string) => string | undefined
  readonly write: (path: string, text: string) => void
  readonly real: (path: string) => string
  readonly classify: Classify | undefined
  readonly coding: Coding | undefined
  readonly dry: (args: ReadonlyArray<string>, cwd: string, session: string) => Promise<boolean>
  readonly asker: Pick<Asker, 'ask'>
  readonly allow: (task: string, session: string) => Promise<boolean>
  readonly now?: () => number
  readonly asks?: (session: string) => Promise<Verdicts | null>  // Asking first's (Deps.asks)
  readonly away?: (session: string) => Promise<boolean>
  readonly chat?: (session: string, text: string) => Promise<void>
  readonly never?: (session: string, topics: string[], label: string, about: string) => Promise<string>
}

export const CODING_ASK = { yes: 'Allow', no: "Don't", always: ALLOW_ALWAYS }
export const LOCAL_ASK = { yes: 'Let API models see it', no: "Don't" }
export const LOCAL_QUESTION = 'Let API models see this repo? Its code then goes to the API providers your roles name ' +
  "(commands.json's local_only, which keeps them off it, is lifted)."

export const CODING_SAID = 'Allow, in the workbench form'
export const NO_KERNEL = (task: string) => `workbench: not edited: ${task}'s coding gate can't be read here (the ` +
  'plugin was installed without mod/hooks/core.ts beside it), and the user\'s coding choice keeps it closed. ' +
  'Run bin/wb setup --opencode in a Workbench clone, or the user lets it through with wb coding allow.'

export class Gates {
  private asking = new Map<string, Promise<string>>() // one form per task at a time: its answer shared
  private calls = new Map<string, ShellCall>()        // the last CALLS_KEPT shell calls, by call id
  constructor(private d: GateDeps) {}

  // The shell call a permission asks for: by its call id, else (a Code Mode program's call, whose
  // permission names the program's) the session's newest whose line holds every resource
  private call(e: Evaluation): ShellCall | undefined {
    const byId = e.source?.id ? this.calls.get(e.source.id) : undefined
    if (byId?.session === e.sessionID) return byId
    return [...this.calls.values()].reverse()
      .find(c => c.session === e.sessionID && e.resources.every(r => c.command.includes(r)))
  }

  // OpenCode's permission hook: a deny sets `effect` and the words the model reads
  async evaluate(e: Evaluation): Promise<void> {
    if (e.effect === 'deny') return
    const why = await this.refusal(e).catch(() => '')
    if (why) {
      e.effect = 'deny'
      e.message = why
    }
  }

  async refusal(e: Evaluation): Promise<string> {
    const key = await this.keyRefusal(e)
    if (key) return key
    if (e.action === 'shell') {
      // a line OpenCode couldn't scan (metadata.reason) is one text: wb's own refusal guards it
      if (e.metadata?.reason !== undefined || !this.d.classify) return ''
      // most calls: no parse. upstream-repos names the tracked clones' record, whose removal (rm,
      // unlink, shred, truncate: shellRefusal's removedBy) this skipped, so the check never ran (#1782,
      // 2026-12-04: rm "$WB_HOME/upstream-repos.json" untracked every clone, the gate with them)
      if (!e.resources.some(r => /\b(?:wb|workbench|route|start|settings|patch|-ok)\b|routes\.json|upstream-repos|>|\btee\b|\bcp\b|\bmv\b|\bdd\b|\binstall\b|\bln\b|\brsync\b/.test(r))) return ''
      const session = await this.d.dir(e.sessionID)
      const p = this.d.places()
      // the call's own line and workdir (OpenCode tells the model to set workdir over a cd): the
      // cds its scan dropped put back, the commands run from workdir
      const call = this.call(e)
      const dir = call?.workdir ? wordPath(call.workdir, session, p) : session
      const commands = (call ? lineCommands(call.command, e.resources) : e.resources).map(r => simpleWords(r))
      return shellRefusal(commands, dir, p, this.d.classify,
        (args, cwd) => this.d.dry(args, cwd || session, e.sessionID), this.d.real,
        () => sendMode({ mode: () => upstreamMode(this.d.read(upstreamFile(p))), asks: this.d.asks }, e.sessionID))
    }
    if (e.action !== 'edit') return ''
    const dir = await this.d.dir(e.sessionID)
    const p = this.d.places()
    for (const r of e.resources) {
      const abs = isAbsolute(r) ? r : resolve(dir, r)
      const kind = guarded(abs, p, this.d.real)
      if (kind === 'routes') return ROUTES_EDIT
      if (kind === 'approval') return APPROVAL_OWN(abs.slice(abs.lastIndexOf('/') + 1))
      if (kind === 'upstream') return UPSTREAM_OWN
      const why = await this.coding(abs, p, e.sessionID)
      if (why) return why
    }
    return ''
  }

  // The web app's key (#1707, gates.ts's chatKeyUse): a shell line that reads, prints or sends it,
  // or any tool's permission on its path (a read, an edit); a line OpenCode couldn't scan too
  private async keyRefusal(e: Evaluation): Promise<string> {
    const p = this.d.places()
    const file = chatKeyFile(p)
    const session = await this.d.dir(e.sessionID)
    if (e.action === 'shell') {
      const call = this.call(e)
      const line = call?.command ?? e.resources.join('\n')
      const cwd = call?.workdir ? wordPath(call.workdir, session, p) : session
      return this.keyLine(line, call ? lineCommands(call.command, e.resources) : [...e.resources], cwd) ? CHAT_KEY_OWN : ''
    }
    if (e.action === 'external_directory') return '' // `<dir>/*`: routes.json's directory is the key's too
    return e.resources.some(r => this.isKey(expandPath(r, { HOME: p.user }, session), file, false)) ? CHAT_KEY_OWN : ''
  }

  private keyLine(line: string, commands: ReadonlyArray<string>, cwd: string): boolean {
    const p = this.d.places()
    const file = chatKeyFile(p)
    if (!/chat|server|token|bearer|wbu-/i.test(line) && !line.includes(basename(file))) return false // most calls: no parse
    return chatKeyUse(line, commands.map(c => simpleWords(c).words), { file, home: p.user, cwd, port: chatPort(p.home, this.d.read) })
  }

  // ``abs`` is the key, by its path or its real path; ``orDir``: its directory too (a grep reads it there)
  private isKey(abs: string, file: string, orDir: boolean): boolean {
    return abs === file || (orDir && abs === dirname(file)) || this.d.real(abs) === this.d.real(file)
      || abs === join(dirname(file), AGENTS_FILE) // the tokens' hashes (#1724): a write would make one
      || this.inTokensDir(abs)
  }

  // ``abs`` is in (or is) ~/.workbench-tokens, where the Connect page keeps clients' tokens (#1724)
  private inTokensDir(abs: string): boolean {
    const dir = join(this.d.places().user, TOKENS_DIR)
    return abs === dir || abs.startsWith(`${dir}/`)
  }

  // The coding gate for an edit of ``abs``: '' to let it through
  async coding(abs: string, p: Places, session: string): Promise<string> {
    const task = taskOfPath(abs, p.home) || taskOfPath(this.d.real(abs), this.d.real(p.home))
    if (!task || !existsTask(this.d.read, p.home, task)) return ''
    // none chosen is Asking first's `coding` verdict, as cli.coding_mode reads it (#1720): "Ask me
    // first" at careful, or with "always ask: coding" in How you work; a choice the verdict
    // contradicts is the user's line over it, which wins (studio.row_as_read, #1758)
    const chosen = codingMode(this.d.read(join(p.home, 'coding.json')), true)
    const v = (this.d.asks ? await this.d.asks(session) : null)?.coding
    const mode = !v || (chosen && (chosen !== 'decide') === v.ask) ? chosen || 'decide' : v.ask ? 'ask' : 'decide'
    if (mode === 'decide') return ''
    if (!this.d.coding) return NO_KERNEL(task)
    const file = join(p.home, 'tasks', task, 'coding.json')
    const allowed = allowances(this.d.read(file))
    const { verdict, open } = this.d.coding({
      mode, allowed: allowed.map(x => ({ used: !!x.used, when: !!x.when, started: !!x.started })),
    })
    if (verdict === 'start') {
      // a one-task exception (#94) is under way from its first edit: the next hand-back spends it
      allowed[open]!.started = (this.d.now?.() ?? Date.now()) / 1000
      try { this.d.write(file, JSON.stringify({ allowed })) } catch { /* the edit goes on */ }
      return ''
    }
    if (verdict === 'pass') return ''
    if (verdict === 'ask') {
      const key = `${session}\0${task}`
      let pending = this.asking.get(key)
      if (!pending) {
        pending = this.askCoding(task, session).finally(() => this.asking.delete(key))
        this.asking.set(key, pending)
      }
      return pending
    }
    return ONLY(task)
  }

  private async askCoding(task: string, session: string): Promise<string> {
    const question = `Let the driver edit ${task}'s code now?`
    if (this.d.away && await this.d.away(session)) { // nothing waits on a user who is away (#1720)
      await this.d.chat?.(session, `${CONSENT_WAITING} ${question}`)
      return WAITING_YES(question)
    }
    const a = await this.d.asker.ask(session, { title: 'Workbench', question, ...CODING_ASK })
    if (a === 'none') return NO_FORM('not edited', `wb coding allow ${task}`)
    if (a === 'no') return NOT_EDITED(task)
    // "don't ask again": the user's "never ask: coding", written through as Let it decide
    if (a === 'always' && this.d.never) {
      await this.d.never(session, ['coding'], ALLOW_ALWAYS, question)
      return ''
    }
    return (await this.d.allow(task, session)) ? '' : NOT_EDITED(task)
  }

  // A local_only lift (#1720, the owner, 2026-12-03: refused, the user had to hand-edit the file
  // they had just asked about): one form, the user's click the yes; never a How you work line (a
  // privacy setting the user made, never waived by a level), and never while they are away
  private async lift(why: string, session: string): Promise<string> {
    if (this.d.away && await this.d.away(session)) { // the web chat's one line, as the mod's consentAnswer
      await this.d.chat?.(session, `${CONSENT_WAITING} ${LOCAL_QUESTION}`)
      return `${why} The user is away, so nobody was asked.`
    }
    const a = await this.d.asker.ask(session, { title: 'Workbench', question: LOCAL_QUESTION, ...LOCAL_ASK })
    return a === 'yes' ? '' : a === 'none' ? `${why} No OpenCode window is open to ask the user in.` : why
  }

  // execute.before: a shell call's line and workdir kept for the permission hook that follows it
  // (it hands the hook only the simple commands its scan kept); an edit of commands.json that
  // lifts a repo's local_only refused (the permission hook sees only the path, never the text)
  async before(e: Before): Promise<void> {
    const input = (e.input ?? {}) as Row
    // the web app's key (#1707): the whole line here (a heredoc, `$(…)`: no scan), a read or a grep's path
    if ((e.tool === 'shell' || e.tool === 'bash') && typeof input.command === 'string') {
      const session = await this.d.dir(e.sessionID)
      const cwd = typeof input.workdir === 'string' ? wordPath(input.workdir, session, this.d.places()) : session
      if (this.keyLine(input.command, input.command.split(/&&|\|\||[;|&\n]/), cwd)) throw new Error(CHAT_KEY_OWN)
    }
    const named = String(input.path ?? input.filePath ?? '')
    if (named && ['read', 'grep', 'edit', 'write'].includes(e.tool)) {
      const p = this.d.places()
      if (this.isKey(expandPath(named, { HOME: p.user }, await this.d.dir(e.sessionID)), chatKeyFile(p), e.tool === 'grep')) throw new Error(CHAT_KEY_OWN)
    }
    if ((e.tool === 'shell' || e.tool === 'bash') && e.id && typeof input.command === 'string') {
      this.calls.delete(e.id)
      this.calls.set(e.id, { session: e.sessionID, command: input.command,
        workdir: typeof input.workdir === 'string' ? input.workdir : '' })
      for (const k of this.calls.keys()) if (this.calls.size > CALLS_KEPT) this.calls.delete(k); else break
      return
    }
    if (e.tool !== 'edit' && e.tool !== 'write' && e.tool !== 'patch') return
    const p = this.d.places()
    const file = this.d.real(p.commands)
    const dir = await this.d.dir(e.sessionID)
    const at = (f: string) => this.d.real(isAbsolute(f) ? f : resolve(dir, f))
    const now = this.d.read(file)
    if (now === undefined) return
    let why = ''
    if (e.tool === 'patch') {
      const text = String(input.patchText ?? '')
      if (!patchFiles(text).some(f => at(f) === file)) return
      const deleted = [...text.matchAll(/^\*\*\* Delete File: (.+?)\s*$/gm)].some(m => at(m[1]!) === file)
      if (deleted) why = localOnlyRefusal(now, '')
      else {
        const { removed, added } = patchLines(text, file, at)
        why = localOnlyPatchRefusal(removed, added)
      }
    } else {
      // 2.3.2's and 2.4.1's edit and write name the file `path`; `filePath` is 1.x's, and an
      // OpenCode that still takes it is covered (the kernel-gates lane notes, #1314)
      if (at(String(input.path ?? input.filePath ?? '')) !== file) return
      const next = editedText(e.tool, input, now)
      if (next !== undefined) why = localOnlyRefusal(now, next)
    }
    if (why) why = await this.lift(why, e.sessionID)
    if (why) throw new Error(why)
  }
}

const existsTask = (read: GateDeps['read'], home: string, task: string) =>
  read(join(home, 'tasks', task, 'task.json')) !== undefined

// --- setup

const readText = (path: string): string | undefined => {
  try { return readFileSync(path, 'utf8') } catch { return undefined }
}
const realOf = (path: string): string => {
  try { return realpathSync(path) } catch { return path }
}
const writeText = (path: string, text: string) => {
  const tmp = `${path}.${Math.random().toString(36).slice(2)}.tmp`
  writeFileSync(tmp, text)
  renameSync(tmp, path)
}

// The kernel's membrane, when it is beside this directory (the Git install's files and a clone
// bring it; a copy of opencode-plugin/ alone doesn't): its gate classifier and coding gate
export async function kernelGates(): Promise<{ classify?: Classify; coding?: Coding }> {
  try {
    const core = await import('../mod/hooks/core.ts') as { gateOf: Classify; codingGate: Coding }
    return { classify: core.gateOf, coding: core.codingGate }
  } catch {
    return {}
  }
}

// The server part's consent gates: the tools, the RPC, the form events and the hooks at once.
// Nothing without the context's rpc, event, session, tool and permission domains (a server too
// old for them, a test's ctx).
export async function consent(ctx: ServerContext): Promise<(() => Promise<void>) | undefined> {
  const c = ctx as unknown as Partial<ConsentContext>
  if (!c.rpc || !c.event || !c.session || !c.tool || !c.permission) return undefined
  const run = runner(ctx.options)
  const env = () => wbEnv(ctx.options) as Env
  const place = () => places(env(), process.cwd())
  const dirs = new Map<string, string>()
  const sessions = c.session
  const dir = async (sessionID: string): Promise<string> => {
    const known = dirs.get(sessionID)
    if (known) return known
    let got = c.location?.directory ?? process.cwd()
    try {
      got = dirOfSession(await sessions.get({ sessionID })) ?? got
    } catch { /* the plugin's location */ }
    dirs.set(sessionID, got)
    return got
  }
  let asker: Asker | undefined
  const rpc = await c.rpc.register(Consent, {
    shown: async input => ({ ok: asker?.shown(String((input as Row | undefined)?.formID ?? '')) ?? false }),
  })
  asker = new Asker((name, data) => rpc.events.emit(name, data))
  // subscribed to the answers from setup on, before any ask
  const stream = c.event.subscribe({ types: ['form.replied', 'form.cancelled'] })[Symbol.asyncIterator]()
  let open = true
  void (async () => {
    while (open) {
      const next = await stream.next().catch(() => ({ done: true, value: undefined }))
      if (next.done) break
      asker?.event(next.value as OcEvent)
    }
  })()
  const k = await kernelGates()
  const git = (args: string[], cwd: string) => new Promise<string>(done => {
    const child = execFile('git', ['-C', cwd, ...args], { timeout: 5000, maxBuffer: 1 << 20 },
      (e, stdout) => done(e ? '' : String(stdout ?? '')))
    child.stdin?.end()
  })
  const root = sessionRoots({ session: sessions })
  // Asking first's verdicts (#1720), read again only when a file a verdict reads changed
  // (studio.ask_inputs: studio.json, How you work, upstream.json, coding.json)
  let verdicts: { key: string; got: Verdicts } | undefined
  const askFiles = () => {
    const e = env(), p = place()
    const studio = e.WB_STUDIO ? expandPath(e.WB_STUDIO, e, process.cwd()) : join(p.user, '.config', 'workbench', 'studio')
    return [join(studio, 'studio.json'), join(studio, 'how-you-work.md'), upstreamFile(p), join(p.home, 'coding.json')]
  }
  const asks = async (session: string): Promise<Verdicts | null> => {
    const key = askFiles().map(f => { const st = statSync(f, { throwIfNoEntry: false }); return st ? `${st.size}@${st.mtimeMs}` : '-' }).join('|')
    if (verdicts?.key === key) return verdicts.got
    const got = parseVerdicts((await run(['studio', 'asks', '--json'], { session, timeout: DRY_MS })).out)
    if (got) verdicts = { key, got }
    return got
  }
  // wb's chat.away for the session, only when chat/away.json has a time at all (upkeep.ts's away)
  const away = async (session: string): Promise<boolean> => {
    let at = 0
    try { at = Number(JSON.parse(readText(join(place().home, 'chat', 'away.json')) ?? '{}')?.at) || 0 } catch { /* none */ }
    if (!(at > 0)) return false
    const r = await run(['chat', 'away'], { session, timeout: DRY_MS })
    return r.code === 0 && r.out.trim() === 'away'
  }
  const chat = async (session: string, text: string) => {
    await run(['chat', 'reply', `--text=${text}`, '--to=user'], { session, timeout: DRY_MS })
  }
  const d: Deps = { run, git, asker, home: () => place().home, dir, root, read: readText,
    mode: () => upstreamMode(readText(upstreamFile(place()))),
    asks: async s => asks(await root(s)), away: async s => away(await root(s)), chat: async (s, t) => chat(await root(s), t) }
  await c.tool.transform(editor => {
    editor.namespace({ name: NAMESPACE, description: NAMESPACE_DESCRIPTION })
    for (const t of tools(d)) editor.add(t)
  })
  const gates = new Gates({
    places: place, dir, read: readText, write: writeText, real: realOf, classify: k.classify, coding: k.coding,
    asker, asks: d.asks, away: d.away, chat: d.chat,
    never: async (session, topics, label, about) => neverAsk(d, await root(session), topics, label, about),
    // a gated change whose topic Asking first asks about (#1720): only that one goes through the tool
    dry: async (args, cwd, session) => {
      const argv = args[0] === '--settings' ? ['settings', 'set', ...args.slice(1), '--dry-run', '--json']
        : ['route', '--dry-run', '--json', ...args]
      const owner = await root(session)
      const q = gatedChange(await run(argv, { session: owner, cwd: existsSync(cwd) ? cwd : undefined, timeout: DRY_MS }))
      return q !== null && askedFor(await asks(owner), topicsOf(argv, q), q).ask
    },
    allow: async (task, session) =>
      (await run(['coding', 'allow', task, `--said=${CODING_SAID}`], { session: await root(session), timeout: RUN_MS })).code === 0,
  })
  await c.permission.hook('evaluate', e => gates.evaluate(e))
  await c.tool.hook('execute.before', e => gates.before(e))
  // the sends upstream the mod's dialog holds: a gh write, a git push, a GitHub MCP write (#1296's
  // row 14, upstream.ts), asked in the same form. Imported here, as the kernel is: its line reader
  // (mod/hooks/shell.ts) sits beside the kernel, and a copy without it keeps the rest of the gates
  const up = await import('./upstream.ts').catch(() => undefined)
  if (up) {
    const origin = (cwd: string) => git(['remote', 'get-url', 'origin'], cwd)
    // gh's word on .permissions.push, never its token: upstream's maintainer is never asked (upstream.ts)
    const canPush = (slug: string) => new Promise<boolean>(done => {
      const child = execFile('gh', ['api', `repos/${slug}`, '--jq', '.permissions.push'], { timeout: 8000, maxBuffer: 1 << 16 },
        (e, stdout) => done(!e && String(stdout ?? '').trim() === 'true'))
      child.stdin?.end()
    })
    const wb = async (args: string[], session: string) => {
      const r = await run(args, { session: await root(session), timeout: SEND_MS })
      return { code: r.code, out: r.out }
    }
    const approve = async (session: string, ids: string[]) => { writeApproval(place().home, 'upstream-ok.json', await root(session), { ids }) }
    const list = (d: string) => { try { return readdirSync(d) } catch { return [] } } // ask mode's outbox form
    const remotes = (cwd: string) => git(['remote', '-v'], cwd)
    const upstream = new up.Upstream({ env, dir, read: readText, real: realOf, origin, remotes, asker, canPush, wb, approve, list,
      away: d.away, github: async s => { const v = (await d.asks!(s))?.github; return v ? v.ask : null } })
    await c.tool.hook('execute.before', e => upstream.before(e))
    // Posting to GitHub's daily form (ask mode's per-row one), at the user's typed prompt in the TUI
    // (never the web chat's, a subagent's or wb's own notices: deep.ts's usersWords)
    const hook = (c as { session?: { hook?: (name: string, f: (e: unknown) => unknown) => Promise<unknown> } }).session?.hook
    if (hook) {
      const { usersWords } = await import('./deep.ts')
      await hook('prompt', (e: any) => {
        if (!e?.sessionID || usersWords(e) === null || (e.metadata && Object.keys(e.metadata).length)) return
        void upstream.daily(e.sessionID)
      }).catch(() => {})
    }
  }
  return async () => {
    open = false
    await stream.return?.().catch(() => {})
    await rpc.dispose().catch(() => {})
  }
}
