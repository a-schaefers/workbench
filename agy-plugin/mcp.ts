// Typed wb MCP server & fail-closed gate ticket broker for Antigravity CLI (#1976).
// Runs via `./bin/run mcp` (`agy-plugin/mcp_config.json`):
// - Exposes 14 eager stdio MCP tools (start, status, diff, feedback, accept, discard, resume,
//   wait, route, settings_set, patch_send, upstream, chat_reply, run), stripping `additionalProperties: false` so
//   agy 1.5.21's injected `toolSummary` never fails schema validation.
// - Binds `0700` `$PLUGIN_DATA` / `0600` `$PLUGIN_DATA/gate.sock` (or `gate-<hostPid>.sock` when
//   another live window already owns `gate.sock`) so `PreToolUse` registers `{key, conversationId,
//   cwd, gated, approval}` in memory only, clearing any stale/forged ticket on every PreToolUse
//   re-evaluation, cross-conversation collision, or PostToolUse error, and a conversation's
//   unconsumed `gated: true` tickets on `PreInvocation` and `Stop` (`{op: 'clear_gated'}`, #2021).
// - On MCP `tools/call`, atomically consumes the matching live registration (computed with
//   `stripToolSummary` + recursively sorted keys), failing closed if absent, and only writes
//   `<stem>.<conversationId>.json` right before spawning `wb` (unlinking in `finally`).
import { execFile, execFileSync, spawn } from 'node:child_process'
import { createHash } from 'node:crypto'
import { dlopen, FFIType, ptr } from 'bun:ffi'
import {
  chmodSync, closeSync, existsSync, mkdirSync, openSync, readdirSync, readFileSync, statSync, unlinkSync,
} from 'node:fs'
import { connect, createServer, type Server, type Socket } from 'node:net'
import { endianness } from 'node:os'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import {
  ACCEPT_MS, RUN_MS as TOOL_RUN_MS, SPECS, START_INPUT, STOP_GRACE_MS, WAIT_MAX_MIN, WAIT_MIN,
  said as toolSaid, startCall, type Row,
} from '../opencode-plugin/tools.ts'
import {
  BODY_LINES, CANT_SHOW, CONSENT_WAITING, RUN_MS, SEND_MS, SESSION_RE, WAITING_YES,
  askedFor, gatedChange, parseVerdicts, topicsOf, upstreamOf, writeApproval,
  type Gated, type Verdicts,
} from '../opencode-plugin/consent.ts'
import {
  UPSTREAM_AWAY, expandPath, places, postingMode, upstreamFile, upstreamMode,
} from '../opencode-plugin/gates.ts'
import { NOW_AWAY, NOW_NAME_POSTS, nowBeside, nowQuestion } from '../mod/hooks/shell.ts'
import { ANSWER_ARGV, markExplicitReply, startListenerLifecycle, threadIdFor } from './chat.ts'
import { startDriverBeatLifecycle } from './driver.ts'
import { isWaiterArmed, rearmNote } from './notices.ts'
import { findWb, wbEnv, wbHome } from './wb.ts'

export const DEFAULT_PLUGIN_ROOT = fileURLToPath(new URL('.', import.meta.url)).replace(/\/$/, '')
export const TICKET_TTL_MS = 60_000
// A `gated: true` ticket waits in the user's own prompt for a yes: reading it may take minutes,
// and the ticket must outlive that read, so its lifetime is the worktree `coding-ask` marker's
// (#2021). `PreInvocation` and `Stop` clear any left unconsumed.
export const FORCE_ASK_TTL_MS = 30 * 60_000
export const HOOK_DRY_MS = 4_000
export const GATE_SOCK_TIMEOUT_MS = 10_000
export const KILL_GRACE_MS = 2_000
export const DEFAULT_PROTOCOL_VERSION = '2024-11-05'

export type GateDecision =
  | { readonly decision: 'allow' }
  | { readonly decision: 'force_ask'; readonly reason: string }
  | { readonly decision: 'deny'; readonly reason: string }

export interface Promptable {
  readonly ok: boolean
  readonly reason?: string
}

export interface PreToolReq {
  readonly op: 'pretool'
  readonly toolName: string
  readonly args: Row
  readonly conversationId: string
  readonly cwd: string
  readonly promptable?: Promptable
}

export interface ClearReq {
  readonly op: 'clear'
  readonly toolName: string
  readonly args: Row
}

export interface PingReq {
  readonly op: 'ping'
}

export interface ClearGatedReq {
  readonly op: 'clear_gated'
  readonly conversationId: string
}

export type GateReq = PreToolReq | ClearReq | PingReq | ClearGatedReq

export interface Ran {
  readonly code: number
  readonly out: string
  readonly err: string
}

export type RunWb = (
  args: readonly string[],
  opts: { readonly session: string; readonly cwd?: string; readonly input?: string; readonly timeout?: number },
) => Promise<Ran>

export interface McpDeps {
  readonly env: Record<string, string | undefined>
  readonly pluginRoot?: string
  readonly home: () => string
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly stat: (path: string) => { readonly size: number; readonly mtimeMs: number } | undefined
  /** `gated: true` tickets' lifetime: the user's prompt may take minutes to read and answer (#2021) */
  readonly gatedTtlMs?: number
  readonly list: (dir: string) => string[]
  readonly unlink: (path: string) => void
  readonly run: RunWb
  readonly git: (args: readonly string[], cwd: string) => Promise<string>
  readonly asks?: (session: string) => Promise<Verdicts | null>
  readonly away?: (session: string) => Promise<boolean>
  readonly chat?: (session: string, text: string) => Promise<void>
  readonly mode?: () => string
}

interface Ticket {
  readonly key: string
  readonly tool: string
  readonly conversationId: string
  readonly cwd: string
  readonly gated: boolean
  readonly approvalName?: 'route-ok.json' | 'send-ok.json' | 'upstream-ok.json'
  readonly approval?: Row
  readonly expiresAt: number
}

interface CallSpec {
  readonly args: string[]
  readonly stdin?: string
  readonly timeout: number
  readonly soft?: number
}

