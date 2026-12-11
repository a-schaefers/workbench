import { expect, test } from 'bun:test'
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { Gates, type Answer } from '../consent.ts'
import { gateOf } from '../../mod/hooks/core.ts'
import { NOW_NAME_POSTS } from '../../mod/hooks/shell.ts'
import { NOT_SENT, SEND_VIA_TOOL, UPSTREAM_NEVER, UPSTREAM_OWN, UPSTREAM_QUEUE, guarded, places, shellRefusal, upstreamMode } from '../gates.ts'
import { simpleWords } from '../words.ts'
import { NO_FORM_SENT, PUSH_RECHECK_MS, UPSTREAM_ASK, Upstream, githubTool, packageCaches, type UpstreamBefore } from '../upstream.ts'

// The upstream gate on OpenCode's path (#1296's parity row 14, 2026-11-26): a gh write, a git push
// or a GitHub MCP write aimed at workbench upstream asks the user in the session's form, as the
// mod's dialog does; under OpenCode's own Bun: `BUN_BE_BUN=1 opencode test opencode-plugin/test`.

const UP = 'https://github.com/a-schaefers/workbench.git'
const has = (text: string | undefined, part: string) => expect((text ?? '').includes(part)).toBe(true)

function setup(answer: Answer) {
  const origins: Record<string, string> = {}  // a directory's origin, as git would say it
  const top = realpathSync(mkdtempSync(join(tmpdir(), 'wb-upstream-')))
  const home = join(top, 'home'), root = join(top, 'state'), work = join(top, 'work')
  for (const d of [home, join(root, 'upstream', 'fix'), work]) mkdirSync(d, { recursive: true })
  // the form per send (upstream.json's `ask`, no Settings stop): these tests are of that gate;
  // Posting to GitHub's own modes have theirs below (the owner, 2026-11-27)
  const mode = join(home, '.config', 'workbench', 'upstream.json')
  mkdirSync(join(home, '.config', 'workbench'), { recursive: true })
  writeFileSync(mode, JSON.stringify({ mode: 'ask' }))
  const asked: string[] = []
  const at = { dir: work }  // the session's directory
  const up = new Upstream({
    env: () => ({ HOME: home, WB_HOME: root }),
    dir: async () => at.dir,
    read: path => { try { return readFileSync(path, 'utf8') } catch { return undefined } },
    real: path => { try { return realpathSync(path) } catch { return path } },
    origin: async dir => origins[dir] ?? '',
    asker: { ask: async (_s, q) => { asked.push(q.question); return answer } },
  })
  const shell = (command: string, workdir = ''): UpstreamBefore =>
    ({ tool: 'shell', sessionID: 'ses_1', id: 'c1', input: { command, ...(workdir ? { workdir } : {}) } })
  return { top, home, root, work, up, asked, shell, origins, at, mode, done: () => rmSync(top, { recursive: true, force: true }) }
}

test('a git push in a gated directory asks in the form: sent on the yes, refused on a no and with no TUI', async () => {
  for (const [answer, want] of [['yes', ''], ['no', NOT_SENT], ['none', NO_FORM_SENT]] as const) {
    const t = setup(answer)
    try {
      const fix = join(t.root, 'upstream', 'fix')
      expect(await t.up.refusal(t.shell(`cd ${fix} && git push -u origin HEAD`))).toBe(want)
      expect(t.asked.length).toBe(1)
      has(t.asked[0], `publicly: cd ${fix} && git push -u origin HEAD`)
      has(t.asked[0], 'GitHub (a-schaefers/workbench)')
      // the call's workdir is where it runs, and $WB_HOME spells the state's directory
      expect(await t.up.refusal(t.shell('git push', fix))).toBe(want)
      expect(await t.up.refusal(t.shell('git -C "$WB_HOME/upstream/fix" push'))).toBe(want)
      // before() throws the refusal, which OpenCode hands the model; the yes lets the call run
      expect(await t.up.before(t.shell('git push', fix)).then(() => '', (e: Error) => e.message)).toBe(want)
    } finally { t.done() }
  }
})

test('a push or gh write aimed elsewhere asks nothing, and text naming one is no command', async () => {
  const t = setup('no')
  try {
    expect(await t.up.refusal(t.shell('git push origin main'))).toBe('')            // the user's own repo
    expect(await t.up.refusal(t.shell('gh issue create --repo someone/else --title x --body y'))).toBe('')
    expect(await t.up.refusal(t.shell('echo "gh issue comment 1 --repo a-schaefers/workbench"'))).toBe('')
    expect(await t.up.refusal(t.shell(`git log ${t.root}/upstream/fix`))).toBe('')  // no outward form
    expect(await t.up.refusal({ tool: 'read', sessionID: 's', input: { filePath: '/x' } })).toBe('')
    expect(t.asked).toEqual([])
  } finally { t.done() }
})

test('a gh write naming upstream asks, the opaque --body "$(cat <<EOF …)" form and a bash -c too, unless in a developer\'s clone', async () => {
  const t = setup('no')
  try {
    const body = "gh issue create --repo a-schaefers/workbench --title t --body \"$(cat <<'EOF'\nit can't (really)\nEOF\n)\""
    expect(await t.up.refusal(t.shell(body))).toBe(NOT_SENT)
    expect(await t.up.refusal(t.shell("bash -c 'gh pr comment 3 -R a-schaefers/workbench -b hi'"))).toBe(NOT_SENT)
    // the former name GitHub redirects
    expect(await t.up.refusal(t.shell('gh issue comment 3 --repo a-schaefers/claudes-workbench -b hi'))).toBe(NOT_SENT)
    expect(t.asked.length).toBe(3)
  } finally { t.done() }
  const dev = setup('no')
  try {
    // the same line from a developer's own clone of upstream (its origin upstream): no user's driver
    dev.origins[dev.work] = UP
    expect(await dev.up.refusal(dev.shell('gh issue comment 3 --repo a-schaefers/workbench -b hi'))).toBe('')
    // but a gated directory is gated whatever its origin
    dev.origins[join(dev.root, 'upstream', 'fix')] = UP
    expect(await dev.up.refusal(dev.shell('git push', join(dev.root, 'upstream', 'fix')))).toBe(NOT_SENT)
    // and a GitHub MCP write from a session in one, a clone of upstream though it is (the mod's rule)
    const repo = { owner: 'a-schaefers', repo: 'workbench' }
    const mcp: UpstreamBefore = { tool: 'github_create_issue', sessionID: 'ses_1', input: repo }
    expect(await dev.up.refusal(mcp)).toBe('')
    dev.at.dir = join(dev.root, 'upstream', 'fix')
    expect(await dev.up.refusal(mcp)).toBe(NOT_SENT)
    expect(dev.asked.length).toBe(2)
  } finally { dev.done() }
})

