// Every tab live, in a real browser (live.py; the owner, 2026-12-04: "whenever claude/orchestrator
// does do something in the dashboard for a user, in any section, on any of the tab pages, it is
// automatic reactive, nobody should ever have to manually hit refresh, for any reason, whatsoever").
// With each view open, a change made the way the orchestrator makes it (`wb settings set`, `wb
// route`, `wb notes add`, `wb studio page`, a task accepted, a token made, a run started) shows on
// the open page, never reloaded; a half-typed token name and an open section stay; and a change made
// while the server was down shows once the page is back on the line.
// Run: PLAYWRIGHT=/path/to/node_modules/playwright node tests/e2e_live.mts (ENGINES=chromium,webkit
// by default; CHROMIUM names a Chromium to use, as e2e_chat.mts's does)
import { spawn, execFileSync } from 'node:child_process'
import type { ChildProcess } from 'node:child_process'
import { mkdtempSync, writeFileSync, appendFileSync, readFileSync, mkdirSync, rmSync, existsSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const pw: any = createRequire(import.meta.url)(process.env.PLAYWRIGHT || 'playwright')
const CHROMIUM = process.env.CHROMIUM || (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : '')
// a port no one holds now (WB_E2E_LIVE_PORT names one): a server left on a fixed one answered 404
const PORT = Number(process.env.WB_E2E_LIVE_PORT) || await new Promise<number>(resolve => {
  const s = createServer().listen(0, '127.0.0.1', () => { const a = s.address() as { port: number }; s.close(() => resolve(a.port)) })
})
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms))
let failed = 0
async function check(name: string, fn: () => Promise<unknown>) {
  try { await fn(); console.log('ok   ' + name) }
  catch (e) { failed++; console.log('FAIL ' + name + '\n     ' + String((e as Error).message || e).split('\n')[0]) }
}
const until = async (fn: () => unknown, ms = 20000) => {
  const end = Date.now() + ms
  for (;;) {
    try { if (await fn()) return } catch {}
    if (Date.now() > end) throw new Error('timed out: ' + fn.toString().slice(0, 120))
    await sleep(100)
  }
}