const isObj = (v: unknown): v is Row => !!v && typeof v === 'object' && !Array.isArray(v)
const readUtf8 = (p: string): string | undefined => { try { return readFileSync(p, 'utf8') } catch { return undefined } }
const quoted = (w: string): string => (/^[\w@%+=:,./-]+$/.test(w) ? w : `'${w.replace(/'/g, `'\\''`)}'`)
const line = (args: readonly string[]): string => args.map(quoted).join(' ')
const argsOf = (input: Row): string[] => (Array.isArray(input.args) ? input.args.map(String) : [])

export function shortToolName(name: string): string {
  return name.startsWith('mcp_workbench_wb_') ? name.slice('mcp_workbench_wb_'.length) : name
}

// agy 1.5.21 injects `toolSummary` into eager MCP tool arguments; strip it before hashing
// so PreToolUse and tools/call derive identical keys whether or not toolSummary is present.
export function stripToolSummary(args: unknown): Row {
  if (!isObj(args)) return {}
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(args)) {
    if (k !== 'toolSummary') out[k] = v
  }
  return out
}

export function canonicalize(value: unknown): unknown {
  if (value === null || typeof value !== 'object') return value
  if (Array.isArray(value)) return value.map(canonicalize)
  const sorted: Record<string, unknown> = {}
  for (const k of Object.keys(value as Record<string, unknown>).sort()) {
    const v = (value as Record<string, unknown>)[k]
    if (v !== undefined) sorted[k] = canonicalize(v)
  }
  return sorted
}

export function callKey(toolName: string, args: unknown): string {
  const clean = stripToolSummary(args)
  const canon = canonicalize(clean)
  return createHash('sha256').update(JSON.stringify([shortToolName(toolName), canon])).digest('hex')
}

// Strip `additionalProperties` recursively from tool schemas so agy 1.5.21's injected
// `toolSummary` argument is never rejected by schema validation.
export function withoutAdditionalProperties<T>(schema: T): T {
  if (schema === null || typeof schema !== 'object') return schema
  if (Array.isArray(schema)) return schema.map(withoutAdditionalProperties) as unknown as T
  const out: Record<string, unknown> = {}
  for (const [k, v] of Object.entries(schema as Record<string, unknown>)) {
    if (k === 'additionalProperties') continue
    out[k] = withoutAdditionalProperties(v)
  }
  return out as T
}

export function pluginDataDir(env: Record<string, string | undefined> = process.env, cwd: string = process.cwd()): string {
  const given = env.PLUGIN_DATA?.trim()
  if (given) return expandPath(given, env, cwd)
  const home = env.HOME ?? '~'
  return join(home, '.gemini', 'antigravity-cli', 'plugin_data', 'workbench')
}

// Live gate socket & marker directory: placed under `~/.config/workbench/agy-gate` (beside
// `routes.json`) rather than `$HOME/.gemini/antigravity-cli/plugin_data`, because `agy 1.5.21`'s
// Linux `--sandbox` mounts `$HOME/.gemini` read-write while masking `$HOME/.config` at the OS
// mount-namespace level. Both `gateDir` and `pluginDataDir` are guarded in `PreToolUse`.
export function gateDir(env: Record<string, string | undefined> = process.env, cwd: string = process.cwd()): string {
  const explicit = env.WB_AGY_GATE_DIR?.trim()
  if (explicit) return expandPath(explicit, env, cwd)
  return join(dirname(places(env, cwd).routes), 'agy-gate')
}

export function ensurePluginDataDir(dir: string): void {
  mkdirSync(dir, { recursive: true, mode: 0o700 })
  chmodSync(dir, 0o700)
}

function withShortUnixPath<T>(fullPath: string, fn: (connectPath: string) => Promise<T>): Promise<T> {
  if (Buffer.byteLength(fullPath, 'utf8') < 96 || process.platform !== 'linux') {
    return fn(fullPath)
  }
  let fd = -1
  try {
    fd = openSync(dirname(fullPath), 'r')
    const shortPath = `/proc/${process.pid}/fd/${fd}/${basename(fullPath)}`
    return fn(shortPath).finally(() => {
      if (fd >= 0) { try { closeSync(fd) } catch { /* ignore */ } }
    })
  } catch {
    if (fd >= 0) { try { closeSync(fd) } catch { /* ignore */ } }
    return fn(fullPath)
  }
}

export interface HostAgy {
  readonly pid: number
  readonly argv: string[]
  // False for `ps`'s whitespace-flattened args, which cannot be trusted as argv (#2018).
  readonly argvExact: boolean
}

// `-ww` keeps `ps` from clipping long command lines; only the PIDs and `comm` are trusted here.
export const PS_ARGS_DARWIN = ['-ww', '-o', 'ppid=,comm=,args=', '-p'] as const

// Darwin's sysctl [CTL_KERN, KERN_PROCARGS2, pid]: argc, the executable path, NUL padding, argv, then
// environ (`runner.py`'s partition: the path's NUL is argv[0]'s and argv starts right after it, the
// zeros that follow are only padding before argv[1]).
const KERN_PROCARGS2 = 49 // sys/sysctl.h
const KERN_PROCARGS2_MAX = 4 * 1024 * 1024

// libSystem's `sysctl(int *name, u_int namelen, void *oldp, size_t *oldlenp, void *newp, size_t newlen)`.
export type DarwinSysctl = (mib: Int32Array, oldp: Uint8Array | null, oldlenp: BigUint64Array) => number

let darwinSysctl: DarwinSysctl | null | undefined

// In-process `bun:ffi`, never a spawned interpreter: on macOS without Xcode's Command Line Tools, an
// unpinned `python3` stub pops Apple's "install developer tools" dialog on every gated call (#2018).
export function getDarwinSysctl(): DarwinSysctl | null {
  if (darwinSysctl !== undefined) return darwinSysctl
  darwinSysctl = null
  if (process.platform !== 'darwin') return darwinSysctl
  try {
    const lib = dlopen('/usr/lib/libSystem.B.dylib', {
      sysctl: { args: [FFIType.ptr, FFIType.u32, FFIType.ptr, FFIType.ptr, FFIType.ptr, FFIType.u64], returns: FFIType.i32 },
    })
    darwinSysctl = (mib, oldp, oldlenp) =>
      Number(lib.symbols.sysctl(ptr(mib), 3, oldp ? ptr(oldp) : null, ptr(oldlenp), null, 0))
  } catch {
    darwinSysctl = null
  }
  return darwinSysctl
}

export function parseKernProcargs2(buf: Uint8Array, littleEndian: boolean = endianness() === 'LE'): string[] | null {
  if (buf.byteLength < 5) return null
  const argc = new DataView(buf.buffer, buf.byteOffset, buf.byteLength).getInt32(0, littleEndian)
  if (argc <= 0 || argc > 65536) return null
  let i = 4
  while (i < buf.byteLength && buf[i] !== 0) i++
  if (i >= buf.byteLength) return null
  i++
  while (i < buf.byteLength && buf[i] === 0) i++
  const decoder = new TextDecoder('utf-8')
  const out: string[] = []
  for (let k = 0; k < argc; k++) {
    let end = i
    while (end < buf.byteLength && buf[end] !== 0) end++
    if (end >= buf.byteLength) return null // argv was cut short: no terminator
    out.push(decoder.decode(buf.subarray(i, end)))
    i = end + 1
  }
  return out.length === argc && out[0]!.length > 0 ? out : null
}

// Two `sysctl` calls: the size, then the bytes into a buffer with room to spare (the process may
// grow between the calls, `size` comes back smaller than what was offered).
export function readDarwinProcArgs(
  pid: number,
  sysctl: DarwinSysctl | null = getDarwinSysctl(),
): string[] | null {
  if (!sysctl || !Number.isInteger(pid) || pid <= 1) return null
  const mib = new Int32Array([1, KERN_PROCARGS2, pid])
  const size = new BigUint64Array(1)
  if (sysctl(mib, null, size) !== 0) return null
  const need = Number(size[0]!)
  if (!(need >= 5 && need <= KERN_PROCARGS2_MAX)) return null
  const buf = new Uint8Array(need + 4096)
  size[0] = BigInt(buf.byteLength)
  if (sysctl(mib, buf, size) !== 0) return null
  const got = Number(size[0]!)
  if (!(got >= 5 && got <= buf.byteLength)) return null
  try { return parseKernProcargs2(buf.subarray(0, got)) } catch { return null }
}

export function findHostAgy(
  startPid: number = process.ppid,
  readText: (path: string) => string | undefined = readUtf8,
  runPs?: (pid: number) => string,
  readProcArgs?: (pid: number) => string[] | null,
): HostAgy | null {
  if (process.platform === 'darwin' || runPs) {
    const execPs = runPs ?? ((pid: number) =>
      execFileSync('ps', [...PS_ARGS_DARWIN, String(pid)], { encoding: 'utf8', timeout: 2000 }))
    let pid = startPid
    const seen = new Set<number>()
    for (let hop = 0; hop < 64 && pid > 1 && !seen.has(pid); hop++) {
      seen.add(pid)
      let raw = ''
      try { raw = execPs(pid).trim() } catch { break }
      if (!raw) break
      const m = /^(\d+)\s+(\S+)\s+([\s\S]+)$/.exec(raw)
      if (!m) break
      const ppid = Number(m[1])
      const comm = basename(m[2] ?? '').toLowerCase()
      const psArgv = m[3]!.trim().split(/\s+/).filter(Boolean)
      const bin = basename(psArgv[0] ?? '').toLowerCase()
      if (/^(?:agy|antigravity)(?:-cli)?$/.test(bin) || /^(?:agy|antigravity)(?:-cli)?$/.test(comm)) {
        const exact = readProcArgs ? readProcArgs(pid) : (process.platform === 'darwin' ? readDarwinProcArgs(pid) : null)
        if (exact && exact.length > 0) return { pid, argv: exact, argvExact: true }
        // argvExact: false still gives PID-only callers .pid; verifyPromptable refuses on it.
        return psArgv.length ? { pid, argv: psArgv, argvExact: false } : null
      }
      pid = Number.isInteger(ppid) && ppid > 0 ? ppid : 0
    }
    return null
  }

  let pid = startPid
  const seen = new Set<number>()
  for (let hop = 0; hop < 64 && pid > 1 && !seen.has(pid); hop++) {
    seen.add(pid)
    const stat = readText(`/proc/${pid}/stat`)
    if (!stat) break
    const closeParen = stat.lastIndexOf(')')
    const openParen = stat.indexOf('(')
    if (closeParen < 0 || openParen < 0 || openParen >= closeParen) break
    const comm = stat.slice(openParen + 1, closeParen)
    const rest = stat.slice(closeParen + 1).trim().split(/\s+/)
    const ppid = Number(rest[1] ?? 0)
    const rawCmd = readText(`/proc/${pid}/cmdline`) ?? ''
    const parts = rawCmd.split('\0')
    // Only the final terminator is dropped: an empty argument after argv[0] is a real one.
    if (rawCmd.endsWith('\0')) parts.pop()
    if (!parts.length || !parts[0]) {
      pid = Number.isInteger(ppid) && ppid > 0 ? ppid : 0
      continue
    }
    const argv = parts
    const bin = basename(argv[0] ?? '').toLowerCase()
    if (/^(?:agy|antigravity)(?:-cli)?$/.test(bin) || /^(?:agy|antigravity)(?:-cli)?$/.test(comm.toLowerCase())) {
      return { pid, argv, argvExact: true }
    }
    pid = Number.isInteger(ppid) && ppid > 0 ? ppid : 0
  }
  return null
}

export function mcpToolSchemas(): Array<{ name: string; description: string; inputSchema: object }> {
  const fromSpecs = SPECS.map((s) => ({
    name: s.name,
    description: s.description,
    inputSchema: withoutAdditionalProperties(s.input),
  }))
  const extra = [
    {
      name: 'start',
      description: 'Start a delegated task (wb start): the spec, the repo, the role and the acceptance test '
        + 'by name, any other flag in `args`. It returns at once; a detached runner does the work. On an API '
        + 'model it asks the user in a confirmation prompt first only when they asked to be asked about spending '
        + '(`wb studio asks`); otherwise it starts at once.',
      inputSchema: withoutAdditionalProperties(START_INPUT),
    },
    {
      name: 'resume',
      description: 'Continue stopped or interrupted tasks in a fresh session (wb resume <tasks...> or --all). '
        + 'It returns at once; a detached runner does the work.',
      inputSchema: {
        type: 'object',
        properties: {
          tasks: {
            type: 'array',
            items: { type: 'string' },
            description: 'task names to resume (in start order)',
          },
          task: { type: 'string', description: 'single task name to resume' },
          all: { type: 'boolean', description: 'resume every interrupted task in scope (--all)' },
          repo: { type: 'string', description: 'with all: only tasks of a session started in DIR (--repo)' },
          backlog: { type: 'string', description: 'with all: only tasks of this backlog (--backlog)' },
        },
      },
    },
    {
      name: 'route',
      description: 'Show or change the roles (wb route): which model each kind of work goes to, the day cap, '
        + 'the Agents switch. Change a role only when the user asks; their words are the yes. A change applies '
        + 'at once and wb says it in one line, unless the user asked to be asked first (`wb studio asks`): then '
        + 'a confirmation prompt asks them, and it applies only on their yes.',
      inputSchema: {
        type: 'object',
        properties: {
          args: {
            type: 'array',
            items: { type: 'string' },
            description: "wb route's arguments, as on its command line (none: show the roles)",
          },
        },
      },
    },
    {
      name: 'settings_set',
      description: 'Set one Settings row (wb settings set <key> <value>), when the user asks. A row that '
        + 'changes a role asks the user first only when they asked to be asked (`wb studio asks`); the others '
        + 'apply at once. busy and undo-<role> need the user\'s words (`said`); a role\'s rows take them.',
      inputSchema: {
        type: 'object',
        properties: {
          key: { type: 'string' },
          value: { type: 'string' },
          said: { type: 'string', description: "the user's words asking for it (wb settings set --said)" },
        },
        required: ['key', 'value'],
      },
    },
    {
      name: 'patch_send',
      description: 'Send a patch wb patch upstream prepared to GitHub (wb patch send): a fork, a push and a '
        + 'pull request, public. It shows the user the title and the body and sends only on their yes.',
      inputSchema: {
        type: 'object',
        properties: {
          slug: { type: 'string' },
          title: { type: 'string' },
          body_file: { type: 'string', description: "the pull request's body, a file filled in from the template" },
          draft: { type: 'boolean' },
          anyway: { type: 'boolean' },
        },
        required: ['slug', 'title', 'body_file'],
      },
    },
    {
      name: 'upstream',
      description: 'Manage Posting to GitHub and queued outbox posts (`wb upstream ...`). Sending queued posts '
        + '(`args: ["send", ...]`) asks the user first in `daily` or `ask` mode.',
      inputSchema: {
        type: 'object',
        properties: {
          args: {
            type: 'array',
            items: { type: 'string' },
            description: "wb upstream's arguments, as on its command line",
          },
        },
      },
    },
    {
      name: 'chat_reply',
      description: 'Reply to the user (or to another agent) in Workbench\'s web chat: for a [web chat] '
        + 'message, briefly, and for what finishes or needs them while they are away. `to`: the ids of the '
        + 'messages it answers (an agent\'s [message <id>]); none: the messages this turn took, the user\'s.',
      inputSchema: {
        type: 'object',
        properties: {
          text: { type: 'string', description: 'the reply, plain text' },
          to: { type: 'array', items: { type: 'string' }, description: 'message ids it answers, or "user"' },
          files: {
            type: 'array',
            items: { type: 'string' },
            description: 'optional image or audio files to post in the web chat alongside the text',
          },
        },
        required: ['text'],
      },
    },
    // `wb run` on the host, never through `run_command`: agy's Linux `--sandbox` hides `~/.config`
    // (routes.json, commands.json, opencode.json) and the run's detached driver would live inside
    // the ephemeral sandbox (#2039).
    {
      name: 'run',
      description: 'Run, follow or steer a deep workflow (wb run) on the host, outside agy\'s sandbox: '
        + '`args` as on `wb run`\'s command line, or `action` (start, status, report, stop, resume/next, '
        + 'amend, feed, close, flows) with `name` and the flags as fields. A `start` returns at once; a '
        + 'detached driver does the work.',
      inputSchema: {
        type: 'object',
        properties: {
          args: {
            type: 'array',
            items: { type: 'string' },
            description: "wb run's arguments, as on its command line (e.g. ['flows'], "
              + "['start', 'audit-1', '--flow', 'audit', '--dry-run'], ['report', 'audit-1'], "
              + "['stop', 'audit-1'], ['resume', 'audit-1'])",
          },
          action: {
            type: 'string',
            enum: ['start', 'status', 'report', 'stop', 'resume', 'next', 'amend', 'feed', 'close', 'flows'],
            description: 'wb run subcommand (start, status, report, stop, resume/next, amend, feed, close, flows)',
          },
          name: { type: 'string', description: "the run's kebab-case name" },
          flow: { type: 'string', description: 'shipped or user flow name (--flow)' },
          plan: { type: 'string', description: 'flow plan file (--plan)' },
          param: { type: 'array', items: { type: 'string' }, description: 'flow params K=V (--param)' },
          flow_args: { type: 'string', description: "a flow slash command's argument line (--args)" },
          dry_run: { type: 'boolean', description: 'check and estimate without starting (--dry-run)' },
          repo: { type: 'string', description: 'repository directory (--repo)' },
          base: { type: 'string', description: 'base commit ref (--base)' },
          budget_usd: { type: 'number', description: 'run dollar budget (--budget-usd)' },
          budget_min: { type: 'number', description: 'run GPU minutes budget (--budget-min)' },
          overnight: { type: 'boolean', description: 'allow running past midnight (--overnight)' },
          context: { type: 'string', description: 'text every item carries (--context)' },
          context_file: { type: 'string', description: 'context file (--context-file)' },
        },
      },
    },
  ]
  const byName = new Map<string, { name: string; description: string; inputSchema: object }>()
  for (const t of [...extra, ...fromSpecs]) byName.set(t.name, t)
  const order = [
    'start', 'status', 'diff', 'feedback', 'accept', 'discard', 'resume', 'wait',
    'route', 'settings_set', 'patch_send', 'upstream', 'chat_reply', 'run',
  ]
  return order.map((n) => byName.get(n)!)
}

export function mcpWbRunner(
  base: Record<string, string | undefined> = process.env,
  killGraceMs: number = KILL_GRACE_MS,
): RunWb {
  return (args, opts) => new Promise((done) => {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(wbEnv({}, base))) {
      if (typeof v === 'string') env[k] = v
    }
    for (const k of [
      'CLAUDECODE',
      'CLAUDE_PID',
      'CLAUDE_CODE_SESSION_ID',
      'OPENCODE_SESSION_ID',
      'WB_TASK',
      'ANTIGRAVITY_CONVERSATION_ID',
      'ANTIGRAVITY_SOURCE_METADATA',
    ]) {
      delete env[k]
    }
    env.ANTIGRAVITY_AGENT = '1'
    if (opts.session) env.ANTIGRAVITY_CONVERSATION_ID = opts.session
    const wb = findWb({}, env).wb
    const child = spawn(wb, [...args], { env, cwd: opts.cwd || undefined, stdio: ['pipe', 'pipe', 'pipe'] })
    let out = ''
    let err = ''
    let settled = false
    let killTimer: ReturnType<typeof setTimeout> | undefined
    const finish = (r: Ran) => {
      if (settled) return
      settled = true
      clearTimeout(timer)
      if (killTimer) clearTimeout(killTimer)
      done(r)
    }
    const timer = setTimeout(() => {
      try { child.kill('SIGTERM') } catch { /* ignore */ }
      killTimer = setTimeout(() => {
        try { child.kill('SIGKILL') } catch { /* ignore */ }
      }, killGraceMs)
    }, opts.timeout ?? RUN_MS)
    child.stdout.on('data', (b) => { out += String(b) })
    child.stderr.on('data', (b) => { err += String(b) })
    child.on('error', (e) => finish({ code: 127, out, err: String(e) }))
    child.on('close', (code) => finish({ code: code ?? 1, out, err }))
    child.stdin.on?.('error', () => {})
    child.stdin.end(opts.input ?? '')
  })
}

export function defaultMcpDeps(env: Record<string, string | undefined> = process.env): McpDeps {
  const run = mcpWbRunner(env)
  const read = readUtf8
  const home = () => wbHome(env)
  const place = () => places(env, process.cwd())
  let verdicts: { key: string; got: Verdicts } | undefined

  const askFiles = () => {
    const p = place()
    const studio = env.WB_STUDIO ? expandPath(env.WB_STUDIO, env, process.cwd()) : join(p.user, '.config', 'workbench', 'studio')
    return [join(studio, 'studio.json'), join(studio, 'how-you-work.md'), upstreamFile(p), join(p.home, 'coding.json')]
  }

  return {
    env,
    pluginRoot: env.PLUGIN_ROOT?.trim() ? expandPath(env.PLUGIN_ROOT.trim(), env, process.cwd()) : DEFAULT_PLUGIN_ROOT,
    home,
    now: () => Date.now(),
    read,
    stat: (p) => {
      const st = statSync(p, { throwIfNoEntry: false })
      return st ? { size: st.size, mtimeMs: st.mtimeMs } : undefined
    },
    list: (d) => { try { return readdirSync(d) } catch { return [] } },
    unlink: (p) => { try { unlinkSync(p) } catch { /* absent */ } },
    run,
    git: (args, cwd) => new Promise((done) => {
      const child = execFile('git', ['-C', cwd, ...args], { timeout: 5000, maxBuffer: 1 << 20 },
        (e, stdout) => done(e ? '' : String(stdout ?? '')))
      child.stdin.end('')
    }),
    asks: async (session: string) => {
      const key = askFiles().map((f) => {
        const st = statSync(f, { throwIfNoEntry: false })
        return st ? `${st.size}@${st.mtimeMs}` : '-'
      }).join('|')
      if (verdicts?.key === key) return verdicts.got
      const got = parseVerdicts((await run(['studio', 'asks', '--json'], { session, timeout: HOOK_DRY_MS })).out)
      if (got) verdicts = { key, got }
      return got
    },
    away: async (session: string) => {
      let at = 0
      try { at = Number(JSON.parse(read(join(home(), 'chat', 'away.json')) ?? '{}')?.at) || 0 } catch { /* none */ }
      if (!(at > 0)) return false
      const r = await run(['chat', 'away'], { session, timeout: HOOK_DRY_MS })
      return r.code === 0 && r.out.trim() === 'away'
    },
    chat: async (session: string, text: string) => {
      await run(['chat', 'reply', `--text=${text}`, '--to=user'], { session, timeout: HOOK_DRY_MS })
    },
    mode: () => upstreamMode(read(upstreamFile(place()))),
  }
}

async function personalPatch(git: McpDeps['git'], wt: string): Promise<boolean> {
  const out = await git(
    ['log', '--format=%(trailers:key=Scope,valueonly,separator=%x2C)', 'HEAD', '--not', '--remotes', '--'],
    wt,
  )
  return out.split(/[\n,]/).some((x) => x.trim().toLowerCase() === 'me')
}

export class McpBroker {
  private readonly tickets = new Map<string, Ticket>()
  private readonly inflight = new Map<string, { readonly token: symbol; readonly conversationId: string }>()
  private readonly specByName = new Map(SPECS.map((s) => [s.name, s]))
  private readonly gatedTtlMs: number

  constructor(
    private readonly d: McpDeps,
    private readonly ttlMs: number = TICKET_TTL_MS,
  ) {
    this.gatedTtlMs = d.gatedTtlMs ?? FORCE_ASK_TTL_MS
  }

  private prune(now: number): void {
    for (const [k, t] of this.tickets) {
      if (now >= t.expiresAt) this.tickets.delete(k)
    }
  }

  private async effectiveSendMode(session: string): Promise<string> {
    const m = this.d.mode ? this.d.mode() : upstreamMode(this.d.read(upstreamFile(places(this.d.env, process.cwd()))))
    if (m === 'never' || !this.d.asks) return m
    return postingMode(m, (await this.d.asks(session).catch(() => null))?.github?.ask ?? null)
  }

  private async isAway(session: string): Promise<boolean> {
    return this.d.away ? await this.d.away(session).catch(() => false) : false
  }

  private buildCall(short: string, input: Row, cwd: string, conversationId: string): CallSpec {
    const spec = this.specByName.get(short)
    if (spec) {
      const c = spec.call(input)
      return { args: c.args, stdin: c.stdin, timeout: c.timeout ?? TOOL_RUN_MS, soft: spec.soft }
    }
    if (short === 'start') {
      const c = startCall(input)
      return { args: ['start', ...c.args], stdin: c.stdin, timeout: RUN_MS }
    }
    if (short === 'resume') {
      const names: string[] = []
      if (typeof input.task === 'string' && input.task.trim()) names.push(input.task.trim())
      if (Array.isArray(input.tasks)) {
        for (const t of input.tasks) {
          const s = String(t).trim()
          if (s && !names.includes(s)) names.push(s)
        }
      }
      if (!names.length && input.all !== true) {
        throw new Error('workbench: resume: name a task (task/tasks) or set all: true')
      }
      const args = ['resume', ...names]
      if (input.all === true) args.push('--all')
      if (typeof input.repo === 'string' && input.repo.trim()) args.push(`--repo=${input.repo.trim()}`)
      if (typeof input.backlog === 'string' && input.backlog.trim()) args.push(`--backlog=${input.backlog.trim()}`)
      return { args, timeout: RUN_MS }
    }
    if (short === 'route') {
      return { args: ['route', ...argsOf(input)], timeout: RUN_MS }
    }
    if (short === 'settings_set') {
      const key = String(input.key ?? '')
      const value = String(input.value ?? '')
      const said = input.said
      const words = typeof said === 'string' && said.trim() ? ['--said', said] : []
      return { args: ['settings', 'set', key, value, ...words], timeout: RUN_MS }
    }
    if (short === 'patch_send') {
      const slug = String(input.slug ?? '')
      const title = String(input.title ?? '')
      const raw = String(input.body_file ?? '')
      const file = isAbsolute(raw) ? raw : resolve(cwd, raw)
      const draft = !!input.draft
      const anyway = !!input.anyway
      return {
        args: [
          'patch', 'send', slug, '--title', title, '--body-file', file,
          ...(draft ? ['--draft'] : []),
          ...(anyway ? ['--anyway'] : []),
        ],
        timeout: SEND_MS,
      }
    }
    if (short === 'upstream') {
      const args = argsOf(input)
      return { args: ['upstream', ...args], timeout: args[0] === 'send' ? SEND_MS : RUN_MS }
    }
    if (short === 'run') {
      const rest = argsOf(input)
      const action = typeof input.action === 'string' ? input.action.trim() : ''
      if (!action) {
        if (!rest.length) {
          throw new Error('wb run needs a subcommand (e.g. start, flows, status, report, stop, resume)')
        }
        return { args: ['run', ...rest], timeout: RUN_MS }
      }
      const sub = action === 'next' ? 'resume' : action
      const word = (k: string): string | undefined =>
        (typeof input[k] === 'string' && (input[k] as string).trim() ? (input[k] as string).trim() : undefined)
      const flag = (k: string, name: string): string[] => {
        const v = word(k)
        return v ? [name, v] : []
      }
      const num = (k: string, name: string): string[] => {
        const v = input[k]
        return typeof v === 'number' && Number.isFinite(v) ? [`${name}=${v}`] : []
      }
      const name = word('name')
      const params = Array.isArray(input.param) ? input.param.map(String).filter(Boolean) : []
      const flags = [
        ...flag('flow', '--flow'),
        ...flag('plan', '--plan'),
        ...params.flatMap((p) => ['--param', p]),
        ...flag('flow_args', '--args'),
        ...(input.dry_run === true ? ['--dry-run'] : []),
        ...flag('repo', '--repo'),
        ...flag('base', '--base'),
        ...num('budget_usd', '--budget-usd'),
        ...num('budget_min', '--budget-min'),
        ...(input.overnight === true ? ['--overnight'] : []),
        ...flag('context', '--context'),
        ...flag('context_file', '--context-file'),
      ]
      return { args: ['run', sub, ...(name ? [name] : []), ...flags, ...rest], timeout: RUN_MS }
    }
    if (short === 'chat_reply') {
      const text = String(input.text ?? '').trim()
      const files = Array.isArray(input.files) ? input.files.map(String).filter(Boolean) : []
      if (!text && !files.length) throw new Error('the reply is empty')
      const to = Array.isArray(input.to) ? input.to.map(String).filter(Boolean) : []
      if (files.length && !to.length) {
        return {
          args: ['chat', 'listen', ...files, ...(text ? [`--text=${text}`] : [])],
          timeout: RUN_MS,
        }
      }
      const fullText = files.length ? `${text}\n${files.join('\n')}`.trim() : text
      const textArgs = fullText.length <= ANSWER_ARGV ? [`--text=${fullText}`] : ['--message', '-']
      // the registered thread, never `agy:<conversationId>`: a headless conversation attached here
      // answers as `agy:<placeholder>` (#2041)
      const threadId = threadIdFor(this.d.home(), conversationId, this.d.read)
      return {
        args: ['chat', 'reply', '--thread', threadId, ...textArgs, ...to.map((t) => `--to=${t}`)],
        stdin: fullText.length <= ANSWER_ARGV ? undefined : fullText,
        timeout: RUN_MS,
      }
    }
    throw new Error(`workbench: unknown tool ${short}`)
  }

  clear(toolName: string, args: unknown): void {
    const k = callKey(toolName, args)
    this.tickets.delete(k)
    this.inflight.delete(k)
  }

  // agy skips PostToolUse on a Deny, so a prompt the user denied leaves its `gated: true` ticket
  // unconsumed for the rest of FORCE_ASK_TTL_MS: the conversation's next turn clears it (#2021).
  // Unprompted tickets and other conversations' are left alone: theirs are still live.
  clearGated(conversationId: string): void {
    if (!SESSION_RE.test(conversationId)) return
    for (const [k, t] of this.tickets) {
      if (t.gated && t.conversationId === conversationId) this.tickets.delete(k)
    }
    for (const [k, r] of this.inflight) {
      if (r.conversationId === conversationId) this.inflight.delete(k)
    }
  }

  // Only used by tests/inspection; never trusts or skips PreToolUse registration.
  hasTicket(toolName: string, args: unknown): boolean {
    this.prune(this.d.now())
    return this.tickets.has(callKey(toolName, args))
  }

  // Test-only helper to plant a forged/stale ticket for verifying PreToolUse wipes it.
  _seedTicketForTest(toolName: string, args: unknown, conversationId: string, cwd: string): void {
    const key = callKey(toolName, args)
    this.tickets.set(key, {
      key,
      tool: shortToolName(toolName),
      conversationId,
      cwd,
      gated: false,
      expiresAt: this.d.now() + this.ttlMs,
    })
  }

  async pretool(req: PreToolReq, opts?: { readonly isCanceled?: () => boolean }): Promise<GateDecision> {
    const now = this.d.now()
    this.prune(now)
    const short = shortToolName(req.toolName)
    const args = stripToolSummary(req.args)
    const key = callKey(short, args)

    const existing = this.tickets.get(key)
    const running = this.inflight.get(key)

    // Clear any stale/forged ticket immediately before validating conversationId or collision.
    this.tickets.delete(key)

    if (!SESSION_RE.test(req.conversationId)) {
      this.inflight.delete(key)
      return { decision: 'deny', reason: 'workbench: missing or invalid conversationId; refusing tool call.' }
    }

    if (running !== undefined || (existing && existing.conversationId !== req.conversationId)) {
      this.inflight.delete(key)
      return {
        decision: 'deny',
        reason: 'workbench: conflicting concurrent or cross-conversation tool call with identical arguments; retry.',
      }
    }

    const known = this.specByName.has(short)
      || ['start', 'resume', 'route', 'settings_set', 'patch_send', 'upstream', 'chat_reply', 'run'].includes(short)
    if (!known) {
      return { decision: 'deny', reason: `workbench: unknown tool ${short}` }
    }

    const cwd = req.cwd || process.cwd()
    const promptable = req.promptable ?? { ok: false, reason: 'workbench: skip-permissions check did not run' }

    const resToken = Symbol()
    this.inflight.set(key, { token: resToken, conversationId: req.conversationId })

    const commitTicket = (ticket: Ticket, decision: GateDecision): GateDecision => {
      if (this.inflight.get(key)?.token !== resToken) {
        return { decision: 'deny', reason: 'workbench: registration superseded or cleared during evaluation.' }
      }
      if (opts?.isCanceled?.()) {
        return { decision: 'deny', reason: 'workbench: hook disconnected before registration completed.' }
      }
      this.tickets.set(key, ticket)
      return decision
    }

    const storeUngated = (): GateDecision => commitTicket({
      key,
      tool: short,
      conversationId: req.conversationId,
      cwd,
      gated: false,
      expiresAt: this.d.now() + this.ttlMs,
    }, { decision: 'allow' })

    const gateWithDry = async (dry: string[], q: Gated | null): Promise<GateDecision> => {
      if (!q) return storeUngated()
      const verdicts = this.d.asks ? await this.d.asks(req.conversationId).catch(() => null) : null
      const v = askedFor(verdicts, topicsOf(dry, q), q)
      if (!v.ask) return storeUngated()
      if (await this.isAway(req.conversationId)) {
        await this.d.chat?.(req.conversationId, `${CONSENT_WAITING} ${q.change}`).catch(() => {})
        return { decision: 'deny', reason: WAITING_YES(q.change) }
      }
      if (!promptable.ok) {
        return { decision: 'deny', reason: promptable.reason || 'workbench: promptability check failed' }
      }
      const reason = q.why ? `${q.change}\n(${q.why})` : q.change
      return commitTicket({
        key,
        tool: short,
        conversationId: req.conversationId,
        cwd,
        gated: true,
        approvalName: 'route-ok.json',
        approval: q.approval,
        expiresAt: this.d.now() + this.gatedTtlMs,
      }, { decision: 'force_ask', reason })
    }

    try {
      if (short === 'route') {
        const a = argsOf(args)
        const live = !a.includes('--dry-run') && a.some((x) => x !== '--json')
        if (!live) return storeUngated()
        const dry = ['route', '--dry-run', '--json', ...a]
        const q = gatedChange(await this.d.run(dry, { session: req.conversationId, cwd, timeout: HOOK_DRY_MS }))
        return await gateWithDry(dry, q)
      }

      if (short === 'start') {
        const c = startCall(args)
        const hasModel = c.args.some((a) => a.startsWith('--m'))
        if (!hasModel) return storeUngated()
        const dry = ['route', '--dry-run', '--json', '--start', ...c.args]
        const q = gatedChange(await this.d.run(dry, { session: req.conversationId, cwd, timeout: HOOK_DRY_MS }))
        return await gateWithDry(dry, q)
      }

      if (short === 'settings_set') {
        const keyArg = String(args.key ?? '')
        const valArg = String(args.value ?? '')
        const said = args.said
        const words = typeof said === 'string' && said.trim() ? ['--said', said] : []
        const dry = ['settings', 'set', keyArg, valArg, ...words, '--dry-run', '--json']
        const q = gatedChange(await this.d.run(dry, { session: req.conversationId, cwd, timeout: HOOK_DRY_MS }))
        return await gateWithDry(dry, q)
      }

      if (short === 'patch_send') {
        const slug = String(args.slug ?? '')
        const title = String(args.title ?? '')
        const raw = String(args.body_file ?? '')
        const draft = !!args.draft
        const anyway = !!args.anyway
        if (!slug || !title || !raw) {
          return {
            decision: 'deny',
            reason: CANT_SHOW(!slug ? 'no slug' : !title ? 'no title' : 'no body file'),
          }
        }
        const file = isAbsolute(raw) ? raw : resolve(cwd, raw)
        const body = this.d.read(file)
        if (body === undefined) {
          return { decision: 'deny', reason: CANT_SHOW(`can't read ${file}`) }
        }
        if ((await this.effectiveSendMode(req.conversationId)) !== 'ask') {
          return storeUngated()
        }
        if (await this.isAway(req.conversationId)) {
          return { decision: 'deny', reason: UPSTREAM_AWAY }
        }
        if (!promptable.ok) {
          return { decision: 'deny', reason: promptable.reason || 'workbench: promptability check failed' }
        }
        const home = this.d.home()
        const upstream = upstreamOf(this.d.read(join(home, 'patches.json')))
        const mine = /^[a-z0-9][a-z0-9-]*$/.test(slug)
          && (await personalPatch(this.d.git, join(home, 'upstream', slug)))
        const real = [
          'patch', 'send', slug, '--title', title, '--body-file', file,
          ...(draft ? ['--draft'] : []),
          ...(anyway ? ['--anyway'] : []),
        ]
        const lines = body.split('\n')
        const shown = lines.slice(0, BODY_LINES).join('\n') + (lines.length > BODY_LINES ? '\n…' : '')
        const scopeLine = mine ? "Scope: me (a personal patch: a commit's Scope trailer is me).\n\n" : ''
        const question = `The driver wants to send this to GitHub (${upstream}), publicly: wb ${line(real)}\n\n`
          + `${scopeLine}Title: ${title}\n\nBody:\n${shown}\n\nSend it?`
        return commitTicket({
          key,
          tool: 'patch_send',
          conversationId: req.conversationId,
          cwd,
          gated: true,
          approvalName: 'send-ok.json',
          approval: { slug, title, body_file: file, body, draft, anyway },
          expiresAt: this.d.now() + this.gatedTtlMs,
        }, { decision: 'force_ask', reason: question })
      }

      if (short === 'upstream') {
        const a = argsOf(args)
        if (a[0] === 'send') {
          const mode = await this.effectiveSendMode(req.conversationId)
          if (mode === 'daily' || mode === 'ask') {
            const ids = a.slice(1).filter((x) => !x.startsWith('-'))
            if (!ids.length && nowBeside(`wb upstream ${line(a)}`)) {
              return { decision: 'deny', reason: NOW_NAME_POSTS }
            }
            const box = join(this.d.home(), 'outbox')
            const names = ids.length
              ? ids
              : this.d.list(box).filter((n) => /^[0-9a-f]{8}\.json$/.test(n)).map((n) => n.slice(0, -5)).sort()
            const posts: { row: Row; body: string }[] = []
            let valid = names.length > 0
            for (const id of names) {
              if (!/^[0-9a-f]{8}$/.test(id)) { valid = false; break }
              let row: unknown
              try { row = JSON.parse(this.d.read(join(box, `${id}.json`)) ?? '') } catch { valid = false; break }
              if (!isObj(row) || String(row.id ?? '') !== id) { valid = false; break }
              posts.push({ row, body: this.d.read(join(box, `${id}.md`)) ?? '' })
            }
            if (valid && posts.length) {
              if (await this.isAway(req.conversationId)) {
                return { decision: 'deny', reason: NOW_AWAY }
              }
              if (!promptable.ok) {
                return { decision: 'deny', reason: promptable.reason || 'workbench: promptability check failed' }
              }
              const question = nowQuestion('The driver', posts)
              return commitTicket({
                key,
                tool: 'upstream',
                conversationId: req.conversationId,
                cwd,
                gated: true,
                approvalName: 'upstream-ok.json',
                approval: { ids: posts.map((p) => String(p.row.id)) },
                expiresAt: this.d.now() + this.gatedTtlMs,
              }, { decision: 'force_ask', reason: question })
            }
          }
        }
        return storeUngated()
      }

      return storeUngated()
    } finally {
      if (this.inflight.get(key)?.token === resToken) {
        this.inflight.delete(key)
      }
    }
  }

  async callTool(name: string, rawArgs: unknown): Promise<{ readonly isError: boolean; readonly text: string }> {
    const now = this.d.now()
    this.prune(now)
    const short = shortToolName(name)
    const args = stripToolSummary(rawArgs)
    const key = callKey(short, args)

    const entry = this.tickets.get(key)
    this.tickets.delete(key)

    if (!entry) {
      return {
        isError: true,
        text: 'workbench: refused: no active PreToolUse registration for this tool call '
          + '(missing, expired, already consumed, or arguments changed); nothing ran.',
      }
    }

    let call: CallSpec
    try {
      call = this.buildCall(short, args, entry.cwd, entry.conversationId)
    } catch (e) {
      return { isError: true, text: e instanceof Error ? e.message : String(e) }
    }

    let approvalFile: string | undefined
    try {
      if (entry.gated) {
        if (!entry.approvalName || !entry.approval) {
          return { isError: true, text: 'workbench: refused: missing approval payload for gated call.' }
        }
        approvalFile = writeApproval(this.d.home(), entry.approvalName, entry.conversationId, entry.approval, now)
      }
      const r = await this.d.run(call.args, {
        session: entry.conversationId,
        cwd: entry.cwd,
        input: call.stdin,
        timeout: call.timeout,
      })
      if (r.code && r.code !== call.soft) {
        return { isError: true, text: `${toolSaid(r, call.soft)}\n(exit ${r.code})` }
      }
      if (short === 'chat_reply') {
        try { markExplicitReply(this.d.home(), entry.conversationId, { read: this.d.read }) } catch { /* ignore */ }
      }
      let text = toolSaid(r, call.soft)
      // `wb run start|resume|feed` detaches a driver as `wb start` does (#2039): its notices need a
      // waiter too. A `--dry-run` starts nothing.
      const ranRun = short === 'run'
        && ['start', 'resume', 'feed'].includes(call.args[1] ?? '')
        && !call.args.includes('--dry-run')
      if ((short === 'start' || short === 'feedback' || short === 'resume' || ranRun)
        && this.d.env.WB_AGY_WAKE !== 'off') {
        const armed = isWaiterArmed(this.d.home(), entry.conversationId, this.d.now(), {
          read: this.d.read,
          unlink: this.d.unlink,
        })
        if (!armed) {
          const pluginRoot = this.d.pluginRoot ?? (
            this.d.env.PLUGIN_ROOT?.trim()
              ? expandPath(this.d.env.PLUGIN_ROOT.trim(), this.d.env, entry.cwd)
              : DEFAULT_PLUGIN_ROOT
          )
          const note = rearmNote(pluginRoot, this.d.env)
          if (note) text += `\n${note}`
        }
      }
      return { isError: false, text }
    } finally {
      if (approvalFile) this.d.unlink(approvalFile)
    }
  }
}