test('a symlinked spelling of a gated directory is gated by its real path', async () => {
  const t = setup('no')
  try {
    const link = join(t.top, 'link')
    symlinkSync(join(t.root, 'upstream', 'fix'), link)
    expect(await t.up.refusal(t.shell(`git -C ${link} push`))).toBe(NOT_SENT)
  } finally { t.done() }
})

test('a wb patch send in a shell is refused with the tool that shows its title and body, no form', async () => {
  const t = setup('yes')
  try {
    expect(await t.up.refusal(t.shell('wb patch send fix --title T --body-file b.md'))).toBe(SEND_VIA_TOOL)
    expect(await t.up.refusal(t.shell("bash -c 'wb patch send fix --title T --body-file b.md'"))).toBe(SEND_VIA_TOOL)
    expect(t.asked).toEqual([])
  } finally { t.done() }
})

test('a GitHub MCP write naming upstream asks with its input; a read, another repo or another server does not', async () => {
  const t = setup('no')
  try {
    const info = (name: string, namespace = 'github') => ({ name, options: { namespace } })
    const call = (tool: string, input: Record<string, unknown>, i?: ReturnType<typeof info>): UpstreamBefore =>
      ({ tool, sessionID: 'ses_1', input, ...(i ? { info: i } : {}) })
    const repo = { owner: 'a-schaefers', repo: 'workbench', title: 'x' }
    expect(await t.up.refusal(call('github_create_issue', repo, info('create_issue')))).toBe(NOT_SENT)
    has(t.asked[0], 'publicly: github_create_issue {')
    expect(await t.up.refusal(call('github_create_issue', repo))).toBe(NOT_SENT)  // no info: by its name
    expect(await t.up.refusal(call('github_get_issue', repo, info('get_issue')))).toBe('')
    expect(await t.up.refusal(call('github_create_issue', { owner: 'x', repo: 'y' }, info('create_issue')))).toBe('')
    expect(await t.up.refusal(call('notes_create_issue', repo, info('create_issue', 'notes')))).toBe('')
    expect(t.asked.length).toBe(2)
  } finally { t.done() }
  expect(githubTool('my-github_add_issue_comment')).toBe('add_issue_comment')
  expect(githubTool('workbench_route')).toBe('')
  expect(packageCaches({ HOME: '/h', XDG_CACHE_HOME: '/x' })).toEqual(['/x/opencode/npm', '/h/.cache/opencode/npm'])
})

test('the patch clone patches.json names, and OpenCode\'s package cache by its origin, are gated too', async () => {
  const t = setup('no')
  try {
    const clone = join(t.top, 'clone')
    mkdirSync(clone, { recursive: true })
    writeFileSync(join(t.root, 'patches.json'), JSON.stringify({ source: clone }))
    expect(await t.up.refusal(t.shell(`cd ${clone} && git push`))).toBe(NOT_SENT)
    const cached = join(t.home, '.cache/opencode/npm/x')
    mkdirSync(cached, { recursive: true })
    expect(await t.up.refusal(t.shell(`cd ${cached} && git push`))).toBe('')          // its origin isn't upstream
    t.origins[cached] = UP
    expect(await t.up.refusal(t.shell(`cd ${cached} && git push`))).toBe(NOT_SENT)
  } finally { t.done() }
})

test('upstream\'s maintainer\'s own driver is never asked to write to it, and a user who can\'t push is, gh asked again only after a while', async () => {
  // 2026-11-26: the owner's own issue comments waited on his answer: "it never should halt our work"
  const t = setup('no')
  try {
    const fix = join(t.root, 'upstream', 'fix')
    let push = true, clock = 1_000
    const ghs: string[] = []
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      canPush: async slug => { ghs.push(slug); return push } }, () => clock)
    expect(await up.refusal(t.shell(`cd ${fix} && git push -u origin HEAD`))).toBe('')
    expect(await up.refusal(t.shell('gh issue comment 5 --repo a-schaefers/workbench --body x'))).toBe('')
    expect(await up.refusal({ tool: 'github_add_issue_comment', sessionID: 'ses_1', id: 'c2',
      input: { owner: 'a-schaefers', repo: 'workbench', body: 'x' } })).toBe('')
    expect([t.asked, ghs]).toEqual([[], ['a-schaefers/workbench', 'a-schaefers/claudes-workbench']]) // each name (#1549)
    // wb patch send goes through its tool, as before
    expect(await up.refusal(t.shell('wb patch send fix --title t --body-file b.md'))).toBe(SEND_VIA_TOOL)
    // one who can't push: asked; gh asked again only past PUSH_RECHECK_MS
    push = false
    const other = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      canPush: async slug => { ghs.push(slug); return push } }, () => clock)
    ghs.length = 0
    expect(await other.refusal(t.shell('git push', fix))).toBe(NOT_SENT)
    expect(await other.refusal(t.shell('git push', fix))).toBe(NOT_SENT)
    expect(ghs.length).toBe(1)
    clock += PUSH_RECHECK_MS
    expect(await other.refusal(t.shell('git push', fix))).toBe(NOT_SENT)
    expect(ghs.length).toBe(2)
    // gh failing is a no: asked
    const failing = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      canPush: async () => { throw new Error('no gh') } })
    expect(await failing.refusal(t.shell('git push', fix))).toBe(NOT_SENT)
  } finally { t.done() }
})

