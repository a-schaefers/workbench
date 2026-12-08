import { expect, test } from 'bun:test'
import * as core from '../../mod/hooks/core.ts'
import { NoticeLane } from '../notices.ts'
import { mine, hereOf, scoped } from '../pane-view.ts'
import { createPathResolver, foldsCase, resolveReal, type PathFs, type PathStat } from '../paths.ts'
import { Upkeep, type Io, type UpkeepHost } from '../upkeep.ts'

// Path resolution and case-folding parity (#1928) across notices.ts, upkeep.ts and pane.tsx /
// pane-view.ts, under OpenCode's own Bun: `BUN_BE_BUN=1 opencode test opencode-plugin/test/paths.test.ts`.

const HOME = '/state'
interface Phases { readonly review: string; readonly running: string }
const P = Object.fromEntries([...core.ACTIVE, ...core.NEEDS, ...core.CLOSED].map(p => [p, p])) as unknown as Phases
const RUNNING = P.running
const WAITING = P.review

function fakeFs(opts: {
  links?: Record<string, string>
  stats?: Record<string, PathStat>
  foldPrefixes?: readonly string[]
} = {}): PathFs & { statsCalls: string[]; realCalls: string[] } {
  const links = opts.links ?? {}
  const stats = opts.stats ?? {}
  const foldPrefixes = opts.foldPrefixes ?? []
  const statsCalls: string[] = []
  const realCalls: string[] = []

  const foldNormalize = (p: string): string => {
    for (const prefix of foldPrefixes) {
      if (p.toLowerCase() === prefix.toLowerCase() || p.toLowerCase().startsWith(`${prefix.toLowerCase()}/`)) {
        return p.toLowerCase()
      }
    }
    return p
  }

  return {
    statsCalls,
    realCalls,
    real: (path: string) => {
      realCalls.push(path)
      if (links[path]) return links[path]!
      for (const [k, v] of Object.entries(links)) {
        if (path.startsWith(`${k}/`)) return `${v}${path.slice(k.length)}`
      }
      const norm = foldNormalize(path)
      return stats[norm] ? norm : path
    },
    stat: (path: string) => {
      statsCalls.push(path)
      return stats[foldNormalize(path)] ?? stats[path]
    },
  }
}

test('resolveReal resolves symlinks and falls back gracefully on empty or missing paths', () => {
  const fs: PathFs = {
    real: p => {
      if (p === '/missing') throw new Error('ENOENT')
      return p === '/tmp/proj' ? '/private/tmp/proj' : p
    },
    stat: () => undefined,
  }
  expect(resolveReal('', fs)).toBe('')
  expect(resolveReal('/tmp/proj', fs)).toBe('/private/tmp/proj')
  expect(resolveReal('/missing', fs)).toBe('/missing')
})

test('foldsCase probes each component by (dev, ino) and skips non-alphabetic or distinct entries', () => {
  // WSL2-style fake: /mnt/c/users/alice is case-folding (drvfs), while Repo inside it is case-sensitive
  // (WSL case=dir); walking parents still finds /mnt/c/users/alice folding
  const wsl = fakeFs({
    foldPrefixes: ['/mnt/c/users/alice'],
    stats: {
      '/mnt/c/users': { dev: 1, ino: 10 },
      '/mnt/c/users/alice': { dev: 1, ino: 11 },
      '/mnt/c/users/alice/Repo': { dev: 1, ino: 12 },
    },
  })
  expect(foldsCase('/mnt/c/users/alice/Repo', wsl)).toBe(true)

  // Case-sensitive filesystem where both "foo" and "FOO" exist with DIFFERENT inodes
  const linuxDistinct = fakeFs({
    stats: {
      '/src/foo': { dev: 2, ino: 100 },
      '/src/FOO': { dev: 2, ino: 200 },
    },
  })
  expect(foldsCase('/src/foo', linuxDistinct)).toBe(false)

  // Component without ASCII letters is skipped; empty/missing returns false
  const numeric = fakeFs({ stats: { '/123/456': { dev: 1, ino: 1 } } })
  expect(foldsCase('/123/456', numeric)).toBe(false)
  expect(numeric.statsCalls).toEqual([])
  expect(foldsCase('', numeric)).toBe(false)
})