export function pingSocket(sockPath: string, timeoutMs = 250): Promise<{ ok: boolean; hostPid?: number } | null> {
  return withShortUnixPath(sockPath, (connectPath) => new Promise((done) => {
    let settled = false
    const finish = (v: { ok: boolean; hostPid?: number } | null) => {
      if (settled) return
      settled = true
      try { sock.destroy() } catch { /* ignore */ }
      done(v)
    }
    const sock = connect(connectPath)
    sock.setTimeout(timeoutMs, () => finish(null))
    sock.on('error', () => finish(null))
    let buf = ''
    sock.on('connect', () => {
      sock.write('{"op":"ping"}\n')
    })
    sock.on('data', (chunk) => {
      buf += String(chunk)
      const nl = buf.indexOf('\n')
      if (nl < 0) return
      try {
        const doc = JSON.parse(buf.slice(0, nl)) as { ok?: unknown; hostPid?: unknown }
        finish(doc?.ok === true ? { ok: true, hostPid: typeof doc.hostPid === 'number' ? doc.hostPid : undefined } : null)
      } catch {
        finish(null)
      }
    })
  }))
}

export async function startGateSocket(
  broker: McpBroker,
  opts: {
    readonly dataDir: string
    readonly hostPid?: number
    readonly sockPath?: string
  },
): Promise<{ readonly sockPath: string; readonly close: () => Promise<void> }> {
  ensurePluginDataDir(opts.dataDir)
  let sockPath = opts.sockPath ?? join(opts.dataDir, 'gate.sock')
  if (!opts.sockPath && existsSync(sockPath)) {
    const alive = await pingSocket(sockPath)
    if (alive?.ok) {
      sockPath = join(opts.dataDir, `gate-${opts.hostPid || process.ppid || process.pid}.sock`)
      if (existsSync(sockPath)) {
        try { unlinkSync(sockPath) } catch { /* ignore */ }
      }
    } else {
      try { unlinkSync(sockPath) } catch { /* ignore */ }
    }
  } else if (existsSync(sockPath)) {
    try { unlinkSync(sockPath) } catch { /* ignore */ }
  }

  const server: Server = createServer((conn: Socket) => {
    let buf = ''
    let processing = false
    let closedConn = false
    conn.on('close', () => { closedConn = true })
    conn.on('end', () => { closedConn = true })
    conn.on('error', () => { closedConn = true })
    const isCanceled = () => closedConn || conn.destroyed || !conn.writable
    const queue: string[] = []
    const flush = async () => {
      if (processing) return
      processing = true
      try {
        while (queue.length) {
          const raw = queue.shift()!
          if (!raw.trim()) continue
          let resp: unknown
          try {
            const req = JSON.parse(raw) as GateReq
            if (req.op === 'ping') {
              resp = { ok: true, hostPid: opts.hostPid ?? null, pid: process.pid }
            } else if (req.op === 'clear') {
              broker.clear(String(req.toolName ?? ''), req.args)
              resp = { ok: true }
            } else if (req.op === 'clear_gated') {
              broker.clearGated(String(req.conversationId ?? ''))
              resp = { ok: true }
            } else if (req.op === 'pretool') {
              resp = await broker.pretool(req, { isCanceled })
              if (isCanceled()) {
                broker.clear(String(req.toolName ?? ''), req.args)
              }
            } else {
              resp = { decision: 'deny', reason: 'workbench: unknown gate operation' }
            }
          } catch (e) {
            resp = { decision: 'deny', reason: `workbench: gate error: ${e instanceof Error ? e.message : String(e)}` }
          }
          if (!isCanceled()) {
            try { conn.write(JSON.stringify(resp) + '\n') } catch { /* closed */ }
          }
        }
      } finally {
        processing = false
      }
    }
    conn.on('data', (chunk) => {
      buf += String(chunk)
      for (;;) {
        const nl = buf.indexOf('\n')
        if (nl < 0) break
        const lineStr = buf.slice(0, nl)
        buf = buf.slice(nl + 1)
        queue.push(lineStr)
      }
      void flush()
    })
  })

  await withShortUnixPath(sockPath, (listenPath) => new Promise<void>((resolveListen, rejectListen) => {
    server.on('error', (err) => rejectListen(err instanceof Error ? err : new Error(String(err))))
    server.listen(listenPath, () => {
      try { chmodSync(sockPath, 0o600) } catch { /* ignore */ }
      resolveListen()
    })
  }))

  let closed = false
  const close = () => new Promise<void>((done) => {
    if (closed) { done(); return }
    closed = true
    try { unlinkSync(sockPath) } catch { /* ignore */ }
    server.close(() => done())
  })

  return { sockPath, close }
}