test('#1549: a user whose patches.json upstream is their own fork is still asked before a gh or MCP write to the maintainer\'s repository', async () => {
  // 2026-11-26: a contributor's clone of their fork records it as upstream (patches.note_install),
  // and they can push to it: the exemption asked gh of that slug alone, so their driver's writes to
  // a-schaefers/workbench from any other directory went out unasked
  const t = setup('no')
  try {
    writeFileSync(join(t.root, 'patches.json'), JSON.stringify({ upstream: 'alice/workbench' }))
    const ghs: string[] = []
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      canPush: async slug => { ghs.push(slug); return slug === 'alice/workbench' } })
    expect(await up.refusal(t.shell('gh issue create --repo a-schaefers/workbench --title t --body b'))).toBe(NOT_SENT)
    expect(await up.refusal({ tool: 'github_create_issue', sessionID: 'ses_1', id: 'c2',
      input: { owner: 'a-schaefers', repo: 'workbench', title: 't' } })).toBe(NOT_SENT)
    expect(t.asked.length).toBe(2)
    expect(ghs.includes('a-schaefers/workbench')).toBe(true)
  } finally { t.done() }
})

test('Posting to GitHub never holds work on a form: daily queues, never keeps it local, auto sends', async () => {
  // the owner, 2026-11-27: "i walk away from the computer, so i cannot approve your requests to
  // post ... work stalls"
  const t = setup('yes')
  try {
    const issue = t.shell('gh issue create --repo a-schaefers/workbench --title t --body-file b.md')
    const mcp: UpstreamBefore = { tool: 'github_create_issue', sessionID: 'ses_1', id: 'c2',
      input: { owner: 'a-schaefers', repo: 'workbench', title: 't' }, info: { name: 'create_issue', options: { namespace: 'github' } } }
    const send = t.shell(`wb patch send fix --title T --body-file ${t.work}/b.md`)
    for (const [mode, want] of [[undefined, UPSTREAM_QUEUE], ['daily', UPSTREAM_QUEUE], ['never', UPSTREAM_NEVER],
      ['bogus', UPSTREAM_QUEUE], ['auto', '']] as const) {
      if (mode === undefined) rmSync(t.mode, { recursive: true, force: true })
      else writeFileSync(t.mode, JSON.stringify({ mode }))
      expect([mode, await t.up.refusal(issue)]).toEqual([mode, want])
      expect([mode, await t.up.refusal(mcp)]).toEqual([mode, want])
      expect([mode, await t.up.refusal(send)]).toEqual([mode, ''])  // wb patch send decides itself
    }
    expect(t.asked).toEqual([])
    expect(upstreamMode('{"mode": "auto"}')).toBe('auto')
    expect(upstreamMode('not json')).toBe('daily')                   // fail closed: never auto
  } finally { t.done() }
})

test('#1780: a wb patch send in a line lets no other send upstream in it through: daily and never refuse the line, ask sends it to the tool', async () => {
  // #1737's scan, 2026-12-04: the line read as a send alone, let through in daily and never (wb
  // decides a send itself), and the gh comment beside it went out unasked
  const t = setup('yes')
  try {
    const send = `wb patch send fix-x --title "Fix x" --body-file ${t.work}/b.md`
    const lines = [`gh issue comment 12 -R a-schaefers/workbench --body 'PR coming'; ${send}`,
      `${send} && gh issue create -R a-schaefers/workbench --title X --body Y`, `${send} && git -C ${t.root}/upstream/fix push`]
    for (const [mode, want] of [['daily', UPSTREAM_QUEUE], ['never', UPSTREAM_NEVER], ['auto', ''], ['ask', SEND_VIA_TOOL]] as const) {
      writeFileSync(t.mode, JSON.stringify({ mode }))
      for (const line of lines) expect([mode, line, await t.up.refusal(t.shell(line))]).toEqual([mode, line, want])
      expect([mode, await t.up.refusal(t.shell(send))]).toEqual([mode, mode === 'ask' ? SEND_VIA_TOOL : ''])
    }
    expect(t.asked).toEqual([])                                    // no form for a line of two sends
  } finally { t.done() }
})

test('#1781: wb upstream send --now asks in the form at once, and its yes is wb\'s for exactly those posts; a no, no TUI or away refuses it saying so', async () => {
  // #1737's scan, 2026-12-04: wb promised "their host asks them at once", no form came, and wb told
  // the driver the user hadn't approved what nobody had asked them
  const t = setup('yes')
  try {
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    const box = join(t.root, 'outbox')
    mkdirSync(box, { recursive: true })
    writeFileSync(join(box, 'aaaa0001.json'), JSON.stringify({ id: 'aaaa0001', kind: 'issue', repo: 'x/y', title: 'The push fails', at: 1 }))
    writeFileSync(join(box, 'aaaa0001.md'), 'what went wrong')
    let answer: Answer = 'yes', away = false
    const asked: { question: string; no: string }[] = [], approved: string[][] = []
    const read = (path: string) => { try { return readFileSync(path, 'utf8') } catch { return undefined } }
    const up = new Upstream({
      env: () => ({ HOME: t.home, WB_HOME: t.root }), dir: async () => t.work, read, real: x => x, origin: async () => '',
      asker: { ask: async (_s, q) => { asked.push({ question: q.question, no: q.no }); return answer } },
      approve: async (_s, ids) => { approved.push(ids) }, list: d => { try { return readdirSync(d) } catch { return [] } },
      away: async () => away,
    })
    const now = (command: string) => up.refusal(t.shell(command))
    expect(await now('wb upstream send aaaa0001 --now')).toBe('')
    has(asked[0]?.question, '• aaaa0001  issue on x/y: The push fails')
    has(asked[0]?.question, 'Body:\nwhat went wrong')
    expect(asked[0]?.no).toBe('Not now')
    expect(await now('wb upstream send --now')).toBe('')                      // every waiting post
    expect(approved).toEqual([['aaaa0001'], ['aaaa0001']])
    answer = 'no'
    has(await now('wb upstream send aaaa0001 --now'), 'the user said not now')
    answer = 'none'
    expect(await now('wb upstream send aaaa0001 --now')).toBe(NO_FORM_SENT)
    away = true
    has(await now('wb upstream send aaaa0001 --now'), "the user isn't at the terminal")
    away = false
    expect(approved.length).toBe(2)
    // auto and never are wb's; a post not in the outbox is wb's to name; text is no call
    const n = asked.length
    for (const mode of ['auto', 'never']) {
      writeFileSync(t.mode, JSON.stringify({ mode }))
      expect([mode, await now('wb upstream send aaaa0001 --now')]).toEqual([mode, ''])
    }
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    for (const line of ['wb upstream send bbbb0002 --now', 'echo "wb upstream send aaaa0001 --now"', 'wb upstream send aaaa0001'])
      expect([line, await now(line)]).toEqual([line, ''])
    expect([asked.length, approved.length]).toEqual([n, 2])
  } finally { t.done() }
})

