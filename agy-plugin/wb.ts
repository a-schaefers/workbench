// Which `wb` the agy plugin runs, and with what environment (#1975). Modeled on
// opencode-plugin/wb.ts + commands.ts's sessionRunner: runs the package's own ../bin/wb
// ahead of PATH so the plugin and wb match, and scopes each call to the calling
// Antigravity conversation via ANTIGRAVITY_CONVERSATION_ID + ANTIGRAVITY_AGENT=1.
import { execFile } from 'node:child_process'
import { statSync } from 'node:fs'
import { delimiter, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseAwayAtMs, readSessionAway } from '../mod/hooks/away.ts'
import type { SessionAwayOpts } from '../opencode-plugin/wb.ts'
import { createOwnerChecker } from './owner.ts'

export type Options = Readonly<Record<string, unknown>> | undefined

export interface Found {
  readonly wb: string
  readonly found: boolean
  readonly from: 'options' | 'package' | 'PATH' | 'none'
}

export const OWN = fileURLToPath(new URL('../bin/wb', import.meta.url))
export const HOOK_BUDGET_MS = 25_000
export const RUN_MS = 20_000

export const isExec = (path: string): boolean => {
  const st = statSync(path, { throwIfNoEntry: false })
  return !!st && st.isFile() && (process.platform === 'win32' || (st.mode & 0o111) !== 0)
}

export function optionEnv(options: Options): Record<string, string> {
  const env = options?.env
  if (!env || typeof env !== 'object') return {}
  return Object.fromEntries(Object.entries(env).filter((e): e is [string, string] => typeof e[1] === 'string'))
}

export const wbEnv = (options: Options, base: Record<string | number, string | undefined> = process.env): Record<string, string | undefined> =>
  ({ ...(base as Record<string, string | undefined>), ...optionEnv(options) })

export function findWb(
  options: Options,
  env: Record<string, string | undefined> = process.env,
  exec: (path: string) => boolean = isExec,
  own: string = OWN,
): Found {
  const given = typeof options?.wb === 'string' && options.wb ? options.wb : env.WB_BIN
  if (typeof given === 'string' && given) {
    return { wb: given, found: isAbsolute(given) && exec(given), from: 'options' }
  }
  if (own && exec(own)) return { wb: own, found: true, from: 'package' }
  for (const dir of (env.PATH ?? '').split(delimiter)) {
    if (dir && exec(join(dir, 'wb'))) return { wb: join(dir, 'wb'), found: true, from: 'PATH' }
  }
  return { wb: 'wb', found: false, from: 'none' }
}

// wb's state directory as wb reads it (store.home): WB_HOME (~ and relative expanded),
// else ~/.local/state/workbench.
export function wbHome(env: Record<string, string | undefined>, cwd: string = process.cwd()): string {
  const home = env.HOME ?? '~'
  const v = env.WB_HOME
  if (!v) return join(home, '.local', 'state', 'workbench')
  const expanded = v === '~' ? home : v.startsWith('~/') ? join(home, v.slice(2)) : v
  return resolve(cwd, expanded)
}

export interface Ran {
  readonly ok: boolean
  readonly out: string
  readonly timedOut?: boolean
}

export type SessionRun = (
  args: readonly string[],
  opts: { readonly session?: string; readonly cwd?: string; readonly timeout?: number; readonly input?: string },
) => Promise<Ran>

// Runs `wb` scoped to `opts.session` as an Antigravity driver (`ANTIGRAVITY_AGENT=1`),
// stripping Claude Code, OpenCode, subagent (`WB_TASK`) and stale Antigravity source
// metadata marks so `store.agy_session` attributes the call to `opts.session`.
export function sessionRunner(
  options: Options = {},
  base: Record<string, string | undefined> = process.env,
): SessionRun {
  return (args, opts) => new Promise((done) => {
    const env: Record<string, string> = {}
    for (const [k, v] of Object.entries(wbEnv(options, base))) {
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
    const wb = findWb(options, env).wb
    const child = execFile(
      wb,
      args,
      { env, cwd: opts.cwd || undefined, timeout: opts.timeout ?? RUN_MS, maxBuffer: 1 << 20 },
      (err, stdout, stderr) => {
        const timedOut = !!(
          err
          && (((err as { killed?: boolean }).killed === true) || ((err as { signal?: string }).signal === 'SIGTERM'))
        )
        done({
          ok: !err,
          out: `${String(stdout ?? '')}${err ? String(stderr ?? '') : ''}`.trim(),
          ...(timedOut ? { timedOut: true } : {}),
        })
      },
    )
    if (child.stdin) {
      child.stdin.on?.('error', () => {})
      child.stdin.end(opts.input ?? '')
    }
  })
}

export interface AgySessionAwayOpts extends Omit<SessionAwayOpts, 'host'> {
  readonly isPidAlive?: (pid: number, start?: string) => boolean
  readonly machine?: string
  readonly pidns?: string
}

export function sessionAway(opts: AgySessionAwayOpts): boolean {
  const owner = createOwnerChecker({
    home: opts.home,
    now: opts.now,
    read: opts.read,
    list: opts.list,
    userHome: opts.userHome,
    fold: opts.fold,
    paths: opts.paths,
    real: opts.real,
    stat: opts.stat,
    isPidAlive: opts.isPidAlive,
    machine: opts.machine,
    pidns: opts.pidns,
  })
  return readSessionAway({
    home: opts.home,
    now: opts.now,
    read: opts.read,
    list: opts.list,
    hasPort: opts.hasPort,
    isMine: (sp) => (!sp.session && !opts.dir ? false : owner.isTaskMine(sp, opts.session, opts.dir ?? '')),
  })
}

export async function resolveSessionAway(
  opts: Omit<AgySessionAwayOpts, 'dir'> & { readonly dir: () => Promise<string> | string },
): Promise<boolean> {
  const home = opts.home.replace(/\/+$/, '')
  if (!(parseAwayAtMs(opts.read(`${home}/chat/away.json`)) > 0)) return false
  return sessionAway({ ...opts, dir: await opts.dir() })
}