export function socketCandidates(dataDir: string, hostPid?: number): string[] {
  const out: string[] = []
  if (hostPid && hostPid > 0) {
    const specific = join(dataDir, `gate-${hostPid}.sock`)
    if (existsSync(specific)) out.push(specific)
  }
  out.push(join(dataDir, 'gate.sock'))
  return out
}

export async function queryGateSocket<T = GateDecision>(
  dataDir: string,
  req: GateReq,
  opts: { readonly hostPid?: number; readonly timeoutMs?: number; readonly sockPath?: string } = {},
): Promise<T | null> {
  const paths = opts.sockPath ? [opts.sockPath] : socketCandidates(dataDir, opts.hostPid)
  const timeoutMs = opts.timeoutMs ?? GATE_SOCK_TIMEOUT_MS
  for (const sockPath of paths) {
    if (!existsSync(sockPath)) continue
    const got = await withShortUnixPath(sockPath, (connectPath) => new Promise<T | null>((done) => {
      let settled = false
      const finish = (v: T | null) => {
        if (settled) return
        settled = true
        try { sock.destroy() } catch { /* ignore */ }
        done(v)
      }
      const sock = connect(connectPath)
      sock.setTimeout(timeoutMs, () => finish(null))
      sock.on('error', () => finish(null))
      let buf = ''
      sock.on('connect', () => {
        sock.write(JSON.stringify(req) + '\n')
      })
      sock.on('data', (chunk) => {
        buf += String(chunk)
        const nl = buf.indexOf('\n')
        if (nl < 0) return
        try {
          finish(JSON.parse(buf.slice(0, nl)) as T)
        } catch {
          finish(null)
        }
      })
    }))
    if (got !== null) return got
  }
  return null
}