test('#1781: a Not now to wb upstream send --now is the post\'s one form: the outbox form leaves it alone at the next prompt', async () => {
  // the review of #1781, 2026-12-04: the --now form never marked the post asked, so the outbox form
  // brought the same pull request up again at the user's next prompt
  const t = setup('no')
  try {
    const box = join(t.root, 'outbox')
    mkdirSync(box, { recursive: true })
    writeFileSync(join(box, 'bbbb0001.json'), JSON.stringify({ id: 'bbbb0001', kind: 'pr', repo: 'someone/skills',
      dir: join(t.top, 'skills'), branch: 'pr/fix-scale', sha: 'f'.repeat(40), base: 'main', title: 'Fix', at: 1, by: 'opencode' }))
    writeFileSync(join(box, 'bbbb0001.md'), 'the fix')
    const approved: string[][] = []
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      list: d => { try { return readdirSync(d) } catch { return [] } },
      wb: async args => ({ code: 0, out: args[1] === 'ask' ? '{"items": []}' : 'sent' }),
      approve: async (_s, ids) => { approved.push(ids) } })
    has(await up.refusal(t.shell('wb upstream send bbbb0001 --now')), 'the user said not now')
    expect(t.asked.length).toBe(1)
    await up.daily('ses_1')
    expect([t.asked.length, approved]).toEqual([1, []])
  } finally { t.done() }
})

test('#1781: a --now with no ids beside another wb upstream command in the line is refused unasked, naming the way that asks about the right post', async () => {
  // the review of #1781, 2026-12-04: `wb upstream post issue … && wb upstream send --now` asked about
  // the older post alone (the outbox before the line ran), and wb then found the yes for another set
  const t = setup('yes')
  try {
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    const box = join(t.root, 'outbox')
    mkdirSync(box, { recursive: true })
    writeFileSync(join(box, 'aaaa0001.json'), JSON.stringify({ id: 'aaaa0001', kind: 'issue', repo: 'x/y', title: 'Older', at: 1 }))
    const approved: string[][] = []
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      list: d => { try { return readdirSync(d) } catch { return [] } }, approve: async (_s, ids) => { approved.push(ids) } })
    for (const line of ['wb upstream post issue --title X --body-file f && wb upstream send --now',
      'wb upstream drop aaaa0001; wb upstream send --now', 'bash -c "wb upstream post issue --title X --body-file f" && wb upstream send --now'])
      expect([line, await up.refusal(t.shell(line))]).toEqual([line, NOW_NAME_POSTS])
    expect([t.asked.length, approved]).toEqual([0, []])
    // its ids named, or alone, it asks as before
    expect(await up.refusal(t.shell('wb upstream post issue --title X --body-file f && wb upstream send aaaa0001 --now'))).toBe('')
    expect(await up.refusal(t.shell('wb upstream send --now'))).toBe('')
    expect([t.asked.length, approved]).toEqual([2, [['aaaa0001'], ['aaaa0001']]])
  } finally { t.done() }
})

test('at Asking first\'s Never a post goes as auto, as wb reads the mode; daily stays where github is asked or wb can\'t say (#1720)', async () => {
  // the owner, 2026-12-04: Never "asks nothing, not even before GitHub posts", each said in a line;
  // a hand-chosen never is the user's row and stands
  const t = setup('yes')
  try {
    const issue = t.shell('gh issue create --repo a-schaefers/workbench --title t --body-file b.md')
    let github: boolean | null = false
    const calls: string[][] = []
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      github: async () => github, wb: async (args, session) => { calls.push([session, ...args]); return { code: 0, out: '{"items": []}' } } })
    for (const [mode, asked, want] of [['daily', false, ''], [undefined, false, ''], ['daily', true, UPSTREAM_QUEUE],
      ['daily', null, UPSTREAM_QUEUE], ['never', false, UPSTREAM_NEVER], ['auto', false, ''], ['auto', null, '']] as const) {
      if (mode === undefined) rmSync(t.mode, { recursive: true, force: true })
      else writeFileSync(t.mode, JSON.stringify({ mode }))
      github = asked
      expect([mode, asked, await up.refusal(issue)]).toEqual([mode, asked, want])
    }
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    github = false
    await up.daily('ses_1')                                            // auto: no daily form, wb not run
    expect([calls, t.asked]).toEqual([[], []])
  } finally { t.done() }
})

