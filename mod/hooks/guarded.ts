// Shared guarded-path classification, shell target resolution, local_only inspection and
// Posting to GitHub effective-mode calculation (#1992).
// Pure TypeScript: ZERO `node:*` imports (Claude Code's mod tsconfig has no @types/node) and
// ZERO `./core` import (so gates still hold if the kernel fails to load).

export interface Places {
  readonly home: string       // $WB_HOME
  readonly routes: string     // routes.json (routes.path: $WB_ROUTES)
  readonly commands: string   // commands.json (context.commands_path: $WB_COMMANDS)
  readonly user: string       // $HOME
  readonly upstream?: string  // upstream.json, beside routes.json (upstream.path): Posting to GitHub's mode
  readonly chatToken?: string // the web app's key (chat.token_path: $WB_CHAT_TOKEN), else ~/.config/workbench/chat-token
}

export function normPath(p: string): string {
  if (!p) return '.'
  const isAbs = p.startsWith('/')
  const parts: string[] = []
  for (const seg of p.split('/')) {
    if (!seg || seg === '.') continue
    if (seg === '..') {
      if (parts.length > 0 && parts[parts.length - 1] !== '..') parts.pop()
      else if (!isAbs) parts.push('..')
    } else {
      parts.push(seg)
    }
  }
  if (isAbs) return `/${parts.join('/')}`
  return parts.join('/') || '.'
}

export function baseName(p: string): string {
  const s = p.replace(/\/+$/, '')
  if (!s) return ''
  const i = s.lastIndexOf('/')
  return i < 0 ? s : s.slice(i + 1)
}

export function dirName(p: string): string {
  const s = p.replace(/\/+$/, '')
  if (!s) return p.startsWith('/') ? '/' : '.'
  const i = s.lastIndexOf('/')
  if (i < 0) return '.'
  return i === 0 ? '/' : s.slice(0, i).replace(/\/+$/, '') || '/'
}

export function joinPath(...parts: string[]): string {
  const nonEmpty = parts.filter(Boolean)
  return nonEmpty.length ? normPath(nonEmpty.join('/')) : '.'
}

export function resolvePath(...parts: string[]): string {
  let resolved = ''
  for (let i = parts.length - 1; i >= 0 && !resolved.startsWith('/'); i--) {
    const p = parts[i]
    if (p) resolved = resolved ? `${p}/${resolved}` : p
  }
  return normPath(resolved || '/')
}

// upstream.json: beside routes.json (upstream.path)
export const upstreamFile = (p: Places): string =>
  p.upstream ?? joinPath(dirName(p.routes), 'upstream.json')

export const TRACKED_FILE = 'upstream-repos.json' // wb's record of the tracked clones (shell.ts's TRACKED), in $WB_HOME

// The host's one-shot yes in $WB_HOME: Claude Code's mod writes route-ok.json and send-ok.json,
// OpenCode/agy `<stem>.<session>.json` (store.approval_name, #1363); none is any model's to write
export const APPROVAL = /^(?:route|send|upstream)-ok(?:\.[\w-]{1,128})?\.json$/

export type GuardedKind = '' | 'routes' | 'approval' | 'upstream' | 'commands'

// Which protected file `abs` is, by its path or by real path (`real`: a link to one is it)
export function guarded(abs: string, p: Places, real: (path: string) => string = x => x): GuardedKind {
  const up = upstreamFile(p)
  const home = p.home ? normPath(p.home) : ''
  const homeReal = p.home ? normPath(real(p.home)) : ''
  const routes = p.routes ? normPath(p.routes) : ''
  const routesReal = p.routes ? normPath(real(p.routes)) : ''
  const upNorm = up ? normPath(up) : ''
  const upReal = up ? normPath(real(up)) : ''
  const cmd = p.commands ? normPath(p.commands) : ''
  const cmdReal = p.commands ? normPath(real(p.commands)) : ''
  for (const path of new Set([normPath(abs), normPath(real(abs))])) {
    if (routes && (path === routes || path === routesReal)) return 'routes'
    if (upNorm && (path === upNorm || path === upReal)) return 'upstream'
    const base = baseName(path)
    const dir = dirName(path)
    const inHome = Boolean(home) && (dir === home || dir === homeReal)
    // the tracked clones' record: no model untracks a clone, and with it the gate, by editing it
    if (inHome && base === TRACKED_FILE) return 'upstream'
    if (inHome && /^upstream-ok/.test(base) && APPROVAL.test(base)) return 'upstream'
    if (inHome && APPROVAL.test(base)) return 'approval'
    if (cmd && (path === cmd || path === cmdReal)) return 'commands'
  }
  return ''
}

// A word a command writes or removes, as a path: `~`, $HOME and $WB_HOME spelled out; '' for one
// only the shell knows (another variable, a glob) or a relative one where the directory is unknown
export function wordPath(w: string, at: string, p: Places): string {
  const v = w
    .replace(/^\$(?:\{WB_HOME\}|WB_HOME\b)/, p.home)
    .replace(/^\$(?:\{HOME\}|HOME\b)/, p.user)
    .replace(/^~(?=\/|$)/, p.user)
  if (!v || /[$`*?[]/.test(v) || (!v.startsWith('/') && !at)) return ''
  return resolvePath(at || '/', v)
}

// Every path a write operand touches: the destination itself, plus each source basename joined into
// it when copying/moving into a directory (e.g. `cp /tmp/route-ok.json "$WB_HOME"`)
export function writeTargets(w: { readonly to: string; readonly names?: ReadonlyArray<string> }, at: string, p: Places): string[] {
  const to = wordPath(w.to, at, p)
  if (!to) return []
  return [to, ...(w.names ?? []).map(n => joinPath(to, baseName(n)))]
}

// Whether commands.json currently marks any repo `"local_only": true`. Fails closed (true) on
// malformed JSON when `"local_only": true` appears in the raw text.
export function hasLocalOnly(text: string | undefined): boolean {
  if (!text) return false
  try {
    const doc = JSON.parse(text)
    if (!doc || typeof doc !== 'object') return false
    const repos = (doc as Record<string, unknown>).repos
    if (!repos || typeof repos !== 'object') return false
    return Object.values(repos).some((v: unknown) => v !== null && typeof v === 'object' && (v as Record<string, unknown>).local_only === true)
  } catch {
    return /"local_only"\s*:\s*true\b/.test(text)
  }
}

export const COMMANDS_LOCAL_ONLY_SHELL =
  'workbench: not run: commands.json holds "local_only": true (keeping API models off a repository), ' +
  'which only the user lifts; no shell command writes, moves or removes commands.json while local_only is set. ' +
  'Use the file edit tool on commands.json instead (which asks the user before local_only is lifted), or let the user edit it.'

// Posting to GitHub's mode (upstream.mode, the owner, 2026-11-27): auto, daily (the default:
// missing or unreadable too, never auto), never; `ask`, the form per send as before, no Settings stop
export function upstreamMode(text: string | undefined): string {
  try {
    const m = JSON.parse(text ?? '').mode
    return ['auto', 'daily', 'never', 'ask'].includes(m) ? m : 'daily'
  } catch {
    return 'daily'
  }
}

// Posting to GitHub's mode as wb reads it (upstream.effective_mode, #1720, #1763): never as set;
// else `auto` where Asking first's `github` verdict doesn't ask, and `ask` where `auto` is asked.
// `ask` null/undefined (wb unable to say): the file's mode.
export function postingMode(file: string, ask: boolean | null | undefined): string {
  if (file === 'never' || ask === null || ask === undefined) return file
  if (!ask) return 'auto'
  return file === 'auto' ? 'ask' : file
}