async function run(engine: string) {
  console.log(`\n== ${engine}`)
  // the user's config, roles, engines and OpenCode stay out, as in e2e_chat.mts
  const home = mkdtempSync(join(tmpdir(), 'wblive-'))
  const env: Record<string, string> = { ...process.env as Record<string, string>, WB_HOME: join(home, 'state'),
    WB_CHAT_TOKEN: join(home, 'token'), WB_CHAT_CONFIG: join(home, 'chat.json'), WB_SAVINGS: join(home, 'savings.json'),
    WB_AUDIO: join(home, 'audio.json'), WB_IMAGES: join(home, 'images.json'), WB_VIDEOS: join(home, 'videos.json'),
    WB_ROUTES: join(home, 'routes.json'), WB_OPENCODE_CONFIG: join(home, 'opencode.json'), WB_OPENCODE_BIN: 'false',
    WB_GPU_DIR: join(home, 'state'), WB_FAKE_MODELS: '1', WB_MODELS: join(home, 'wb-models.json'), WB_STUDIO: join(home, 'studio'),
    WB_COMMANDS: join(home, 'commands.json'), WB_AGENTS_MD: join(home, 'AGENTS.md'), WB_SKILLS: join(home, 'skills') }
  // the user's own terminal: no driver's or agent's marks, so no change waits on a dialog
  for (const k of ['CLAUDECODE', 'CLAUDE_CODE_SESSION_ID', 'CLAUDE_PID', 'WB_TASK', 'OPENCODE_SESSION_ID', 'OPENCODE', 'AGENT', 'AI_AGENT'])
    delete env[k]
  const wb = (...args: string[]) => execFileSync(join(ROOT, 'bin', 'wb'), args, { env, encoding: 'utf8', input: '' })
  const py = (code: string) => execFileSync(process.env.PYTHON || 'python3', ['-c', code], { cwd: ROOT, env, encoding: 'utf8' })
  wb('chat', 'log'); wb('chat', 'url')
  const token = readFileSync(env.WB_CHAT_TOKEN, 'utf8').trim()
  let server: ChildProcess
  const start = async () => {
    server = spawn(join(ROOT, 'bin', 'wb'), ['chat', 'serve', '--port', String(PORT)], { env, stdio: 'ignore' })
    await until(async () => (await fetch(`http://localhost:${PORT}/`)).status > 0)
  }
  const stop = async () => { if (server.exitCode !== null || server.signalCode !== null) return; server.kill('SIGTERM'); await new Promise(r => server.once('exit', r)) }
  await start()
  const browser = await pw[engine].launch(engine === 'chromium' && CHROMIUM ? { executablePath: CHROMIUM } : {})
  try {
    const ctx = await browser.newContext(engine === 'webkit' ? pw.devices['iPhone 13'] : { viewport: { width: 1280, height: 800 } })
    await ctx.addInitScript(() => { try { localStorage.setItem('wb-tour-seen', 'true') } catch {} })
    const page = await ctx.newPage()
    const errors: string[] = []
    page.on('pageerror', (e: unknown) => errors.push(String(e)))
    await page.goto(`http://localhost:${PORT}/#token=${token}`)
    await until(() => page.evaluate(() => !!window.WB && window.WB.current() === 'chat'))
    // set once: a reload would lose it, so every check below also says "never reloaded"
    await page.evaluate(() => { window.sameLoad = true })
    const sameLoad = async () => { if (!(await page.evaluate(() => window.sameLoad === true))) throw new Error('the page reloaded') }
    const goTo = async (name: string) => {
      await page.click(`#tabbar .tab[data-view="${name}"]`)
      await until(() => page.evaluate((n: string) => document.body.dataset.view === n, name))
    }
    const text = (sel: string) => page.evaluate((s: string) => {
      const at = document.querySelector(s)
      return at ? at.textContent + ' ' + [...at.querySelectorAll<HTMLInputElement>('input, textarea')].map(i => i.value).join(' ') : ''
    }, sel)
    // a row's value as drawn: its chosen button, its list's or its box's value
    const rowValue = (key: string) => page.evaluate((k: string) => {
      const row = document.querySelector(`#settings-rows .set-row[data-key="${k}"]`)
      if (!row) return null
      const on = row.querySelector('[aria-checked="true"], [aria-pressed="true"]')
      const box = row.querySelector<HTMLInputElement | HTMLSelectElement>('input, select')
      return on ? on.textContent : box ? box.value : null
    }, key)
    const shows = async (fn: () => Promise<boolean>, what: string) => {
      await until(fn, 15000).catch(() => { throw new Error(what + ' never showed without a reload') })
      await sameLoad()
    }

    await check('Settings: `wb settings set`, `wb route` and routes.json written by hand each show on the open page', async () => {
      await goTo('settings')
      await until(async () => (await rowValue('splash')) !== null && (await rowValue('cap')) !== null)
      wb('settings', 'set', 'splash', 'off')
      await shows(async () => /off/i.test(String(await rowValue('splash'))), 'splash off')
      wb('route', 'cap', '7.25')
      await shows(async () => (await rowValue('cap')) === '7.25', 'the cap')
      // no logged change: only the file moved, as an editor or another tool moves it
      const p = env.WB_ROUTES, r = JSON.parse(existsSync(p) ? readFileSync(p, 'utf8') : '{}')
      r.roles = r.roles || {}; r.roles.significant = { ...(r.roles.significant || {}), about: 'Live jobs by hand' }
      writeFileSync(p, JSON.stringify(r))
      await shows(async () => (await text('#settings-rows')).includes('Live jobs by hand'), "a role's Used for")
    })

    await check('Studio: `wb notes add` and `wb studio page` show on the open page', async () => {
      await goTo('studio')
      await until(async () => (await page.locator('#studio-body .sd-card').count()) > 0)
      wb('notes', 'add', 'Live note from the terminal')
      await shows(async () => (await text('#studio-body')).includes('Live note from the terminal'), 'the note')
      const version = JSON.parse(py('import json; from workbench import studio; print(json.dumps(studio.page()))'))[1]
      execFileSync(join(ROOT, 'bin', 'wb'), ['studio', 'page', '--set-file', '-', '--base', version], { env, input: 'Live page line\n', encoding: 'utf8' })
      await shows(async () => (await text('#studio-body')).includes('Live page line'), 'How you work')
    })

    await check('Stats: a task accepted shows in the history and the Spend card on the open page', async () => {
      await goTo('stats')
      await until(async () => (await page.locator('#stats-body .st-hist-box').count()) === 1)
      appendFileSync(join(home, 'state/results.jsonl'), JSON.stringify({ ts: Date.now() / 1000, outcome: 'accepted', kind: 'api',
        provider: 'deepseek', model: 'deepseek/live-flash', rounds: 1, api: { cost: 0.42, source: 'opencode' } }) + '\n')
      await shows(async () => (await text('#stats-body')).includes('0.42'), 'the API task')
      appendFileSync(join(home, 'state/results.jsonl'), JSON.stringify({ ts: Date.now() / 1000, outcome: 'accepted',
        claude: { turns: 1, calls: 1, input: 1000, cache_write_5m: 0, cache_write_1h: 0, cache_read: 0, output: 3000 }, gpu_wh: 600 }) + '\n')
      await shows(async () => (await text('#spend')).includes('600 Wh'), 'the GPU task in Spend')
    })

    await check('Connect: a token made elsewhere shows, and the name being typed and an open section stay', async () => {
      await goTo('connect')
      await until(async () => (await page.locator('#cn-tokens .cn-name').count()) === 1)
      const can = page.locator('#cn-tokens ~ .cn-way details, .cn-way details').first()
      await can.locator('summary').click()                          // "What it can do", opened
      await page.fill('#cn-tokens .cn-name', 'half-typ')
      await page.focus('#cn-tokens .cn-name')
      py('from workbench import chat; chat.agent_add("live-bot")')
      await shows(async () => (await text('#cn-tokens')).includes('live-bot'), 'the token')
      const kept = await page.evaluate(() => {
        const n = document.querySelector<HTMLInputElement>('#cn-tokens .cn-name')!
        return { name: n.value, open: document.querySelector<HTMLDetailsElement>('.cn-way details')!.open }
      })
      if (kept.name !== 'half-typ' || !kept.open) throw new Error('lost: ' + JSON.stringify(kept))
      await page.fill('#cn-tokens .cn-name', '')
    })

    await check('Chat: a run started shows in the runs strip, and the theme set by wb is worn', async () => {
      await goTo('chat')
      const d = join(home, 'state/runs/live')
      mkdirSync(d, { recursive: true })
      writeFileSync(join(d, 'run.json'), JSON.stringify({ name: 'live', flow: JSON.parse(readFileSync(join(ROOT, 'agent/flows/audit.json'), 'utf8')),
        flow_name: 'audit', params: { areas: ['a.py'] }, created: Date.now() / 1000 }))
      writeFileSync(join(d, 'status.json'), JSON.stringify({ phase: 'running', why: '', updated_at: Date.now() / 1000,
        stages: { find: { done: 1, running: 2, null: 0 } }, spent_usd: 0.25, budget_usd: 2 }))
      await shows(async () => (await page.textContent('#runs') || '').startsWith('Run: live (audit) · running'), 'the run')
      rmSync(d, { recursive: true, force: true })
      wb('settings', 'set', 'theme', 'claude-light')
      await shows(async () => (await page.evaluate(() => document.documentElement.dataset.theme)) === 'claude-light', 'the theme')
    })

    await check('a change made while the server was down shows once the page is back on the line, never reloaded', async () => {
      await goTo('studio')
      await until(async () => (await text('#studio-body')).includes('Live note from the terminal'))
      await stop()
      wb('notes', 'add', 'Made while the line was down')
      await sleep(1500)
      await start()
      await until(async () => (await text('#studio-body')).includes('Made while the line was down'), 40000)
        .catch(() => { throw new Error('the note made while down never showed') })
      await sameLoad()
    })
    if (errors.length) { failed++; console.log('FAIL the page threw\n     ' + errors.join('; ')) }
  } finally {
    await browser.close()
    await stop()
    rmSync(home, { recursive: true, force: true })
  }
}

for (const engine of (process.env.ENGINES || 'chromium,webkit').split(',').filter(Boolean)) await run(engine)
console.log(failed ? `\n${failed} failed` : '\nall passed')
process.exit(failed ? 1 : 0)