test('#1763: an "always ask: github" line over Automatic asks before a post, as wb reads the mode', async () => {
  // upstream.json auto with the user's line typed into How you work past wb studio ask: wb said it
  // asked (upstream.effective_mode: ask) while the plugin let gh issue create go out unasked
  for (const [answer, want] of [['no', NOT_SENT], ['yes', '']] as const) {
    const t = setup(answer)
    try {
      writeFileSync(t.mode, JSON.stringify({ mode: 'auto' }))
      const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d, github: async () => true })
      expect(await up.refusal(t.shell('gh issue create -R a-schaefers/workbench --title t --body-file b.md'))).toBe(want)
      expect(t.asked.length).toBe(1)
      has(t.asked[0], 'GitHub (a-schaefers/workbench), publicly: gh issue create -R a-schaefers/workbench')
      // a "never ask: github" line over a hand-set ask: auto, as wb reads it
      writeFileSync(t.mode, JSON.stringify({ mode: 'ask' }))
      const never = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d, github: async () => false })
      expect(await never.refusal(t.shell('gh issue create -R a-schaefers/workbench --title t --body-file b.md'))).toBe('')
      expect(t.asked.length).toBe(1)
    } finally { t.done() }
  }
})

test('Posting to GitHub: upstream.json and the daily yes are the user\'s, guarded as routes.json is', () => {
  const p = places({ HOME: '/u', WB_HOME: '/u/state' }, '/')
  expect(guarded('/u/.config/workbench/upstream.json', p)).toBe('upstream')
  expect(guarded('/u/state/upstream-ok.json', p)).toBe('upstream')
  expect(guarded('/u/state/upstream-ok.ses_abc.json', p)).toBe('upstream')
  expect(guarded('/u/state/send-ok.json', p)).toBe('approval')
  expect(guarded('/u/notes/upstream.json', p)).toBe('')
  has(UPSTREAM_OWN, 'no other command and no edit writes them')
})

test('Posting to GitHub\'s daily form: Send all writes the yes for exactly those posts, then sends them', async () => {
  const t = setup('yes')
  try {
    const calls: string[][] = []
    const approved: [string, string[]][] = []
    let items: unknown[] = []
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      wb: async (args, session) => { calls.push([session, ...args]); return { code: 0, out: args[1] === 'ask' ? JSON.stringify({ items }) : 'sent' } },
      approve: async (session, ids) => { approved.push([session, ids]) },
      asker: { ask: async (_s, q) => { t.asked.push(q.question); expect([q.yes, q.no]).toEqual([UPSTREAM_ASK.yes, UPSTREAM_ASK.no]); return 'yes' } } })
    await up.daily('ses_1')                                            // upstream.json's ask: not daily, wb not run
    expect(calls).toEqual([])
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    await up.daily('ses_1')                                            // nothing waits: nothing asked
    expect(t.asked).toEqual([])
    items = [{ id: 'aaaa0001', line: 'aaaa0001  issue on x/y: T' }]
    await up.daily('ses_1')
    has(t.asked[0], 'aaaa0001  issue on x/y: T')
    expect(approved).toEqual([['ses_1', ['aaaa0001']]])
    expect(calls.at(-1)).toEqual(['ses_1', 'upstream', 'send', 'aaaa0001'])
  } finally { t.done() }
})

// The clones the user tracks (the patch-any-tool design, 2026-12-02): $WB_HOME/upstream-repos.json,
// as wb upstream track writes it (the plugin only reads it); before it a raw gh pr create or git
// push in a skill's clone passed both hosts ungated
function track(t: ReturnType<typeof setup>, repos: Record<string, string>) {
  writeFileSync(join(t.root, 'upstream-repos.json'), JSON.stringify({ repos: Object.fromEntries(Object.entries(repos)
    .map(([dir, repo]) => [dir, { repo, at: 1_800_000_000, by: 'opencode', sent: [] }])) }))
}
const withPush = (t: ReturnType<typeof setup>, canPush: (slug: string) => Promise<boolean>) =>
  new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d, canPush })

test('a push in a clone the user tracks waits for the outbox in daily mode, stays local in never, goes in auto, and asks naming its repo in ask', async () => {
  const t = setup('no')
  try {
    const skills = join(t.top, 'skills')
    mkdirSync(skills, { recursive: true })
    track(t, { [skills]: 'someone/skills' })
    for (const [mode, want] of [['daily', UPSTREAM_QUEUE], [undefined, UPSTREAM_QUEUE], ['never', UPSTREAM_NEVER], ['auto', '']] as const) {
      if (mode === undefined) rmSync(t.mode, { recursive: true, force: true })
      else writeFileSync(t.mode, JSON.stringify({ mode }))
      for (const [command, workdir] of [['git push -u origin fix', skills], ['gh pr create --fill', skills],
        [`git -C ${skills} push`, ''], ['gh pr create --repo someone/skills --head u:fix --body-file b.md', '']] as [string, string][])
        expect([mode, command, await t.up.refusal(t.shell(command, workdir))]).toEqual([mode, command, want])
    }
    has(UPSTREAM_QUEUE, 'a pull request to another repo: wb upstream post pr')
    // wb patch send is Workbench's pass's alone (it queues itself in daily), and reading past it
    // still finds a push after it in the same line
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    expect(await t.up.refusal(t.shell('wb patch send fix --title T --body-file b.md', skills))).toBe('')
    expect(await t.up.refusal(t.shell(`wb patch send fix --title T --body-file b.md && git -C ${skills} push`))).toBe(UPSTREAM_QUEUE)
    expect(t.asked).toEqual([])
    writeFileSync(t.mode, JSON.stringify({ mode: 'ask' }))
    expect(await t.up.refusal(t.shell('git push', skills))).toBe(NOT_SENT)
    expect(t.asked).toEqual(['The driver wants to send this to GitHub (someone/skills), publicly: git push\n\nSend it?'])
    // what only reads, and text naming a push, are no sends
    for (const command of ['git log --oneline -3', 'git fetch origin', 'echo "git push"', 'gh pr view 3'])
      expect([command, await t.up.refusal(t.shell(command, skills))]).toEqual([command, ''])
    expect(t.asked.length).toBe(1)
  } finally { t.done() }
})