/** Clears this conversation's unconsumed `gated: true` tickets from the live MCP server, if one runs
 * (`PreInvocation` and `Stop`, #2021). No socket file on disk: nothing to ask, no connect at all. */
export async function clearGatedTickets(
  env: Record<string, string | undefined>,
  conversationId: string,
  hostPid?: number,
): Promise<void> {
  if (!SESSION_RE.test(conversationId)) return
  const dir = gateDir(env)
  if (!socketCandidates(dir, hostPid).some((p) => existsSync(p))) return
  await queryGateSocket(dir, { op: 'clear_gated', conversationId }, { hostPid, timeoutMs: 1500 }).catch(() => null)
}

// --- JSON-RPC 2.0 stdio transport (NDJSON + Content-Length framing)

export interface JsonRpcMessage {
  readonly jsonrpc?: string
  readonly id?: string | number | null
  readonly method?: string
  readonly params?: Record<string, unknown>
}

export async function handleJsonRpc(
  broker: McpBroker,
  msg: JsonRpcMessage,
): Promise<Record<string, unknown> | null> {
  const id = msg.id
  const isNotification = id === undefined || id === null
  const method = String(msg.method ?? '')
  const params = isObj(msg.params) ? msg.params : {}

  if (method === 'initialize') {
    const pv = typeof params.protocolVersion === 'string' && params.protocolVersion
      ? params.protocolVersion
      : DEFAULT_PROTOCOL_VERSION
    return {
      jsonrpc: '2.0',
      id,
      result: {
        protocolVersion: pv,
        capabilities: { tools: {} },
        serverInfo: { name: 'wb', version: '0.0.0' },
      },
    }
  }
  if (method === 'notifications/initialized' || method.startsWith('notifications/')) {
    return null
  }
  if (isNotification) return null

  if (method === 'ping') {
    return { jsonrpc: '2.0', id, result: {} }
  }
  if (method === 'tools/list') {
    return { jsonrpc: '2.0', id, result: { tools: mcpToolSchemas() } }
  }
  if (method === 'tools/call') {
    const toolName = String(params.name ?? '')
    const args = isObj(params.arguments) ? params.arguments : {}
    const res = await broker.callTool(toolName, args)
    return {
      jsonrpc: '2.0',
      id,
      result: {
        content: [{ type: 'text', text: res.text }],
        ...(res.isError ? { isError: true } : {}),
      },
    }
  }
  return {
    jsonrpc: '2.0',
    id,
    error: { code: -32601, message: `Method not found: ${method}` },
  }
}

