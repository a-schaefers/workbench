// Fail-closed consent gates, skip-permissions verifier, guarded paths, upstream/coding/local_only
// gates, and claude-calls/ tracking for Antigravity CLI (#1976).
// Runs via `./bin/pretool-fast PreToolUse|PostToolUse` -> `./bin/run hook PreToolUse|PostToolUse`.
import { execFile } from 'node:child_process'
import { createHash } from 'node:crypto'
import {
  existsSync, mkdirSync, readdirSync, readFileSync, realpathSync, renameSync, statSync, unlinkSync, writeFileSync,
} from 'node:fs'
import { basename, dirname, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { codingGate, gateOf } from '../mod/hooks/core.ts'
import {
  NOW_AWAY, absolutePath, gatedWhere, githubAimsUpstream, inside, originIs, outwardPlaces,
  removedBy, runs, sendsNow, shownCommand, shownInput, trackedAims, trackedWhere, upstreamAim,
  newShell, type Aim, type Where,
} from '../mod/hooks/shell.ts'
import { AGY as SAY } from '../mod/hooks/story.ts'
import {
  CONSENT_WAITING, LOCAL_ASK, LOCAL_QUESTION, SESSION_RE, WAITING_YES, askedFor, gatedChange,
  parseVerdicts, topicsOf, type Verdicts,
} from '../opencode-plugin/consent.ts'
import {
  AGENTS_FILE, APPROVAL_OWN, CHAT_KEY_OWN, ONLY, ROUTES_EDIT,
  SEND_VIA_TOOL, TOKENS_DIR, UPSTREAM_AWAY, UPSTREAM_NEVER, UPSTREAM_OWN, UPSTREAM_QUEUE,
  allowances, chatKeyFile, chatKeyUse, chatPort, codingMode, editedText, expandPath, guarded,
  localOnlyRefusal, places, postingMode, shellRefusal, taskOfPath, upstreamFile, upstreamMode,
  wordPath, type Command, type Env, type Places,
} from '../opencode-plugin/gates.ts'
import { simpleWords } from '../opencode-plugin/words.ts'
import {
  FORCE_ASK_TTL_MS, HOOK_DRY_MS, canonicalize, ensurePluginDataDir, findHostAgy, gateDir, mcpWbRunner,
  pluginDataDir, queryGateSocket, stripToolSummary,
  type GateDecision, type GateReq, type Promptable, type Ran, type RunWb,
} from './mcp.ts'
import { WAITER_FUTURE_SKEW_S, WAITER_STALE_S, waiterFilePath } from './notices.ts'
import { wbHome } from './wb.ts'

export type HookEvent = 'PreToolUse' | 'PostToolUse'
export type Row = Record<string, unknown>

export interface ConsentPayload {
  readonly conversationId?: string
  readonly conversation_id?: string
  readonly transcriptPath?: string
  readonly transcript_path?: string
  readonly cwd?: string
  readonly workspacePath?: string
  readonly workspace_path?: string
  readonly workspacePaths?: readonly string[]
  readonly workspace_paths?: readonly string[]
  readonly toolCall?: {
    readonly id?: string
    readonly name?: string
    readonly args?: unknown
    readonly arguments?: unknown
  }
  readonly tool_call?: {
    readonly id?: string
    readonly name?: string
    readonly args?: unknown
    readonly arguments?: unknown
  }
  readonly toolCallId?: string
  readonly id?: string
  readonly toolName?: string
  readonly tool_name?: string
  readonly name?: string
  readonly args?: unknown
  readonly arguments?: unknown
  readonly input?: unknown
  readonly tool_input?: unknown
  readonly error?: unknown
  readonly toolResult?: { readonly error?: unknown }
  readonly result?: { readonly error?: unknown }
}

export type StrictReadResult =
  | { readonly kind: 'ok'; readonly text: string }
  | { readonly kind: 'absent' }
  | { readonly kind: 'error'; readonly why: string }

export interface ConsentDeps {
  readonly env: Env
  readonly cwd: () => string
  readonly pluginRoot: string
  readonly dataDir: string
  readonly hostPid?: number
  readonly now: () => number
  readonly read: (path: string) => string | undefined
  readonly readStrict: (path: string) => StrictReadResult
  readonly writeAtomic: (path: string, content: string) => void
  readonly unlink: (path: string) => void
  readonly exists: (path: string) => boolean
  readonly list: (dir: string) => string[]
  readonly real: (path: string) => string
  readonly run: RunWb
  readonly git: (args: readonly string[], cwd: string) => Promise<string>
  readonly origin: (dir: string) => Promise<string>
  readonly remotes: (dir: string) => Promise<string>
  readonly canPush: (slug: string) => Promise<boolean>
  readonly readHostArgv?: () => readonly string[] | null
  readonly readHostAgy?: () => { readonly pid: number; readonly argv: readonly string[]; readonly argvExact?: boolean } | null
  readonly queryGate: (dataDir: string, req: GateReq) => Promise<GateDecision | null>
  readonly asks?: (session: string) => Promise<Verdicts | null>
  readonly away?: (session: string) => Promise<boolean>
  readonly chat?: (session: string, text: string) => Promise<void>
}

export const DEFAULT_PLUGIN_ROOT = fileURLToPath(new URL('.', import.meta.url)).replace(/\/$/, '')
export const ALLOWED_TOOL_PERMISSIONS = new Set(['', 'request-review', 'proceed-in-sandbox', 'strict'])
export const PUSH_RECHECK_MS = 10 * 60_000
export const DRY_MS = 60_000
export const RUN_MS = 120_000
export const CODING_SAID = 'Allow, in the workbench prompt'

const FILE_SEARCH_TOOLS = new Set([
  'read_file', 'write_file', 'edit_file', 'grep_search', 'find_by_name', 'list_dir',
])
const WRITE_TOOLS = new Set(['write_file', 'edit_file'])
const PATH_ARG_KEYS = [
  'Path', 'AbsolutePath', 'SearchPath', 'SearchDirectory', 'DirectoryPath',
  'TargetFile', 'TargetDirectory', 'path', 'filePath', 'directory',
] as const

const isObj = (v: unknown): v is Row => !!v && typeof v === 'object' && !Array.isArray(v)
const readUtf8 = (p: string): string | undefined => { try { return readFileSync(p, 'utf8') } catch { return undefined } }
const realOf = (p: string): string => { try { return realpathSync(p) } catch { return p } }

export function strictReadUtf8(path: string): StrictReadResult {
  try {
    return { kind: 'ok', text: readFileSync(path, 'utf8') }
  } catch (e) {
    const code = (e as { code?: unknown } | undefined)?.code
    if (code === 'ENOENT' || code === 'ENOTDIR') return { kind: 'absent' }
    return { kind: 'error', why: code ? String(code) : 'read error' }
  }
}

function writeAtomicFile(path: string, content: string): void {
  mkdirSync(dirname(path), { recursive: true, mode: 0o700 })
  const tmp = `${path}.${process.pid}.${Math.random().toString(36).slice(2)}.tmp`
  writeFileSync(tmp, content, 'utf8')
  renameSync(tmp, path)
}

export function defaultConsentDeps(env: Env = process.env): ConsentDeps {
  const host = findHostAgy()
  const home = () => wbHome(env)
  const place = () => places(env, process.cwd())
  let verdicts: { key: string; got: Verdicts } | undefined

  const run: RunWb = mcpWbRunner(env)

  const git = (args: readonly string[], cwd: string) => new Promise<string>((done) => {
    const child = execFile('git', ['-C', cwd, ...args], { timeout: 5000, maxBuffer: 1 << 20 },
      (e, stdout) => done(e ? '' : String(stdout ?? '')))
    child.stdin.end('')
  })

  const askFiles = () => {
    const p = place()
    const studio = env.WB_STUDIO ? expandPath(env.WB_STUDIO, env, process.cwd()) : join(p.user, '.config', 'workbench', 'studio')
    return [join(studio, 'studio.json'), join(studio, 'how-you-work.md'), upstreamFile(p), join(p.home, 'coding.json')]
  }

  return {
    env,
    cwd: () => process.cwd(),
    pluginRoot: env.PLUGIN_ROOT?.trim() ? expandPath(env.PLUGIN_ROOT.trim(), env, process.cwd()) : DEFAULT_PLUGIN_ROOT,
    dataDir: gateDir(env),
    hostPid: host?.pid,
    now: () => Date.now(),
    read: readUtf8,
    readStrict: strictReadUtf8,
    writeAtomic: writeAtomicFile,
    unlink: (p) => { try { unlinkSync(p) } catch { /* absent */ } },
    exists: (p) => existsSync(p),
    list: (d) => { try { return readdirSync(d) } catch { return [] } },
    real: realOf,
    run,
    git,
    origin: (cwd) => git(['remote', 'get-url', 'origin'], cwd),
    remotes: (cwd) => git(['remote', '-v'], cwd),
    canPush: (slug) => new Promise<boolean>((done) => {
      const child = execFile('gh', ['api', `repos/${slug}`, '--jq', '.permissions.push'], { timeout: 8000, maxBuffer: 1 << 16 },
        (e, stdout) => done(!e && String(stdout ?? '').trim() === 'true'))
      child.stdin.end('')
    }),
    readHostAgy: () => host,
    queryGate: (dataDir, req) => queryGateSocket(dataDir, req, { hostPid: host?.pid }),
    asks: async (session) => {
      const key = askFiles().map((f) => {
        const st = statSync(f, { throwIfNoEntry: false })
        return st ? `${st.size}@${st.mtimeMs}` : '-'
      }).join('|')
      if (verdicts?.key === key) return verdicts.got
      const got = parseVerdicts((await run(['studio', 'asks', '--json'], { session, timeout: HOOK_DRY_MS })).out)
      if (got) verdicts = { key, got }
      return got
    },
    away: async (session) => {
      let at = 0
      try { at = Number(JSON.parse(readUtf8(join(home(), 'chat', 'away.json')) ?? '{}')?.at) || 0 } catch { /* none */ }
      if (!(at > 0)) return false
      const r = await run(['chat', 'away'], { session, timeout: HOOK_DRY_MS })
      return r.code === 0 && r.out.trim() === 'away'
    },
    chat: async (session, text) => {
      await run(['chat', 'reply', `--text=${text}`, '--to=user'], { session, timeout: HOOK_DRY_MS })
    },
  }
}

export const skipRefusal = (why: string): string =>
  `workbench: not done: cannot prompt safely (${why}); this gate fails closed when prompts may be skipped. `
  + 'Run with `agy --mode auto` (which prompts on explicit approvals) or run this in your own terminal / Settings.'

const ALLOWED_CLI_MODES = new Set(['', 'auto', 'request-review', 'proceed-in-sandbox', 'strict'])

function parseGoBool(raw: string): 'true' | 'false' | 'invalid' {
  if (raw === '1' || raw === 't' || raw === 'T' || raw === 'true' || raw === 'TRUE' || raw === 'True') return 'true'
  if (raw === '0' || raw === 'f' || raw === 'F' || raw === 'false' || raw === 'FALSE' || raw === 'False') return 'false'
  return 'invalid'
}

// Parse host agy CLI flags using Go `flag` rules (-x and --x equivalent, =value allowed, -- stops flags).
function parseAgyArgv(
  argv: readonly string[],
): { readonly ok: true; readonly settingsFlags: string[] } | { readonly ok: false; readonly why: string } {
  const settingsFlags: string[] = []
  const args = argv.slice(1)
  for (let i = 0; i < args.length; i++) {
    const a = args[i]!
    if (a === '--') break
    if (i === 0 && a === 'acp') return { ok: false, why: 'non-interactive acp server mode is active' }
    if (!a.startsWith('-') || a === '-') continue
    if (a.startsWith('---')) return { ok: false, why: `malformed flag ${a}` }
    const rest = a.startsWith('--') ? a.slice(2) : a.slice(1)
    const eq = rest.indexOf('=')
    const name = eq >= 0 ? rest.slice(0, eq) : rest
    const inlineVal = eq >= 0 ? rest.slice(eq + 1) : undefined

    if (name === 'dangerously-skip-permissions') {
      if (inlineVal === undefined) {
        return { ok: false, why: '--dangerously-skip-permissions is active' }
      }
      const b = parseGoBool(inlineVal)
      if (b === 'true') return { ok: false, why: '--dangerously-skip-permissions is active' }
      if (b === 'invalid') return { ok: false, why: `unparseable boolean in ${a}` }
    } else if (name === 'p' || name === 'print' || name === 'prompt') {
      return { ok: false, why: `non-interactive print mode (-${name}) is active` }
    } else if (name === 'settings') {
      if (inlineVal !== undefined) {
        if (!inlineVal) return { ok: false, why: '--settings value is empty' }
        settingsFlags.push(inlineVal)
      } else {
        if (i + 1 >= args.length) return { ok: false, why: '--settings flag has no value' }
        settingsFlags.push(args[++i]!)
      }
    } else if (name === 'mode' || name === 'approval-mode') {
      const value = inlineVal !== undefined ? inlineVal : (i + 1 < args.length ? args[++i] : undefined)
      if (value === undefined) return { ok: false, why: `-${name} flag has no value` }
      if (!ALLOWED_CLI_MODES.has(value)) return { ok: false, why: `-${name} is "${value}"` }
    }
  }
  return { ok: true, settingsFlags }
}

// Fail-closed skip-permissions verifier: re-evaluated fresh on every gated PreToolUse call.
export function verifyPromptable(opts: {
  readonly env: Env
  readonly cwd: string
  readonly workspacePaths?: readonly string[]
  readonly transcriptPath?: string
  readonly readStrict: (path: string) => StrictReadResult
  readonly readHostArgv?: () => readonly string[] | null
  readonly readHostAgy?: () => { readonly pid: number; readonly argv: readonly string[]; readonly argvExact?: boolean } | null
}): Promptable {
  const fail = (why: string): Promptable => ({ ok: false, reason: skipRefusal(why) })

  if (opts.env.WB_HEADLESS) return fail(`headless session WB_HEADLESS=${opts.env.WB_HEADLESS}`)
  if (opts.env.WB_SCHEDULE) return fail(`scheduled run WB_SCHEDULE=${opts.env.WB_SCHEDULE}`)

  let argv: readonly string[] | null
  if (opts.readHostArgv) {
    argv = opts.readHostArgv()
  } else {
    const host = opts.readHostAgy ? opts.readHostAgy() : findHostAgy()
    if (!host || host.argv.length === 0) return fail('host agy process argv could not be read')
    // A whitespace-split `ps` line is no argv: `--settings` JSON, a prompt's `-p` or `--` would be misread.
    if (host.argvExact === false) return fail('exact host agy process argv could not be read')
    argv = host.argv
  }
  if (!argv || argv.length === 0) return fail('host agy process argv could not be read')

  const parsedArgv = parseAgyArgv(argv)
  if (!parsedArgv.ok) return fail(parsedArgv.why)
  const settingsFlags = parsedArgv.settingsFlags

  let effective = ''
  const applySettingsObj = (rawText: string, label: string): Promptable | null => {
    let parsed: unknown
    try {
      parsed = JSON.parse(rawText)
    } catch {
      return fail(`invalid JSON in ${label}`)
    }
    if (!isObj(parsed)) return fail(`non-object JSON in ${label}`)
    if (parsed.toolPermission !== undefined) {
      if (typeof parsed.toolPermission !== 'string') return fail(`non-string toolPermission in ${label}`)
      effective = parsed.toolPermission
    }
    return null
  }

  const home = opts.env.HOME ?? '~'
  const wsDirs: string[] = []
  for (const d of [...(opts.workspacePaths ?? []), opts.cwd]) {
    if (d && !wsDirs.includes(d)) wsDirs.push(d)
  }

  const diskFiles: Array<{ path: string; label: string }> = [
    { path: join(home, '.gemini', 'antigravity-cli', 'settings.json'), label: 'user settings.json' },
    ...wsDirs.flatMap((ws) => [
      { path: join(ws, '.gemini', 'antigravity-cli', 'settings.json'), label: `workspace settings (${ws}/.gemini/antigravity-cli/settings.json)` },
      { path: join(ws, '.agents', 'settings.json'), label: `workspace settings (${ws}/.agents/settings.json)` },
    ]),
  ]

  for (const f of diskFiles) {
    const res = opts.readStrict(f.path)
    if (res.kind === 'absent') continue
    if (res.kind === 'error') return fail(`unreadable ${f.label} (${res.why})`)
    const bad = applySettingsObj(res.text, f.label)
    if (bad) return bad
  }

  for (const s of settingsFlags) {
    const trimmed = s.trim()
    if (trimmed.startsWith('{')) {
      const bad = applySettingsObj(trimmed, '--settings inline JSON')
      if (bad) return bad
    } else {
      const p = expandPath(s, opts.env, opts.cwd)
      const res = opts.readStrict(p)
      if (res.kind !== 'ok') return fail(`unreadable --settings file (${p})`)
      const bad = applySettingsObj(res.text, `--settings (${p})`)
      if (bad) return bad
    }
  }

  if (!ALLOWED_TOOL_PERMISSIONS.has(effective)) {
    return fail(`toolPermission is "${effective}"`)
  }

  const tPath = (opts.transcriptPath ?? '').trim()
  if (!tPath) return fail('missing transcriptPath')
  const tRes = opts.readStrict(tPath)
  if (tRes.kind !== 'ok') return fail(`unreadable transcriptPath (${tPath})`)

  let transcriptMode: 'ok' | 'always-proceed' = 'ok'
  for (const rawLine of tRes.text.split('\n')) {
    const lineStr = rawLine.trim()
    if (!lineStr) continue
    let text = lineStr
    try {
      const row = JSON.parse(lineStr) as { source?: unknown; content?: unknown }
      if (isObj(row)) {
        if (row.source === 'MODEL') continue
        if (typeof row.content === 'string') text = row.content
      }
    } catch { /* plain text transcript line */ }
    if (!text.includes('<USER_SETTINGS_CHANGE>')) continue
    for (const m of text.matchAll(/<USER_SETTINGS_CHANGE>[\s\S]*?(?:<\/USER_SETTINGS_CHANGE>|$)/g)) {
      const hits = [...m[0].matchAll(/\b(always-proceed|request-review|proceed-in-sandbox|strict)\b/g)]
      const last = hits.at(-1)?.[1]
      if (last === 'always-proceed') transcriptMode = 'always-proceed'
      else if (last) transcriptMode = 'ok'
    }
  }

  if (transcriptMode === 'always-proceed') {
    return fail('transcript <USER_SETTINGS_CHANGE> switched toolPermission to always-proceed')
  }

  return { ok: true }
}

const mapToolNames = (msg: string): string =>
  msg
    .replace(/\bworkbench_route\b/g, 'mcp_workbench_wb_route')
    .replace(/\bworkbench_start\b/g, 'mcp_workbench_wb_start')
    .replace(/\bworkbench_settings_set\b/g, 'mcp_workbench_wb_settings_set')
    .replace(/\bworkbench_patch_send\b/g, 'mcp_workbench_wb_patch_send')

const isPluginDataPath = (abs: string, d: ConsentDeps): boolean => {
  const dirs = [d.dataDir, pluginDataDir(d.env), gateDir(d.env)]
  const base = basename(abs)
  for (const data of dirs) {
    if (!data) continue
    const dataReal = d.real(data)
    if (inside(abs, data) || inside(d.real(abs), dataReal)
      || ((base === 'gate.sock' || /^gate-\d+\.sock$/.test(base))
        && (dirname(abs) === data || dirname(d.real(abs)) === dataReal))) {
      return true
    }
  }
  return false
}

const isPluginRootPath = (abs: string, d: ConsentDeps): boolean => {
  const root = d.pluginRoot
  return inside(abs, root) || inside(d.real(abs), d.real(root))
}

const isWaitWrapperPath = (abs: string, d: ConsentDeps): boolean => {
  const own = join(d.pluginRoot, 'bin', 'wb-agy-wait')
  const ownReal = join(d.real(d.pluginRoot), 'bin', 'wb-agy-wait')
  return abs === own || d.real(abs) === ownReal
}

const isKeyPath = (abs: string, p: Places, real: (x: string) => string, orDir: boolean): boolean => {
  const file = chatKeyFile(p)
  const tokDir = join(p.user, TOKENS_DIR)
  return abs === file || (orDir && abs === dirname(file)) || real(abs) === real(file)
    || abs === join(dirname(file), AGENTS_FILE)
    || abs === tokDir || abs.startsWith(`${tokDir}/`)
}

function antigravityEditedText(tool: string, args: Row, now: string): string {
  if (tool === 'write_file') {
    const content = String(args.Content ?? args.content ?? '')
    return args.Append === true || args.append === true ? now + content : content
  }
  if (typeof args.Target === 'string') {
    const target = args.Target
    const repl = String(args.Replacement ?? '')
    return target ? now.split(target).join(repl) : now
  }
  return editedText('edit', args, now) ?? now
}

function expandPluginVars(v: string, d: ConsentDeps): string {
  return v
    .replace(/^\$(?:\{PLUGIN_DATA\}|PLUGIN_DATA\b)/, d.dataDir)
    .replace(/^\$(?:\{PLUGIN_ROOT\}|PLUGIN_ROOT\b)/, d.pluginRoot)
}

function pluginWordPath(w: string, dir: string, p: Places, d: ConsentDeps): string {
  return wordPath(expandPluginVars(w, d), dir, p)
}

function extractPaths(args: Row, cwd: string, p: Places, d: ConsentDeps): string[] {
  const out: string[] = []
  for (const k of PATH_ARG_KEYS) {
    const v = args[k]
    if (typeof v !== 'string' || !v.trim()) continue
    out.push(pluginWordPath(v.trim(), cwd, { ...p, user: p.user }, d) || resolve(cwd, v.trim()))
  }
  return [...new Set(out)]
}

export const VERIFIER_FILES_OWN =
  'workbench: not allowed: Antigravity settings.json and conversation transcript files are trusted by Workbench consent gates and cannot be accessed or modified by the model.'

const AGENT_SETTINGS_DIRS = ['.agents', '.agent', '_agents', '_agent'] as const

function hostSettingsFiles(cwd: string, d: ConsentDeps): string[] {
  const argv = d.readHostArgv ? d.readHostArgv() : (findHostAgy()?.argv ?? null)
  if (!argv || argv.length === 0) return []
  const parsed = parseAgyArgv(argv)
  if (!parsed.ok) return []
  const out: string[] = []
  for (const s of parsed.settingsFlags) {
    const trimmed = s.trim()
    if (trimmed && !trimmed.startsWith('{')) {
      out.push(expandPath(s, d.env, cwd))
    }
  }
  return out
}

export function isVerifierTrustedPath(
  abs: string,
  cwd: string,
  wsPaths: readonly string[],
  transcriptPath: string,
  d: ConsentDeps,
  isSearch: boolean = false,
): boolean {
  const home = d.env.HOME ?? ''
  const wsDirs: string[] = []
  for (const ws of [cwd, ...wsPaths]) {
    if (ws && !wsDirs.includes(ws)) wsDirs.push(ws)
  }

  const exactFiles = new Set<string>()
  const guardedDirs = new Set<string>()
  if (home) {
    const userAgyDir = join(home, '.gemini', 'antigravity-cli')
    exactFiles.add(join(userAgyDir, 'settings.json'))
    exactFiles.add(join(userAgyDir, 'settings.json.bak'))
    exactFiles.add(join(home, '.gemini', 'config', 'config.json'))
    guardedDirs.add(userAgyDir)
  }
  for (const ws of wsDirs) {
    const wsAgyDir = join(ws, '.gemini', 'antigravity-cli')
    exactFiles.add(join(wsAgyDir, 'settings.json'))
    exactFiles.add(join(wsAgyDir, 'settings.json.bak'))
    guardedDirs.add(wsAgyDir)
    for (const sub of AGENT_SETTINGS_DIRS) {
      const agentDir = join(ws, sub)
      exactFiles.add(join(agentDir, 'settings.json'))
      exactFiles.add(join(agentDir, 'settings.json.bak'))
      guardedDirs.add(agentDir)
    }
  }
  for (const sf of hostSettingsFiles(cwd, d)) {
    exactFiles.add(sf)
  }
  const tPath = transcriptPath.trim()
  if (tPath) {
    exactFiles.add(tPath)
    exactFiles.add(join(dirname(tPath), 'transcript.jsonl'))
    exactFiles.add(join(dirname(tPath), 'transcript_full.jsonl'))
  }

  const exactReal = new Set<string>()
  for (const f of exactFiles) {
    exactReal.add(f)
    exactReal.add(d.real(f))
  }
  const dirReal = new Set<string>()
  for (const dir of guardedDirs) {
    dirReal.add(dir)
    dirReal.add(d.real(dir))
  }

  for (const cand of [abs, d.real(abs)]) {
    if (!cand) continue
    if (exactReal.has(cand)) return true
    if (cand.endsWith('/.gemini/antigravity-cli/settings.json') || cand.endsWith('/.gemini/antigravity-cli/settings.json.bak')) return true
    if (/\/(?:\.agents|\.agent|_agents|_agent)\/settings\.json(?:\.bak)?$/.test(cand)) return true
    if (/\/brain\/[^/]+\/\.system_generated\/logs\/transcript(?:_full)?\.jsonl$/.test(cand)) return true
    if (isSearch) {
      for (const gd of dirReal) {
        if (inside(cand, gd)) return true
      }
      if (/\/(?:\.agents|\.agent|_agents|_agent|\.gemini\/antigravity-cli|\.system_generated\/logs)(?:\/|$)/.test(cand)) {
        return true
      }
    }
  }
  return false
}

export function commandTouchesVerifierFiles(
  command: string,
  dir: string,
  wsPaths: readonly string[],
  transcriptPath: string,
  d: ConsentDeps,
): boolean {
  const p = places(d.env, dir)
  const tPath = transcriptPath.trim()
  const hostFiles = hostSettingsFiles(dir, d)
  const mentionsSensitiveText = (text: string): boolean => {
    if (/\.gemini\/(?:antigravity-cli\/settings|config\/config)\.json(?=$|[^A-Za-z0-9_.-])/.test(text)) return true
    if (/(?:\.agents|\.agent|_agents|_agent)\/settings\.json(?=$|[^A-Za-z0-9_.-])/.test(text)) return true
    if (/(?:^|[\s'"`=/\\])transcript(?:_full)?\.jsonl(?=$|[\s'"`;&|)])/.test(text)) return true
    if (tPath && (text.includes(tPath) || text.includes(d.real(tPath)))) return true
    for (const sf of hostFiles) {
      if (sf && (text.includes(sf) || text.includes(d.real(sf)))) return true
    }
    return false
  }
  if (mentionsSensitiveText(command)) return true

  const info = newShell()
  for (const r of runs(command, false, info)) {
    for (const w of [...r.words, ...(info.writes.get(r.words) ?? []), ...removedBy(r.words)]) {
      const candidates = [w]
      const eq = w.indexOf('=')
      if (eq >= 0 && eq + 1 < w.length) candidates.push(w.slice(eq + 1))
      for (const cw of candidates) {
        const wp = pluginWordPath(cw, dir, p, d)
        if (wp && isVerifierTrustedPath(wp, dir, wsPaths, transcriptPath, d, true)) return true
      }
    }
    if (r.code && mentionsSensitiveText(r.code)) return true
  }
  return false
}

function codingBindingKey(conversationId: string, callId: string, toolName: string, args: Row): string {
  return createHash('sha256')
    .update(JSON.stringify([conversationId, callId, toolName, canonicalize(stripToolSummary(args))]))
    .digest('hex')
}

function sweepCodingMarkers(d: ConsentDeps, conversationId: string): void {
  const now = d.now()
  for (const name of d.list(d.dataDir)) {
    if (!name.startsWith('coding-ask-') || !name.endsWith('.json')) continue
    const path = join(d.dataDir, name)
    let remove = false
    try {
      const info = JSON.parse(d.read(path) ?? '') as { conversationId?: unknown; expiresAt?: unknown }
      if (!isObj(info) || info.conversationId === conversationId || typeof info.expiresAt !== 'number' || now >= info.expiresAt) {
        remove = true
      }
    } catch {
      remove = true
    }
    if (remove) d.unlink(path)
  }
}

function markerKey(callId: string, conversationId: string, fallback: string): string {
  const clean = callId.replace(/[^A-Za-z0-9_-]/g, '')
  if (clean) return clean
  return createHash('sha256').update(`${conversationId}\0${fallback}`).digest('hex').slice(0, 24)
}

function commandTouchesPluginData(command: string, dir: string, d: ConsentDeps): boolean {
  const p = places(d.env, dir)
  const dirs = [...new Set([d.dataDir, pluginDataDir(d.env), gateDir(d.env)].filter(Boolean))]
  if (/\$\{?(?:PLUGIN_DATA|WB_AGY_GATE_DIR)\}?/.test(command)) return true
  for (const data of dirs) {
    const dataReal = d.real(data)
    if (command.includes(data) || command.includes(dataReal)) return true
  }
  if (/(?:^|[\s'"`=/])(?:gate\.sock|agy-gate)(?![\w.-])/.test(command)) return true
  const info = newShell()
  for (const r of runs(command, false, info)) {
    for (const w of [...r.words, ...(info.writes.get(r.words) ?? [])]) {
      const wp = pluginWordPath(w, dir, p, d)
      if (wp && isPluginDataPath(wp, d)) return true
    }
    if (r.code && (r.code.includes('gate.sock') || r.code.includes('agy-gate') || r.code.includes('PLUGIN_DATA')
      || dirs.some((data) => r.code!.includes(data)))) return true
  }
  return false
}

function commandTouchesPluginRoot(command: string, dir: string, d: ConsentDeps): boolean {
  const p = places(d.env, dir)
  const root = d.pluginRoot
  const rootReal = d.real(root)
  const info = newShell()
  for (const r of runs(command, false, info)) {
    const cmdWord = r.words[r.gate.at] ?? r.words[0] ?? ''
    const cmdPath = cmdWord ? pluginWordPath(cmdWord, dir, p, d) : ''
    // Direct invocation of hook runners / cli.ts
    for (const w of r.words) {
      const wp = pluginWordPath(w, dir, p, d)
      if (wp && isPluginRootPath(wp, d) && (wp.endsWith('/bin/run') || wp.endsWith('/bin/pretool-fast') || wp.endsWith('/cli.ts'))) {
        return true
      }
      if (/(?:^|\/)(?:bin\/run|pretool-fast|agy-plugin\/cli\.ts)$/.test(w)) {
        // Only deny direct execution when run as command or passed to sh/bun/node/opencode
        if (w === cmdWord || /^(?:bash|sh|zsh|dash|ksh|ash|fish|bun|node|deno|opencode|env|exec|nohup|timeout|command)$/.test(basename(cmdWord))) {
          return true
        }
      }
    }
    if (cmdPath && isPluginRootPath(cmdPath, d) && !isWaitWrapperPath(cmdPath, d)) return true
    // Redirect writes into plugin root
    for (const w of info.writes.get(r.words) ?? []) {
      const wp = pluginWordPath(w, dir, p, d)
      if (wp && isPluginRootPath(wp, d)) return true
    }
    // Removals or file-writing commands targeting plugin root
    for (const w of removedBy(r.words)) {
      const wp = pluginWordPath(w, dir, p, d)
      if (wp && isPluginRootPath(wp, d)) return true
    }
    if (['cp', 'mv', 'tee', 'install', 'ln', 'dd', 'chmod', 'chown', 'rsync'].includes(r.gate.word)) {
      for (const w of r.words.slice(r.gate.at + 1)) {
        if (w.startsWith('-')) continue
        const wp = pluginWordPath(w, dir, p, d)
        if (wp && isPluginRootPath(wp, d)) return true
      }
    }
    if (r.code && (r.code.includes(`${root}/bin/`) || r.code.includes(`${rootReal}/bin/`) || r.code.includes('pretool-fast'))) {
      return true
    }
  }
  return false
}

const pushableCache = new Map<string, { ok: boolean; at: number }>()

async function isMaintainer(d: ConsentDeps, slugs: readonly string[]): Promise<boolean> {
  if (!slugs.length) return false
  const now = d.now()
  for (const slug of slugs) {
    const hit = pushableCache.get(slug)
    if (hit && (hit.ok || now - hit.at < PUSH_RECHECK_MS)) {
      if (!hit.ok) return false
      continue
    }
    const ok = await d.canPush(slug).catch(() => false)
    pushableCache.set(slug, { ok, at: now })
    if (!ok) return false
  }
  return true
}

function whereOf(d: ConsentDeps, cwd: string): Where & { home: string; root: string } {
  const home = d.env.HOME ?? ''
  const root = places(d.env, cwd).home
  let patches: Row = {}
  try {
    const got = JSON.parse(d.read(join(root, 'patches.json')) ?? '{}')
    if (isObj(got)) patches = got
  } catch { /* defaults */ }
  const agyPlugins = [
    join(home, '.gemini', 'config', 'plugins'),
    join(home, '.local', 'share', 'workbench', 'agy-plugin'),
  ]
  return {
    home,
    root,
    ...gatedWhere({
      patches,
      home,
      cwd,
      root,
      source: d.env.WB_SOURCE,
      claudeConfig: d.env.CLAUDE_CONFIG_DIR,
      pluginCache: d.env.CLAUDE_CODE_PLUGIN_CACHE_DIR,
      plugins: agyPlugins,
    }),
  }
}

async function effectiveSendMode(d: ConsentDeps, session: string, cwd: string): Promise<string> {
  const m = upstreamMode(d.read(upstreamFile(places(d.env, cwd))))
  if (m === 'never' || !d.asks) return m
  return postingMode(m, (await d.asks(session).catch(() => null))?.github?.ask ?? null)
}

async function checkUpstreamShell(
  d: ConsentDeps,
  session: string,
  command: string,
  dir: string,
  promptable: Promptable,
): Promise<GateDecision | null> {
  if (!/\b(?:gh|git|wb|workbench)\b/i.test(command)) return null
  const g = whereOf(d, dir)

  // Check `wb upstream send ... --now` in daily/ask mode: direct to mcp_workbench_wb_upstream
  if (sendsNow(command)) {
    const mode = await effectiveSendMode(d, session, dir)
    if (mode === 'daily' || mode === 'ask') {
      return {
        decision: 'deny',
        reason: 'workbench: not sent: `wb upstream send --now` goes through `mcp_workbench_wb_upstream`, '
          + 'which shows the waiting posts and asks the user first; nothing ran.',
      }
    }
  }

  let aim = upstreamAim(command, dir, g.home, g.slugs, g.dirs, g.root, g.plugins)
  if ((!aim.why || aim.why === 'send') && aim.outAt.length) {
    const dirs = g.dirs.map(d.real)
    for (const p of aim.outAt) {
      const real = d.real(p)
      if (real !== p && dirs.some((x) => inside(real, x))) {
        aim = { ...aim, why: 'dir', at: p, send: aim.why === 'send' ? aim : undefined }
        break
      }
    }
  }

  const developer = async (at: string): Promise<boolean> => {
    if ([...g.dirs, ...g.plugins].some((x) => inside(at, x))) return false
    return originIs(await d.origin(at), g.slugs)
  }

  const cleared = async (a: Aim): Promise<boolean> => {
    if (a.why === 'plugin' && !a.named && !originIs(await d.origin(a.at), g.slugs)) return true
    if (a.why === 'slug' && (await developer(a.at))) return true
    return isMaintainer(d, g.slugs)
  }

  if (aim.why && aim.why !== 'send' && !(await cleared(aim))) {
    const mode = await effectiveSendMode(d, session, dir)
    if (mode !== 'auto') {
      if (mode !== 'ask') {
        return { decision: 'deny', reason: mode === 'never' ? UPSTREAM_NEVER : mapToolNames(UPSTREAM_QUEUE) }
      }
      if (aim.send) {
        return { decision: 'deny', reason: mapToolNames(SEND_VIA_TOOL) }
      }
      if (d.away && (await d.away(session))) {
        return { decision: 'deny', reason: UPSTREAM_AWAY }
      }
      if (!promptable.ok) {
        return { decision: 'deny', reason: promptable.reason! }
      }
      return {
        decision: 'force_ask',
        reason: `The driver wants to send this to GitHub (${g.slug}), publicly: ${shownCommand(command, aim)}\n\nSend it?`,
      }
    }
  } else if ((aim.why === 'send' || aim.send) && (await effectiveSendMode(d, session, dir)) === 'ask') {
    return { decision: 'deny', reason: mapToolNames(SEND_VIA_TOOL) }
  }

  // Tracked clones pass
  let record: unknown = {}
  try { record = JSON.parse(d.read(join(g.root, 'upstream-repos.json')) ?? '{}') } catch { /* none */ }
  const targets = trackedWhere(record).filter((t) => !g.slugs.includes(t.repo.toLowerCase()))
  if (!targets.length) return null
  const mode = await effectiveSendMode(d, session, dir)
  if (mode === 'auto') return null

  const remotes = new Map<string, string>()
  for (const p of new Set(outwardPlaces(command, dir, g.home, g.root))) {
    if (!targets.some((t) => t.dirs.some((x) => [p, d.real(p)].some((y) => inside(y, x) || inside(y, d.real(x)))))) {
      remotes.set(p, (await d.remotes(p)) || (await d.origin(p)))
    }
  }
  const hits = trackedAims(command, dir, g.home, g.root, targets, d.real, (p) => remotes.get(p) ?? '')
  for (const h of hits) {
    if (await isMaintainer(d, [h.target.repo])) continue
    if (mode !== 'ask') {
      return { decision: 'deny', reason: mode === 'never' ? UPSTREAM_NEVER : mapToolNames(UPSTREAM_QUEUE) }
    }
    if (d.away && (await d.away(session))) {
      return { decision: 'deny', reason: UPSTREAM_AWAY }
    }
    if (!promptable.ok) {
      return { decision: 'deny', reason: promptable.reason! }
    }
    return {
      decision: 'force_ask',
      reason: `The driver wants to send this to GitHub (${h.target.repo}), publicly: ${shownCommand(command, h.aim)}\n\nSend it?`,
    }
  }

  return null
}

async function checkGithubMcp(
  d: ConsentDeps,
  session: string,
  toolName: string,
  ghAction: string,
  input: Row,
  dir: string,
  promptable: Promptable,
): Promise<GateDecision | null> {
  const g = whereOf(d, dir)
  const targets: Array<{ repo: string; slugs: string[]; isWb: boolean }> = [
    { repo: g.slug, slugs: g.slugs, isWb: true },
  ]
  let record: unknown = {}
  try { record = JSON.parse(d.read(join(g.root, 'upstream-repos.json')) ?? '{}') } catch { /* none */ }
  for (const t of trackedWhere(record)) {
    if (!g.slugs.includes(t.repo.toLowerCase())) targets.push({ repo: t.repo, slugs: t.slugs, isWb: false })
  }

  for (const t of targets) {
    if (!githubAimsUpstream(ghAction, input, t.slugs)) continue
    if (t.isWb) {
      const inGated = [...g.dirs, ...g.plugins].some((x) => inside(dir, x))
      if (!inGated && originIs(await d.origin(dir), g.slugs)) continue
    }
    if (await isMaintainer(d, t.isWb ? g.slugs : [t.repo])) continue
    const mode = await effectiveSendMode(d, session, dir)
    if (mode === 'auto') return null
    if (mode !== 'ask') {
      return { decision: 'deny', reason: mode === 'never' ? UPSTREAM_NEVER : mapToolNames(UPSTREAM_QUEUE) }
    }
    if (d.away && (await d.away(session))) {
      return { decision: 'deny', reason: UPSTREAM_AWAY }
    }
    if (!promptable.ok) {
      return { decision: 'deny', reason: promptable.reason! }
    }
    return {
      decision: 'force_ask',
      reason: `The driver wants to send this to GitHub (${t.repo}), publicly: ${toolName} ${shownInput(input)}\n\nSend it?`,
    }
  }
  return null
}

function recordCallBegun(
  d: ConsentDeps,
  p: Places,
  callId: string,
  conversationId: string,
  tasks: readonly string[],
  row: Row,
): void {
  if (!tasks.length) return
  const at = d.now()
  const safeId = markerKey(callId, conversationId, JSON.stringify(row))
  const fileName = `${Math.round(at)}-${safeId}.json`
  const text = JSON.stringify({ ...row, at: at / 1000, end: null })
  for (const t of tasks) {
    try {
      d.writeAtomic(join(p.home, 'rules', t, 'claude-calls', fileName), text)
    } catch { /* never fail tool on call log error */ }
  }
  try {
    ensurePluginDataDir(d.dataDir)
    d.writeAtomic(join(d.dataDir, `call-${safeId}.json`), JSON.stringify({ tasks, row, at, name: fileName, home: p.home }))
  } catch { /* ignore */ }
}

function isDeniedError(err: unknown): boolean {
  if (!err) return false
  if (isObj(err) && (err.denied === true || err.rejected === true)) return true
  const s = typeof err === 'string' ? err : JSON.stringify(err)
  return /\b(?:denied|rejected|declined|cancell?ed|not approved|user refused)\b/i.test(s)
}

function extractCall(payload: ConsentPayload, env: Env, cwdFn: () => string) {
  const tc = (isObj(payload.toolCall) ? payload.toolCall : isObj(payload.tool_call) ? payload.tool_call : {}) as Row
  const callId = String(tc.id ?? payload.toolCallId ?? payload.id ?? '')
  const toolName = String(tc.name ?? payload.toolName ?? payload.tool_name ?? payload.name ?? '')
  const rawArgs = tc.args ?? tc.arguments ?? payload.args ?? payload.arguments ?? payload.input ?? payload.tool_input
  const args: Row = isObj(rawArgs) ? rawArgs : {}
  const wsPaths = Array.isArray(payload.workspacePaths) ? payload.workspacePaths.map(String)
    : Array.isArray(payload.workspace_paths) ? payload.workspace_paths.map(String) : []
  const cwd = String(payload.cwd ?? payload.workspacePath ?? payload.workspace_path ?? wsPaths[0] ?? env.PWD ?? cwdFn())
  const conversationId = String(payload.conversationId ?? payload.conversation_id ?? env.ANTIGRAVITY_CONVERSATION_ID ?? '').trim()
  const transcriptPath = String(payload.transcriptPath ?? payload.transcript_path ?? '')
  const error = payload.error ?? payload.toolResult?.error ?? payload.result?.error
  return { callId, toolName, args, wsPaths, cwd, conversationId, transcriptPath, error }
}

export async function handlePreToolUse(
  payload: ConsentPayload,
  d: ConsentDeps = defaultConsentDeps(),
): Promise<GateDecision | Record<string, never>> {
  const { callId, toolName, args, wsPaths, cwd, conversationId, transcriptPath } = extractCall(payload, d.env, d.cwd)
  sweepCodingMarkers(d, conversationId)
  const p = places(d.env, cwd)
  const promptable = () => verifyPromptable({
    env: d.env,
    cwd,
    workspacePaths: wsPaths,
    transcriptPath,
    readStrict: d.readStrict,
    readHostArgv: d.readHostArgv,
    readHostAgy: d.readHostAgy,
  })

  // 1. Typed wb MCP tools: mandatory registration over gate.sock, fail-closed if unreachable
  if (toolName.startsWith('mcp_workbench_wb_')) {
    const res = await d.queryGate(d.dataDir, {
      op: 'pretool',
      toolName,
      args,
      conversationId,
      cwd,
      promptable: promptable(),
    })
    if (!res || (res.decision !== 'allow' && res.decision !== 'force_ask' && res.decision !== 'deny')) {
      return {
        decision: 'deny',
        reason: 'workbench: MCP gate socket is unavailable or returned an invalid response; refusing tool call.',
      }
    }
    return res
  }

  // 2. call_mcp_tool: refuse targeting wb MCP server, gate targeting GitHub MCP server
  // agy 1.5.21's `call_mcp_tool` schema is PascalCase (`ServerName`, `ToolName`, `Arguments`, the
  // last an object or a JSON string): read those first, or every real call skipped both gates (#2037)
  if (toolName === 'call_mcp_tool') {
    const srv = String(args.ServerName ?? args.serverName ?? args.server ?? args.server_name ?? '')
    const subTool = String(args.ToolName ?? args.toolName ?? args.tool ?? args.name ?? '')
    if (/^(?:workbench[_-]?wb|wb|workbench)$/i.test(srv) || /^mcp_workbench_wb_/i.test(subTool)) {
      return {
        decision: 'deny',
        reason: 'workbench: call the typed `mcp_workbench_wb_<tool>` tool directly instead of `call_mcp_tool`.',
      }
    }
    if (/github/i.test(srv) || /github/i.test(subTool)) {
      const rawArgs = args.Arguments ?? args.arguments
      let parsedArgs: unknown = null
      if (typeof rawArgs === 'string') {
        try { parsedArgs = JSON.parse(rawArgs) } catch { /* not JSON: fall back to args */ }
      }
      const ghInput = isObj(parsedArgs) ? parsedArgs : isObj(rawArgs) ? rawArgs : args
      const ghAction = subTool.replace(/^[^_]*github[^_]*_/i, '')
      const res = await checkGithubMcp(d, conversationId, subTool || srv, ghAction, ghInput, cwd, promptable())
      if (res) return res
    }
  }

  // 3. Direct GitHub MCP tools
  if (/github/i.test(toolName)) {
    const ghAction = toolName.replace(/^.*github[^_]*_/i, '')
    const res = await checkGithubMcp(d, conversationId, toolName, ghAction, args, cwd, promptable())
    if (res) return res
  }

  // 4. ask_question while away -> post in web chat instead
  if (toolName === 'ask_question') {
    if (d.away && (await d.away(conversationId))) {
      return { decision: 'deny', reason: SAY['refusal.question'] }
    }
    return {}
  }

  // 5. File & Search tools
  if (FILE_SEARCH_TOOLS.has(toolName)) {
    const paths = extractPaths(args, cwd, p, d)
    const isSearch = toolName === 'grep_search' || toolName === 'find_by_name' || toolName === 'list_dir'
    for (const abs of paths) {
      if (isPluginDataPath(abs, d)) {
        return {
          decision: 'deny',
          reason: 'workbench: not allowed: `$PLUGIN_DATA` and `gate.sock` are internal plugin gate files.',
        }
      }
      if (isKeyPath(abs, p, d.real, isSearch)) {
        return { decision: 'deny', reason: CHAT_KEY_OWN }
      }
      if (isVerifierTrustedPath(abs, cwd, wsPaths, transcriptPath, d, isSearch)) {
        return { decision: 'deny', reason: VERIFIER_FILES_OWN }
      }
    }

    if (WRITE_TOOLS.has(toolName)) {
      for (const abs of paths) {
        if (isPluginRootPath(abs, d)) {
          return {
            decision: 'deny',
            reason: 'workbench: not allowed: plugin hook scripts and manifest files cannot be edited by the model.',
          }
        }
        const kind = guarded(abs, p, d.real)
        if (kind === 'routes') return { decision: 'deny', reason: mapToolNames(ROUTES_EDIT) }
        if (kind === 'approval') return { decision: 'deny', reason: APPROVAL_OWN(basename(abs)) }
        if (kind === 'upstream') return { decision: 'deny', reason: UPSTREAM_OWN }

        // commands.json local_only lift check
        if (abs === p.commands || d.real(abs) === d.real(p.commands)) {
          const nowText = d.read(p.commands)
          if (nowText !== undefined) {
            const nextText = antigravityEditedText(toolName, args, nowText)
            const why = localOnlyRefusal(nowText, nextText)
            if (why) {
              if (d.away && (await d.away(conversationId))) {
                await d.chat?.(conversationId, `${CONSENT_WAITING} ${LOCAL_QUESTION}`).catch(() => {})
                return { decision: 'deny', reason: `${why} The user is away, so nobody was asked.` }
              }
              const pr = promptable()
              if (!pr.ok) return { decision: 'deny', reason: pr.reason! }
              return { decision: 'force_ask', reason: `${LOCAL_QUESTION}\n\n${LOCAL_ASK.yes} / ${LOCAL_ASK.no}` }
            }
          }
        }

        // Worktree codingGate
        const task = taskOfPath(abs, p.home) || taskOfPath(d.real(abs), d.real(p.home))
        if (task && d.exists(join(p.home, 'tasks', task, 'task.json'))) {
          const chosen = codingMode(d.read(join(p.home, 'coding.json')), true)
          const v = (d.asks ? await d.asks(conversationId).catch(() => null) : null)?.coding
          const mode = !v || (chosen && (chosen !== 'decide') === v.ask) ? chosen || 'decide' : v.ask ? 'ask' : 'decide'
          if (mode !== 'decide') {
            const codingFile = join(p.home, 'tasks', task, 'coding.json')
            const allowed = allowances(d.read(codingFile))
            const { verdict, open } = codingGate({
              mode,
              allowed: allowed.map((x) => ({ used: !!x.used, when: !!x.when, started: !!x.started })),
            })
            if (verdict === 'refuse') return { decision: 'deny', reason: ONLY(task) }
            if (verdict === 'start') {
              allowed[open]!.started = d.now() / 1000
              try { d.writeAtomic(codingFile, JSON.stringify({ allowed })) } catch { /* ignore */ }
            } else if (verdict === 'ask') {
              const q = `Let the driver edit ${task}'s code now?`
              if (d.away && (await d.away(conversationId))) {
                await d.chat?.(conversationId, `${CONSENT_WAITING} ${q}`).catch(() => {})
                return { decision: 'deny', reason: WAITING_YES(q) }
              }
              const pr = promptable()
              if (!pr.ok) return { decision: 'deny', reason: pr.reason! }
              if (!callId.trim() || !SESSION_RE.test(conversationId)) {
                return {
                  decision: 'deny',
                  reason: 'workbench: missing or invalid conversationId or callId; refusing worktree edit.',
                }
              }
              const bindingKey = codingBindingKey(conversationId, callId, toolName, args)
              const expectedText = antigravityEditedText(toolName, args, d.read(abs) ?? '')
              const expectedSha = createHash('sha256').update(expectedText).digest('hex')
              ensurePluginDataDir(d.dataDir)
              d.writeAtomic(join(d.dataDir, `coding-ask-${bindingKey}.json`), JSON.stringify({
                bindingKey,
                task,
                conversationId,
                callId,
                toolName,
                cwd,
                abs,
                expectedSha,
                // the user's own prompt: reading it may take minutes (#2021)
                expiresAt: d.now() + FORCE_ASK_TTL_MS,
              }))
              recordCallBegun(d, p, callId, conversationId, [task], {
                tool: toolName === 'write_file' ? 'write' : 'edit',
                path: abs,
              })
              return { decision: 'force_ask', reason: q }
            }
          }
          recordCallBegun(d, p, callId, conversationId, [task], {
            tool: toolName === 'write_file' ? 'write' : 'edit',
            path: abs,
          })
        }
      }
    }
    return {}
  }

  // 6. run_command
  if (toolName === 'run_command') {
    const command = String(args.CommandLine ?? args.command ?? '')
    if (!command) return {}
    const workdir = String(args.Cwd ?? args.cwd ?? args.workdir ?? '')
    const dir = workdir ? (wordPath(workdir, cwd, p) || resolve(cwd, workdir)) : cwd

    if (commandTouchesPluginData(command, dir, d)) {
      return {
        decision: 'deny',
        reason: 'workbench: not allowed: `$PLUGIN_DATA` and `gate.sock` are internal plugin gate files.',
      }
    }
    if (commandTouchesPluginRoot(command, dir, d)) {
      return {
        decision: 'deny',
        reason: 'workbench: not allowed: plugin hook scripts and manifest files cannot be executed or modified by the model.',
      }
    }
    if (commandTouchesVerifierFiles(command, dir, wsPaths, transcriptPath, d)) {
      return { decision: 'deny', reason: VERIFIER_FILES_OWN }
    }

    const info = newShell()
    const parsedRuns = runs(command, false, info)

    if (chatKeyUse(command, parsedRuns.map((r) => r.words), {
      file: chatKeyFile(p),
      home: p.user,
      cwd: dir,
      port: chatPort(p.home, d.read),
    })) {
      return { decision: 'deny', reason: CHAT_KEY_OWN }
    }

    const commands: Command[] = parsedRuns.map((r) => ({
      words: r.words,
      writes: info.writes.get(r.words) ?? [],
    }))
    const shellWhy = await shellRefusal(
      commands,
      dir,
      p,
      gateOf,
      async (dryArgs, dryCwd) => {
        const argv = dryArgs[0] === '--settings'
          ? ['settings', 'set', ...dryArgs.slice(1), '--dry-run', '--json']
          : ['route', '--dry-run', '--json', ...dryArgs]
        const q = gatedChange(await d.run(argv, {
          session: conversationId,
          cwd: d.exists(dryCwd) ? dryCwd : dir,
          timeout: DRY_MS,
        }))
        if (!q) return false
        const v = d.asks ? await d.asks(conversationId).catch(() => null) : null
        return askedFor(v, topicsOf(argv, q), q).ask
      },
      d.real,
      () => effectiveSendMode(d, conversationId, dir),
    )
    if (shellWhy) {
      return { decision: 'deny', reason: mapToolNames(shellWhy) }
    }

    const upRes = await checkUpstreamShell(d, conversationId, command, dir, promptable())
    if (upRes) return upRes

    if (command.includes('/tasks/') || dir.includes('/tasks/')) {
      const homeRoot = d.real(p.home)
      const tasks = new Set<string>()
      const esc = (s: string) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
      const ways = new Set(['$WB_HOME', '${WB_HOME}'])
      for (const root of [p.home, homeRoot].filter(Boolean)) {
        ways.add(root)
        if (p.user && inside(root, p.user) && root !== p.user) {
          const rest = root.slice(p.user.length)
          ways.add(`~${rest}`, )
          ways.add(`$HOME${rest}`)
          ways.add(`\${HOME}${rest}`)
        }
        if (dir.startsWith(`${root}/tasks/`)) {
          const at = /^([a-z0-9][a-z0-9-]*)(?:\/|$)/.exec(dir.slice(root.length + 7))?.[1]
          if (at) tasks.add(at)
        }
      }
      if (command.includes('/tasks/')) {
        for (const w of ways) {
          for (const m of command.matchAll(new RegExp(`${esc(w)}/tasks/([a-z0-9][a-z0-9-]*)(?=$|[/\\s'"\`;&|)])`, 'g'))) {
            tasks.add(m[1]!)
          }
        }
      }
      const existing = [...tasks].filter((t) => d.exists(join(p.home, 'tasks', t, 'task.json')))
      if (existing.length) {
        recordCallBegun(d, p, callId, conversationId, existing, { tool: 'shell', command, cwd: dir })
      }
    }
  }

  return {}
}

export async function handlePostToolUse(
  payload: ConsentPayload,
  d: ConsentDeps = defaultConsentDeps(),
): Promise<Record<string, never>> {
  const { callId, toolName, args, cwd, conversationId, error } = extractCall(payload, d.env, d.cwd)

  if (toolName.startsWith('mcp_workbench_wb_') && error) {
    await d.queryGate(d.dataDir, { op: 'clear', toolName, args }).catch(() => null)
  }

  if (toolName === 'run_command') {
    const command = String(args.CommandLine ?? args.command ?? '')
    if (command.includes('wb-agy-wait')) {
      const parsed = runs(command, false, newShell())
      let session = conversationId
      let cmdToken = ''
      for (const r of parsed) {
        for (let i = 0; i < r.words.length; i++) {
          const w = r.words[i]!
          if (w === '--session' && i + 1 < r.words.length) session = r.words[++i]!
          else if (w.startsWith('--session=')) session = w.slice('--session='.length)
          else if (w === '--token' && i + 1 < r.words.length) cmdToken = r.words[++i]!
          else if (w.startsWith('--token=')) cmdToken = w.slice('--token='.length)
        }
      }
      if (SESSION_RE.test(session)) {
        const wPath = waiterFilePath(wbHome(d.env, cwd), session)
        const raw = d.read(wPath)
        if (raw !== undefined) {
          let parsedWaiter: Row | null = null
          try {
            const v = JSON.parse(raw)
            if (isObj(v)) parsedWaiter = v
          } catch { /* corrupt waiter */ }
          const tokenMatches = !!cmdToken && parsedWaiter?.token === cmdToken
          const beatAt = parsedWaiter?.beat_at
          const nowS = d.now() / 1000
          const stale = !parsedWaiter
            || parsedWaiter.conversation !== session
            || typeof parsedWaiter.token !== 'string'
            || !parsedWaiter.token
            || typeof beatAt !== 'number'
            || !Number.isFinite(beatAt)
            || (nowS - beatAt) > WAITER_STALE_S
            || (beatAt - nowS) > WAITER_FUTURE_SKEW_S
          if (tokenMatches || stale) {
            d.unlink(wPath)
          }
        }
      }
    }
  }

  if (callId.trim() && SESSION_RE.test(conversationId)) {
    const bindingKey = codingBindingKey(conversationId, callId, toolName, args)
    const codingMarker = join(d.dataDir, `coding-ask-${bindingKey}.json`)
    const codingRaw = d.read(codingMarker)
    if (codingRaw !== undefined) {
      d.unlink(codingMarker)
      if (!error) {
        try {
          const info = JSON.parse(codingRaw) as {
            bindingKey?: unknown
            task?: unknown
            conversationId?: unknown
            callId?: unknown
            toolName?: unknown
            cwd?: unknown
            abs?: unknown
            expectedSha?: unknown
            expiresAt?: unknown
          }
          const diskContent = typeof info.abs === 'string' ? d.read(info.abs) : undefined
          const diskSha = diskContent !== undefined
            ? createHash('sha256').update(diskContent).digest('hex')
            : undefined
          if (
            typeof info.task === 'string' && info.task
            && info.bindingKey === bindingKey
            && info.conversationId === conversationId
            && info.callId === callId
            && info.toolName === toolName
            && typeof info.expiresAt === 'number' && d.now() < info.expiresAt
            && typeof info.abs === 'string'
            && diskSha !== undefined
            && diskSha === info.expectedSha
          ) {
            await d.run(['coding', 'allow', info.task, `--said=${CODING_SAID}`], {
              session: conversationId,
              cwd: typeof info.cwd === 'string' ? info.cwd : cwd,
              timeout: RUN_MS,
            })
          }
        } catch { /* ignore */ }
      }
    }
  }

  const cleanId = callId.replace(/[^A-Za-z0-9_-]/g, '')
  if (cleanId) {
    const callMarker = join(d.dataDir, `call-${cleanId}.json`)
    const callRaw = d.read(callMarker)
    if (callRaw !== undefined) {
      d.unlink(callMarker)
      try {
        const info = JSON.parse(callRaw) as { tasks?: string[]; row?: Row; at?: number; name?: string; home?: string }
        const how = error && isDeniedError(error) ? 'denied' : 'over'
        const end = d.now() / 1000
        const text = JSON.stringify({
          ...(info.row ?? {}),
          at: (info.at ?? d.now()) / 1000,
          end,
          ...(how === 'denied' ? { denied: true } : {}),
        })
        for (const t of info.tasks ?? []) {
          d.writeAtomic(join(String(info.home ?? wbHome(d.env, cwd)), 'rules', t, 'claude-calls', String(info.name)), text)
        }
      } catch { /* ignore */ }
    }
  }

  return {}
}

export async function handleConsentHook(
  event: HookEvent,
  payload: ConsentPayload,
  d: ConsentDeps = defaultConsentDeps(),
): Promise<GateDecision | Record<string, never>> {
  if (event === 'PreToolUse') return handlePreToolUse(payload, d)
  return handlePostToolUse(payload, d)
}
