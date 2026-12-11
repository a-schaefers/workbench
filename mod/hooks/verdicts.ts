// Shared `--dry-run --json` parsing, `wb studio asks --json` verdict parsing/caching,
// topic resolution and Asking first evaluation across all three hosts (#1992).
// Pure TypeScript: ZERO `node:*` imports (Claude Code's mod tsconfig has no @types/node) and
// ZERO `./core` import.

export type Row = Record<string, unknown>

export interface Ran {
  readonly code: number
  readonly out: string
  readonly err: string
}

export interface Verdict {
  readonly ask: boolean
  readonly why: string
}

export type Verdicts = Record<string, Verdict>

export interface Gated {
  change: string
  approval: Row
  ask?: boolean
  gate?: boolean
  why?: string
  asks?: string
  topics?: string[]
}

export interface FileStat {
  readonly size: number
  readonly mtimeMs: number
}

export interface VerdictCache {
  key: string
  got: Verdicts
}

// Parse a `wb route --dry-run --json` (or `--start`, `wb settings set ... --dry-run --json`)
// output into a gated change, or null on non-zero exit, ungated change, or malformed JSON
// (requiring a non-empty `change` string and a non-null, non-array `approval` object).
export function gatedChange(r: { readonly code: number; readonly out: string; readonly err?: string }): Gated | null {
  if (r.code !== 0) return null
  try {
    const q = JSON.parse(r.out)
    if (
      !q ||
      typeof q !== 'object' ||
      Array.isArray(q) ||
      !Boolean(q.gate || q.ask) ||
      typeof q.change !== 'string' ||
      q.change.length === 0 ||
      !Boolean(q.approval) ||
      typeof q.approval !== 'object' ||
      Array.isArray(q.approval)
    ) {
      return null
    }
    const ask = typeof q.ask === 'boolean' ? q.ask : typeof q.gate === 'boolean' ? q.gate : undefined
    const why = typeof q.why === 'string' ? q.why : typeof q.asks === 'string' ? q.asks : undefined
    return {
      change: q.change,
      approval: q.approval as Row,
      ...(ask !== undefined ? { ask } : {}),
      ...(typeof q.gate === 'boolean' ? { gate: q.gate } : {}),
      ...(why !== undefined ? { why } : {}),
      ...(typeof q.asks === 'string' ? { asks: q.asks } : {}),
      ...(Array.isArray(q.topics) && q.topics.length ? { topics: q.topics.map(String) } : {}),
    }
  } catch {
    return null
  }
}

// Parse `wb studio asks --json` output into per-topic verdicts, or null when malformed
// (including top-level arrays or entries lacking a boolean `ask`).
export function parseVerdicts(out: string): Verdicts | null {
  try {
    const doc = JSON.parse(out)
    if (!doc || typeof doc !== 'object' || Array.isArray(doc)) return null
    const ok = Object.values(doc).every(
      (v): v is Verdict => Boolean(v) && typeof v === 'object' && !Array.isArray(v) && typeof (v as Verdict).ask === 'boolean',
    )
    return ok ? (doc as Verdicts) : null
  } catch {
    return null
  }
}

// Topics for a dry run: wb's own `topics` when given, else `['spend']` for `--start` and `['roles']` otherwise.
export function topicsOf(dry: ReadonlyArray<string>, q: Pick<Gated, 'topics'>): string[] {
  return Array.isArray(q.topics) && q.topics.length ? q.topics.map(String) : dry.includes('--start') ? ['spend'] : ['roles']
}

// Whether Asking first asks for `topics` (with wb's own `ask`/`gate` winning when present),
// which topics ask, and whether the verdict is known (so "don't ask again" can be offered).
export function askedFor(
  all: Verdicts | null,
  topics: ReadonlyArray<string>,
  q?: Pick<Gated, 'ask' | 'gate'>,
): { ask: boolean; topics: string[]; known: boolean } {
  const got = all ? topics.filter(t => all[t]) : []
  const qAsk = typeof q?.ask === 'boolean' ? q.ask : typeof q?.gate === 'boolean' ? q.gate : undefined
  const ask = qAsk !== undefined ? qAsk : !got.length || got.some(t => all![t]!.ask)
  const asking = got.filter(t => all![t]!.ask)
  return { ask, topics: asking, known: got.length > 0 && (!ask || asking.length > 0) }
}

// Human reason string (`why`) for a verdict across `topics`, preferring wb's own `why`/`asks`
// when `q` carries a boolean `ask`/`gate`.
export function verdictWhy(
  all: Verdicts | null,
  topics: ReadonlyArray<string>,
  q?: Pick<Gated, 'ask' | 'gate' | 'why' | 'asks'>,
): string {
  const got = all ? topics.map(t => all[t]).filter((v): v is Verdict => Boolean(v)) : []
  const baseWhy = got.length ? (got.find(v => v.ask) ?? got[0]!).why : ''
  const qAsk = typeof q?.ask === 'boolean' ? q.ask : typeof q?.gate === 'boolean' ? q.gate : undefined
  if (qAsk !== undefined) return String(q?.why ?? q?.asks ?? baseWhy)
  return baseWhy
}

// The files `wb studio asks --json` depends on (studio.ask_inputs).
export function askInputFiles(studioDir: string, upstreamPath: string, wbHome: string): string[] {
  return [`${studioDir}/studio.json`, `${studioDir}/how-you-work.md`, upstreamPath, `${wbHome}/coding.json`]
}

// Cache key built from file stat sizes and mtimes.
export function verdictStatKey(stats: ReadonlyArray<FileStat | null | undefined>): string {
  return stats.map(s => (s ? `${s.size}@${s.mtimeMs}` : '-')).join('|')
}

// Return cached verdicts when `key` matches, otherwise fetch and parse `wb studio asks --json`.
export async function readCachedVerdicts(
  cache: { current?: VerdictCache },
  key: string,
  fetchOut: () => Promise<{ readonly code: number; readonly out: string }>,
): Promise<Verdicts | null> {
  if (cache.current?.key === key) return cache.current.got
  try {
    const r = await fetchOut()
    if (r.code !== 0) return null
    const got = parseVerdicts(r.out)
    if (got) cache.current = { key, got }
    return got
  } catch {
    return null
  }
}

// Run a dry-run command and evaluate whether Asking first asks the user about it.
export async function dryNeedsAsk(
  argv: ReadonlyArray<string>,
  runDry: (args: string[]) => Promise<{ readonly code: number; readonly out: string }>,
  asks: () => Promise<Verdicts | null>,
): Promise<boolean> {
  const args = [...argv]
  const q = gatedChange(await runDry(args))
  if (!q) return false
  return askedFor(await asks(), topicsOf(args, q), q).ask
}
