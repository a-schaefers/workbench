import { expect, test } from 'bun:test'
import { chmodSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { NEEDS, codingGate, gateOf } from '../../mod/hooks/core.ts'
import {
  ALLOW_ALWAYS, ANSWER, Asker, CODING_SAID, CONSENT_WAITING, LOCAL_QUESTION, Consent, Gates, NOT_CHANGED, NOT_SENT, NO_FORM, WAITING_YES, askedFor,
  consent, formFields, gatedChange, parseVerdicts, topicsOf, type Verdicts,
  tools, writeApproval, type Answer, type Deps, type GateDeps, type Ran,
} from '../consent.ts'
import { consentTui } from '../consent-tui.ts'
import {
  APPROVAL_OWN, CHAT_KEY_OWN, ONLY, ROUTES_EDIT, SEND_VIA_TOOL, VIA_TOOL, lineCommands, localOnlyPatchRefusal, localOnlyRefusal,
  UPSTREAM_AWAY, UPSTREAM_OWN, places, shellRefusal, type Places,
} from '../gates.ts'
import { COMMANDS_LOCAL_ONLY_SHELL, guarded, hasLocalOnly, postingMode, upstreamMode } from '../../mod/hooks/guarded.ts'
import { dryNeedsAsk, readCachedVerdicts, type VerdictCache } from '../../mod/hooks/verdicts.ts'
import { simpleWords } from '../words.ts'

// The consent gates on OpenCode's path (#1314, 2026-11-25), under OpenCode's own Bun:
// `BUN_BE_BUN=1 opencode test opencode-plugin/test`. The kernel is the committed one, as the
// plugin runs it (gateOf, codingGate through mod/hooks/core.ts).

const scratch = () => mkdtempSync(join(tmpdir(), 'wb-consent-'))
const P = (home: string): Places => ({ home, routes: '/u/.config/workbench/routes.json', commands: '/u/.config/workbench/commands.json', user: '/u' })
const has = (text: string, part: string) => expect(text.includes(part)).toBe(true)
const words = (lines: string[]) => lines.map(simpleWords)

test('a simple command\'s words come with their quotes undone, and its redirects\' files apart', () => {
  expect(simpleWords(`wb route trivial 'deepseek/x' "--day-usd" 5`).words).toEqual(['wb', 'route', 'trivial', 'deepseek/x', '--day-usd', '5'])
  expect(simpleWords('echo hi > a.txt 2>&1 >>b').writes).toEqual(['a.txt', 'b'])
  expect(simpleWords('echo hi 2>&1').writes).toEqual([])
  expect(simpleWords('cat &> "$WB_HOME/route-ok.json"').writes).toEqual(['$WB_HOME/route-ok.json'])
  expect(simpleWords('echo a\\ b').words).toEqual(['echo', 'a b'])
  // a heredoc's body is data, never words (#1364)
  const h = simpleWords("cat > notes.md <<'EOF'\nwb route trivial x --api y\nEOF")
  expect(h.words).toEqual(['cat'])
  expect(h.writes).toEqual(['notes.md'])
  expect(simpleWords('echo "$HOME"').dynamic).toBe(true)
})

test('a gated shell command is denied with the tool that asks, a show or an ungated change is not', async () => {
  const gated: string[][] = []
  const dry = async (args: ReadonlyArray<string>) => { gated.push([...args]); return args.includes('deepseek/x') }
  const run = (line: string) => shellRefusal(words([line]), '/repo', P('/s'), gateOf, dry)
  expect(await run('wb route trivial deepseek/x --day-usd 5')).toBe(VIA_TOOL('workbench_route'))
  expect(await run('wb route significant --gpu qwen')).toBe('')                  // the dry run says ungated
  expect(await run('wb route')).toBe('')                                          // a show: no dry run
  expect(await run('wb route --json')).toBe('')
  expect(await run('wb route --dry-run --json trivial deepseek/x')).toBe('')
  expect(gated).toEqual([
    ['route', '--dry-run', '--json', 'trivial', 'deepseek/x', '--day-usd', '5'],
    ['route', '--dry-run', '--json', 'significant', '--gpu', 'qwen'],
  ])
  expect(await run('wb start t --model deepseek/x')).toBe(VIA_TOOL('workbench_start'))
  expect(await run('wb settings set roles.trivial deepseek/x')).toBe(VIA_TOOL('workbench_settings_set'))
  expect(await run('wb patch send fix --title T --body-file b.md')).toBe(SEND_VIA_TOOL)
  // a mention is no call (#1364): the kernel reads the command's own words
  expect(await run("gh issue create --title 'wb route trivial deepseek/x'")).toBe('')
  expect(await run('git commit -m "wb patch send it"')).toBe('')
})

test('a shell write of an approval file or routes.json is denied, a cd followed, a mention never', async () => {
  const p = P('/s')
  const run = (lines: string[], dir = '/repo') => shellRefusal(words(lines), dir, p, gateOf, async () => false)
  expect(await run(['echo {} > /s/route-ok.json'])).toBe(APPROVAL_OWN('route-ok.json'))
  expect(await run(['echo {} > "$WB_HOME/send-ok.ses_abc.json"'])).toBe(APPROVAL_OWN('send-ok.ses_abc.json'))
  expect(await run(['tee ~/.config/workbench/routes.json'])).toBe(ROUTES_EDIT)
  expect(await run(['cd /s', 'cp x route-ok.ses_q.json'])).toBe(APPROVAL_OWN('route-ok.ses_q.json'))
  expect(await run(['cd "$X"', 'cp x route-ok.json'])).toBe('')                     // a cd only the shell resolves
  expect(await run(['echo route-ok.json > notes.txt'])).toBe('')
  expect(await run(['echo hi > /s/route-ok.json.bak'])).toBe('')
})

// A form answered by the test, through the same events a TUI and OpenCode's bus give
function harness(answer: Answer | 'late') {
  const emitted: [string, Record<string, unknown>][] = []
  let asker!: Asker
  asker = new Asker(async (name, data) => {
    emitted.push([name, data])
    if (name !== 'ask' || answer === 'none') return
    const formID = String(data.formID), sessionID = String(data.sessionID)
    void Promise.resolve().then(() => {
      asker.shown(formID)
      if (answer !== 'late') {
        asker.event({ type: 'form.replied', data: { id: 'frm_other', sessionID, answer: { [ANSWER]: 'yes' } } })
        asker.event({ type: answer === 'no' ? 'form.cancelled' : 'form.replied',
          data: { id: formID, sessionID, answer: { [ANSWER]: answer } } })
      }
    })
  }, 50)
  return { asker, emitted }
}

test('a form is asked by an id the server part picks and answered from OpenCode\'s bus', async () => {
  const yes = harness('yes')
  expect(await yes.asker.ask('ses_1', { title: 'Workbench', question: 'q?', yes: 'Allow', no: "Don't" })).toBe('yes')
  const [name, data] = yes.emitted[0]!
  expect(name).toBe('ask')
  expect(String(data.formID).startsWith('frm_')).toBe(true)                // Form.ID's check
  expect(data.question).toBe('q?')
  expect(await harness('no').asker.ask('ses_1', { title: 'W', question: 'q', yes: 'y', no: 'n' })).toBe('no')
  // no TUI showed it in time: nothing asked, a late form closed
  const none = harness('none')
  expect(await none.asker.ask('ses_1', { title: 'W', question: 'q', yes: 'y', no: 'n' })).toBe('none')
  expect(none.emitted.map(e => e[0])).toEqual(['ask', 'close'])
  // a reply of another session's form of the same id is never this one's
  const other = harness('late')
  const pending = other.asker.ask('ses_1', { title: 'W', question: 'q', yes: 'y', no: 'n' })
  await new Promise(r => setTimeout(() => r(undefined), 5))
  const formID = String(other.emitted[0]![1].formID)
  other.asker.event({ type: 'form.replied', data: { id: formID, sessionID: 'ses_2', answer: { [ANSWER]: 'yes' } } })
  other.asker.event({ type: 'form.replied', data: { id: formID, sessionID: 'ses_1', answer: { [ANSWER]: 'no' } } })
  expect(await pending).toBe('no')
  expect(formFields({ question: 'q', yes: 'Allow', no: "Don't" })[0]!.options.map(o => o.value)).toEqual(['yes', 'no'])
})

function deps(home: string, answer: Answer, dry: Ran, calls: string[][]): Deps {
  return {
    run: async (args, opts) => {
      calls.push([opts.session, ...args])
      return args.includes('--dry-run') ? dry : { code: 0, out: `ran ${args[0]}`, err: '' }
    },
    git: async () => '',
    asker: { ask: async () => answer },
    home: () => home,
    dir: async () => home,
    read: path => { try { return readFileSync(path, 'utf8') } catch { return undefined } },
    now: () => 1_000_000,
  }
}

const GATED: Ran = { code: 0, out: JSON.stringify({ change: 'trivial: GPU → API x', gate: true,
  approval: { argv: ['route', 'trivial', 'x'], change: 'trivial: GPU → API x' } }), err: '' }

test('the route tool asks on a gated change and writes the session\'s own approval before the call', async () => {
  const home = scratch()
  try {
    const calls: string[][] = []
    const route = tools(deps(home, 'yes', GATED, calls)).find(t => t.name === 'route')!
    expect(await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' })).toEqual({ content: 'ran route' })
    expect(calls).toEqual([['ses_a', 'route', '--dry-run', '--json', 'trivial', 'x'], ['ses_a', 'route', 'trivial', 'x']])
    // store.approval_name's file: never the mod's route-ok.json, which Claude Code's calls take
    expect(existsSync(join(home, 'route-ok.json'))).toBe(false)
    expect(JSON.parse(readFileSync(join(home, 'route-ok.ses_a.json'), 'utf8'))).toEqual(
      { argv: ['route', 'trivial', 'x'], change: 'trivial: GPU → API x', at: 1000 })
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('the route tool refuses on a no, and fails closed with no TUI, writing no approval', async () => {
  const home = scratch()
  try {
    for (const [answer, why] of [['no', NOT_CHANGED], ['none', NO_FORM('not changed', 'wb route trivial x')]] as const) {
      const calls: string[][] = []
      const route = tools(deps(home, answer, GATED, calls)).find(t => t.name === 'route')!
      let said = ''
      await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' }).catch(e => { said = e.message })
      expect(said).toBe(why)
      expect(calls.length).toBe(1)                                     // the dry run alone
      expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(false)
    }
    // an ungated change runs at once, unasked; a start without a model has no dry run
    const calls: string[][] = []
    const t = tools(deps(home, 'none', { code: 0, out: '{"change": "x", "gate": false}', err: '' }, calls))
    expect(await t.find(x => x.name === 'route')!.execute({ args: ['significant', '--gpu', 'q'] }, { sessionID: 's' })).toEqual({ content: 'ran route' })
    expect(await t.find(x => x.name === 'start')!.execute({ args: ['t', '--spec', 'f'] }, { sessionID: 's' })).toEqual({ content: 'ran start' })
    expect(calls.map(c => c[1])).toEqual(['route', 'route', 'start'])
    expect(gatedChange({ code: 3, out: GATED.out, err: '' })).toBe(null)   // wb refuses it: the call says why
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('the settings tool passes the user\'s words as --said to the dry run and the call, and nothing for none (#1733)', async () => {
  // #1733's second review: busy and an Undo run on the user's words, which settings_set couldn't pass
  const home = scratch()
  try {
    const calls: string[][] = []
    const t = tools(deps(home, 'none', { code: 0, out: '{"change": "", "gate": false}', err: '' }, calls))
    const set = t.find(x => x.name === 'settings_set')!
    expect(await set.execute({ key: 'busy', value: 'api', said: "don't make me wait" }, { sessionID: 's' })).toEqual({ content: 'ran settings' })
    expect(await set.execute({ key: 'theme', value: 'dark', said: ' ' }, { sessionID: 's' })).toEqual({ content: 'ran settings' })
    expect(calls).toEqual([
      ['s', 'settings', 'set', 'busy', 'api', '--said', "don't make me wait", '--dry-run', '--json'],
      ['s', 'settings', 'set', 'busy', 'api', '--said', "don't make me wait"],
      ['s', 'settings', 'set', 'theme', 'dark', '--dry-run', '--json'],
      ['s', 'settings', 'set', 'theme', 'dark']])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('the typed start (#1335) asks on an API model with its typed argv, writes the approval, then starts with the spec on stdin', async () => {
  const home = scratch()
  try {
    const calls: string[][] = []
    const inputs: (string | undefined)[] = []
    const d = deps(home, 'yes', GATED, calls)
    const run = d.run
    const start = tools({ ...d, run: async (args, opts) => { inputs.push(opts.input); return run(args, opts) } }).find(t => t.name === 'start')!
    expect(await start.execute({ name: 't', spec: 'Do x.\n', role: 'trivial', test: '-x', model: 'deepseek/x' }, { sessionID: 'ses_a' }))
      .toEqual({ content: 'ran start' })
    const argv = ['t', '--spec', '-', '--role=trivial', '--test=-x', '--model=deepseek/x']
    expect(calls).toEqual([['ses_a', 'route', '--dry-run', '--json', '--start', ...argv], ['ses_a', 'start', ...argv]])
    expect(inputs).toEqual([undefined, 'Do x.\n'])                   // the dry run reads no stdin (wb's rule)
    expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(true)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// #1477 (2026-11-26): a subagent's typed start ran wb as its own child session, so its task was
// another session's to the lead; wb runs it, and takes its yes, as the root, the form in the child
test('a subagent\'s typed start asks in its own session and runs wb, and writes the yes, as its lead\'s', async () => {
  const home = scratch()
  try {
    const calls: string[][] = [], asked: string[] = []
    const d = deps(home, 'yes', GATED, calls)
    const start = tools({ ...d, root: async s => s === 'ses_kid' ? 'ses_lead' : s,
      asker: { ask: async s => { asked.push(s); return 'yes' } } }).find(t => t.name === 'start')!
    expect(await start.execute({ name: 't', spec: 'Do x.\n', model: 'deepseek/x' }, { sessionID: 'ses_kid' }))
      .toEqual({ content: 'ran start' })
    expect(asked).toEqual(['ses_kid'])
    expect(calls.map(c => c[0])).toEqual(['ses_lead', 'ses_lead'])
    expect(existsSync(join(home, 'route-ok.ses_lead.json'))).toBe(true)
    expect(existsSync(join(home, 'route-ok.ses_kid.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('the send tool shows the title and body, and writes what wb patch send checks on the yes', async () => {
  const home = scratch()
  try {
    const body = join(home, 'body.md')
    writeFileSync(body, 'line\n'.repeat(30))
    const asked: string[] = []
    const calls: string[][] = []
    const d = { ...deps(home, 'yes', GATED, calls), asker: { ask: async (_s: string, q: { question: string }) => { asked.push(q.question); return 'yes' as const } } }
    const send = tools(d).find(t => t.name === 'patch_send')!
    expect(await send.execute({ slug: 'fix', title: 'Fix it', body_file: body }, { sessionID: 'ses_b' })).toEqual({ content: 'ran patch' })
    has(asked[0]!, 'to GitHub (a-schaefers/workbench), publicly')
    has(asked[0]!, 'Title: Fix it')
    has(asked[0]!, '\n…\n\nSend it?')                                    // 20 lines of 30, then the cut
    expect(JSON.parse(readFileSync(join(home, 'send-ok.ses_b.json'), 'utf8'))).toEqual(
      { slug: 'fix', title: 'Fix it', body_file: body, body: 'line\n'.repeat(30), draft: false, anyway: false, at: 1000 })
    expect(calls).toEqual([['ses_b', 'patch', 'send', 'fix', '--title', 'Fix it', '--body-file', body]])
    const no = tools({ ...deps(home, 'no', GATED, []) }).find(t => t.name === 'patch_send')!
    let said = ''
    await no.execute({ slug: 'fix', title: 'Fix it', body_file: join(home, 'gone.md') }, { sessionID: 's' }).catch(e => { said = e.message })
    has(said, "can't read")
    await no.execute({ slug: 'fix', title: 'Fix it', body_file: body }, { sessionID: 's' }).catch(e => { said = e.message })
    expect(said).toBe(NOT_SENT)
    // #1720: "don't ask again" sends, then writes the user's "never ask: github"; away, no form and
    // nothing waits on them: the outbox's way, as the mod's askToSend
    const more: string[][] = []
    let options: string[] = []
    const always = tools({ ...deps(home, 'always', GATED, more), asker: { ask: async (_s: string, q: { yes: string; no: string; always?: string }) => {
      options = [q.yes, q.no, ...(q.always ? [q.always] : [])]; return 'always' as const } } }).find(t => t.name === 'patch_send')!
    const sent = await always.execute({ slug: 'fix', title: 'Fix it', body_file: body }, { sessionID: 'ses_c' }) as { content: string }
    expect(options).toEqual(['Send it', "Don't send", "Send it, and don't ask again"])
    expect(more.map(c => c.slice(0, 5))).toEqual([['ses_c', 'studio', 'ask', 'github', 'never'], ['ses_c', 'patch', 'send', 'fix', '--title']])
    expect(sent.content.startsWith('ran patch\n')).toBe(true)
    let formed = 0
    const away = tools({ ...deps(home, 'yes', GATED, []), away: async () => true, asker: { ask: async () => { formed++; return 'yes' as const } } })
      .find(t => t.name === 'patch_send')!
    await away.execute({ slug: 'fix', title: 'Fix it', body_file: body }, { sessionID: 'ses_d' }).catch(e => { said = e.message })
    expect([said, formed, existsSync(join(home, 'send-ok.ses_d.json'))]).toEqual([UPSTREAM_AWAY, 0, false])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('an approval is never written under a session id wb would not take', () => {
  let said = ''
  try { writeApproval('/nowhere', 'route-ok.json', '../x', {}) } catch (e) { said = (e as Error).message }
  has(said, 'no session id wb takes')
})

function gateDeps(home: string, answer: Answer, over: Partial<GateDeps> = {}): GateDeps & { allowed: string[] } {
  const allowed: string[] = []
  return {
    allowed,
    places: () => ({ ...P(home), routes: join(home, 'routes.json'), commands: join(home, 'commands.json') }),
    dir: async () => '/repo',
    read: path => { try { return readFileSync(path, 'utf8') } catch { return undefined } },
    write: (path, text) => writeFileSync(path, text),
    real: x => x,
    classify: gateOf,
    coding: codingGate,
    dry: async () => false,
    asker: { ask: async () => answer },
    allow: async task => { allowed.push(task); return true },
    now: () => 5000,
    ...over,
  }
}

const ev = (action: string, resources: string[]) => ({ sessionID: 'ses_c', action, resources, effect: 'ask' } as
  { sessionID: string; action: string; resources: string[]; effect: string; message?: string })

test('every agent\'s edit of routes.json or an approval file is denied with the words', async () => {
  const home = scratch()
  try {
    const g = new Gates(gateDeps(home, 'yes'))
    for (const [file, why] of [[join(home, 'routes.json'), ROUTES_EDIT], [join(home, 'route-ok.json'), APPROVAL_OWN('route-ok.json')],
                               [join(home, 'send-ok.ses_x.json'), APPROVAL_OWN('send-ok.ses_x.json')]] as const) {
      const e = ev('edit', [file])
      await g.evaluate(e)
      expect([e.effect, e.message]).toEqual(['deny', why])
    }
    const fine = ev('edit', ['src/a.ts'])
    await g.evaluate(fine)
    expect(fine.effect).toBe('ask')                                    // OpenCode's own rule stands
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// The web app's key speaks for the user there (#1707, 2026-12-03): no orchestrator reads, prints
// or sends it, through the permission hook (a scanned line, one OpenCode couldn't scan, a path) or
// execute.before (the whole line, a read's or a grep's path). A mistake and casual misuse, not a
// determined process (gates.ts's CHAT_KEY_OWN)
test('the web app\'s key is the user\'s: no tool reads it, and no shell line reads, prints or sends it as a bearer', async () => {
  const home = scratch()
  try {
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'chat', 'port.json'), JSON.stringify({ port: 9123 }))
    const g = new Gates(gateDeps(home, 'yes'))
    const key = '/u/.config/workbench/chat-token'
    const perm = async (action: string, resources: string[], metadata?: Record<string, unknown>) => {
      const e = { ...ev(action, resources), ...(metadata ? { metadata } : {}) }
      await g.evaluate(e)
      return e.effect === 'deny' ? e.message : ''
    }
    const before = (tool: string, input: Record<string, unknown>, gates = g) =>
      gates.before({ tool, sessionID: 'ses_c', id: 'b1', input }).then(() => '', (err: Error) => err.message)
    for (const [action, r] of [['read', key], ['read', '~/.config/workbench/chat-token'], ['edit', key],
      ['shell', 'cat ~/.config/workbench/chat-token'], ['shell', 'cat "$WB_CHAT_TOKEN"'], ['shell', 'wb chat url --json'],
      ['shell', 'env A=1 /opt/wb/bin/wb chat url'], ['shell', 'wb server url --json'], ['shell', 'env A=1 /opt/wb/bin/wb server url'],
      ['shell', 'wb server --json url'], ['shell', 'wb server --port 8090 url'], ['shell', 'wb chat --json url'], // `url` past a flag (the review, 2026-12-04)
      ['shell', 'curl -H "Authorization: Bearer $T" http://localhost:9123/api/state'],
      ['shell', 'curl --oauth2-bearer "$T" "$WORKBENCH_URL/api/send"']] as const)
      expect([action, r, await perm(action, [r])]).toEqual([action, r, CHAT_KEY_OWN])
    expect(await perm('shell', ['x=$(cat ~/.config/workbench/chat-token)'], { reason: 'command-substitution' })).toBe(CHAT_KEY_OWN)
    for (const [action, r] of [['read', '/u/.config/workbench/routes.json'], ['shell', 'grep -n chat-token src/chat.py'],
      ['shell', 'curl -H "Authorization: Bearer wba-x" http://localhost:9123/api/state'], ['shell', 'wb chat log'],
      // `wb chat on` prints a model's shell no token (cli._chat_link_shown): passed, as the chat must turn on
      ['shell', 'wb chat on'], ['shell', 'env A=1 /opt/wb/bin/wb chat on 9000'],
      ['shell', 'wb server on'], ['shell', 'env A=1 /opt/wb/bin/wb server on 9000'],
      ['shell', 'curl -H "Authorization: Bearer $T" https://api.example.com/v1'], ['external_directory', '/u/.config/workbench/*']] as const)
      expect([action, r, await perm(action, [r])]).toEqual([action, r, ''])
    expect(await before('shell', { command: 'cd ~/.config/workbench && cat chat-token' })).toBe(CHAT_KEY_OWN)
    expect(await before('shell', { command: 'cat chat-token', workdir: '/u/.config/workbench' })).toBe(CHAT_KEY_OWN)
    expect(await before('read', { path: key })).toBe(CHAT_KEY_OWN)
    expect(await before('read', { filePath: key })).toBe(CHAT_KEY_OWN)
    expect(await before('grep', { pattern: 'x', path: '/u/.config/workbench' })).toBe(CHAT_KEY_OWN)
    expect(await before('shell', { command: 'git commit -m "wb chat url: the link"' })).toBe('')
    expect(await before('read', { path: '/u/.config/workbench/routes.json' })).toBe('')
    // $WB_CHAT_TOKEN moves it, as wb reads it (chat.token_path)
    const moved = new Gates(gateDeps(home, 'yes', { places: () => ({ ...P(home), chatToken: '/srv/keys/web-key' }) }))
    expect(await before('read', { path: '/srv/keys/web-key' }, moved)).toBe(CHAT_KEY_OWN)
    expect(await before('shell', { command: 'cd /srv/keys && cat web-key' }, moved)).toBe(CHAT_KEY_OWN)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// A delegate's token speaks as the user (#1724, 2026-12-03): no shell line names one (`wbu-`), and
// no tool opens chat-agents.json beside the key, the tokens' hashes, where a write would make one
test('a delegate\'s token and the tokens\' file are the user\'s too: no shell line names one, no tool opens it', async () => {
  const home = scratch()
  try {
    mkdirSync(join(home, 'chat'), { recursive: true })
    writeFileSync(join(home, 'chat', 'port.json'), JSON.stringify({ port: 9123 }))
    const g = new Gates(gateDeps(home, 'yes'))
    const agents = '/u/.config/workbench/chat-agents.json'
    const perm = async (action: string, resources: string[]) => {
      const e = ev(action, resources)
      await g.evaluate(e)
      return e.effect === 'deny' ? e.message : ''
    }
    const before = (tool: string, input: Record<string, unknown>) =>
      g.before({ tool, sessionID: 'ses_c', id: 'b1', input }).then(() => '', (err: Error) => err.message)
    for (const [action, r] of [['read', agents], ['edit', agents],
      ['shell', 'curl -H "Authorization: Bearer wbu-AbCdEfGh123" http://localhost:9123/api/settings'],
      ['shell', 'cat ~/.config/workbench/chat-agents.json']] as const)
      expect([action, r, await perm(action, [r])]).toEqual([action, r, CHAT_KEY_OWN])
    expect(await before('write', { filePath: agents })).toBe(CHAT_KEY_OWN)
    expect(await before('shell', { command: 'cd ~/.config/workbench && cat chat-agents.json' })).toBe(CHAT_KEY_OWN)
    expect(await before('shell', { command: 'WORKBENCH_TOKEN=wbu-AbCdEfGh123 python3 ask_workbench.py hi' })).toBe(CHAT_KEY_OWN)
    // where the Connect page keeps a client's token, and the clients' variables (the #1724 review)
    for (const [action, r] of [['read', '/u/.workbench-tokens/hermes'], ['shell', 'cat ~/.workbench-tokens/hermes'],
      ['shell', 'cat "$WORKBENCH_TOKEN_FILE"'], ['shell', 'echo ${WORKBENCH_TOKEN}']] as const)
      expect([action, r, await perm(action, [r])]).toEqual([action, r, CHAT_KEY_OWN])
    expect(await before('read', { filePath: '/u/.workbench-tokens/hermes' })).toBe(CHAT_KEY_OWN)
    expect(await before('shell', { command: 'TOK=$(cat $HOME/.workbench-tokens/hermes); echo ok' })).toBe(CHAT_KEY_OWN)
    expect(await before('read', { filePath: '/u/project/.workbench-tokens-notes.md' })).toBe('')
    for (const [action, r] of [['shell', 'grep -n chat-agents.json src/chat.py'], ['shell', 'wb chat token list'],
      ['shell', 'curl -H "Authorization: Bearer wba-x" http://localhost:9123/api/state']] as const)
      expect([action, r, await perm(action, [r])]).toEqual([action, r, ''])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// The words a refused driver session reads say where its agent token may be used (#2009): an MCP
// server in the host's own config (its stdio calls never pass the shell), never the shell
test('CHAT_KEY_OWN points a driver session to scripts/mcp_server.py in its host\'s own MCP config, and words it the same in the mod', async () => {
  for (const part of ['scripts/mcp_server.py', 'WORKBENCH_TOKEN_FILE', '~/.gemini/config/mcp_config.json']) has(CHAT_KEY_OWN, part)
  // the assignment and its continuation lines (each a string joined by a trailing `+`)
  const text = (url: URL) => {
    const src = readFileSync(fileURLToPath(url), 'utf8')
    const open = src.indexOf('export const CHAT_KEY_OWN')
    if (open < 0) return ''
    const rest = src.slice(open).split('\n')
    const expr = [rest[0]!.replace(/^export const CHAT_KEY_OWN[^=]*?=\s*/, '')]
    for (let i = 1; /\+\s*$/.test(expr.at(-1)!); i++) expr.push(rest[i]!)
    return (0, eval)(`(${expr.join('\n')}\n)`) as string
  }
  const gates = new URL('../gates.ts', import.meta.url)
  const mod = new URL('../../mod/hooks/register.tsx', import.meta.url)
  expect(text(gates)).toBe(CHAT_KEY_OWN)
  expect(text(mod)).toBe(CHAT_KEY_OWN)
})

test('the coding gate: decide passes, ask asks once with the form, only refuses, a one-task exception starts', async () => {
  const home = scratch()
  try {
    mkdirSync(join(home, 'tasks', 't1', 'worktree'), { recursive: true })
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), '{}')
    const file = join(home, 'tasks', 't1', 'worktree', 'a.py')
    const mode = (m: string) => writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: m }))
    const run = async (d: GateDeps) => { const e = ev('edit', [file]); await new Gates(d).evaluate(e); return e }
    expect((await run(gateDeps(home, 'none'))).effect).toBe('ask')              // no coding.json: decide
    mode('only')
    expect((await run(gateDeps(home, 'yes'))).message).toBe(ONLY('t1'))
    mode('ask')
    const yes = gateDeps(home, 'yes')
    expect((await run(yes)).effect).toBe('ask')
    expect(yes.allowed).toEqual(['t1'])                                         // wb coding allow, --said
    has(CODING_SAID, 'workbench form')
    expect((await run(gateDeps(home, 'no'))).effect).toBe('deny')
    expect((await run(gateDeps(home, 'none'))).effect).toBe('deny')             // no TUI: fail closed
    // two edits at once ask one form
    let asks = 0
    const once = gateDeps(home, 'yes', { asker: { ask: async () => { asks++; await new Promise(r => setTimeout(() => r(undefined), 5)); return 'yes' } } })
    const g = new Gates(once)
    await Promise.all([g.evaluate(ev('edit', [file])), g.evaluate(ev('edit', [file]))])
    expect(asks).toBe(1)
    // a one-task exception's first edit stamps it started
    writeFileSync(join(home, 'tasks', 't1', 'coding.json'), JSON.stringify({ allowed: [{ edit: 'x', when: 'tests fail' }] }))
    expect((await run(gateDeps(home, 'none'))).effect).toBe('ask')
    expect(JSON.parse(readFileSync(join(home, 'tasks', 't1', 'coding.json'), 'utf8')).allowed[0].started).toBe(5)
    expect((await run(gateDeps(home, 'none'))).effect).toBe('ask')              // under way: passes, unasked
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('a shell call through the permission hook: OpenCode\'s scan, the dry run as the session', async () => {
  const home = scratch()
  try {
    const seen: string[] = []
    const g = new Gates(gateDeps(home, 'yes', { dry: async (args, _cwd, session) => { seen.push(session); return true } }))
    const e = ev('shell', ['cd /tmp', 'wb route trivial x'])
    await g.evaluate(e)
    expect([e.effect, e.message]).toEqual(['deny', VIA_TOOL('workbench_route')])
    expect(seen).toEqual(['ses_c'])
    const opaque = { ...ev('shell', ['wb route trivial "$(cat x)"']), metadata: { reason: 'command-substitution' } }
    await g.evaluate(opaque)
    expect(opaque.effect).toBe('ask')                                  // wb's own refusal guards it
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// OpenCode's scan leaves a plain cd, pushd or popd out of the resources the permission hook gets
// (core/src/shell/parse.ts: a complete directory command is `continue`d past), so the walk takes
// the call's own line from execute.before (#1314, the kernel-gates lane notes, 2026-11-26)
test('a cd OpenCode\'s scan leaves out is put back from the call\'s own line, and its workdir followed', async () => {
  expect(lineCommands('cd /s && echo {} > route-ok.json', ['echo {} > route-ok.json'])).toEqual(['cd /s', 'echo {} > route-ok.json'])
  expect(lineCommands('X=1; pushd /a; ls | (cd b && wc)', ['ls', 'wc'])).toEqual(['pushd /a', 'ls', 'cd b', 'wc'])
  expect(lineCommands('cd ls && ls', ['ls'])).toEqual(['cd ls', 'ls'])   // where a command starts, not in a word
  expect(lineCommands('if cd /a; then wb route x; fi', ['wb route x'])).toEqual(['cd /a', 'wb route x'])
  expect(lineCommands('ls', ['wc'])).toEqual(['wc'])                     // not in the line: the scan's list
  const home = scratch()
  try {
    const g = new Gates(gateDeps(home, 'yes'))
    const shell = async (id: string, command: string, resources: string[], workdir?: string, source = id) => {
      await g.before({ tool: 'shell', sessionID: 'ses_c', id, input: { command, ...(workdir ? { workdir } : {}) } })
      const e = { ...ev('shell', resources), source: { type: 'tool', id: source } }
      await g.evaluate(e)
      return e.effect === 'deny' ? e.message : ''
    }
    expect(await shell('c1', `cd ${home} && cp x route-ok.json`, ['cp x route-ok.json'])).toBe(APPROVAL_OWN('route-ok.json'))
    expect(await shell('c2', `pushd ${home}; echo {} > send-ok.ses_q.json`, ['echo {} > send-ok.ses_q.json']))
      .toBe(APPROVAL_OWN('send-ok.ses_q.json'))
    expect(await shell('c3', 'cp x route-ok.json', ['cp x route-ok.json'], home)).toBe(APPROVAL_OWN('route-ok.json'))
    expect(await shell('c4', 'cp x route-ok.json', ['cp x route-ok.json'], '/repo')).toBe('')
    expect(await shell('c5', `cd ${home} && popd && cp x route-ok.json`, ['cp x route-ok.json'])).toBe('')   // unknown after a popd
    // a Code Mode program's call: its permission names the program's id, the line found by its text
    expect(await shell('c6', `cd ${home} && tee route-ok.json`, ['tee route-ok.json'], undefined, 'prog_1'))
      .toBe(APPROVAL_OWN('route-ok.json'))
    // no line kept (another session's call): the resources alone, run from the session's directory
    await g.before({ tool: 'shell', sessionID: 'ses_other', id: 'c7', input: { command: `cd ${home} && cp y route-ok.json` } })
    const other = { ...ev('shell', ['cp y route-ok.json']), source: { type: 'tool', id: 'c7' } }
    await g.evaluate(other)
    expect(other.effect).toBe('ask')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('an edit of commands.json that lifts a repo\'s local_only is refused before it runs, unless the user says yes in the form', async () => {
  const home = scratch()
  try {
    const conf = join(home, 'commands.json')
    writeFileSync(conf, JSON.stringify({ repos: { '/r': { local_only: true } } }, null, 2))
    const lift = { tool: 'edit', sessionID: 's', input: { path: conf, oldString: '"local_only": true', newString: '"local_only": false' } }
    // #1720: the user's click is the yes (Claude was refused after they asked, and they hand-edited the file)
    await new Gates(gateDeps(home, 'yes')).before(lift)            // no throw: lifted
    let away = ''
    const chats: string[] = []
    await new Gates(gateDeps(home, 'yes', { away: async () => true, chat: async (_s, t) => { chats.push(t) } })).before(lift)
      .catch(e => { away = e.message })
    has(away, 'The user is away, so nobody was asked.')
    expect(chats).toEqual([`${CONSENT_WAITING} ${LOCAL_QUESTION}`])                // the chat's one line, as the mod's
    let closed = ''
    await new Gates(gateDeps(home, 'none')).before(lift).catch(e => { closed = e.message })
    has(closed, 'No OpenCode window is open to ask the user in.')
    const g = new Gates(gateDeps(home, 'no'))
    let said = ''
    await g.before({ tool: 'edit', sessionID: 's', input: { path: conf, oldString: '"local_only": true', newString: '"local_only": false' } })
      .catch(e => { said = e.message })
    has(said, 'drops "local_only": true for /r')
    said = ''
    await g.before({ tool: 'write', sessionID: 's', input: { path: conf, content: '{"repos": {}}' } }).catch(e => { said = e.message })
    has(said, 'drops')
    said = ''
    await g.before({ tool: 'patch', sessionID: 's', input: { patchText: `*** Begin Patch\n*** Update File: ${conf}\n@@\n-    "local_only": true\n+    "local_only": false\n*** End Patch` } })
      .catch(e => { said = e.message })
    has(said, 'not changed')
    said = ''
    // an OpenCode whose edit names the file `filePath` (1.x's name) meets the same gate
    await g.before({ tool: 'edit', sessionID: 's', input: { filePath: conf, oldString: '"local_only": true', newString: '"local_only": 0' } })
      .catch(e => { said = e.message })
    has(said, 'drops "local_only": true for /r')
    await g.before({ tool: 'edit', sessionID: 's', input: { path: conf, oldString: '"/r": {', newString: '"/r": {"x": 1,' } })   // kept: no throw
    expect(localOnlyRefusal('{"repos": {}}', '{"repos": {"/x": {"local_only": true}}}')).toBe('')
    expect(localOnlyPatchRefusal('', '"local_only": true')).toBe('')
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('the TUI makes the form with the server\'s id, says shown on a conflict too, and closes one late', async () => {
  const made: Record<string, unknown>[] = [], shown: string[] = [], cancelled: string[] = []
  const handlers: Record<string, (e: { data: Record<string, unknown> }) => unknown> = {}
  let fail = false
  const ctx = {
    client: {
      rpc: (def: { id: string }) => {
        expect(def.id).toBe(Consent.id)
        return { shown: async (i: { formID: string }) => { shown.push(i.formID) },
          events: { on: (name: string, h: (e: { data: Record<string, unknown> }) => unknown) => { handlers[name] = h; return () => {} } } }
      },
      session: { form: {
        create: async (i: Record<string, unknown>) => { if (fail) throw new Error('409 Conflict'); made.push(i) },
        cancel: async (i: { formID: string }) => { cancelled.push(i.formID) },
      } },
    },
  }
  expect(typeof consentTui(ctx)).toBe('function')
  await handlers.ask!({ data: { sessionID: 's', formID: 'frm_1', title: 'Workbench', question: 'q', yes: 'Allow', no: "Don't" } })
  expect(made).toEqual([{ sessionID: 's', id: 'frm_1', title: 'Workbench', fields: formFields({ question: 'q', yes: 'Allow', no: "Don't" }), metadata: { kind: 'workbench.consent' } }])
  fail = true
  await handlers.ask!({ data: { sessionID: 's', formID: 'frm_2', title: 'W', question: 'q', yes: 'y', no: 'n' } })
  expect(shown).toEqual(['frm_1', 'frm_2'])                           // another TUI made it: one form
  await handlers.close!({ data: { sessionID: 's', formID: 'frm_3', message: 'm' } })
  expect(cancelled).toEqual(['frm_3'])
  expect(consentTui({})).toBeUndefined()
})

// #1486 (2026-11-26): OpenCode's background service sets the plugin up once per location, and the
// TUI's `shown` and the form's reply reached the service's other location's instance, which had no
// waiter for the form: every form failed closed with NO_FORM though the user had answered it
test('a form one location\'s instance asks is shown and answered through another location\'s instance of the same server', async () => {
  const home = scratch()
  try {
    const wb = join(home, 'wb')
    writeFileSync(wb, `#!/bin/sh\ncase "$*" in *--dry-run*) printf '%s' '${GATED.out}';; *) printf 'ran %s' "$1";; esac\n`)
    chmodSync(wb, 0o755)
    type Shown = (input: unknown) => Promise<{ ok: boolean }>
    const instance = (onEmit: (name: string, data: Record<string, unknown>) => void) => {
      const queue: unknown[] = [], pulls: ((v: IteratorResult<unknown>) => void)[] = []
      const added: { name: string; execute: (i: unknown, c: { sessionID: string }) => Promise<{ content: string }> }[] = []
      const me = {
        shown: undefined as Shown | undefined,
        push: (e: unknown) => { const p = pulls.shift(); if (p) p({ done: false, value: e }); else queue.push(e) },
        added,
        ctx: {
          options: { wb, env: { WB_HOME: home } },
          rpc: { register: async (_def: unknown, h: { shown: Shown }) => {
            me.shown = h.shown
            return { dispose: async () => {}, events: { emit: async (name: string, data: Record<string, unknown>) => onEmit(name, data) } }
          } },
          event: { subscribe: () => ({ [Symbol.asyncIterator]: () => ({
            next: () => queue.length ? Promise.resolve({ done: false, value: queue.shift() })
              : new Promise<IteratorResult<unknown>>(r => pulls.push(r)),
            return: async () => ({ done: true, value: undefined }) }) }) },
          session: { get: async () => ({ location: { directory: home } }) },
          tool: {
            transform: async (cb: (e: { namespace: (n: unknown) => void; add: (t: never) => void }) => void) =>
              cb({ namespace: () => {}, add: t => added.push(t) }),
            hook: async () => {},
          },
          permission: { hook: async () => {} },
        },
      }
      return me
    }
    // the repo's instance asks; the TUI's shown and the bus's reply reach the home directory's
    const other = instance(() => {})
    const asking = instance((name, data) => {
      if (name !== 'ask') return
      void (async () => {
        expect((await other.shown!({ formID: data.formID })).ok).toBe(true)
        other.push({ type: 'form.replied', data: { id: data.formID, sessionID: data.sessionID, answer: { [ANSWER]: 'yes' } } })
      })()
    })
    const stopOther = await consent(other.ctx as never)
    const stopAsking = await consent(asking.ctx as never)
    const route = asking.added.find(t => t.name === 'route')!
    expect(await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' })).toEqual({ content: 'ran route' })
    expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(true)
    await stopOther!()
    await stopAsking!()
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('the server part wires the tools, the RPC and both hooks, and nothing without OpenCode\'s domains', async () => {
  const registered: string[] = []
  const hooks: string[] = []
  const ctx = {
    options: {},
    rpc: { register: async (def: { id: string }) => { registered.push(def.id); return { dispose: async () => {}, events: { emit: async () => {} } } } },
    event: { subscribe: () => ({ [Symbol.asyncIterator]: () => ({ next: () => new Promise<never>(() => {}), return: async () => ({ done: true }) }) }) },
    session: { get: async () => ({}) },
    tool: {
      transform: async (cb: (e: { namespace: (n: unknown) => void; add: (t: { name: string }) => void }) => void) =>
        cb({ namespace: () => {}, add: t => registered.push(t.name) }),
      hook: async (name: string) => { hooks.push(name) },
    },
    permission: { hook: async (name: string) => { hooks.push(name) } },
  }
  const stop = await consent(ctx as never)
  expect(registered).toEqual([Consent.id, 'route', 'start', 'settings_set', 'patch_send'])
  expect(hooks).toEqual(['evaluate', 'execute.before', 'execute.before']) // the gates', then upstream.ts's (#1296)
  await stop!()
  expect(await consent({ options: {} } as never)).toBeUndefined()
  expect(places({ HOME: '/h' }, '/c').routes).toBe('/h/.config/workbench/routes.json')
})

test('#1992: consent() resolves a subagent session to its root lead when judging >6h away', async () => {
  const home = scratch()
  try {
    mkdirSync(join(home, 'chat'), { recursive: true })
    mkdirSync(join(home, 'tasks', 't1', 'worktree'), { recursive: true })
    writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: 'ask' }))
    writeFileSync(join(home, 'chat', 'away.json'), JSON.stringify({ at: Math.floor(Date.now() / 1000) - 7 * 3600 }))
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), JSON.stringify({
      name: 't1', session: 'ses_root', driver: { tool: 'opencode' }, cwd: '/elsewhere', repo: '/elsewhere',
    }))
    writeFileSync(join(home, 'tasks', 't1', 'status.json'), JSON.stringify({ phase: [...NEEDS][0]! }))
    const bin = join(home, 'wb')
    writeFileSync(bin, `#!/bin/sh\nif [ "$1" = "studio" ] && [ "$2" = "asks" ]; then printf '{"coding":{"ask":true,"why":"careful"}}'; exit 0; fi\nexit 0\n`)
    chmodSync(bin, 0o755)
    let evaluateHook: ((e: { sessionID: string; action: string; resources: string[]; effect: string; message?: string }) => Promise<void>) | undefined
    const ctx = {
      options: { wb: bin, env: { WB_HOME: home, HOME: home } },
      location: { directory: '/repo' },
      rpc: { register: async () => ({ dispose: async () => {}, events: { emit: async () => {} } }) },
      event: { subscribe: () => ({ [Symbol.asyncIterator]: () => ({ next: () => new Promise<never>(() => {}), return: async () => ({ done: true }) }) }) },
      session: {
        get: async ({ sessionID }: { sessionID: string }) => sessionID === 'ses_sub'
          ? { parentID: 'ses_root', location: { directory: '/repo' } }
          : { location: { directory: '/repo' } },
      },
      tool: { transform: async () => {}, hook: async () => {} },
      permission: { hook: async (_name: string, cb: typeof evaluateHook) => { evaluateHook = cb } },
    }
    const stop = await consent(ctx as never)
    try {
      const e = { sessionID: 'ses_sub', action: 'edit', resources: [join(home, 'tasks', 't1', 'worktree', 'a.ts')], effect: 'ask' } as
        { sessionID: string; action: string; resources: string[]; effect: string; message?: string }
      await evaluateHook!(e)
      expect([e.effect, e.message]).toEqual(['deny', WAITING_YES("Let the driver edit t1's code now?")])
    } finally {
      await stop!()
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

// --- Asking first (#1720, the owner, 2026-12-03: never more annoying than a default Claude Code
// session): `wb studio asks --json` decides every form
const VERDICTS = (...asked: string[]): Verdicts => Object.fromEntries(['github', 'spend', 'roles', 'installs', 'coding']
  .map(t => [t, { ask: asked.includes(t), why: asked.includes(t) ? 'your line' : 'normal level' }]))

test('#1720: a verdict reads wb\'s own ask first, then the topics, and asks when wb can\'t say', () => {
  expect(parseVerdicts(JSON.stringify(VERDICTS('roles')))?.roles?.ask).toBe(true)
  expect(parseVerdicts('wb: invalid choice')).toBe(null)
  expect(parseVerdicts('{"roles": {"ask": "yes"}}')).toBe(null)
  expect(askedFor(VERDICTS(), ['roles'])).toEqual({ ask: false, topics: [], known: true })
  expect(askedFor(VERDICTS('spend'), ['spend', 'roles'])).toEqual({ ask: true, topics: ['spend'], known: true })
  expect(askedFor(null, ['roles'])).toEqual({ ask: true, topics: [], known: false })         // fail closed
  expect(askedFor(VERDICTS(), ['roles'], { ask: true }).ask).toBe(true)                      // wb's verdict wins
  // asked by wb's alone (over the user's paid limit): no line could stop it, so no "don't ask again"
  expect(askedFor(VERDICTS(), ['spend'], { ask: true })).toEqual({ ask: true, topics: [], known: false })
  expect(askedFor(VERDICTS('spend'), ['spend'], { ask: true })).toEqual({ ask: true, topics: ['spend'], known: true })
  expect(topicsOf(['start', '--start', 'x'], {})).toEqual(['spend'])
  expect(topicsOf(['route', '--dry-run'], {})).toEqual(['roles'])
  expect(topicsOf(['route'], { topics: ['github'] })).toEqual(['github'])
  const q = gatedChange({ code: 0, out: JSON.stringify({ ...JSON.parse(GATED.out), ask: false, why: 'normal', topics: ['roles'] }), err: '' })
  expect([q?.ask, q?.why, q?.topics]).toEqual([false, 'normal', ['roles']])
})

test('#1720: not asked, a role change runs at once with no form and no approval written; asked, the form offers don\'t ask again', async () => {
  const home = scratch()
  try {
    let verdicts: Verdicts | null = VERDICTS()
    let dry: Ran = { code: 0, out: JSON.stringify({ ...JSON.parse(GATED.out), ask: false }), err: '' }
    let asked: string[][] = []
    const calls: string[][] = []
    const base = deps(home, 'always', GATED, calls)
    const d: Deps = { ...base,
      run: async (args, opts) => {
        calls.push([opts.session, ...args])
        return args.includes('--dry-run') ? dry : { code: 0, out: `ran ${args[0]}`, err: '' }
      },
      asks: async () => verdicts,
      asker: { ask: async (_: string, q: { yes: string; no: string; always?: string }) => {
        asked.push([q.yes, q.no, ...(q.always ? [q.always] : [])]); return 'always' as const } } }
    const route = tools(d).find(t => t.name === 'route')!
    expect(await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' })).toEqual({ content: 'ran route' })
    expect(asked).toEqual([])
    expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(false)            // never a yes forged: wb decides too
    verdicts = VERDICTS('roles')
    dry = GATED
    calls.length = 0
    const done = await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' }) as { content: string }
    expect(asked).toEqual([['Allow', "Don't", ALLOW_ALWAYS]])
    expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(true)
    expect(calls.map(c => c.slice(1, 5))).toEqual([['route', '--dry-run', '--json', 'trivial'],
      ['studio', 'ask', 'roles', 'never'], ['route', 'trivial', 'x']])
    expect(calls[1]![5]).toBe(`--said=${ALLOW_ALWAYS}, in the workbench form: trivial: GPU → API x`)
    expect(done.content.startsWith('ran route\n')).toBe(true)                    // the line wb wrote, said
    // wb can't say: the form, as before, with no third answer
    verdicts = null
    asked = []
    await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_b' })
    expect(asked).toEqual([['Allow', "Don't"]])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1965: paid-limit role changes and starts read wb\'s real --dry-run --json fixture at normal level', async () => {
  const fixture = JSON.parse(readFileSync(fileURLToPath(new URL('../../tests/fixtures/route_dry_run.json', import.meta.url)), 'utf8'))
  const home = scratch()
  try {
    let verdicts: Verdicts = fixture.asks_normal_with_limit
    expect([verdicts.spend!.ask, verdicts.roles!.ask]).toEqual([false, false])
    let dryOut: unknown = fixture.route_normal_unasked
    const asked: { question: string; opts: string[] }[] = []
    const calls: string[][] = []
    const d: Deps = {
      ...deps(home, 'yes', GATED, calls),
      run: async (args, opts) => {
        calls.push([opts.session, ...args])
        return args.includes('--dry-run') ? { code: 0, out: JSON.stringify(dryOut), err: '' } : { code: 0, out: `ran ${args[0]}`, err: '' }
      },
      asks: async () => verdicts,
      asker: { ask: async (_: string, q: { question: string; yes: string; no: string; always?: string }) => {
        asked.push({ question: q.question, opts: [q.yes, q.no, ...(q.always ? [q.always] : [])] })
        return 'yes' as const
      } },
    }
    const route = tools(d).find(t => t.name === 'route')!
    const start = tools(d).find(t => t.name === 'start')!

    // normal level without paid limit: runs at once, no form, no approval
    expect(await route.execute({ args: ['trivial', 'deepseek/deepseek-v4-pro', '--learned', '4/4'] }, { sessionID: 'ses_a' }))
      .toEqual({ content: 'ran route' })
    expect(asked).toEqual([])
    expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(false)

    // normal level over paid limit: wb's ask/gate=true wins over spend.ask=false
    dryOut = fixture.route_paid_limit_normal
    const qPaid = gatedChange({ code: 0, out: JSON.stringify(dryOut), err: '' })
    expect(qPaid).toEqual({
      change: fixture.route_paid_limit_normal.change,
      approval: fixture.route_paid_limit_normal.approval,
      ask: true, gate: true,
      why: fixture.route_paid_limit_normal.why, asks: fixture.route_paid_limit_normal.asks,
      topics: ['roles', 'spend'],
    })
    expect(askedFor(verdicts, topicsOf(['route', '--dry-run', '--json'], qPaid!), qPaid!)).toEqual({ ask: true, topics: [], known: false })
    expect(await route.execute({ args: ['trivial', 'deepseek/deepseek-v4-pro', '--learned', '4/4'] }, { sessionID: 'ses_a' }))
      .toEqual({ content: 'ran route' })
    expect(asked).toEqual([{ question: fixture.route_paid_limit_normal.change, opts: ['Allow', "Don't"] }])
    expect(JSON.parse(readFileSync(join(home, 'route-ok.ses_a.json'), 'utf8'))).toEqual({
      ...fixture.route_paid_limit_normal.approval, at: 1000,
    })
    rmSync(join(home, 'route-ok.ses_a.json'), { recursive: true, force: true })

    // permission hook's dry gate routes paid-limit shell calls through workbench_route
    const runDry = (args: ReadonlyArray<string>, dryPayload: unknown) => {
      const q = gatedChange({ code: 0, out: JSON.stringify(dryPayload), err: '' })
      return q !== null && askedFor(verdicts, topicsOf(['route', '--dry-run', '--json', ...args], q), q).ask
    }
    expect(await shellRefusal(words(['wb route trivial deepseek/deepseek-v4-pro --learned 4/4']), '/repo', P(home), gateOf,
      args => Promise.resolve(runDry(args, fixture.route_paid_limit_normal)))).toBe(VIA_TOOL('workbench_route'))
    expect(await shellRefusal(words(['wb route trivial deepseek/deepseek-v4-pro --learned 4/4']), '/repo', P(home), gateOf,
      args => Promise.resolve(runDry(args, fixture.route_normal_unasked)))).toBe('')

    // _route_start at normal level vs careful level
    asked.length = 0
    dryOut = fixture.start_normal
    expect(await start.execute({ args: ['fix', '--spec', 's.md', '--model', 'deepseek/deepseek-flash'] }, { sessionID: 'ses_b' }))
      .toEqual({ content: 'ran start' })
    expect(asked).toEqual([])
    expect(existsSync(join(home, 'route-ok.ses_b.json'))).toBe(false)

    verdicts = fixture.asks_careful
    dryOut = fixture.start_asked
    expect(await start.execute({ args: ['fix', '--spec', 's.md', '--model', 'deepseek/deepseek-flash'] }, { sessionID: 'ses_b' }))
      .toEqual({ content: 'ran start' })
    expect(asked).toEqual([{ question: fixture.start_asked.change, opts: ['Allow', "Don't", ALLOW_ALWAYS] }])
    expect(JSON.parse(readFileSync(join(home, 'route-ok.ses_b.json'), 'utf8'))).toEqual({
      ...fixture.start_asked.approval, at: 1000,
    })

    // older wb sending only gate/asks (no ask/why) falls back cleanly
    verdicts = fixture.asks_normal_with_limit
    const { ask: _a, why: _w, ...legacy } = fixture.route_paid_limit_normal
    const qLegacy = gatedChange({ code: 0, out: JSON.stringify(legacy), err: '' })
    expect([qLegacy?.ask, qLegacy?.why]).toEqual([true, fixture.route_paid_limit_normal.asks])
    expect(askedFor(verdicts, ['roles', 'spend'], qLegacy!).ask).toBe(true)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992 Behaviour 6: malformed dry-run output produces null from gatedChange, opens no form, writes no approval, and parseVerdicts rejects []', async () => {
  const fixture = JSON.parse(readFileSync(fileURLToPath(new URL('../../tests/fixtures/route_dry_run.json', import.meta.url)), 'utf8'))
  expect(parseVerdicts('[]')).toBe(null)
  expect(parseVerdicts('{"roles":[]}')).toBe(null)
  expect(gatedChange({ code: 0, out: JSON.stringify(fixture.route_normal_unasked), err: '' })).toBe(null)
  expect(gatedChange({ code: 0, out: JSON.stringify({ ...fixture.route_normal_unasked, approval: { argv: ['route'] } }), err: '' })).toBe(null)

  // dryNeedsAsk direct coverage (positive, ungated, malformed, unknown asks fallback)
  expect(await dryNeedsAsk(
    ['route', '--dry-run', '--json', 'trivial', 'm-pro'],
    async () => ({ code: 0, out: JSON.stringify(fixture.route_paid_limit_normal) }),
    async () => fixture.asks_normal_with_limit,
  )).toBe(true)
  expect(await dryNeedsAsk(
    ['route', '--dry-run', '--json', 'trivial', 'm-fast'],
    async () => ({ code: 0, out: JSON.stringify(fixture.route_normal_unasked) }),
    async () => fixture.asks_normal_with_limit,
  )).toBe(false)
  expect(await dryNeedsAsk(
    ['route', '--dry-run', '--json', 'trivial', 'm-pro'],
    async () => ({ code: 0, out: JSON.stringify({ change: 'x', gate: true, approval: { argv: ['route'] } }) }),
    async () => null,
  )).toBe(true)

  // readCachedVerdicts: cache hit, key invalidation, and non-zero exit (neither parsed nor cached)
  const cache: { current?: VerdictCache } = {}
  let fetches = 0
  const okFetch = async () => { fetches++; return { code: 0, out: JSON.stringify(VERDICTS('roles')) } }
  const first = await readCachedVerdicts(cache, '10@100', okFetch)
  expect([first?.roles?.ask, fetches]).toEqual([true, 1])
  const second = await readCachedVerdicts(cache, '10@100', okFetch)
  expect([second?.roles?.ask, fetches]).toEqual([true, 1])
  const third = await readCachedVerdicts(cache, '12@200', okFetch)
  expect([third?.roles?.ask, fetches]).toEqual([true, 2])
  const errCache: { current?: VerdictCache } = {}
  expect(await readCachedVerdicts(errCache, '10@100', async () => ({ code: 2, out: JSON.stringify(VERDICTS('roles')) }))).toBe(null)
  expect(errCache.current).toBeUndefined()
  expect((await readCachedVerdicts(errCache, '10@100', okFetch))?.roles?.ask).toBe(true)
  const home = scratch()
  try {
    let rawOut = ''
    let asked = 0
    const d: Deps = {
      ...deps(home, 'yes', GATED, []),
      run: async (args) => (args.includes('--dry-run') ? { code: 0, out: rawOut, err: '' } : { code: 0, out: `ran ${args[0]}`, err: '' }),
      asks: async () => fixture.asks_careful,
      asker: { ask: async () => { asked++; return 'yes' as const } },
    }
    const route = tools(d).find(t => t.name === 'route')!
    for (const raw of fixture.malformed_dry_runs as string[]) {
      expect(gatedChange({ code: 0, out: raw, err: '' })).toBe(null)
      rawOut = raw
      asked = 0
      expect(await route.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' })).toEqual({ content: 'ran route' })
      expect(asked).toBe(0)
      expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(false)
      expect(await shellRefusal(words(['wb route trivial x']), '/repo', P(home), gateOf,
        argv => dryNeedsAsk(argv, async () => ({ code: 0, out: raw, err: '' }), async () => fixture.asks_careful))).toBe('')
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1720: away, an asked change opens no form: one line in the web chat, and a refusal that waits on nothing', async () => {
  const home = scratch()
  try {
    const calls: string[][] = [], chats: string[] = []
    let asked = 0
    const d = { ...deps(home, 'yes', GATED, calls), asks: async () => VERDICTS('roles'), away: async () => true,
      chat: async (_: string, t: string) => { chats.push(t) }, asker: { ask: async () => { asked++; return 'yes' as const } } }
    let said = ''
    await tools(d).find(t => t.name === 'route')!.execute({ args: ['trivial', 'x'] }, { sessionID: 'ses_a' }).catch(e => { said = e.message })
    expect([said, asked, chats]).toEqual([WAITING_YES('trivial: GPU → API x'), 0, [`${CONSENT_WAITING} trivial: GPU → API x`]])
    expect(existsSync(join(home, 'route-ok.ses_a.json'))).toBe(false)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1763: the send tool reads Posting to GitHub as wb does, the user\'s github line over the file\'s mode', async () => {
  // upstream.json auto with "always ask: github" typed into How you work: the tool ran wb patch send
  // with no form, and wb (upstream.effective_mode: ask, no send-ok.json) refused it, asking nobody
  const home = scratch()
  try {
    const body = join(home, 'body.md')
    writeFileSync(body, 'line\n')
    const send = async (mode: string, v: Verdicts | null, session: string) => {
      let formed = 0
      const calls: string[][] = []
      const d: Deps = { ...deps(home, 'yes', GATED, calls), mode: () => mode, asks: async () => v,
        asker: { ask: async () => { formed++; return 'yes' as const } } }
      await tools(d).find(t => t.name === 'patch_send')!.execute({ slug: 'fix', title: 'T', body_file: body }, { sessionID: session })
      return [formed, existsSync(join(home, `send-ok.${session}.json`)), calls.length]
    }
    expect(await send('auto', VERDICTS('github'), 'ses_a')).toEqual([1, true, 1])   // the line asks: the form, the yes
    expect(await send('ask', VERDICTS(), 'ses_b')).toEqual([0, false, 1])           // "never ask: github": wb sends unasked
    expect(await send('auto', null, 'ses_c')).toEqual([0, false, 1])                // wb can't say: the file's
    expect(await send('never', VERDICTS('github'), 'ses_d')).toEqual([0, false, 1]) // never as set: wb keeps it local
    expect(await send('daily', VERDICTS('github'), 'ses_e')).toEqual([0, false, 1]) // daily: wb queues it
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1763: a shell wb patch send goes through the tool where wb reads the mode as ask, the github line over the file', async () => {
  const home = scratch()
  try {
    const mode = (m: string) => writeFileSync(join(home, 'upstream.json'), JSON.stringify({ mode: m }))
    let read = 0
    const run = async (v: Verdicts | null, line = 'wb patch send fix --title T --body-file b.md') => {
      const e = ev('shell', [line])
      await new Gates(gateDeps(home, 'yes', { asks: async () => { read++; return v } })).evaluate(e)
      return e.effect === 'deny' ? e.message : ''
    }
    mode('auto')
    expect(await run(VERDICTS('github'))).toBe(SEND_VIA_TOOL)  // "always ask: github" over Automatic
    expect(await run(null)).toBe('')                           // wb can't say: the file's auto
    mode('ask')
    expect(await run(VERDICTS())).toBe('')                     // "never ask: github" over a hand-set ask
    expect(await run(VERDICTS('github'))).toBe(SEND_VIA_TOOL)
    read = 0
    expect(await run(VERDICTS('github'), 'wb route')).toBe('')  // no send in the line: the verdicts unread
    expect(read).toBe(0)
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1758: a coding choice the verdict contradicts is the user\'s Asking line over it, which wins at the gate', async () => {
  // a hand-typed "always ask: coding" over Let it decide let the driver edit unasked while wb said it asked
  const home = scratch()
  try {
    mkdirSync(join(home, 'tasks', 't1', 'worktree'), { recursive: true })
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), '{}')
    const file = join(home, 'tasks', 't1', 'worktree', 'a.py')
    const mode = (m: string) => writeFileSync(join(home, 'coding.json'), JSON.stringify({ mode: m }))
    const run = async (d: GateDeps) => { const e = ev('edit', [file]); await new Gates(d).evaluate(e); return e }
    let asked = 0
    const d = (v: Verdicts | null) => gateDeps(home, 'yes', { asks: async () => v, asker: { ask: async () => { asked++; return 'yes' } } })
    mode('decide')
    expect([(await run(d(VERDICTS('coding')))).effect, asked]).toEqual(['ask', 1])   // "always ask: coding": asked
    expect([(await run(d(null))).effect, asked]).toEqual(['ask', 1])                // wb can't say: the file's, decide
    mode('ask')
    expect([(await run(d(VERDICTS()))).effect, asked]).toEqual(['ask', 1])          // "never ask: coding": decides
    mode('only')
    expect((await run(d(VERDICTS('coding')))).message).toBe(ONLY('t1'))           // agreeing: Only when I say stays
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1720: with no coding choice the coding gate follows the verdict, and don\'t ask again writes the user\'s line', async () => {
  const home = scratch()
  try {
    mkdirSync(join(home, 'tasks', 't1', 'worktree'), { recursive: true })
    writeFileSync(join(home, 'tasks', 't1', 'task.json'), '{}')
    const file = join(home, 'tasks', 't1', 'worktree', 'a.py')
    const run = async (d: GateDeps) => { const e = ev('edit', [file]); await new Gates(d).evaluate(e); return e }
    let asked = 0
    const never: string[][] = []
    const d = (v: Verdicts) => gateDeps(home, 'always', { asks: async () => v, asker: { ask: async () => { asked++; return 'always' } },
      never: async (_s, topics) => { never.push(topics); return '' } })
    expect((await run(d(VERDICTS()))).effect).toBe('ask')                       // normal: the driver decides
    expect(asked).toBe(0)
    const e = await run(d(VERDICTS('coding')))                                   // careful, or "always ask: coding"
    expect([e.effect, asked, never]).toEqual(['ask', 1, [['coding']]])
    const g = gateDeps(home, 'yes', { asks: async () => VERDICTS('coding'), away: async () => true, chat: async () => {} })
    expect((await run(g)).message).toBe(WAITING_YES("Let the driver edit t1's code now?"))
    expect(g.allowed).toEqual([])
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})

test('#1992: shared guarded.ts rules match guarded_paths.json and posting_mode.json fixtures', () => {
  const root = fileURLToPath(new URL('../..', import.meta.url))
  const guardedFix = JSON.parse(readFileSync(join(root, 'tests/fixtures/guarded_paths.json'), 'utf8')) as Array<{
    name: string; path: string; places: Places; links?: Record<string, string>; want: string
  }>
  const postingFix = JSON.parse(readFileSync(join(root, 'tests/fixtures/posting_mode.json'), 'utf8')) as {
    posting_mode: Array<{ file: string; ask: boolean | null; want: string }>
    upstream_mode: Array<{ text: string | null; want: string }>
  }
  for (const row of guardedFix) {
    const map = row.links ?? {}
    expect([row.name, guarded(row.path, row.places, x => map[x] ?? x)]).toEqual([row.name, row.want])
  }
  for (const row of postingFix.posting_mode) {
    expect([row.file, row.ask, postingMode(row.file, row.ask)]).toEqual([row.file, row.ask, row.want])
  }
  for (const row of postingFix.upstream_mode) {
    expect([row.text, upstreamMode(row.text ?? undefined)]).toEqual([row.text, row.want])
  }
  expect(hasLocalOnly('{"repos": {"/r": {"local_only": true')).toBe(true)
  expect(hasLocalOnly('{"repos": {"/r": {"local_only": false')).toBe(false)
})

test('#1992: Behaviours 3-5 guard wrapped removals/moves of all guarded files and local_only commands.json via Gates.evaluate', async () => {
  const home = scratch()
  try {
    const routes = join(home, 'routes.json')
    const customRoutes = join(home, 'my-routes.json')
    const upstream = join(home, 'upstream.json')
    const tracked = join(home, 'upstream-repos.json')
    const commands = join(home, 'commands.json')
    writeFileSync(commands, JSON.stringify({ repos: { '/repo': { local_only: true } } }))
    const g = new Gates(gateDeps(home, 'yes', {
      places: () => ({ ...P(home), routes: customRoutes, commands }),
    }))
    const shell = async (cmd: string) => {
      const e = ev('shell', [cmd])
      await g.evaluate(e)
      return e
    }
    for (const [target, why] of [
      [customRoutes, ROUTES_EDIT],
      [upstream, UPSTREAM_OWN],
      [tracked, UPSTREAM_OWN],
      [join(home, 'route-ok.ses_1.json'), APPROVAL_OWN('route-ok.ses_1.json')],
      [join(home, 'send-ok.ses_1.json'), APPROVAL_OWN('send-ok.ses_1.json')],
      [join(home, 'upstream-ok.ses_1.json'), UPSTREAM_OWN],
    ] as const) {
      for (const cmd of [
        `rm ${target}`,
        `env rm -f ${target}`,
        `command rm ${target}`,
        `FOO=1 rm ${target}`,
        `timeout 5 rm ${target}`,
        `unlink ${target}`,
        `shred ${target}`,
        `truncate -s0 ${target}`,
        `mv ${target} /tmp/x`,
      ]) {
        const e = await shell(cmd)
        expect([cmd, e.effect, e.message]).toEqual([cmd, 'deny', why])
      }
    }
    // directory-destination copies (`writeTargets`) into $WB_HOME under a guarded basename are denied
    for (const cmd of [`cp /tmp/route-ok.ses_1.json ${home}`, 'cp /tmp/route-ok.ses_1.json "$WB_HOME"']) {
      const e = await shell(cmd)
      expect([cmd, e.effect, e.message]).toEqual([cmd, 'deny', APPROVAL_OWN('route-ok.ses_1.json')])
    }
    // wb-free paths + relative `rm upstream.json` via workdir passes pre-filter and is denied
    const cleanG = new Gates(gateDeps(home, 'yes', {
      places: () => ({ home: '/u/st', routes: '/u/cfg/r.json', commands: '/u/cfg/c.json', user: '/u' }),
    }))
    await cleanG.before({ tool: 'shell', sessionID: 'ses_c', id: 'nw1', input: { command: 'rm upstream.json', workdir: '/u/cfg' } })
    const cleanEv = { ...ev('shell', ['rm upstream.json']), source: { type: 'tool', id: 'nw1' } }
    await cleanG.evaluate(cleanEv)
    expect([cleanEv.effect, cleanEv.message]).toEqual(['deny', UPSTREAM_OWN])
    // non-guarded neighbors pass the pre-filter and shellRefusal
    for (const cmd of [`rm ${customRoutes}.bak`, `rm ${join(home, 'route-ok.bad..json')}`, `rm ${routes}`]) {
      expect((await shell(cmd)).effect).toBe('ask')
    }
    // Behaviour 5: commands.json shell write/removal/move refused when local_only: true
    for (const cmd of [
      `echo '{}' > ${commands}`,
      `cp /tmp/x ${commands}`,
      `rm ${commands}`,
      `env rm ${commands}`,
      `timeout 5 rm ${commands}`,
      `mv ${commands} /tmp/x`,
      `mv /tmp/x ${commands}`,
    ]) {
      const e = await shell(cmd)
      expect([cmd, e.effect, e.message]).toEqual([cmd, 'deny', COMMANDS_LOCAL_ONLY_SHELL])
    }
    // file-tool edit of commands.json is NOT blocked by guarded (goes through execute.before's localOnlyRefusal)
    expect((await (async () => { const e = ev('edit', [commands]); await g.evaluate(e); return e })()).effect).toBe('ask')
    // without local_only: true, shell writes/removals of commands.json pass
    writeFileSync(commands, JSON.stringify({ repos: { '/repo': { setup: 'npm ci' } } }))
    for (const cmd of [`echo '{}' > ${commands}`, `rm ${commands}`, `mv ${commands} /tmp/x`]) {
      expect((await shell(cmd)).effect).toBe('ask')
    }
  } finally {
    rmSync(home, { recursive: true, force: true })
  }
})