test('createPathResolver caches realpath and case-folding probes by resolved directory', () => {
  const fs = fakeFs({
    links: { '/tmp/proj': '/private/tmp/proj' },
    foldPrefixes: ['/private/tmp/proj'],
    stats: { '/private/tmp/proj': { dev: 9, ino: 99 } },
  })
  const paths = createPathResolver(fs)
  expect(paths.scope('/tmp/proj', '/home/alice')).toEqual({
    dir: '/private/tmp/proj', home: '/home/alice', fold: true,
  })
  const firstStats = fs.statsCalls.length
  const firstReals = fs.realCalls.length
  expect(firstStats > 0).toBe(true)

  // Repeated TUI renders with the symlink OR with the resolved directory hit the cache with zero FS calls
  expect(paths.scope('/tmp/proj', '/home/alice')).toEqual({
    dir: '/private/tmp/proj', home: '/home/alice', fold: true,
  })
  expect(paths.scope('/private/tmp/proj', '/home/alice')).toEqual({
    dir: '/private/tmp/proj', home: '/home/alice', fold: true,
  })
  expect(fs.statsCalls.length).toBe(firstStats)
  expect(fs.realCalls.length).toBe(firstReals + 1) // only the one uncached raw key '/private/tmp/proj'
})

test('case-folding fake FS (even on non-darwin) matches sessionless tasks across swapped ASCII case in notices, upkeep and pane', async () => {
  const fs = fakeFs({
    foldPrefixes: ['/mnt/c/users/alice'],
    stats: {
      '/mnt/c': { dev: 1, ino: 1 },
      '/mnt/c/users': { dev: 1, ino: 2 },
      '/mnt/c/users/alice': { dev: 1, ino: 3 },
      '/mnt/c/users/alice/repo': { dev: 1, ino: 4 },
    },
  })
  // Fake FS resolves /mnt/c/Users/Alice/Repo -> /mnt/c/users/alice/repo OR keeps mixed case while
  // task was recorded with mixed case on a case-folding drive
  const mixedFs: PathFs = {
    real: p => p,
    stat: fs.stat,
  }

  // 1. pane-view.ts hereOf + mine
  const paths = createPathResolver(mixedFs)
  const h = hereOf('ses_1', '/mnt/c/users/alice/repo', '/home/alice', paths)
  expect(h.fold).toBe(true)
  expect(mine({
    name: 't1', phase: RUNNING, round: 1, model: 'gpu/m', label: 'm', via: 'gpu', role: 'trivial', provider: '',
    tests: null, last: '', createdAt: 0, updatedAt: 0, recent: [], parked: false, group: '', cards: [], tools: 0,
    tokOut: 0, ctxUsed: 0, window: 0, freshAt: null, autoFixes: 0, autoFixMax: 2, roundFor: '', reviews: 0,
    steps: 0, activeS: 0, roundStartedAt: 0, typicalMin: 0, typicalN: 0, lateMin: 0, spend: null,
    session: '', driver: '', cwd: '/mnt/c/Users/Alice/Repo', repo: '/mnt/c/Users/Alice/Repo', subdir: '',
  }, h)).toBe(true)

  // 2. upkeep.ts Upkeep.refresh (via learn + refresh)
  const files: Record<string, string> = {
    [`${HOME}/tasks/t1/status.json`]: JSON.stringify({ phase: WAITING }),
    [`${HOME}/tasks/t1/task.json`]: JSON.stringify({ name: 't1', cwd: '/mnt/c/Users/Alice/Repo', repo: '/mnt/c/Users/Alice/Repo' }),
  }
  const ran: { args: readonly string[]; cwd?: string }[] = []
  const io: Io = {
    read: p => files[p],
    list: d => d === `${HOME}/tasks` ? ['t1'] : [],
    run: async (args, opts) => { ran.push({ args, cwd: opts.cwd }); return { ok: true, out: 't1  review' } },
    env: { HOME: '/home/alice' },
    now: () => 1_000_000,
    real: mixedFs.real,
    stat: mixedFs.stat,
  }
  const host = {
    options: {},
    session: {
      hook: async () => ({ dispose: async () => {} }),
      get: async () => ({ data: { agent: 'build', location: { directory: '/mnt/c/users/alice/repo' } } }),
      instructions: { entry: { list: async () => ({ data: [] }), put: async () => {}, remove: async () => {} } },
    },
    event: { subscribe: async function* () {} },
  } as unknown as UpkeepHost
  const u = new Upkeep(core, host, io, HOME)
  await u.learn('s1')
  await u.refresh('s1')
  expect(u.sess('s1').tasksSig).toBe(`t1:${WAITING}`)
  expect(u.sess('s1').put?.has('workbench')).toBe(true)

  // 3. notices.ts NoticeLane (without hardcoding fold)
  const acked: string[] = []
  const admitted: string[] = []
  const now = 1_800_000_000_000
  files[`${HOME}/notify.jsonl`] = JSON.stringify({ task: 't1', kind: WAITING, ts: now / 1000, text: 'ready' }) + '\n'
  const lane = new NoticeLane({
    run: async args => { if (args[0] === 'ack') acked.push(args[1]!); return { code: 0, out: '' } },
    read: (p, tail) => { const t = files[p]; return t === undefined ? undefined : tail ? t.slice(-tail) : t },
    size: p => files[p]?.length ?? -1,
    list: d => d === `${HOME}/tasks` ? ['t1'] : [],
    now: () => now, pid: 1, home: HOME, routes: '/config/routes.json', wake: true, alive: () => false,
    real: mixedFs.real, stat: mixedFs.stat, userHome: '/home/alice',
  })
  lane.sessions = {
    get: async ({ sessionID }) => ({ id: sessionID, location: { directory: '/mnt/c/users/alice/repo' } }),
    synthetic: async input => { admitted.push(input.sessionID); return {} },
  }
  lane.started('ses_wsl')
  await lane.ended('ses_wsl')
  expect(acked).toEqual(['t1'])
  expect(admitted).toEqual(['ses_wsl'])
})