test('a repo nobody tracked is gated as before, and an unreadable record tracks nothing', async () => {
  const t = setup('no')
  try {
    const skills = join(t.top, 'skills')
    mkdirSync(join(t.top, 'skills-old'), { recursive: true })
    mkdirSync(skills, { recursive: true })
    track(t, { [skills]: 'someone/skills' })
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    expect(await t.up.refusal(t.shell('git push origin main'))).toBe('')
    expect(await t.up.refusal(t.shell('gh pr create --repo u/other --fill'))).toBe('')
    expect(await t.up.refusal(t.shell('git push', join(t.top, 'skills-old')))).toBe('')
    writeFileSync(join(t.root, 'upstream-repos.json'), '{"repos": ')
    expect(await t.up.refusal(t.shell('git push', skills))).toBe('')
    expect(await t.up.refusal(t.shell('git push', join(t.root, 'upstream', 'fix')))).toBe(UPSTREAM_QUEUE)  // Workbench's, untouched
  } finally { t.done() }
})

test('a tracked repo\'s maintainer is never asked about it, and Workbench\'s maintainer exemption covers Workbench alone', async () => {
  const t = setup('no')
  try {
    const skills = join(t.top, 'skills'), theirs = join(t.top, 'theirs'), fix = join(t.root, 'upstream', 'fix')
    for (const d of [skills, theirs]) mkdirSync(d, { recursive: true })
    track(t, { [skills]: 'someone/skills', [theirs]: 'other/theirs' })
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    const ghs: string[] = []
    let can = new Set(['someone/skills'])
    let up = withPush(t, async slug => { ghs.push(slug); return can.has(slug) })
    expect(await up.refusal(t.shell('git push', skills))).toBe('')
    expect(ghs).toEqual(['someone/skills'])                           // that repo's own answer, not Workbench's
    expect(await up.refusal(t.shell('git push', theirs))).toBe(UPSTREAM_QUEUE)
    expect(await up.refusal(t.shell('git push', fix))).toBe(UPSTREAM_QUEUE)  // Workbench still gated
    // Workbench's maintainer is no maintainer of another's repo
    can = new Set(['a-schaefers/workbench', 'a-schaefers/claudes-workbench'])
    up = withPush(t, async slug => can.has(slug))
    expect(await up.refusal(t.shell('git push', fix))).toBe('')
    expect(await up.refusal(t.shell('git push', skills))).toBe(UPSTREAM_QUEUE)
  } finally { t.done() }
})

test('the most specific tracked clone decides, and a symlinked spelling of one is matched by its real path', async () => {
  const t = setup('no')
  try {
    const mono = join(t.top, 'mono'), paint = join(mono, 'servers', 'paint')
    for (const d of [paint, join(mono, 'docs')]) mkdirSync(d, { recursive: true })
    track(t, { [mono]: 'other/mono', [paint]: 'u/paint' })
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    const up = withPush(t, async slug => slug === 'u/paint')
    expect(await up.refusal(t.shell(`cd ${paint} && git push`))).toBe('')
    expect(await up.refusal(t.shell(`cd ${mono}/docs && git push`))).toBe(UPSTREAM_QUEUE)
    // judged over the whole line: a push in the outer clone after one in the inner is the outer's
    // (the review of PR 2, 2026-12-02: the reading stopped at the inner push and let it through)
    expect(await up.refusal(t.shell(`git -C ${paint} push && git -C ${mono} push`))).toBe(UPSTREAM_QUEUE)
    expect(await up.refusal(t.shell(`cd ${paint} && git push && cd ${mono} && git push`))).toBe(UPSTREAM_QUEUE)
    expect(await up.refusal(t.shell(`git -C ${paint} push && git -C ${paint} push --tags`))).toBe('')
    symlinkSync(paint, join(t.top, 'paint-link'))
    symlinkSync(mono, join(t.top, 'mono-link'))
    expect(await up.refusal(t.shell(`git -C ${join(t.top, 'paint-link')} push`))).toBe('')
    expect(await up.refusal(t.shell(`git -C ${join(t.top, 'mono-link')} push`))).toBe(UPSTREAM_QUEUE)
  } finally { t.done() }
})

test('a push from a worktree or another clone of a tracked repo is gated as one in the clone, by its remote', async () => {
  // the review of PR 2, 2026-12-02: by directory alone, the PR flow's own worktree (outside the
  // clone) and a second clone of the repo pushed ungated
  const t = setup('no')
  try {
    const skills = join(t.top, 'skills'), wt = join(t.top, 'wt-fix'), again = join(t.top, 'skills-pr'), other = join(t.top, 'other')
    for (const d of [skills, wt, again, other]) mkdirSync(d, { recursive: true })
    track(t, { [skills]: 'someone/skills' })
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    t.origins[wt] = 'git@github.com:someone/skills.git'
    t.origins[again] = 'https://github.com/someone/skills'
    t.origins[other] = 'https://github.com/u/other.git'
    expect(await t.up.refusal(t.shell('git push -u origin pr/fix && gh pr create --fill', wt))).toBe(UPSTREAM_QUEUE)
    expect(await t.up.refusal(t.shell(`git -C ${again} push origin pr/fix`))).toBe(UPSTREAM_QUEUE)
    expect(await t.up.refusal(t.shell('git push origin main', other))).toBe('')       // its remote is another repo
    expect(await t.up.refusal(t.shell('git push'))).toBe('')                          // no remote git can name
    // every remote, not origin's alone, when the host reads them (a fork's clone: upstream is the repo)
    const remotes: Record<string, string> = { [other]: 'origin\tgit@github.com:u/skills.git (push)\nupstream\thttps://github.com/someone/skills.git (fetch)\n' }
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d, remotes: async d => remotes[d] ?? '' })
    expect(await up.refusal(t.shell('gh pr create --fill', other))).toBe(UPSTREAM_QUEUE)
    expect(await withPush(t, async slug => slug === 'someone/skills').refusal(t.shell('git push', wt))).toBe('')  // its maintainer
  } finally { t.done() }
})