export function createFrameParser(onMessage: (msg: JsonRpcMessage, framed: boolean) => void) {
  let buf = Buffer.alloc(0)
  return (chunk: unknown) => {
    const next = typeof chunk === 'string' ? Buffer.from(chunk, 'utf8') : (chunk as Buffer)
    buf = Buffer.concat([buf, next])
    for (;;) {
      while (buf.length > 0 && (buf[0] === 0x0d || buf[0] === 0x0a)) {
        buf = buf.subarray(1)
      }
      if (buf.length === 0) break
      const head = buf.subarray(0, Math.min(buf.length, 64)).toString('utf8')
      if (/^content-length:/i.test(head)) {
        const crlf = buf.indexOf('\r\n\r\n')
        const lf = buf.indexOf('\n\n')
        const sepIdx = crlf >= 0 && (lf < 0 || crlf < lf) ? crlf : lf
        const sepLen = crlf >= 0 && (lf < 0 || crlf < lf) ? 4 : 2
        if (sepIdx < 0) break
        const headerStr = buf.subarray(0, sepIdx).toString('utf8')
        const m = /content-length:\s*(\d+)/i.exec(headerStr)
        if (!m) {
          buf = buf.subarray(sepIdx + sepLen)
          continue
        }
        const len = Number(m[1])
        if (buf.length < sepIdx + sepLen + len) break
        const body = buf.subarray(sepIdx + sepLen, sepIdx + sepLen + len).toString('utf8')
        buf = buf.subarray(sepIdx + sepLen + len)
        try { onMessage(JSON.parse(body) as JsonRpcMessage, true) } catch { /* ignore */ }
      } else {
        const nl = buf.indexOf('\n')
        if (nl < 0) break
        const lineStr = buf.subarray(0, nl).toString('utf8').trim()
        buf = buf.subarray(nl + 1)
        if (!lineStr) continue
        try { onMessage(JSON.parse(lineStr) as JsonRpcMessage, false) } catch { /* ignore */ }
      }
    }
  }
}