test('symlinked project directory (/tmp/proj -> /private/tmp/proj) matches in upkeep.ts and pane-view.ts', async () => {
  const fs = fakeFs({
    links: { '/tmp/proj': '/private/tmp/proj' },
    stats: { '/private/tmp/proj': { dev: 1, ino: 50 } },
  })
  const paths = createPathResolver(fs)

  // pane-view.ts hereOf + scoped
  const h = hereOf('ses_1', '/tmp/proj', '/home/alice', paths)
  expect(h.dir).toBe('/private/tmp/proj')
  const task = {
    name: 't-sym', phase: RUNNING, round: 1, model: 'gpu/m', label: 'm', via: 'gpu' as const, role: 'trivial',
    provider: '', tests: null, last: '', createdAt: 0, updatedAt: 0, recent: [], parked: false, group: '', cards: [],
    tools: 0, tokOut: 0, ctxUsed: 0, window: 0, freshAt: null, autoFixes: 0, autoFixMax: 2, roundFor: '',
    reviews: 0, steps: 0, activeS: 0, roundStartedAt: 0, typicalMin: 0, typicalN: 0, lateMin: 0, spend: null,
    session: '', driver: '', cwd: '/private/tmp/proj', repo: '/private/tmp/proj', subdir: '',
  }
  expect(scoped([task], h, false).map(t => t.name)).toEqual(['t-sym'])

  // upkeep.ts Upkeep.learn + refresh
  const files: Record<string, string> = {
    [`${HOME}/tasks/t-sym/status.json`]: JSON.stringify({ phase: RUNNING }),
    [`${HOME}/tasks/t-sym/task.json`]: JSON.stringify({ name: 't-sym', cwd: '/private/tmp/proj', repo: '/private/tmp/proj' }),
  }
  const io: Io = {
    read: p => files[p],
    list: d => d === `${HOME}/tasks` ? ['t-sym'] : [],
    run: async () => ({ ok: true, out: 't-sym  running' }),
    env: { HOME: '/home/alice' },
    now: () => 1_000_000,
    real: fs.real,
    stat: fs.stat,
  }
  const host = {
    options: {},
    session: {
      hook: async () => ({ dispose: async () => {} }),
      get: async () => ({ data: { agent: 'build', location: { directory: '/tmp/proj' } } }),
      instructions: { entry: { list: async () => ({ data: [] }), put: async () => {}, remove: async () => {} } },
    },
    event: { subscribe: async function* () {} },
  } as unknown as UpkeepHost
  const u = new Upkeep(core, host, io, HOME)
  await u.learn('s1')
  await u.refresh('s1')
  expect(u.sess('s1').tasksSig).toBe(`t-sym:${RUNNING}`)
  expect(u.sess('s1').put?.has('workbench')).toBe(true)
})