test('a GitHub MCP write to a tracked repo is gated as a push is, and its reads are not', async () => {
  const t = setup('no')
  try {
    track(t, { [join(t.top, 'skills')]: 'someone/skills' })
    const call = (name: string, input: Record<string, unknown>): UpstreamBefore =>
      ({ tool: `github_${name}`, sessionID: 'ses_1', input, info: { name, options: { namespace: 'github' } } })
    const pr = { owner: 'someone', repo: 'skills', title: 't', head: 'u:fix', base: 'main' }
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    expect(await t.up.refusal(call('create_pull_request', pr))).toBe(UPSTREAM_QUEUE)
    expect(await t.up.refusal(call('get_pull_request', pr))).toBe('')
    expect(await t.up.refusal(call('create_pull_request', { ...pr, owner: 'u', repo: 'project' }))).toBe('')
    writeFileSync(t.mode, JSON.stringify({ mode: 'ask' }))
    expect(await t.up.refusal(call('create_pull_request', pr))).toBe(NOT_SENT)
    has(t.asked[0], 'GitHub (someone/skills), publicly: github_create_pull_request {')
    writeFileSync(t.mode, JSON.stringify({ mode: 'auto' }))
    expect(await t.up.refusal(call('create_pull_request', pr))).toBe('')
  } finally { t.done() }
})

test('upstream-repos.json is wb\'s record, guarded as upstream.json is, its removal and move too, so no model untracks a clone', async () => {
  const p = places({ HOME: '/u', WB_HOME: '/u/state' }, '/')
  expect(guarded('/u/state/upstream-repos.json', p)).toBe('upstream')
  expect(guarded('/u/notes/upstream-repos.json', p)).toBe('')
  has(UPSTREAM_OWN, 'upstream-repos.json are the user\'s')
  // removing it or moving it away untracks every clone (the review of PR 2, 2026-12-02: these passed)
  const run = (lines: string[]) => shellRefusal(lines.map(simpleWords), '/repo', p, gateOf, async () => false)
  for (const line of ['rm "$WB_HOME/upstream-repos.json"', 'rm -f /u/state/upstream-repos.json', 'mv /u/state/upstream-repos.json /tmp/x',
    'truncate -s0 /u/state/upstream-repos.json', 'unlink /u/state/upstream-repos.json', 'shred -u /u/state/upstream-repos.json',
    'mv -t /tmp /u/state/upstream-repos.json', 'echo {} > /u/state/upstream-repos.json',
    'rm /u/state/upstream-ok.json'])
    expect([line, await run([line])]).toEqual([line, UPSTREAM_OWN])
  expect(await run(['cd /u/state', 'rm upstream-repos.json'])).toBe(UPSTREAM_OWN)
  for (const line of ['cat /u/state/upstream-repos.json', 'cp /u/state/upstream-repos.json /tmp/b.json', 'rm /u/notes/upstream-repos.json',
    'mv /tmp/a.json /tmp/upstream-repos.json', 'rm /u/state/upstream-ok.json.bak'])
    expect([line, await run([line])]).toEqual([line, ''])
})

// #1737's scan, 2026-12-04 (#1782): the test above calls shellRefusal itself, and the permission hook
// never reached it for these lines: Gates.refusal's prefilter read none of rm, unlink, shred or
// truncate, and $WB_HOME matched no word in it, so the plugin as shipped asked OpenCode's own rule
test('#1782: OpenCode\'s permission hook denies removing upstream-repos.json, by rm, unlink, shred or truncate, in a cd or a workdir too', async () => {
  const p = places({ HOME: '/u', WB_HOME: '/u/state' }, '/')
  const g = new Gates({ places: () => p, dir: async () => '/repo', read: () => undefined, write: () => {}, real: x => x,
    classify: gateOf, dry: async () => false, asker: { ask: async () => 'yes' as const }, allow: async () => true })
  let n = 0
  const perm = async (command: string, resources: string[], workdir = '') => {
    const id = `c${++n}`
    await g.before({ tool: 'shell', sessionID: 'ses_1', id, input: { command, ...(workdir ? { workdir } : {}) } })
    const e = { sessionID: 'ses_1', action: 'shell', resources, source: { type: 'tool', id }, effect: 'ask' } as
      { sessionID: string; action: string; resources: string[]; source: { type: string; id: string }; effect: string; message?: string }
    await g.evaluate(e)
    return [e.effect, e.message ?? '']
  }
  const denied = ['deny', UPSTREAM_OWN]
  for (const line of ['rm "$WB_HOME/upstream-repos.json"', 'rm -f /u/state/upstream-repos.json', 'unlink /u/state/upstream-repos.json',
    'shred -u /u/state/upstream-repos.json', 'truncate -s0 /u/state/upstream-repos.json', 'rm ~/state/upstream-repos.json'])
    expect([line, await perm(line, [line])]).toEqual([line, denied])
  expect(await perm('rm upstream-repos.json', ['rm upstream-repos.json'], '/u/state')).toEqual(denied)
  expect(await perm('cd /u/state && rm upstream-repos.json', ['rm upstream-repos.json'])).toEqual(denied)
  // the directory spelled as $WB_HOME, as the mod's writesTo reads it (#1782's second review, 2026-12-04: these asked)
  for (const [line, r] of <[string, string][]>[['cd "$WB_HOME" && rm upstream-repos.json', 'rm upstream-repos.json'],
    ['cd $WB_HOME; truncate -s0 upstream-repos.json', 'truncate -s0 upstream-repos.json'],
    ['cd ${WB_HOME} && unlink upstream-repos.json', 'unlink upstream-repos.json'], ['cd ~/state && rm upstream-repos.json', 'rm upstream-repos.json']])
    expect([line, await perm(line, [r])]).toEqual([line, denied])
  // a directory only the shell knows stays unknown: OpenCode's own rule
  expect(await perm('cd "$OTHER" && rm upstream-repos.json', ['rm upstream-repos.json'])).toEqual(['ask', ''])
  // another file of that name, or another file there, is OpenCode's own rule
  for (const line of ['rm /u/notes/upstream-repos.json', 'rm /u/state/notes.json'])
    expect([line, await perm(line, [line])]).toEqual([line, ['ask', '']])
})

