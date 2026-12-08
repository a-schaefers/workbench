// Path resolution and case-folding probe for OpenCode plugin ownership checks (#1928), matching
// workbench/store.py `folds_case` and mod/hooks/register.tsx: both `dir` and `home` are resolved
// with realpath (falling back gracefully when missing or empty), and `fold` is probed per component
// by checking whether swapping ASCII letters in any path component stats to the same (dev, ino)
// in its parent (macOS APFS/HFS+, WSL2 drvfs on /mnt/c; never ext4). Nothing runs at import time.
import { realpathSync, statSync } from 'node:fs'
import { basename, dirname, join } from 'node:path'

export interface PathStat {
  readonly dev: number
  readonly ino: number
}

export interface PathFs {
  readonly real: (path: string) => string
  readonly stat: (path: string) => PathStat | undefined
}

export interface ScopePaths {
  readonly dir: string
  readonly home: string
  readonly fold: boolean
}

export interface PathResolver {
  real(path: string): string
  fold(dir: string): boolean
  scope(dir: string, home: string): ScopePaths
}

export const nodeFs: PathFs = {
  real: path => {
    try { return realpathSync(path) } catch { return path }
  },
  stat: path => {
    try { return statSync(path) } catch { return undefined }
  },
}

const swapAscii = (name: string): string =>
  name.replace(/[a-zA-Z]/g, c => (c <= 'Z' ? c.toLowerCase() : c.toUpperCase()))

/** Resolve ``path`` via realpath, returning ``''`` when empty and falling back to ``path`` when missing. */
export function resolveReal(path: string, fs: PathFs = nodeFs): string {
  if (!path) return ''
  try { return fs.real(path) || path } catch { return path }
}

function foldsCaseResolved(resolved: string, fs: PathFs): boolean {
  if (!resolved) return false
  let p = resolved
  while (true) {
    const head = dirname(p)
    if (head === p) break
    const name = basename(p)
    const twin = swapAscii(name)
    if (twin !== name) {
      try {
        const st = fs.stat(join(head, name))
        const twinSt = st ? fs.stat(join(head, twin)) : undefined
        if (st && twinSt && st.dev === twinSt.dev && st.ino === twinSt.ino) return true
      } catch { /* stat failed: continue walking parents */ }
    }
    p = head
  }
  return false
}

/** Whether ``dir`` lies on a case-folding filesystem: some component of its real path stats to the
 * same (dev, ino) when its ASCII letters' case is swapped in its parent directory. */
export function foldsCase(dir: string, fs: PathFs = nodeFs): boolean {
  return dir ? foldsCaseResolved(resolveReal(dir, fs), fs) : false
}

const MAX_CACHE = 500

/** Cached path resolver so repeated TUI renders and upkeep refreshes avoid re-probing statSync. */
export function createPathResolver(fs: PathFs = nodeFs): PathResolver {
  const realCache = new Map<string, string>()
  const foldCache = new Map<string, boolean>()

  const real = (path: string): string => {
    if (!path) return ''
    const hit = realCache.get(path)
    if (hit !== undefined) return hit
    const resolved = resolveReal(path, fs)
    if (realCache.size >= MAX_CACHE) realCache.clear()
    realCache.set(path, resolved)
    return resolved
  }

  const foldResolved = (resolved: string): boolean => {
    if (!resolved) return false
    const hit = foldCache.get(resolved)
    if (hit !== undefined) return hit
    const folded = foldsCaseResolved(resolved, fs)
    if (foldCache.size >= MAX_CACHE) foldCache.clear()
    foldCache.set(resolved, folded)
    return folded
  }

  const fold = (dir: string): boolean => foldResolved(real(dir))

  const scope = (dir: string, home: string): ScopePaths => {
    const resolvedDir = real(dir)
    const resolvedHome = real(home)
    return {
      dir: resolvedDir,
      home: resolvedHome,
      fold: resolvedDir ? foldResolved(resolvedDir) : false,
    }
  }

  return { real, fold, scope }
}

export const defaultPaths: PathResolver = createPathResolver()