export async function runMcpServer(
  env: Record<string, string | undefined> = process.env,
): Promise<number> {
  const dataDir = gateDir(env)
  const host = findHostAgy()
  const deps = defaultMcpDeps(env)
  const broker = new McpBroker(deps)
  const gate = await startGateSocket(broker, { dataDir, hostPid: host?.pid })
  const listener = startListenerLifecycle({ env, hostPid: host?.pid, run: deps.run, read: deps.read })
  const driverBeat = startDriverBeatLifecycle({ env, hostPid: host?.pid, run: deps.run, read: deps.read })

  let queue = Promise.resolve()
  const writeMsg = (resp: Record<string, unknown>, framed: boolean) => {
    const body = JSON.stringify(resp)
    if (framed) {
      process.stdout.write(`Content-Length: ${Buffer.byteLength(body, 'utf8')}\r\n\r\n${body}`)
    } else {
      process.stdout.write(`${body}\n`)
    }
  }

  const feed = createFrameParser((msg, framed) => {
    queue = queue.then(async () => {
      const resp = await handleJsonRpc(broker, msg)
      if (resp) writeMsg(resp, framed)
    }).catch(() => {})
  })

  await new Promise<void>((done) => {
    let finished = false
    const stop = () => {
      if (finished) return
      finished = true
      driverBeat.stop()
      void queue.then(() => listener.stop()).then(() => gate.close()).then(() => done())
    }
    process.stdin.on('data', feed)
    process.stdin.on('end', stop)
    process.stdin.on('close', stop)
    process.stdin.on('error', stop)
    process.on('SIGTERM', stop)
    process.on('SIGINT', stop)
    process.stdin.resume()
  })
  return 0
}