test('in ask mode a queued pull request to another repo brings up the outbox form naming its repo, once, and its yes sends that row alone', async () => {
  const t = setup('no')
  try {
    const box = join(t.root, 'outbox')
    mkdirSync(box, { recursive: true })
    const row = (id: string, fields: Record<string, unknown>) =>
      writeFileSync(join(box, `${id}.json`), JSON.stringify({ id, kind: 'pr', at: 1_800_000_000, by: 'opencode', ...fields }))
    row('bbbb0001', { repo: 'someone/skills', dir: join(t.top, 'skills'), branch: 'pr/fix-scale', sha: 'f'.repeat(40),
      base: 'main', title: 'Fix the scale step' })
    writeFileSync(join(box, 'bbbb0001.md'), Array.from({ length: 30 }, (_, i) => `body line ${i + 1}`).join('\n'))
    row('aaaa0001', { repo: 'a-schaefers/workbench', slug: 'fix', title: 'T' })  // Workbench's own: its tool asks for it
    const calls: string[][] = []
    const approved: [string, string[]][] = []
    let answer: Answer = 'no'
    const up = new Upstream({ ...(t.up as unknown as { d: ConstructorParameters<typeof Upstream>[0] }).d,
      list: d => { try { return readdirSync(d) } catch { return [] } },
      wb: async (args, session) => { calls.push([session, ...args]); return { code: 0, out: args[1] === 'ask' ? '{"items": []}' : 'sent' } },
      approve: async (session, ids) => { approved.push([session, ids]) },
      asker: { ask: async (_s, q) => { t.asked.push(q.question); expect([q.yes, q.no, q.always]).toEqual(['Send it', "Don't send", "Send it, and don't ask again"]); return answer } } })
    await up.daily('ses_1')
    expect(t.asked.length).toBe(1)
    has(t.asked[0], 'open a pull request on GitHub (someone/skills)')
    has(t.asked[0], 'bbbb0001  pull request pr/fix-scale on someone/skills: Fix the scale step')
    has(t.asked[0], `From branch pr/fix-scale of ${join(t.top, 'skills')}`)
    expect([t.asked[0]!.includes('body line 20'), t.asked[0]!.includes('body line 21')]).toEqual([true, false])
    expect([approved, calls]).toEqual([[], []])                       // a no: it waits in the outbox
    await up.daily('ses_1')                                            // asked once
    expect(t.asked.length).toBe(1)
    row('bbbb0002', { repo: 'other/theirs', dir: join(t.top, 'theirs'), branch: 'pr/typo', sha: 'e'.repeat(40), base: 'main', title: 'Typo' })
    answer = 'yes'
    await up.daily('ses_1')
    has(t.asked[1], '(other/theirs)')
    expect(approved).toEqual([['ses_1', ['bbbb0002']]])
    expect(calls).toEqual([['ses_1', 'upstream', 'send', 'bbbb0002']])
    // a form never shown (no TUI in time) is no answer: asked again at the next prompt (the review
    // of PR 2, 2026-12-02: marked asked first, the row was never offered again)
    row('bbbb0004', { repo: 'someone/skills', dir: join(t.top, 'skills'), branch: 'pr/more', sha: 'd'.repeat(40), base: 'main', title: 'More' })
    answer = 'none'
    await up.daily('ses_1')
    expect(t.asked.length).toBe(3)
    answer = 'no'
    await up.daily('ses_1')
    expect(t.asked.length).toBe(4)
    has(t.asked[3], 'pull request pr/more')
    await up.daily('ses_1')
    expect(t.asked.length).toBe(4)
    // #1720: the row's form offers the way to stop asking, as the mod's askOutbox: it sends, and
    // writes the user's "never ask: github"
    row('bbbb0005', { repo: 'someone/skills', dir: join(t.top, 'skills'), branch: 'pr/last', sha: 'c'.repeat(40), base: 'main', title: 'Last' })
    answer = 'always'
    await up.daily('ses_1')
    expect(t.asked.length).toBe(5)
    expect(calls.slice(-2).map(c => c.slice(0, 5))).toEqual([['ses_1', 'studio', 'ask', 'github', 'never'],
      ['ses_1', 'upstream', 'send', 'bbbb0005']])
    expect(approved.at(-1)).toEqual(['ses_1', ['bbbb0005']])
    // daily keeps its once-a-day form (wb upstream ask), never this one
    writeFileSync(t.mode, JSON.stringify({ mode: 'daily' }))
    row('bbbb0003', { repo: 'someone/skills', dir: join(t.top, 'skills'), branch: 'b', title: 'T' })
    await up.daily('ses_1')
    expect(t.asked.length).toBe(5)
    expect(calls.at(-1)).toEqual(['ses_1', 'upstream', 'ask', '--json'])
  } finally { t.done() }
})

test('#1720: a send asked per post offers don\'t ask again, which writes the user\'s line; away, no form and the post goes to the outbox', async () => {
  const t = setup('always')
  try {
    const fix = join(t.root, 'upstream', 'fix')
    const said: string[][] = []
    let options: string[] = []
    const d = (t.up as unknown as { d: Record<string, unknown> }).d
    d.wb = async (args: string[]) => { said.push(args); return { code: 0, out: '' } }
    d.asker = { ask: async (_s: string, q: { question: string; yes: string; no: string; always?: string }) => {
      t.asked.push(q.question); options = [q.yes, q.no, ...(q.always ? [q.always] : [])]; return 'always' } }
    expect(await t.up.refusal(t.shell('git push', fix))).toBe('')                 // sent
    expect(options).toEqual(['Send it', "Don't send", "Send it, and don't ask again"])
    expect(said.map(a => a.slice(0, 4))).toEqual([['studio', 'ask', 'github', 'never']])
    has(said[0]![4], "--said=Send it, and don't ask again, in the workbench form: ")
    d.away = async () => true
    const away = await t.up.refusal(t.shell('git push', fix))
    has(away, 'not sent: the user is away')
    has(away, 'wb upstream post issue')
    expect(t.asked.length).toBe(1)                                                 // no form nobody watches
    expect(UPSTREAM_ASK.always).toBe("Send all, and don't ask again")
  } finally { t.done() }
})