test('symlinked $HOME (/home/alice -> /mnt/data/alice) never falsely matches broad tasks across ~/* in notices, upkeep and pane', async () => {
  const fs = fakeFs({
    links: { '/home/alice': '/mnt/data/alice' },
    stats: { '/mnt/data/alice': { dev: 1, ino: 70 }, '/mnt/data/alice/proj-a': { dev: 1, ino: 71 } },
  })
  const paths = createPathResolver(fs)

  // Session opened at ~ (either raw /home/alice or resolved /mnt/data/alice) must treat it as broad
  const taskInSub = {
    name: 't-sub', phase: WAITING, round: 1, model: 'gpu/m', label: 'm', via: 'gpu' as const, role: 'trivial',
    provider: '', tests: null, last: '', createdAt: 0, updatedAt: 0, recent: [], parked: false, group: '', cards: [],
    tools: 0, tokOut: 0, ctxUsed: 0, window: 0, freshAt: null, autoFixes: 0, autoFixMax: 2, roundFor: '',
    reviews: 0, steps: 0, activeS: 0, roundStartedAt: 0, typicalMin: 0, typicalN: 0, lateMin: 0, spend: null,
    session: '', driver: '', cwd: '/mnt/data/alice/proj-a', repo: '/mnt/data/alice/proj-a', subdir: '',
  }

  // 1. pane-view.ts hereOf + mine
  const hAtRealHome = hereOf('ses_1', '/mnt/data/alice', '/home/alice', paths)
  const hAtLinkHome = hereOf('ses_1', '/home/alice', '/home/alice', paths)
  const hAtProj = hereOf('ses_1', '/home/alice/proj-a', '/home/alice', paths)
  expect(hAtRealHome.home).toBe('/mnt/data/alice')
  expect(mine(taskInSub, hAtRealHome)).toBe(false)
  expect(mine(taskInSub, hAtLinkHome)).toBe(false)
  expect(mine(taskInSub, hAtProj)).toBe(true)

  // 2. upkeep.ts Upkeep
  const files: Record<string, string> = {
    [`${HOME}/tasks/t-sub/status.json`]: JSON.stringify({ phase: WAITING }),
    [`${HOME}/tasks/t-sub/task.json`]: JSON.stringify({ name: 't-sub', cwd: '/mnt/data/alice/proj-a', repo: '/mnt/data/alice/proj-a' }),
  }
  const io: Io = {
    read: p => files[p],
    list: d => d === `${HOME}/tasks` ? ['t-sub'] : [],
    run: async () => ({ ok: true, out: 't-sub  review' }),
    env: { HOME: '/home/alice' },
    now: () => 1_000_000,
    real: fs.real,
    stat: fs.stat,
  }
  const makeHost = (dir: string) => ({
    options: {},
    session: {
      hook: async () => ({ dispose: async () => {} }),
      get: async () => ({ data: { agent: 'build', location: { directory: dir } } }),
      instructions: { entry: { list: async () => ({ data: [] }), put: async () => {}, remove: async () => {} } },
    },
    event: { subscribe: async function* () {} },
  }) as unknown as UpkeepHost

  const uHome = new Upkeep(core, makeHost('/mnt/data/alice'), io, HOME)
  await uHome.learn('s-home')
  await uHome.refresh('s-home')
  expect(uHome.sess('s-home').tasksSig).toBe('')
  expect(uHome.sess('s-home').put?.has('workbench')).toBe(false)

  const uProj = new Upkeep(core, makeHost('/home/alice/proj-a'), io, HOME)
  await uProj.learn('s-proj')
  await uProj.refresh('s-proj')
  expect(uProj.sess('s-proj').tasksSig).toBe(`t-sub:${WAITING}`)
  expect(uProj.sess('s-proj').put?.has('workbench')).toBe(true)

  // 3. notices.ts NoticeLane
  const now = 1_800_000_000_000
  files[`${HOME}/notify.jsonl`] = JSON.stringify({ task: 't-sub', kind: WAITING, ts: now / 1000, text: 'ready' }) + '\n'
  const acked: string[] = []
  const lane = new NoticeLane({
    run: async args => { if (args[0] === 'ack') acked.push(args[1]!); return { code: 0, out: '' } },
    read: (p, tail) => { const t = files[p]; return t === undefined ? undefined : tail ? t.slice(-tail) : t },
    size: p => files[p]?.length ?? -1,
    list: d => d === `${HOME}/tasks` ? ['t-sub'] : [],
    now: () => now, pid: 1, home: HOME, routes: '/config/routes.json', wake: true, alive: () => false,
    real: fs.real, stat: fs.stat, userHome: '/home/alice',
  })
  lane.sessions = {
    get: async ({ sessionID }) => ({ id: sessionID, location: { directory: sessionID === 'ses_home' ? '/mnt/data/alice' : '/home/alice/proj-a' } }),
    synthetic: async () => ({}),
  }
  lane.started('ses_home')
  await lane.ended('ses_home')
  expect(acked).toEqual([])
  lane.started('ses_proj')
  await lane.ended('ses_proj')
  expect(acked).toEqual(['t-sub'])
})

test('notices.ts, upkeep.ts and pane.tsx do not hardcode darwin for case folding', async () => {
  for (const f of ['notices.ts', 'upkeep.ts', 'pane.tsx']) {
    const src = (await Bun.file(new URL(`../${f}`, import.meta.url)).text()).replace(/^\s*\/\/.*$/gm, '')
    expect(src.includes("process.platform === 'darwin'")).toBe(false)
  }
})
