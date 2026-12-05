// The Settings view's checks in a real browser (#1286). e2e_chat.mts calls check(page, ctx) once
// per device, on a page with the key and the server up; ctx holds { engine, device, desktop, base,
// token, home, env, wb, until, check, sleep, goTo, context, browser } (goTo('settings') taps the
// tab and waits for the view). Leave the page where it was.
//
// The rows come from the server's GET /api/settings and a change goes to its POST (#1280). Until
// that endpoint is in the server (it answers 404), a stand-in routes the page's calls to the
// same table in Python, settings.rows() and settings.apply() on this run's WB_HOME, with #1280's
// shapes and statuses, so a click still runs the real wb and writes the real file.
import { execFile, execFileSync } from 'node:child_process'
import { readFileSync, writeFileSync, existsSync, rmSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')
const bound = new WeakSet()                         // pages given __wbSettings (a binding is made once a page)
const STAND_IN = `
import json, sys, time
from workbench import settings
req = json.loads(sys.argv[1])
if req is None:
    out = 200, {"rows": settings.rows(), "ts": time.time()}
else:
    try:
        r = settings.apply(req["key"], req["value"])
    except KeyError:
        out = 400, {"error": "no such setting"}
    except ValueError:
        out = 400, {"error": "not one of its choices"}
    else:
        rows = settings.rows(fresh=True)
        out = (200, {"ok": True, "said": r["said"], "rows": rows, **({"help": r["help"]} if r.get("help") else {})}) \\
            if r["ok"] else (409, {"ok": False, "error": r["said"], "rows": rows, **({"page": r["page"]} if r.get("page") else {})})
print(json.dumps(out))
`
const standIn = (env: E2eCtx['env'], req: unknown) => new Promise<[number, unknown]>((resolve, reject) =>
  execFile(process.env.PYTHON || 'python3', ['-c', STAND_IN, JSON.stringify(req)], { cwd: ROOT, env, encoding: 'utf8', timeout: 60000 },
    (err, out, stderr) => err ? reject(new Error(String(stderr || err).trim().split('\n').pop())) : resolve(JSON.parse(out))))

// rows of every kind, for the checks the machine's own table can't promise (an API row: only with a provider)
const MOCK_ROWS: SettingRow[] = [
  { key: 'coding', group: 'shared', label: 'Claude coding', kind: 'choice', value: 'decide', other: false, says: 'Claude uses its judgment.',
    choices: [{ value: 'only', label: 'Only when I say', says: 'You tell Claude.' }, { value: 'ask', label: 'Ask me first', says: 'Claude asks.' },
      { value: 'decide', label: 'Let Claude decide (default)', says: 'Claude uses its judgment.' }] },
  { key: 'workflows', group: 'shared', label: 'Dynamic workflows', kind: 'choice', value: 'off', other: false, says: 'One task at a time.',
    choices: [{ value: 'off', label: 'Off (default)', says: 'One task at a time.' }, { value: 'on', label: 'On', says: 'Tasks at once.' }] },
  { key: 'cap', group: 'shared', label: 'API day cap', kind: 'number', value: 5, unit: 'usd', says: 'API tasks stop for the day at $5.' },
  { key: 'gpu-none', group: 'gpu', label: '', kind: 'note', text: 'No GPU model found (wb models)' },
  // a choice beside the note, as settings.py sends it (the media rows after the no-GPU line): both drawn
  { key: 'media-images', group: 'gpu', label: 'Image generation', kind: 'choice', value: 'off', other: false, says: 'No images.',
    choices: [{ value: 'off', label: 'Off (default)', says: 'No images.' }, { value: 'on', label: 'On', says: 'Images.' }] },
  { key: 'api-connected', group: 'api', label: 'Connected', kind: 'info', text: 'Connected: Provider (key stored), run `opencode auth login p`' },
  { key: 'api-writing', group: 'api', label: 'English writing API model', kind: 'choice', value: null, other: true,
    says: 'English writing has no API model: it runs on the GPU.',
    choices: [{ value: 'prov/a', label: 'A model whose name runs long · A provider with a long name too (1049K) · $0.27/$1.10 per M · free',
      says: 'English writing uses prov/a.' }] },
  { key: 'splash', group: 'terminal', label: 'Opening animation', kind: 'choice', value: 'on', other: false, says: 'An animation.',
    choices: [{ value: 'on', label: 'Enabled (default)', says: 'An animation.' }, { value: 'off', label: 'Off', says: 'At once.' }] },
]

// In the page, of a focused element: whether its ring shows (:focus-visible, an outline) and the
// ring's contrast against what is under it, its own fill or the nearest one behind it (WCAG's
// ratio); `outside`, a ring drawn outside the element: the fill behind the element
export function ringContrast(el: Element, outside = false) {
  const rgb = (s: string) => { const n = (s.match(/[\d.]+/g) || []).map(Number); return s.startsWith('color(') ? n.map(x => x * 255) : n }
  const lum = (c: number[]) => { const [r, g, b] = c.slice(0, 3).map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }); return 0.2126 * r + 0.7152 * g + 0.0722 * b }
  const cs = getComputedStyle(el)
  let under = outside ? el.parentElement : el
  while (under && (rgb(getComputedStyle(under).backgroundColor)[3] ?? 1) === 0) under = under.parentElement
  const a = lum(rgb(cs.outlineColor)), b = lum(rgb(getComputedStyle(under || document.body).backgroundColor))
  return { visible: el.matches(':focus-visible') && cs.outlineStyle !== 'none' && parseFloat(cs.outlineWidth) >= 2,
    ratio: Math.round((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) * 100) / 100, ring: cs.outlineColor,
    under: getComputedStyle(under || document.body).backgroundColor }
}

// In the page, of an element's text: its colour's contrast against the nearest fill behind it
// (WCAG's ratio; text needs 4.5:1), as ringContrast reckons it (#1556, #1560)
export function textContrast(el: Element) {
  const rgb = (s: string) => { const n = (s.match(/[\d.]+/g) || []).map(Number); return s.startsWith('color(') ? n.map(x => x * 255) : n }
  const lum = (c: number[]) => { const [r, g, b] = c.slice(0, 3).map(v => { v /= 255; return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4 }); return 0.2126 * r + 0.7152 * g + 0.0722 * b }
  let under: Element | null = el
  while (under && (rgb(getComputedStyle(under).backgroundColor)[3] ?? 1) === 0) under = under.parentElement
  const text = getComputedStyle(el).color, fill = getComputedStyle(under || document.body).backgroundColor
  const a = lum(rgb(text)), b = lum(rgb(fill))
  return { ratio: Math.round((Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05) * 100) / 100, text, fill }
}

export async function check(page: any, ctx: E2eCtx) {
  const { base, token, env, home, until, goTo, desktop, sleep } = ctx
  const view = () => page.locator('#settings-rows')
  const row = (key: string) => page.locator(`#settings-rows .set-row[data-key="${key}"]`)
  const toast = () => page.evaluate(() => { const t = document.getElementById('toast')!; return t.classList.contains('on') ? t.textContent : '' })
  // shown again, from nothing: the waits below see only what this showing's GET drew
  const reshow = async () => {
    await goTo('chat')
    await page.evaluate(() => document.getElementById('settings-rows')!.replaceChildren())
    await goTo('settings')
  }

  const probe = await fetch(base + 'api/settings', { headers: { Authorization: 'Bearer ' + token } })
  const real = probe.status === 200
  console.log(`     (the settings rows from ${real ? "the server's /api/settings" : 'a stand-in for /api/settings: settings.py on this WB_HOME'})`)
  // The page's calls to /api/settings answered here: each handler (method, body) gives [status,
  // json] or null for the next, the newest first, and null from all goes to the server. In the
  // page, not through page.route or context.route: the page is its service worker's client, and
  // WebKit sends such a page's fetches past both (every stand-in call there got the server's 404).
  // a handler's answer: [status, json], or nothing for the next
  type Handler = (method: string, body: any) => unknown
  const handlers: Handler[] = []
  if (!real) handlers.push((method, body) => standIn(env, method === 'POST' ? body : null))
  if (!bound.has(page)) {
    bound.add(page)
    await page.exposeBinding('__wbSettings', async (_: unknown, method: string, body: unknown) => {
      for (let i = handlers.length - 1; i >= 0; i--) {
        try { const out = await handlers[i](method, body); if (out) return out }
        catch (e) { return [500, { error: String((e as Error).message || e) }] }
      }
      return null
    })
  }
  await page.evaluate(() => {
    if (window.__wbFetch) return
    const real = window.__wbFetch = window.fetch
    window.fetch = async (url: RequestInfo | URL, init: RequestInit = {}) => {
      if (new URL(String(url), location.href).pathname !== '/api/settings') return real(url, init)
      const method = (init.method || 'GET').toUpperCase()
      // a hung answer ends as a real fetch's does, at its signal's abort (#1391)
      const out = await new Promise<[number, unknown] | null>((resolve, reject) => {
        if (init.signal) init.signal.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')), { once: true })
        window.__wbSettings(method, init.body ? JSON.parse(init.body as string) : null).then(resolve, reject)
      })
      if (!out) return real(url, init)
      return new Response(JSON.stringify(out[1]), { status: out[0], headers: { 'Content-Type': 'application/json' } })
    }
  })
  const mocks: Handler[] = []                                        // each check's own handler, taken off after it
  const mock = (fn: Handler) => { mocks.push(fn); handlers.push(fn) }
  const unmock = () => { for (const fn of mocks.splice(0)) handlers.splice(handlers.indexOf(fn), 1) }
  const answer = (status: number, body: unknown) => [status, body]
  const fits = async (width: number) => {
    const got = await page.evaluate(() => {
      const v = document.getElementById('view-settings')!, w = v.getBoundingClientRect()
      const out = [...document.querySelectorAll('#settings-rows .set-card, #settings-rows .set-row > *, #settings-rows .seg button')]
        .map(e => ({ e, r: e.getBoundingClientRect() }))
        .filter(({ r }) => r.width && (r.left < w.left - 1 || r.right > w.right + 1))
        .map(({ e, r }) => `${e.className || e.tagName} ${Math.round(r.left)}..${Math.round(r.right)}`)
      return { width: innerWidth, out, scroll: v.scrollWidth - v.clientWidth, page: document.documentElement.scrollWidth - innerWidth,
        cols: Number(getComputedStyle(document.querySelector('#settings-rows .set-section .cards')!).columnCount) || 1 }  // CSS columns on a desktop
    })
    if (got.width !== width || got.out.length || got.scroll > 0 || got.page > 0) throw new Error(JSON.stringify(got))
    return got
  }
  // the folded cards open, so a check reaches their rows on a phone too (their own check is below)
  const FOLDED = ['asking', 'gpu', 'api', 'setup', 'workflows', 'terminal', 'experimental', 'changes']
  const openAll = () => page.evaluate((keys: string[]) => {
    try { localStorage.setItem('wb-settings-open', JSON.stringify(Object.fromEntries(keys.map(k => [k, true])))) } catch {}
  }, FOLDED)
  await openAll()
  try {
    await ctx.check('Settings lists the admin rows in sections, a card per role first with Runs on on top and its skills and thinking under More, the device cards in Web app (#1553, 2026-12-04)', async () => {
      await reshow()
      await until(async () => (await page.locator('#settings-rows .set-card[data-group]').count()) > 0)
        .catch(async () => { throw new Error('no rows: ' + await view().textContent()) })
      const got = await page.evaluate(() => ({
        groups: [...document.querySelectorAll<HTMLElement>('#settings-rows .set-card')].map(c => c.dataset.group + ':' + (c.querySelector('h3')?.textContent ?? '')),
        // index.html's device cards right after Web app's section, the last (2026-12-04)
        devices: [...document.querySelectorAll<HTMLElement>('#settings-rows .set-section')].pop()?.dataset.section === 'web'
          && document.getElementById('settings-rows')!.nextElementSibling?.id === 'settings',
        // Orchestrator coding is Asking first's coding topic (the owner-approved Studio vs Settings review, 2026-12-04)
        coding: !!document.querySelector('#settings-rows .set-card[data-group="asking"] .set-topic[data-topic="coding"] .set-row[data-key="coding"] [role="radio"]'),
        // the role's own row captioned by what it sets (Runs on), its skills, upload and thinking under a closed More
        role: document.querySelector('#settings-rows .set-card[data-group="significant"] > .set-row[data-key="role-significant"] .set-label')?.textContent,
        // the card's other rows by their own names, the role said once by the card (the unslop pass, 2026-12-04)
        named: document.querySelector('.set-row[data-key="skills-significant"] .set-label')?.textContent === 'Skills',
        more: [...document.querySelectorAll<HTMLElement>('#settings-rows .set-card[data-group="significant"] details.set-more:not([open]) .set-row')].map(r => r.dataset.key),
        // the lead above the bar, said once (it took in rule.settings)
        lead: !!(document.querySelector('.set-lead')!.compareDocumentPosition(document.getElementById('settings-bar')!) & Node.DOCUMENT_POSITION_FOLLOWING),
        rule: document.querySelectorAll('[data-story="rule.settings"]').length }))
      if (got.groups.slice(0, 3).join() !== 'significant:Complex coding,trivial:Trivial coding,writing:English writing'
        || !got.coding || !got.devices || got.role !== 'Runs on' || !got.named || !got.lead || got.rule
        || !got.more.includes('skills-significant') || got.more.some((k: string) => !/^(think|review|fallback|skills|skillup)-significant$/.test(k))) throw new Error(JSON.stringify(got))
      // settings.GROUPS, the sections' order (the roles: #1553; web: #1719; the sections: 2026-12-04)
      const order = ['significant', 'trivial', 'writing', 'addrole', 'setup', 'shared', 'gpu', 'api', 'asking', 'media', 'workflows', 'terminal', 'experimental', 'web']
      const idx = got.groups.map((g: string) => order.indexOf(g.split(':')[0]))
      if (idx.some((v: number, i: number) => v < 0 || (i && v <= idx[i - 1]))) throw new Error('the groups out of order: ' + got.groups.join())
      // Roles' grid holds the role cards alone, Add a role a button after it and what every subagent gets a
      // section of its own, next in the bar (the owner, 2026-12-04: "it almost appears like 'Add a role' is
      // itself a role, or 'What subagents get' is itself a role")
      const roles = await page.evaluate(() => {
        const sec = document.querySelector<HTMLElement>('#settings-rows .set-section[data-section="roles"]')!
        return { grid: [...sec.querySelectorAll<HTMLElement>(':scope > .cards > .set-card')].map(c => c.dataset.group),
          add: sec.querySelector(':scope > .cards + .set-addrole > button.set-add-role')?.textContent ?? null,
          card: !!sec.querySelector('.set-add-role')?.closest('.card'),
          next: (sec.nextElementSibling as HTMLElement | null)?.dataset.section,
          jumps: [...document.querySelectorAll<HTMLElement>('#settings-bar .set-jump')].map(b => b.textContent).slice(0, 2).join() }
      })
      if (roles.grid.some((g: string | undefined) => g === 'addrole' || g === 'setup') || roles.grid.slice(0, 3).join() !== 'significant,trivial,writing'
          || roles.add !== '+Add a role' || roles.card || roles.next !== 'subagents' || roles.jumps !== 'Roles,Every subagent') throw new Error(JSON.stringify(roles))
      const sub = await page.evaluate(() => {
        const sec = document.querySelector<HTMLElement>('#settings-rows .set-section[data-section="subagents"]')!
        return { cards: [...sec.querySelectorAll<HTMLElement>('.set-card')].map(c => c.dataset.group).join(), h3: sec.querySelectorAll('.set-card h3').length,
          blurb: sec.querySelector('.set-blurb')?.textContent ?? '' }
      })
      if (sub.cards !== 'setup' || sub.h3 || !sub.blurb.includes('whatever its role')) throw new Error('Every subagent: ' + JSON.stringify(sub))
    })

    await ctx.check('Settings\' lead line ends with Show the tour, which opens the tour and gives the focus back when it ends (2026-12-04)', async () => {
      // the owner, 2026-12-04: the tour was found again only under Web app › This device, a screen down
      await goTo('settings')
      const link = page.locator('#view-settings .set-lead button.set-tour')
      if (await link.textContent() !== 'Show the tour') throw new Error('the link: ' + await link.textContent())
      await link.click()
      await until(() => page.evaluate(() => { const t = document.getElementById('tour'); return !!t && !t.hidden }))
      const first = await page.locator('#tour .tour-title').textContent()
      if (first !== 'Welcome to Workbench') throw new Error('not from the start: ' + first)
      await page.keyboard.press('Escape')
      await until(() => page.evaluate(() => document.getElementById('tour')!.hidden))
      await until(() => page.evaluate(() => !!document.activeElement?.classList.contains('set-tour')))
      // the story's line names where it is now
      if (!(await page.evaluate(() => (window as any).storyText('tour.done') as string)).includes('Show the tour, at the top')) throw new Error('tour.done')
    })

    await ctx.check('Studio and media has each kind\'s default engine row with an online service\'s models under it, filtered, and a kind with none named says None set, chosen nothing (2026-12-04)', async () => {
      // the owner, 2026-12-04: the section was only "Media engines … Open Studio": a kind needed two engines of
      // the user's own, and a service's models were left out unless one was the default
      const PY = process.env.PYTHON || 'python3'
      const images = env.WB_IMAGES!, svcs = env.WB_SERVICES!, adapter = join(env.WB_HOME!, 'pf-models.py')
      const had = [images, svcs].map(f => existsSync(f) ? readFileSync(f, 'utf8') : null)
      const models = [...Array.from({ length: 12 }, (_, i) => ({ id: `m${i + 1}`, kind: 'image', label: `Model ${i + 1}`, price: `$0.0${i % 9 + 1}` })),
        { id: 'clip-1', kind: 'video', label: 'Clip One' }]
      writeFileSync(adapter, `import json\nprint(json.dumps(${JSON.stringify(models)}))\n`)
      writeFileSync(svcs, JSON.stringify({ pixelforge: { label: 'PixelForge', models: `${PY} ${adapter}`, command: `${PY} ${adapter} {model} {out}` } }))
      writeFileSync(images, JSON.stringify({ sketch: { command: 'true {out}' } }))
      execFileSync(PY, ['-c', 'from workbench import services; services.refresh()'], { cwd: ROOT, env, encoding: 'utf8' })
      try {
        unmock()
        // the server's rows are kept ROWS_CACHE_S: shown again until they are read anew
        await until(async () => { await reshow(); return await row('media-video').count() === 1 }, 40000)
          .catch(async () => { throw new Error('no video row: ' + await page.locator('#settings-rows .set-section[data-section="media"]').textContent()) })
        const look = () => page.evaluate(() => {
          const r = (k: string) => document.querySelector<HTMLElement>(`#settings-rows .set-row[data-key="${k}"]`)
          const img = r('media-image')!, vid = r('media-video')!
          const sel = (x: HTMLElement) => x.querySelector('select') as HTMLSelectElement
          return { filter: !!img.querySelector('input.set-filter'), value: sel(img).value,
            groups: [...sel(img).querySelectorAll('optgroup')].map(g => `${g.label}:${g.children.length}`).join(),
            video: sel(vid).value, videoFirst: sel(vid).options[0]?.textContent, videoFirstOff: sel(vid).options[0]?.disabled,
            says: vid.querySelector('.set-says')?.textContent ?? '',
            bare: !!document.querySelector('#settings-rows .set-section[data-section="media"] .set-row[data-key="studio-pointer"]') }
        })
        const g = await look()
        if (!g.filter || g.value !== 'sketch' || g.groups !== 'PixelForge:12' || g.video !== '' || g.videoFirst !== 'None set'
            || !g.videoFirstOff || !g.says.startsWith('None set')) throw new Error(JSON.stringify(g))
        // a pick sets the default as wb image --default does
        await row('media-image').locator('select').selectOption('pixelforge/m3')
        // lit at once, then written by wb (the toast its answer)
        await until(() => readFileSync(images, 'utf8').includes('pixelforge/m3'), 30000)
          .catch(async () => { throw new Error(`images.json: ${readFileSync(images, 'utf8')}; toast: ${await toast()}`) })
        await until(async () => (await look()).value === 'pixelforge/m3', 30000).catch(async () => { throw new Error('the pick: ' + JSON.stringify(await look())) })
      } finally {
        [images, svcs].forEach((f, i) => { if (had[i] === null) rmSync(f, { force: true }); else writeFileSync(f, had[i]!) })
        rmSync(adapter, { force: true })
        execFileSync(PY, ['-c', 'from workbench import services; services.refresh()'], { cwd: ROOT, env, encoding: 'utf8' })
      }
    })

    await ctx.check('the section bar lists every section, stays at the top as the view scrolls, and a click brings its heading into view under it (2026-12-04)', async () => {
      // the owner, 2026-12-04: "more usage of the topbar to click to various sections to jump around … so
      // that i can get a lay of the land"
      const sections = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>('#settings-rows .set-section')]
        .map(s => `${s.dataset.section}:${s.querySelector('h2')!.id}:${s.querySelector('h2')!.textContent}`))
      const listed = await page.locator('#settings-bar .set-jump').evaluateAll((bs: HTMLElement[]) => bs.map(b => `${b.dataset.section}:${b.textContent}`))
      if (sections.map((x: string) => x.split(':')[0] + ':' + x.split(':')[2]).join() !== listed.join()
          || !listed.length || sections.some((x: string) => !x.split(':')[1].startsWith('settings-'))) throw new Error(JSON.stringify({ sections, listed }))
      for (const want of ['roles', 'models', 'asking', 'web']) if (!listed.some((x: string) => x.startsWith(want + ':'))) throw new Error(`no ${want}: ${listed.join()}`)
      // each heading with its line saying what the section is for, as the other tabs' (the UX review, 2026-12-04)
      const blurbs = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>('#settings-rows .set-section')]
        .map(s => (s.querySelector(':scope > .set-h2 + .set-blurb')?.textContent ?? '').trim()))
      if (blurbs.some((b: string) => b.length < 20)) throw new Error('a heading with no line under it: ' + JSON.stringify(blurbs))
      // one line under the bar: the first section's own made two, 13 px apart (the UX review, 2026-12-04)
      const first = await page.evaluate(() => getComputedStyle(document.querySelector('#settings-rows .set-section')!).borderTopStyle)
      if (first !== 'none') throw new Error('the first section draws a line under the bar\'s: ' + first)
      for (const id of [listed[listed.length - 2].split(':')[0], 'models', 'roles']) {
        await page.locator(`#settings-bar .set-jump[data-section="${id}"]`).click()
        await until(() => page.evaluate((id: string) => {
          const h = document.getElementById(`settings-${id}`)!.getBoundingClientRect(), bar = document.getElementById('settings-bar')!.getBoundingClientRect()
          const v = document.getElementById('view-settings')!.getBoundingClientRect()
          // stuck to the view's top past Roles, the heading just under it
          return h.top >= bar.bottom - 1 && h.bottom <= v.bottom && (id === 'roles' || Math.abs(bar.top - v.top) <= 1)
        }, id)).catch(async () => { throw new Error(`${id} not in view: ` + JSON.stringify(await page.evaluate((id: string) => [
          document.getElementById(`settings-${id}`)!.getBoundingClientRect().top, document.getElementById('settings-bar')!.getBoundingClientRect().bottom], id))) })
        const lit = await page.locator('#settings-bar .set-jump[aria-current="true"]').getAttribute('data-section')
        if (lit !== id) throw new Error(`${id} clicked, ${lit} lit`)
      }
    })

    await ctx.check('choosing Orchestrator coding → "Ask me first" lights at once, runs wb coding ask and writes coding.json; the toast says it in the page\'s words', async () => {
      const file = join(home, 'state', 'coding.json')
      const mode = () => existsSync(file) ? JSON.parse(readFileSync(file, 'utf8')).mode : undefined
      const ask = row('coding').locator('[role="radio"][data-value="ask"]')
      await ask.click()
      if ((await ask.getAttribute('aria-checked')) !== 'true') throw new Error('not lit at once')
      await until(() => mode() === 'ask').catch(() => { throw new Error('coding.json: ' + mode()) })
      // the row's label and the choice's, then its new sentence: never wb's stdout (the web app's review, 2026-11-26)
      await until(async () => (await toast()).startsWith('Orchestrator coding: Ask me first. '))
        .catch(async () => { throw new Error('toast: ' + await toast()) })
      await until(async () => (await row('coding').locator('[aria-checked="true"]').getAttribute('data-value')) === 'ask')
      if (!ctx.wb('coding').startsWith('Orchestrator coding: Ask me first.')) throw new Error('wb coding disagrees: ' + ctx.wb('coding'))
      await row('coding').locator('[role="radio"][data-value="decide"]').click()  // as it was
      await until(() => mode() === 'decide')
    })

    const askCard = '#settings-rows .set-card[data-group="asking"]'
    const py = (code: string) => execFileSync(process.env.PYTHON || 'python3', ['-c', code], { cwd: ROOT, env, encoding: 'utf8' })
    const page_ = () => JSON.parse(py('import json; from workbench import studio; print(json.dumps(studio.page()[0]))')) as string
    await ctx.check('Asking first: a grayed switch clicked is Custom from the level and that click, and a level again says what it drops first (#1747)', async () => {
      // #1747 (the owner, 2026-12-04): under a level each topic's one switch is the level's, grayed; a
      // click on one unlocks the card from that level and writes the topic's line, in one write; a level
      // chosen over lines first says inline what it drops. In Settings since the owner-approved Studio vs
      // Settings review (2026-12-04). The devices share one page: Normal first
      unmock()
      py('from workbench import studio; studio.choose_level("normal")')
      await reshow()
      await until(async () => await page.locator(askCard).isVisible())
      const topic = `${askCard} .set-topic[data-topic="gpu-time"]`
      const sw = `${topic} [role=switch]`
      const level = () => page.locator(`${askCard} .set-row[data-key="studio.level"] [role=radio][aria-checked=true]`).textContent()
      await until(async () => (await level()) === 'Normal')
      if ((await page.locator(`${askCard} .set-topic`).count()) !== 13) throw new Error('not every topic shown')
      const state = () => page.locator(sw).evaluate((b: HTMLElement) => [b.textContent, b.getAttribute('aria-checked'), b.classList.contains('set-locked')].join('|'))
      await until(async () => (await state()) === "Don't ask|false|true")
      await page.click(sw)
      await until(async () => /^- always ask: gpu-time\b/m.test(page_()))
      await until(async () => (await state()) === 'Ask|true|false')
      await until(async () => (await level()) === 'Custom')
      const sum = () => page.locator(`${askCard} > summary .set-sum`).textContent()
      await until(async () => /^Custom \(from Normal\) · asks before /.test(await sum() || '')).catch(async () => { throw new Error('the summary: ' + await sum()) })
      // back to Normal: the confirm names the line, inline (never a browser dialog), and Keep changes nothing
      let dialog = ''
      const onDialog = (d: any) => { dialog = d.message(); d.dismiss() }
      page.on('dialog', onDialog)
      await page.locator(`${askCard} [role=radio]`, { hasText: 'Normal' }).click()
      const drops = `${askCard} .set-drops`
      await until(async () => await page.locator(drops).isVisible())
      page.off('dialog', onDialog)
      if (dialog) throw new Error('a browser dialog: ' + dialog)
      if (!(await page.locator(drops).textContent() || '').includes('always ask: gpu-time')) throw new Error('the drops: ' + await page.locator(drops).textContent())
      await page.locator(`${drops} button`, { hasText: 'Keep Custom' }).click()
      await until(async () => (await page.locator(drops).count()) === 0)
      if (!/ask: gpu-time\b/.test(page_())) throw new Error('Keep dropped the line')
      await page.locator(`${askCard} [role=radio]`, { hasText: 'Normal' }).click()
      await page.locator(`${drops} button`, { hasText: 'Switch to Normal' }).click()
      await until(async () => !/ask: gpu-time\b/.test(page_()))
      await until(async () => (await state()) === "Don't ask|false|true")
    })

    await ctx.check('Asking first draws Posting to GitHub, Orchestrator coding and tool updates as their topics\' controls, the paid limit under spend; one under a level is Custom from it and that choice', async () => {
      // the owner-approved Studio vs Settings review (2026-12-04): one control per fact, each mirrored
      // Settings row in its topic's place, no switch beside it; Waiting to post and the limit drawn under
      unmock()
      py('from workbench import studio; studio.choose_level("normal")')
      await reshow()
      await until(async () => await page.locator(askCard).isVisible())
      const got = await page.evaluate((card: string) => Object.fromEntries(['github', 'coding', 'updates', 'spend'].map(t => {
        const li = document.querySelector<HTMLElement>(`${card} .set-topic[data-topic="${t}"]`)!
        return [t, { sw: li.querySelectorAll('[role=switch]').length, rows: [...li.querySelectorAll<HTMLElement>('.set-row')].map(r => r.dataset.key).join(),
                     locked: li.querySelector('.set-mirror')?.classList.contains('set-locked') ?? null }]
      })), askCard)
      const want = { github: { sw: 0, rows: 'upstream', locked: true }, coding: { sw: 0, rows: 'coding', locked: true },
                     updates: { sw: 0, rows: 'tool-updates', locked: true }, spend: { sw: 1, rows: 'studio.limit', locked: null } }
      if (JSON.stringify(got) !== JSON.stringify(want)) throw new Error(JSON.stringify(got))
      // no row drawn twice: Orchestrator and subagents holds none of them
      if (await page.locator('#settings-rows .set-card[data-group="shared"] .set-row[data-key="coding"], #settings-rows .set-row[data-key="studio.level"]').count() !== 1)
        throw new Error('a row drawn twice')
      const coding = `${askCard} .set-topic[data-topic="coding"] .set-row[data-key="coding"]`
      const mode = () => ctx.wb('coding')
      const was = await page.locator(`${coding} [aria-checked="true"]`).getAttribute('data-value')
      const other = was === 'ask' ? 'decide' : 'ask'
      await page.locator(`${coding} [role="radio"][data-value="${other}"]`).click()
      const level = () => page.locator(`${askCard} .set-row[data-key="studio.level"] [role=radio][aria-checked=true]`).textContent()
      await until(async () => (await level()) === 'Custom').catch(async () => { throw new Error('level: ' + await level()) })
      await until(async () => (await page.locator(`${coding} [aria-checked="true"]`).getAttribute('data-value')) === other)
      await until(() => mode().startsWith(other === 'ask' ? 'Orchestrator coding: Ask me first.' : 'Orchestrator coding: Let'))
      // the chained choice's answer drawn (its toast): the level's rows came before it, without its drop
      await until(async () => (await toast()).startsWith('Orchestrator coding: ')).catch(async () => { throw new Error('toast: ' + await toast()) })
      if (await page.locator(`${askCard} .set-topic[data-topic="coding"] .set-mirror.set-locked`).count()) throw new Error('still grayed under Custom')
      // a level again sets the topic back with the rest
      await page.locator(`${askCard} [role=radio]`, { hasText: 'Normal' }).click()
      const drops = `${askCard} .set-drops`
      await until(async () => await page.locator(drops).isVisible())
      await page.locator(`${drops} button`, { hasText: 'Switch to Normal' }).click()
      await until(async () => (await level()) === 'Normal')
      await until(async () => (await page.locator(`${coding} [aria-checked="true"]`).getAttribute('data-value')) === 'decide')
    })

    await ctx.check('choosing Theme → Claude light wears it at once, before wb answers, writes chat.json, and the page is served in it; OpenCode dark again (#1719)', async () => {
      // #1719 (the owner, 2026-12-03): one theme for every device, chosen here; the page switches
      // with no reload, and the next load's first paint is the theme's (chat.py writes it in)
      const file = env.WB_CHAT_CONFIG!
      const kept = () => existsSync(file) ? JSON.parse(readFileSync(file, 'utf8') || '{}').theme : undefined
      const worn = () => page.evaluate(() => ({ theme: document.documentElement.dataset.theme, bg: getComputedStyle(document.body).backgroundColor,
        color: document.querySelector<HTMLMetaElement>('meta[name="theme-color"]')!.content }))
      const served = async () => /<html\b[^>]*data-theme="([^"]*)"/.exec(await (await fetch(base)).text())![1]
      await reshow()
      await until(async () => (await row('theme').count()) > 0).catch(async () => { throw new Error('no Theme row: ' + await view().textContent()) })
      const lit = async () => row('theme').locator('[aria-checked="true"]').getAttribute('data-value')
      if ((await lit()) !== 'opencode-dark' || (await worn()).theme !== 'opencode-dark') throw new Error(JSON.stringify(await worn()))
      if ((await row('theme').locator('[role="radio"]').allTextContents()).join() !== 'OpenCode dark (default),Claude light,Claude dark')
        throw new Error('choices: ' + (await row('theme').locator('[role="radio"]').allTextContents()).join())
      let gate: () => void = () => {}
      const held = new Promise<void>(go => { gate = go })
      mock(async (method: string) => { if (method === 'POST') await held; return null })  // the answer held: worn before it
      try {
        await row('theme').locator('[role="radio"][data-value="claude-light"]').click()
        const now = await worn()
        if (now.theme !== 'claude-light' || now.bg !== 'rgb(245, 243, 236)' || now.color !== '#f5f3ec') throw new Error('not at once: ' + JSON.stringify(now))
      } finally { gate(); unmock() }
      await until(() => kept() === 'claude-light').catch(() => { throw new Error('chat.json: ' + kept()) })
      await until(async () => (await lit()) === 'claude-light')
      if ((await served()) !== 'claude-light' || (await worn()).theme !== 'claude-light') throw new Error('served ' + await served())
      await row('theme').locator('[role="radio"][data-value="opencode-dark"]').click()  // as it was
      await until(() => kept() === 'opencode-dark')
      await until(async () => (await worn()).bg === 'rgb(8, 8, 8)')
      if ((await served()) !== 'opencode-dark') throw new Error('served ' + await served())
    })

    await ctx.check('a state that comes while a Theme click waits leaves the click worn, and the server\'s theme after an answer is taken even when an older state said it (#1719 review)', async () => {
      // the #1719 review (2026-12-03): a state carrying another device's theme was worn over a
      // click still queued, and one equal to the last state's theme was dropped though a click
      // had changed the page since
      const file = env.WB_CHAT_CONFIG!
      const conf = () => existsSync(file) ? JSON.parse(readFileSync(file, 'utf8') || '{}') : {}
      const put = (theme: string) => writeFileSync(file, JSON.stringify({ ...conf(), theme }))  // another device's, or the terminal's
      const worn = () => page.evaluate(() => document.documentElement.dataset.theme)
      // each state's newest message (the event's state is the page's own, without `theme`)
      await page.evaluate(() => { if (window.e2eThemes) return; window.e2eThemes = []
        WB.on('state', (s: any) => { const m = (s.messages || []).at(-1); if (m) window.e2eThemes!.push(String(m.text)) }) })
      let n = 0
      const state = async () => {  // a state from the server built after chat.json was written: it carries its theme
        const text = `A state for the theme, ${++n}.`
        ctx.wb('chat', 'reply', '--text', text)
        await until(() => page.evaluate((t: string) => window.e2eThemes!.includes(t), text))
      }
      await reshow()
      await until(async () => (await row('theme').count()) > 0)
      if ((await worn()) !== 'opencode-dark') throw new Error('not opencode-dark: ' + await worn())
      let gate: () => void = () => {}
      const held = new Promise<void>(go => { gate = go })
      mock(async (method: string) => { if (method === 'POST') await held; return null })
      try {
        await row('theme').locator('[role="radio"][data-value="claude-light"]').click()  // its write held
        await row('theme').locator('[role="radio"][data-value="claude-dark"]').click()   // queued behind it, worn
        if ((await worn()) !== 'claude-dark') throw new Error('the queued click not worn: ' + await worn())
        put('claude-light')
        await state()
        if ((await worn()) !== 'claude-dark') throw new Error('a state put its theme over a waiting click: ' + await worn())
      } finally { gate(); unmock() }
      await until(() => conf().theme === 'claude-dark').catch(() => { throw new Error('chat.json: ' + conf().theme) })
      await until(async () => (await worn()) === 'claude-dark')
      await row('theme').locator('[role="radio"][data-value="opencode-dark"]').click()   // as it was
      await until(async () => conf().theme === 'opencode-dark' && (await worn()) === 'opencode-dark')
      await state()
      // an answer that holds Claude light, its write never landing: the next state's OpenCode dark,
      // the last state's too, is the server's, and the page takes it
      const rows = (real ? await (await fetch(base + 'api/settings', { headers: { Authorization: 'Bearer ' + token } })).json()
        : (await standIn(env, null))[1] as any).rows.map((r: SettingRow) => r.key === 'theme' ? { ...r, value: 'claude-light' } : r)
      mock(async (method: string) => method === 'POST' ? answer(200, { ok: true, said: 'web app theme: Claude light', rows }) : null)
      try {
        await row('theme').locator('[role="radio"][data-value="claude-light"]').click()
        await until(async () => (await worn()) === 'claude-light' && (await lit()) === 'claude-light')
      } finally { unmock() }
      await state()
      await until(async () => (await worn()) === 'opencode-dark', 5000).catch(async () => { throw new Error('the server\'s theme not taken: ' + await worn()) })
      await reshow()
      async function lit() { return row('theme').locator('[aria-checked="true"]').getAttribute('data-value') }
    })

    await ctx.check('a refused change (409) puts the control back, toasts the refusal by the row\'s label and keeps it under the row past the toast; one request at a time, the next click waits (#1563)', async () => {
      let rows = MOCK_ROWS, inFlight = 0, most = 0, posts: any[] = []
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        posts.push(body)
        inFlight++; most = Math.max(most, inFlight)
        await new Promise(res => setTimeout(res, 400))
        inFlight--
        if (body.key === 'workflows') return answer(409, { ok: false, error: 'wb refused: workflows are off for this test', rows })
        rows = rows.map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: 'splash: off', rows })
      })
      await reshow()
      await until(async () => (await row('workflows').count()) === 1)
      const on = row('workflows').locator('[data-value="on"]')
      await on.click()
      if ((await on.getAttribute('aria-checked')) !== 'true') throw new Error('not lit at once')
      await row('splash').locator('[data-value="off"]').click()                    // made meanwhile: it waits
      await until(async () => (await toast()).includes("Dynamic workflows wasn't changed: wb refused: workflows are off for this test"))
      await until(async () => (await row('workflows').locator('[aria-checked="true"]').getAttribute('data-value')) === 'off')
      await until(() => posts.length === 2)
      await until(async () => (await row('splash').locator('[aria-checked="true"]').getAttribute('data-value')) === 'off')
      if (most !== 1 || posts.map(p => p.key).join() !== 'workflows,splash') throw new Error(JSON.stringify({ most, posts }))
      // #1563: the toast went in 3.5 s, and the reverted row said nothing of the refusal
      await until(async () => !(await toast()).includes('workflows are off'), 30000)
      const kept = await row('workflows').locator('.set-refused').textContent()
      if (!kept.includes("wasn't changed") || !(await row('workflows').locator('.set-ask').count())) throw new Error('kept: ' + kept)
    })

    await ctx.check('a refusal\'s toast stays to be read past 5 s, marked an error, and a tap closes it (#1624)', async () => {
      // #1624 (the owner, 2026-11-27): "this message disappeared too fast i couldn't read it"
      const rows = MOCK_ROWS
      unmock()
      mock(async (method: string) => method !== 'POST' ? answer(200, { rows, ts: 1 })
        : answer(409, { ok: false, error: "wb refused: this test's own refusal", rows }))
      await reshow()
      await until(async () => (await row('workflows').count()) === 1)
      await row('workflows').locator('[data-value="on"]').click()
      await until(async () => (await toast()).includes("this test's own refusal"))
      if (!(await page.evaluate(() => document.getElementById('toast')!.classList.contains('error')))) throw new Error('not an error')
      await new Promise(res => setTimeout(res, 5000))
      if (!(await toast()).includes("this test's own refusal")) throw new Error('gone before 5 s')
      await page.locator('#toast').click()
      await until(async () => (await toast()) === '')
    })

    await ctx.check('a change whose POST never answers is given up after POST_MS: the toast says so, the next change goes, and the control shows the computer\'s value (#1391)', async () => {
      // #1391: with no deadline the hung change stayed lit as applied, and every later click
      // queued behind it, never sent until a reload
      let rows = MOCK_ROWS, release = null as ((v?: unknown) => void) | null  // set in the handler: not narrowed to null
      const posts: any[] = []
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        posts.push(body)
        if (body.key === 'workflows') { await new Promise(res => { release = res }); return answer(200, { ok: true, said: 'late', rows }) }
        await new Promise(res => setTimeout(res, 1500))  // the lost one's toast stays up to be read
        rows = rows.map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: 'images: on', rows })
      })
      try {
        await reshow()
        // not splash: the last check's answer, landing after its end, may have drawn it off already
        await until(async () => (await row('media-images').locator('[aria-checked="true"]').getAttribute('data-value')) === 'off')
        await row('workflows').locator('[data-value="on"]').click()             // its POST hangs
        await until(() => posts.length === 1)
        await row('media-images').locator('[data-value="on"]').click()          // made meanwhile: it waits
        await until(async () => (await toast()).includes("didn't answer"), 30000)
        await until(() => posts.map(p => p.key).join() === 'workflows,media-images')
        await until(async () => (await row('media-images').locator('[aria-checked="true"]').getAttribute('data-value')) === 'on')
        await until(async () => (await row('workflows').locator('[aria-checked="true"]').getAttribute('data-value')) === 'off')
      } finally { if (release) release() }
    })

    await ctx.check('a change made outside the page is drawn once the page takes the focus, and a click on the value shown still sends (#1392)', async () => {
      // #1392: Settings beside the terminal kept a value changed there, and a click on it to put
      // it back sent nothing, the setting left as the terminal made it
      let rows = MOCK_ROWS
      const posts: any[] = []
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        posts.push(body)
        rows = rows.map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: 'Claude coding: as you chose.', rows })
      })
      const lit = async () => await row('coding').locator('[aria-checked="true"]').getAttribute('data-value')
      await reshow()
      await until(async () => await lit() === 'decide')
      rows = rows.map(x => x.key === 'coding' ? { ...x, value: 'ask' } : x)   // `wb coding ask` at the terminal
      await page.evaluate(() => dispatchEvent(new Event('focus')))             // back to the page
      await until(async () => await lit() === 'ask')
      rows = rows.map(x => x.key === 'coding' ? { ...x, value: 'only' } : x)  // again, not drawn yet
      await row('coding').locator('[data-value="ask"]').click()                // the value shown, put back
      await until(() => posts.length === 1)
      if (JSON.stringify(posts) !== JSON.stringify([{ key: 'coding', value: 'ask' }])) throw new Error(JSON.stringify(posts))
      await until(async () => await lit() === 'ask')
    })

    await ctx.check('a change Claude makes (wb settings set under Claude Code) is drawn with no reload, stamped by Claude, listed in Recent changes and toasted by its choice labels (#1355)', async () => {
      unmock()
      const lit = async () => await row('coding').locator('[aria-checked="true"]').getAttribute('data-value')
      const asClaude = (value: string) => new Promise<void>((resolve, reject) => execFile(join(ROOT, 'bin', 'wb'),
        ['settings', 'set', 'coding', value], { env: { ...env, CLAUDECODE: '1' }, encoding: 'utf8', timeout: 60000 },
        (err, _out, stderr) => err ? reject(new Error(String(stderr || err).trim())) : resolve()))
      await reshow()
      await until(async () => await lit() === 'decide')
      await page.evaluate(() => { (window as any).__wbNoReload = 1 })
      await asClaude('ask')
      await until(async () => await lit() === 'ask', 3000).catch(async () => { throw new Error('not drawn: ' + await lit()) })
      if (await page.evaluate(() => (window as any).__wbNoReload) !== 1) throw new Error('the page reloaded')
      const stamp = await row('coding').locator('.set-changed').textContent()
      if (!stamp.startsWith('Changed by Claude')) throw new Error(stamp)
      // by the row's choice labels, the raw value only for a row not drawn (the web app's review, 2026-11-26)
      await until(async () => (await toast()).includes('Orchestrator coding set to Ask me first by Claude')).catch(async () => { throw new Error('toast: ' + await toast()) })
      const listed = await page.locator('#settings-rows .set-changes').textContent()
      // the page's driver names the choice (settings._named): whichever the page knows, both with none
      if (!/Orchestrator coding: Let (Claude|OpenCode|Claude or OpenCode) decide → Ask me first, by Claude/.test(listed)) throw new Error(listed)
      await asClaude('decide')                               // as it was
      await until(async () => await lit() === 'decide', 3000)
    })

    await ctx.check('a choice made by keyboard keeps the focus on its control, and a number sent with Enter keeps its box (#1409)', async () => {
      // #1409 (2026-11-25): the redraw took the focused radio away, the focus fell to the page,
      // and the next Tab began again at the first row
      let rows = MOCK_ROWS
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        rows = rows.map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: `${body.key}: ${body.value}`, rows })
      })
      const at = () => page.evaluate(() => { const a = document.activeElement as HTMLElement | null, r = a && a.closest<HTMLElement>('.set-row')
        return r ? `${r.dataset.key}:${a!.tagName}:${a!.dataset.value || ''}:${a!.getAttribute('aria-checked') || ''}` : String(a && a.tagName) })
      await reshow()
      await until(async () => (await row('splash').locator('[aria-checked="true"]').getAttribute('data-value')) === 'on')
      await row('splash').locator('[data-value="off"]').focus()
      await page.keyboard.press('Space')
      if (await at() !== 'splash:BUTTON:off:true') throw new Error('after the press: ' + await at())
      await until(async () => (await toast()) === 'Opening animation: Off.')
      if (await at() !== 'splash:BUTTON:off:true') throw new Error('after the answer: ' + await at())
      await row('cap').locator('input').fill('6')
      await row('cap').locator('input').press('Enter')
      await until(async () => (await toast()) === 'API day cap: $6/day.')
      if (await at() !== 'cap:INPUT::') throw new Error('after Enter: ' + await at())
      await page.evaluate(() => (document.activeElement as HTMLElement).blur())
    })

    await ctx.check('the focus ring on a Settings choice, lit or not, stands 3:1 or more against what is under it (#1410)', async () => {
      // #1410 (2026-11-25): the ring was the accent, drawn on the lit choice's own accent fill, and
      // 2.99:1 on the panel
      for (const [v, from] of [['off', 'on'], ['on', 'off']]) {  // splash is off since the last check: lit, then not
        const b = row('splash').locator(`[data-value="${v}"]`)
        await row('splash').locator(`[data-value="${from}"]`).focus()
        await page.keyboard.press('ArrowRight')            // the arrows move the focus within the group, round
        const got = await b.evaluate(ringContrast)
        if (!got.visible || got.ratio < 3) throw new Error(`${v}: ${JSON.stringify(got)}`)
      }
      await page.evaluate(() => (document.activeElement as HTMLElement).blur())
    })

    await ctx.check('a Settings radio group is one Tab stop, its checked choice, and the arrows move the focus within it, picking nothing', async () => {
      // the web app's review (2026-11-26): 45 Tab stops, and arrows that did nothing in a radio group
      const got = await page.evaluate(() => [...document.querySelectorAll<HTMLElement>('.set-row[data-key="splash"] [role="radio"]')]
        .map(b => `${b.dataset.value}:${b.tabIndex}:${b.getAttribute('aria-checked')}`).join())
      if (got !== 'on:-1:false,off:0:true') throw new Error(got)
      await row('splash').locator('[data-value="off"]').focus()
      await page.keyboard.press('ArrowLeft')
      const at = await page.evaluate(() => (document.activeElement as HTMLElement).dataset.value)
      await page.keyboard.press('End')
      const end = await page.evaluate(() => (document.activeElement as HTMLElement).dataset.value)
      if (at !== 'on' || end !== 'off' || (await row('splash').locator('[aria-checked="true"]').getAttribute('data-value')) !== 'off')
        throw new Error(`${at} ${end}`)
      await page.evaluate(() => (document.activeElement as HTMLElement).blur())
    })

    await ctx.check('Settings opened while the computer is out of reach offers Try again, and draws its rows once the line is back, with no tab switch (#1412)', async () => {
      // #1412 (2026-11-25): opened before the line was back, as a phone waking, it said it
      // couldn't load until a tab switch. A page of its own: this one's rows are drawn already
      const p = await ctx.context.newPage()
      await p.addInitScript(() => {
        window.e2eDown = true
        const real = window.fetch
        window.fetch = (u: RequestInfo | URL, o?: RequestInit) => window.e2eDown && /^\/api\/(settings|state|stream)$/.test(new URL(String(u), location.href).pathname)
          ? Promise.reject(new TypeError('Failed to fetch')) : real(u, o)
      })
      try {
        await p.goto(base + '#settings')
        await until(async () => (await p.textContent('#settings-rows')).includes("Settings couldn't load: the computer can't be reached"))
        if (!(await p.locator('#settings-rows .set-retry').isVisible())) throw new Error('no Try again')
        await p.evaluate(() => { window.e2eDown = false })   // the stream's next try gets through
        await until(async () => (await p.locator('#settings-rows .set-card[data-group]').count()) > 0)
          .catch(async () => { throw new Error(await p.textContent('#settings-rows')) })
        if (await p.evaluate(() => document.body.dataset.view) !== 'settings') throw new Error('the view changed')
      } finally { await p.close() }
    })

    await ctx.check('"Other model…" opens a text input, Escape closes it, Enter sends the typed id; a note is a line beside its group\'s rows, an info row a line', async () => {
      let sent: any = null
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows: MOCK_ROWS, ts: 1 })
        sent = body
        const rows = MOCK_ROWS.map(x => x.key === sent.key ? { ...x, value: sent.value } : x)
        return answer(200, { ok: true, said: `English writing: API ${sent.value}`, rows })
      })
      await reshow()
      await until(async () => (await row('api-writing').count()) === 1)
      const gpu = await page.textContent('#settings-rows .set-card[data-group="gpu"]')
      const kinds = await page.locator('#settings-rows .set-card[data-group="gpu"] .set-row').evaluateAll((rs: HTMLElement[]) => rs.map(r => r.dataset.kind).join())
      if (!gpu.includes('No GPU model found') || kinds !== 'note,choice' || await row('media-images').locator('[role="radio"]').count() !== 2)
        throw new Error(`${gpu} [${kinds}]`)
      if (!(await row('api-connected').textContent()).includes('Connected: Provider')) throw new Error('no info line')
      // a `…` span is code, the backticks gone (the web app's review, 2026-11-26)
      const code = await row('api-connected').locator('p code').allTextContents()
      if (code.join() !== 'opencode auth login p' || (await row('api-connected').textContent()).includes('`')) throw new Error('code: ' + code.join())
      await fits(page.viewportSize().width)               // a select's long option stays inside (WebKit counted it past the view)
      const sel = row('api-writing').locator('select')
      const labels = await sel.locator('option').allTextContents()
      if (labels[labels.length - 1] !== 'Other model…') throw new Error(labels.join(' | '))
      if (await row('api-writing').locator('input[data-filter]').count()) throw new Error('a filter box above one model')  // past 12 only (#1617)
      await sel.selectOption({ label: 'Other model…' })
      const input = row('api-writing').locator('input[data-other]')
      await input.fill('p/typed')
      await input.press('Escape')                         // the row back: no input, the select on the row's value
      await until(async () => (await input.count()) === 0).catch(() => { throw new Error('Escape left the input open') })
      if ((await sel.inputValue()) !== '' || sent) throw new Error(`after Escape: ${JSON.stringify(await sel.inputValue())} ${JSON.stringify(sent)}`)
      await sel.selectOption({ label: 'Other model…' })
      await input.fill('prov/typed-model-1')
      if (sent) throw new Error('sent before Enter: ' + JSON.stringify(sent))
      await input.press('Enter')
      await until(() => sent !== null)
      if (JSON.stringify(sent) !== JSON.stringify({ key: 'api-writing', value: 'prov/typed-model-1' })) throw new Error(JSON.stringify(sent))
      await until(async () => (await toast()).includes('prov/typed-model-1'))
      await until(async () => (await sel.inputValue()) === 'prov/typed-model-1')
    })

    await ctx.check('an API model list holds every model, a group per provider after the ones in use, and a filter box narrows it by name, id or provider, the chosen one kept (#1617)', async () => {
      // #1617 (2026-11-27): a cap of 12 showed the owner DeepSeek and 11 Claude models of 111
      const m = (group: string, id: string, name: string) => ({ value: id, label: `${name} · ${group} (160K)`, says: `English writing uses ${id}.`, group })
      const many: SettingChoice[] = [m('In use', 'deepinfra/ds', 'DS'),
        ...'uvwxyz'.split('').map(c => m('Anthropic', `anthropic/c-${c}`, `Claude ${c}`)),
        ...'abcdef'.split('').map(c => m('DeepInfra', `deepinfra/m-${c}`, `Model ${c}`)),
        ...[2, 3, 4].map(n => m('xAI', `xai/grok-${n}`, `Grok ${n}`))]
      let rows: SettingRow[] = MOCK_ROWS.map(r => r.key === 'api-writing' ? { ...r, value: 'deepinfra/ds', choices: many } : r)
      let sent: any = null
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        sent = body
        rows = rows.map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: `English writing: API ${body.value}`, rows })
      })
      await reshow()
      await until(async () => (await row('api-writing').locator('select optgroup').count()) > 0)
      const sel = row('api-writing').locator('select'), filter = row('api-writing').locator('input[data-filter]')
      const groups = () => sel.locator('optgroup').evaluateAll((gs: HTMLOptGroupElement[]) => gs.map(g => `${g.label}:${g.children.length}`).join())
      const listed = () => sel.locator('option:not([disabled])').evaluateAll((os: HTMLOptionElement[]) => os.map(o => o.value === '\u0000other' ? 'other' : o.value).join())
      if (await groups() !== 'In use:1,Anthropic:6,DeepInfra:6,xAI:3') throw new Error(await groups())
      if ((await listed()).split(',').length !== 17) throw new Error(await listed())   // all 16, then Other model…
      if (await filter.count() !== 1) throw new Error('no filter box above 16 models')
      await fits(page.viewportSize().width)
      await filter.fill('grok')                            // by name: the chosen one stays, Other model… last
      await until(async () => await listed() === 'deepinfra/ds,xai/grok-2,xai/grok-3,xai/grok-4,other').catch(async () => { throw new Error('grok: ' + await listed()) })
      if (await groups() !== 'In use:1,xAI:3') throw new Error(await groups())
      await filter.fill('deepinfra m-b')                   // by provider and id, every word
      await until(async () => await listed() === 'deepinfra/ds,deepinfra/m-b,other').catch(async () => { throw new Error('m-b: ' + await listed()) })
      await filter.fill('nothing like it')
      await until(async () => (await sel.locator('option[disabled]').allTextContents()).includes('No model matches'))
      if (await sel.inputValue() !== 'deepinfra/ds') throw new Error('the chosen one lost: ' + await sel.inputValue())
      await filter.press('Escape')                         // the whole list back
      await until(async () => (await listed()).split(',').length === 17).catch(async () => { throw new Error('Escape: ' + await listed()) })
      await filter.fill('xai')
      await page.evaluate(() => dispatchEvent(new Event('focus')))  // a redraw (the rows read again): the box and its list kept
      await sleep(300)
      if (await filter.inputValue() !== 'xai' || await listed() !== 'deepinfra/ds,xai/grok-2,xai/grok-3,xai/grok-4,other') throw new Error('after a redraw: ' + await listed())
      await sel.selectOption('xai/grok-2')
      await until(() => sent !== null)
      if (JSON.stringify(sent) !== JSON.stringify({ key: 'api-writing', value: 'xai/grok-2' })) throw new Error(JSON.stringify(sent))
      await until(async () => (await sel.inputValue()) === 'xai/grok-2')
      if (await filter.inputValue() !== '' || (await listed()).split(',').length !== 17) throw new Error('the filter stayed after the pick: ' + await listed())
    })

    await ctx.check('a number row sends on Enter, and Off sends off; a choice needing the driver\'s help says it will offer to set it up where installs are asked, else that it will set it up (#1720)', async () => {
      const sent: any[] = []
      let setup = 'Offer to set it up, and install nothing without their yes.'   // settings.SETUP_ASK
      unmock()
      const help: SettingRow[] = [...MOCK_ROWS, { key: 'probe', group: 'experimental', label: 'Agent code navigation', kind: 'choice', value: 'off', other: false,
        says: 'Whole files.', choices: [{ value: 'off', label: 'Off (default)', says: 'Whole files.' }, { value: 'on', label: 'On (large files only)', says: 'probe.' }] }]
      mock(async (method: string, b: any) => {
        if (method !== 'POST') return answer(200, { rows: help, ts: 1 })
        sent.push(b)
        const rows = help.map(x => x.key === b.key ? { ...x, value: b.value === null ? null : b.key === 'cap' ? Number(b.value) : b.value } : x)
        return answer(200, { ok: true, rows, said: b.key === 'probe' ? "probe: on, not set up: probe isn't installed" : `day cap: ${b.value ?? 'off'}`,
          ...(b.key === 'probe' && b.value === 'on' ? { help: `It can't work yet. ${setup}` } : {}) })
      })
      await reshow()
      await until(async () => (await row('cap').count()) === 1)
      const units = await row('cap').locator('.set-unit').allTextContents()
      if (units.join() !== '$,/day') throw new Error('units: ' + units.join())
      const input = row('cap').locator('input')
      await input.fill('7.5')
      await input.press('Enter')
      await until(() => sent.length === 1)
      await row('cap').locator('.set-off').click()
      await until(() => sent.length === 2)
      await until(async () => (await row('cap').locator('.set-off').getAttribute('aria-pressed')) === 'true')
      await row('probe').locator('[data-value="on"]').click()
      await until(() => sent.length === 3)
      // named as the state names the driver (#1355): "Claude or OpenCode" with none known (#1339)
      await until(async () => /^Agent code navigation: On \(large files only\)\. (Claude|OpenCode|Claude or OpenCode) will offer to set it up\.$/.test(await toast()))
      if (JSON.stringify(sent) !== JSON.stringify([{ key: 'cap', value: '7.5' }, { key: 'cap', value: null }, { key: 'probe', value: 'on' }])) throw new Error(JSON.stringify(sent))
      // installs not asked (Asking first's normal, #1720): wb wrote settings.SETUP_DO, and the toast
      // says it will be set up, never offered
      setup = 'They turned it on: set it up now, and say what you did in one line.'
      await row('probe').locator('[data-value="off"]').click()
      await until(() => sent.length === 4)
      await row('probe').locator('[data-value="on"]').click()
      await until(() => sent.length === 5)
      await until(async () => /^Agent code navigation: On \(large files only\)\. (Claude|OpenCode|Claude or OpenCode) will set it up\.$/.test(await toast()))
    })

    await ctx.check('with no API provider one line stands for the API controls: a role reads its sentence alone, a hidden row is not drawn; its Ask link keeps what the box holds (#1563)', async () => {
      // the web app's review (2026-11-26): six API controls came before the line saying there was no provider
      const gpuOnly: SettingRow[] = [
        { key: 'role-significant', group: 'significant', label: 'Complex coding', kind: 'choice', value: 'gpu', other: false, fixed: true,
          says: 'Complex coding runs on this machine\'s GPU.', choices: [{ value: 'gpu', label: 'GPU' }, { value: 'api', label: 'API' }] },
        { key: 'gpu-only', group: 'shared', label: '', kind: 'note', text: 'Every role runs on your GPU. To add an API model: /connect in OpenCode, or ask Claude.' },
        { key: 'agents', group: 'shared', label: 'Agents', kind: 'choice', value: 'both', other: false, hidden: true, says: 'x',
          choices: [{ value: 'gpu', label: 'GPU' }, { value: 'both', label: 'Both' }] },
        ...MOCK_ROWS]
      unmock()
      mock(async (method: string) => method === 'POST' ? null : answer(200, { rows: gpuOnly, ts: 1 }))
      await reshow()
      await until(async () => (await row('gpu-only').count()) === 1)
      const got = await page.evaluate(() => ({
        role: document.querySelector('.set-row[data-key="role-significant"]')!.textContent,
        controls: document.querySelectorAll('.set-row[data-key="role-significant"] button, .set-row[data-key="role-significant"] select').length,
        agents: document.querySelectorAll('.set-row[data-key="agents"]').length }))
      if (got.role !== "Complex coding runs on this machine's GPU." || got.controls || got.agents) throw new Error(JSON.stringify(got))
      // the line's Ask link: the chat's box filled with what it is about, sent by the user, not by the tap
      const link = await row('gpu-only').locator('.set-ask').textContent()
      if (!/^Ask (Claude|OpenCode|Claude or OpenCode)$/.test(link)) throw new Error('link: ' + link)  // both named with none known (#1339)
      // a message typed before the tap stays, the request after it: it was replaced, its saved
      // draft with it (#1563, 2026-11-26; the rule of #958's audit: what the box holds is kept)
      await page.evaluate(() => { const i = document.getElementById('input') as HTMLTextAreaElement; i.value = 'my long message'; i.dispatchEvent(new Event('input')) })
      await row('gpu-only').locator('.set-ask').click()
      await until(() => page.evaluate(() => document.body.dataset.view === 'chat'))
      const box = await page.locator('#input').inputValue()
      if (!box.startsWith('my long message\n\nHelp me with Settings › Orchestrator and subagents: Every role runs on your GPU.')) throw new Error('box: ' + box)
      const kept = await page.evaluate(() => localStorage.getItem('wb-chat-draft'))
      if (kept !== JSON.stringify(box)) throw new Error('draft: ' + kept)
      if (!(await page.evaluate(() => document.activeElement === document.getElementById('input')))) throw new Error('the box not focused')
      await page.locator('#input').fill('')
    })

    await ctx.check('a role\'s API choice with no model opens its API model list under the row; a pick sends the model, then the role\'s API (#1558)', async () => {
      // #1558 (2026-11-26): the tap was refused with a terminal command, the list 2,000 px away under another card
      let roles: SettingRow[] = [
        { key: 'role-writing', group: 'writing', label: 'English writing', kind: 'choice', value: 'gpu', other: false, says: 'On the GPU.',
          choices: [{ value: 'gpu', label: 'GPU', says: 'On the GPU.' }, { value: 'api', label: 'API (pick its model)', says: 'Pick its API model first.', needs: 'api-writing' }] },
        ...MOCK_ROWS.map(r => r.key === 'api-writing' ? { ...r, group: 'writing', more: true } : r)]
      const posts: any[] = []
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows: roles, ts: 1 })
        posts.push(body)
        roles = roles.map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: `${body.key}: ${body.value}`, rows: roles })
      })
      await reshow()
      await until(async () => (await row('role-writing').count()) === 1)
      await row('role-writing').locator('[data-value="api"]').click()
      const pick = row('role-writing').locator('.set-pick select')
      await until(async () => (await pick.count()) === 1).catch(() => { throw new Error('no list under the row') })
      if (posts.length) throw new Error('sent on the tap: ' + JSON.stringify(posts))
      const labels = await pick.locator('option').allTextContents()
      if (labels[labels.length - 1] !== 'Other model…' || !labels.some((l: string) => l.startsWith('A model whose name runs long'))) throw new Error(labels.join(' | '))
      await pick.selectOption('prov/a')
      await until(() => posts.length === 2)
      if (JSON.stringify(posts) !== JSON.stringify([{ key: 'api-writing', value: 'prov/a' }, { key: 'role-writing', value: 'api' }])) throw new Error(JSON.stringify(posts))
      await until(async () => (await row('role-writing').locator('[aria-checked="true"]').getAttribute('data-value')) === 'api')
      if (await row('role-writing').locator('.set-pick').count()) throw new Error('the list stayed open')
    })

    await ctx.check('Runs on GPU shows only the GPU model, API only the API model, Both both, the GPU preferred (2026-12-04)', async () => {
      // the owner, 2026-12-04: "if i click GPU then it shows me my gpu models … if both is selected, it
      // should show both … gpu is the preferred and api the fallback"
      let roles: SettingRow[] = [
        { key: 'role-writing', group: 'writing', label: 'English writing', caption: 'Runs on', kind: 'choice', value: 'gpu', other: false, says: 'On the GPU.',
          choices: [{ value: 'gpu', label: 'GPU', says: 'On the GPU.' }, { value: 'api', label: 'API', says: 'Through the API.' },
            { value: 'both', label: 'Both', says: 'The GPU, its API model while the GPU is busy.' }] },
        { key: 'gpu-writing', group: 'writing', label: 'English writing GPU model', kind: 'choice', value: 'auto', other: false, on: ['gpu', 'both'],
          choices: [{ value: 'auto', label: 'Auto (default)' }, { value: 'm1', label: 'Model one' }] },
        { key: 'api-writing', group: 'writing', label: 'English writing API model', kind: 'choice', value: 'prov/a', other: true, on: ['api', 'both'],
          choices: [{ value: 'prov/a', label: 'A model' }] },
        ...MOCK_ROWS.filter(r => r.key !== 'api-writing')]
      const aside = (both: boolean) => roles.map(r => !both || !r.on ? { ...r, aside: undefined } :
        { ...r, aside: r.key.startsWith('gpu-') ? 'preferred' : 'when the GPU is busy' })
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows: roles, ts: 1 })
        roles = aside(body.value === 'both').map(x => x.key === body.key ? { ...x, value: body.value } : x)
        return answer(200, { ok: true, said: `${body.key}: ${body.value}`, rows: roles })
      })
      await reshow()
      await until(async () => (await row('role-writing').count()) === 1)
      const drawn = () => page.evaluate(() => [...document.querySelectorAll<HTMLElement>('#settings-rows .set-card[data-group="writing"] .set-row')]
        .map(r => r.dataset.key + (r.querySelector('.set-aside') ? '|' + r.querySelector('.set-aside')!.textContent : '')).join())
      if (await drawn() !== 'role-writing,gpu-writing') throw new Error('GPU: ' + await drawn())
      for (const [value, want] of [['api', 'role-writing,api-writing'], ['both', 'role-writing,gpu-writing|preferred,api-writing|when the GPU is busy'],
                                   ['gpu', 'role-writing,gpu-writing']]) {
        await row('role-writing').locator(`[data-value="${value}"]`).click()
        await until(async () => await drawn() === want).catch(async () => { throw new Error(`${value}: ` + await drawn()) })
      }
    })

    await ctx.check('a role that makes images shows What it does and its engine picker, and no GPU or API control (2026-12-04)', async () => {
      // the owner, 2026-12-04: "Art on VidLab" showed GPU | API, a GPU model picker and "No API model yet"
      const rows: SettingRow[] = [
        ...MOCK_ROWS,
        { key: 'does-art', group: 'art', label: 'Art does', caption: 'What it does', kind: 'choice', value: 'image', other: false,
          says: 'Makes images with Cloud art · paid, online.', pick: { image: 'cloud' },
          choices: [{ value: 'write', label: 'Writes' }, { value: 'image', label: 'Makes images' }] },
        { key: 'gen-art', group: 'art', label: 'Art generator', caption: 'Engine', kind: 'choice', value: 'image:cloud', other: false, only: 'image',
          choices: [{ value: 'none', label: 'Chat model (GPU or API)' }, { value: 'image:sketch', label: 'sketch', kind: 'image' },
            { value: 'image:cloud', label: 'Cloud art · paid, online', kind: 'image' }, { value: 'audio:boom', label: 'boom (sound effects)', kind: 'audio' }] },
        { key: 'role-art', group: 'art', label: 'Art', card: 'Art', kind: 'choice', value: 'gpu', other: false, hidden: true,
          choices: [{ value: 'gpu', label: 'GPU' }, { value: 'api', label: 'API' }] },
        { key: 'gpu-art', group: 'art', label: 'Art GPU model', kind: 'choice', value: 'auto', other: false, hidden: true, on: ['gpu', 'both'],
          choices: [{ value: 'auto', label: 'Auto (default)' }] },
        { key: 'api-art', group: 'art', label: 'Art API model', kind: 'choice', value: null, other: true, hidden: true, on: ['api', 'both'], says: 'No API model yet.',
          choices: [{ value: 'prov/a', label: 'A model' }] }]
      unmock()
      mock(async (method: string) => method === 'POST' ? null : answer(200, { rows, ts: 1 }))
      await reshow()
      await until(async () => (await row('gen-art').count()) === 1)
      const got = await page.evaluate(() => {
        const card = document.querySelector<HTMLElement>('#settings-rows .set-card[data-group="art"]')!
        return { title: card.querySelector('h3')?.textContent, keys: [...card.querySelectorAll<HTMLElement>('.set-row')].map(r => r.dataset.key).join(),
          labels: [...card.querySelectorAll('.set-label')].map(l => l.textContent).join(),
          engines: [...card.querySelectorAll<HTMLElement>('.set-row[data-key="gen-art"] [role="radio"], .set-row[data-key="gen-art"] option')].map(b => b.textContent).join(),
          text: card.textContent }
      })
      if (got.title !== 'Art' || got.keys !== 'does-art,gen-art' || got.labels !== 'What it does,Engine'
          || got.engines !== 'sketch,Cloud art · paid, online' || /GPU|No API model/.test(got.text!)) throw new Error(JSON.stringify(got))
    })

    await ctx.check('a generator role\'s Engine lists an online service\'s models under the service, filtered by name or service past eight, and a pick sends it (2026-12-04)', async () => {
      // 2026-12-04: a service's models are engines ("<service>/<model>"), hundreds of them: the user's own
      // engines first, then each service's under its name, with a filter box as the API model list has
      const svc = Array.from({ length: 9 }, (_, i) => ({ value: `image:pixelforge/m${i + 1}`, label: `Model ${i + 1} · PixelForge · $0.0${i + 1}`,
        kind: 'image', group: 'PixelForge', service: 'pixelforge' }))
      const rows: SettingRow[] = [
        ...MOCK_ROWS,
        { key: 'does-art', group: 'art', label: 'Art does', caption: 'What it does', kind: 'choice', value: 'image', other: false,
          says: 'Makes images with sketch.', pick: { image: 'sketch' }, choices: [{ value: 'write', label: 'Writes' }, { value: 'image', label: 'Makes images' }] },
        { key: 'gen-art', group: 'art', label: 'Art generator', caption: 'Engine', kind: 'choice', value: 'image:sketch', other: false, only: 'image',
          choices: [{ value: 'none', label: 'Chat model (GPU or API)' }, { value: 'image:sketch', label: 'sketch', kind: 'image' },
            { value: 'image:paint', label: 'paint', kind: 'image' }, ...svc, { value: 'audio:boom', label: 'boom (sound effects)', kind: 'audio' }] },
        { key: 'role-art', group: 'art', label: 'Art', card: 'Art', kind: 'choice', value: 'gpu', other: false, hidden: true,
          choices: [{ value: 'gpu', label: 'GPU' }, { value: 'api', label: 'API' }] }]
      const posts: any[] = []
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        posts.push(body)
        return answer(200, { ok: true, said: 'changed', rows })
      })
      await reshow()
      await until(async () => (await row('gen-art').count()) === 1)
      const look = () => row('gen-art').evaluate((r: HTMLElement) => ({
        filter: (r.querySelector('input.set-filter') as HTMLInputElement | null)?.placeholder ?? null,
        own: [...r.querySelectorAll('select > option')].map(o => o.textContent),
        groups: [...r.querySelectorAll('select > optgroup')].map(g => `${(g as HTMLOptGroupElement).label}:${g.querySelectorAll('option').length}`),
        first: r.querySelector('optgroup option')?.textContent }))
      const got = await look()
      // the role's kind alone (no audio engine), its own two, then the service's nine under its label
      if (got.filter !== 'Filter 11 models by name or service' || got.own.join() !== 'sketch,paint' || got.groups.join() !== 'PixelForge:9'
          || got.first !== 'Model 1 · PixelForge · $0.01') throw new Error(JSON.stringify(got))
      await row('gen-art').locator('input.set-filter').fill('model 7')
      await until(async () => (await look()).groups.join() === 'PixelForge:1').catch(async () => { throw new Error('the filter: ' + JSON.stringify(await look())) })
      await row('gen-art').locator('select').selectOption('image:pixelforge/m7')
      await until(() => posts.length === 1)
      if (posts[0].key !== 'gen-art' || posts[0].value !== 'image:pixelforge/m7') throw new Error(JSON.stringify(posts))
      unmock()
    })

    await ctx.check('a role of the user\'s own has its card after the built-ins\', by its label; Add a role waits for its required fields, makes the name from the label and posts the fields shown as one JSON string (#1625, 2026-12-04)', async () => {
      const rows: SettingRow[] = [
        ...MOCK_ROWS,
        { key: 'role-docs-fr', group: 'docs-fr', label: 'French docs', card: 'French docs', caption: 'Runs on', kind: 'choice', value: 'gpu', other: false,
          says: 'On the GPU.', choices: [{ value: 'gpu', label: 'GPU', says: 'On the GPU.' }, { value: 'api', label: 'API', says: 'On API.' }] },
        { key: 'add-role', group: 'addrole', label: 'Add a role', kind: 'form', text: 'A role of your own.',
          fields: [{ name: 'label', label: 'Label', kind: 'text' }, { name: 'about', label: 'Used for', kind: 'text' },
            { name: 'name', label: 'Its name', kind: 'text', optional: true, from: 'label', pattern: '^[a-z][a-z0-9-]{1,23}$', rule: '2 to 24 lowercase letters',
              taken: ['docs-fr', 'significant', 'auto'] },
            { name: 'does', label: 'What it does', kind: 'choice', value: 'write', choices: [{ value: 'write', label: 'Writes' }, { value: 'image', label: 'Makes images' }] },
            { name: 'via', label: 'Runs on', kind: 'choice', optional: true, value: 'gpu', when: { does: ['write'] },
              choices: [{ value: 'gpu', label: 'GPU' }, { value: 'api', label: 'API' }, { value: 'both', label: 'Both' }] },
            { name: 'gpu', label: 'GPU model', kind: 'select', optional: true, value: 'auto', when: { does: ['write'], via: ['gpu', 'both'] },
              choices: [{ value: 'auto', label: 'Auto (default)' }, { value: 'm1', label: 'Model one' }] },
            { name: 'api', label: 'API model', kind: 'select', when: { does: ['write'], via: ['api', 'both'] }, choices: [{ value: 'prov/a', label: 'A model' }] },
            { name: 'engine-image', label: 'Engine', kind: 'select', value: 'sketch', when: { does: ['image'] }, choices: [{ value: 'sketch', label: 'sketch' }] }],
          choices: [{ value: 'add', label: 'Add' }] }]
      const posts: any[] = []
      unmock()
      mock(async (method: string, body: any) => {
        if (method !== 'POST') return answer(200, { rows, ts: 1 })
        posts.push(body)
        return answer(200, { ok: true, said: 'changed', rows })
      })
      await reshow()
      await until(async () => (await row('role-docs-fr').count()) === 1)
      const cards = await page.locator('#settings-rows .set-card').evaluateAll((cs: Element[]) => cs.map(c => (c as HTMLElement).dataset.group))
      // Add a role closed: a button after the role cards, never a card among them (the owner, 2026-12-04)
      if (cards.indexOf('docs-fr') !== cards.indexOf('writing') + 1 || cards.includes('addrole')) throw new Error(cards.join(' '))
      const title = await page.locator('#settings-rows .set-card[data-group="docs-fr"] h3').textContent()
      if (title !== 'French docs') throw new Error(String(title))
      const opener = page.locator('#settings-rows .set-section[data-section="roles"] button.set-add-role')
      await opener.click()
      await until(async () => (await row('add-role').count()) === 1)
      // the form in the button's place, after the role cards, its first field focused; Cancel closes it, its fields dropped
      const placed = await page.evaluate(() => ({ focus: (document.activeElement as HTMLElement | null)?.dataset.field,
        after: !!document.querySelector('#settings-rows .set-section[data-section="roles"] > .cards + .set-addrole > .set-card[data-group="addrole"]'),
        button: !!document.querySelector('.set-add-role') }))
      if (placed.focus !== 'label' || !placed.after || placed.button) throw new Error('opened: ' + JSON.stringify(placed))
      await row('add-role').locator('[data-field="label"]').fill('Dropped')
      await row('add-role').locator('button.set-cancel').click()
      await until(async () => (await row('add-role').count()) === 0 && (await opener.count()) === 1)
      await until(() => page.evaluate(() => !!document.activeElement?.classList.contains('set-add-role')))
      await opener.click()
      await until(async () => (await row('add-role').count()) === 1)
      if (await row('add-role').locator('[data-field="label"]').inputValue() !== '') throw new Error('Cancel kept the label')
      // open through a live redraw while typing
      const before = posts.length
      await row('add-role').locator('[data-field="label"]').fill('Do')
      await page.evaluate(() => dispatchEvent(new Event('focus')))
      await sleep(800)
      if (await row('add-role').count() !== 1 || await row('add-role').locator('[data-field="label"]').inputValue() !== 'Do' || posts.length !== before)
        throw new Error('a redraw closed the form or lost its text')
      await row('add-role').locator('[data-field="label"]').fill('')
      const form = row('add-role')
      const add = form.locator('button.plain').first()   // Add, then Cancel (2026-12-04)
      const state = () => form.evaluate((f: HTMLElement) => ({
        add: (f.querySelector('button.plain') as HTMLButtonElement).disabled,
        // what it waits for, named under it, and drawn as waiting (the UX review, 2026-12-04: it looked
        // and clicked as enabled, and said nothing)
        waits: (f.querySelector('.set-waits') as HTMLElement).hidden ? '' : f.querySelector('.set-waits')!.textContent,
        dim: getComputedStyle(f.querySelector('button.plain')!).opacity !== '1',
        name: f.querySelector('.set-name code')?.textContent,
        shown: [...f.querySelectorAll<HTMLElement>('.set-field')].filter(l => !l.hidden).map(l => l.querySelector('[data-field]')!.getAttribute('data-field')).join(),
        optional: [...f.querySelectorAll<HTMLElement>('.set-field > span')].map(s => s.textContent).filter(t => t!.endsWith('(optional)')).join() }))
      let s = await state()
      // the required two first and the Add button waiting for them; the side's own fields say "(optional)"
      if (!s.add || s.shown !== 'label,about,does,via,gpu' || s.optional !== 'Its name (optional),Runs on (optional),GPU model (optional)'
          || s.waits !== 'Needed first: Label, Used for.' || !s.dim) throw new Error(JSON.stringify(s))
      await form.locator('[data-field="label"]').fill('Docs (fr)')
      s = await state()
      if (!s.add || s.name !== 'docs-fr-2' || s.waits !== 'Needed first: Used for.') throw new Error('label alone: ' + JSON.stringify(s))  // docs-fr taken: routes.name_from's -2
      await form.locator('[data-field="about"]').fill('French docs')
      s = await state()
      if (s.add || s.waits || s.dim) throw new Error('Add still waits with both given: ' + JSON.stringify(s))
      await form.locator('[data-field="via"][data-value="api"]').click()
      s = await state()
      if (!s.add || s.shown !== 'label,about,does,via,api' || s.waits !== 'Needed first: API model.') throw new Error('API with no model: ' + JSON.stringify(s))
      await form.locator('select[data-field="api"]').selectOption('prov/a')
      if ((await state()).add) throw new Error('Add waits with its API model picked')
      // its name changed: a refused one says the rule, nothing sent
      await form.locator('[data-field="name-change"]').click()
      await form.locator('input[data-field="name"]').fill('Bad Name')
      await add.click()
      if (posts.length || !(await form.locator('.set-note').isVisible())) throw new Error('a bad name was sent, or unsaid')
      await form.locator('input[data-field="name"]').fill('tests')
      await add.click()
      await until(() => posts.length === 1)
      if (posts[0].key !== 'add-role' || JSON.stringify(JSON.parse(posts[0].value)) !==
          JSON.stringify({ label: 'Docs (fr)', about: 'French docs', name: 'tests', does: 'write', via: 'api', api: 'prov/a' })) throw new Error(JSON.stringify(posts))
      // sent: the form closed, its draft gone, the button back with the focus; opened again it is empty, and
      // Makes images shows its engine, needed, and nothing of the side
      await until(async () => (await form.count()) === 0 && (await opener.count()) === 1)
      // its toast by the row's label, never the fields' JSON (2026-12-04)
      await until(async () => (await toast()) === 'Add a role: done.').catch(async () => { throw new Error('toast: ' + await toast()) })
      await opener.click()
      await until(async () => (await form.locator('input[data-field="label"]').count()) === 1)
      if (await form.locator('input[data-field="label"]').inputValue() !== '') throw new Error('the sent label kept')
      await form.locator('[data-field="does"][data-value="image"]').click()
      s = await state()
      if (s.shown !== 'label,about,does,engine-image' || !s.add) throw new Error('Makes images: ' + JSON.stringify(s))
    })

    await ctx.check('Add a role: a filter typed in one engine list stays in that list alone, and keeps the focus through a redraw (2026-12-04)', async () => {
      // the correctness review (2026-12-04): every filter box in the form was keyed by the row, so a live
      // redraw put the engine filter's text in the API model's and the video engine's too, and gave the
      // focus to the first of them, hidden
      const many = (n: number, at: string, svc = '') => Array.from({ length: n }, (_, i) => ({ value: `${at}${i + 1}`, label: `Model ${i + 1}`,
        ...(svc ? { group: 'PixelForge', service: svc } : { group: 'Prov' }) }))
      const rows: SettingRow[] = [
        ...MOCK_ROWS,
        { key: 'add-role', group: 'addrole', label: 'Add a role', kind: 'form', text: 'A role of your own.',
          fields: [{ name: 'label', label: 'Label', kind: 'text' }, { name: 'about', label: 'Used for', kind: 'text' },
            { name: 'does', label: 'What it does', kind: 'choice', value: 'write',
              choices: [{ value: 'write', label: 'Writes' }, { value: 'image', label: 'Makes images' }, { value: 'video', label: 'Makes video' }] },
            { name: 'via', label: 'Runs on', kind: 'choice', optional: true, value: 'api', when: { does: ['write'] },
              choices: [{ value: 'gpu', label: 'GPU' }, { value: 'api', label: 'API' }] },
            { name: 'api', label: 'API model', kind: 'select', when: { does: ['write'], via: ['api'] }, choices: many(13, 'prov/m') },
            { name: 'engine-image', label: 'Engine', kind: 'select', value: '', when: { does: ['image'] }, choices: many(9, 'pixelforge/i', 'pixelforge') },
            { name: 'engine-video', label: 'Engine', kind: 'select', value: '', when: { does: ['video'] }, choices: many(9, 'pixelforge/v', 'pixelforge') }],
          choices: [{ value: 'add', label: 'Add' }] }]
      let reads = 0
      unmock()
      mock(async (method: string) => { if (method !== 'POST') { reads++; return answer(200, { rows, ts: 1 }) } return answer(200, { ok: true, said: 'changed', rows }) })
      await reshow()
      const opener = page.locator('#settings-rows button.set-add-role')
      await until(async () => (await row('add-role').count()) + (await opener.count()) > 0)
      if (await row('add-role').count() === 0) await opener.click()  // the button after the role cards (2026-12-04)
      await until(async () => (await row('add-role').count()) === 1)
      const form = row('add-role')
      await form.locator('[data-field="does"][data-value="image"]').click()
      const box = form.locator('input.set-filter[data-field="engine-image"]')
      await box.fill('model 7')
      const before = reads
      await page.evaluate(() => dispatchEvent(new Event('focus')))  // a live read: settings.ts loads and draws again
      await until(() => reads > before)
      const got = () => form.evaluate((f: HTMLElement) => ({
        boxes: Object.fromEntries([...f.querySelectorAll<HTMLInputElement>('input.set-filter')].map(i => [i.dataset.field, i.value])),
        focus: (document.activeElement as HTMLElement | null)?.dataset.field ?? null }))
      await until(async () => { const g = await got(); return g.focus === 'engine-image' && g.boxes['engine-image'] === 'model 7' })
        .catch(async () => { throw new Error(JSON.stringify(await got())) })
      const g = await got()
      if (g.boxes['api'] !== '' || g.boxes['engine-video'] !== '') throw new Error('the filter spread: ' + JSON.stringify(g))
      unmock()
    })

    await ctx.check('Add a role: Cancel drops a refusal with the fields, so the form opened again is empty and unrefused (the review, 2026-12-04)', async () => {
      // the review (2026-12-04): a refused add's line stayed under the empty form Cancel and + Add a role gave back
      const rows: SettingRow[] = [
        ...MOCK_ROWS,
        { key: 'add-role', group: 'addrole', label: 'Add a role', kind: 'form', text: 'A role of your own.',
          fields: [{ name: 'label', label: 'Label', kind: 'text' }, { name: 'about', label: 'Used for', kind: 'text' },
            { name: 'does', label: 'What it does', kind: 'choice', value: 'write', choices: [{ value: 'write', label: 'Writes' }] }],
          choices: [{ value: 'add', label: 'Add' }] }]
      unmock()
      mock(async (method: string) => method !== 'POST' ? answer(200, { rows, ts: 1 })
        : answer(200, { ok: false, error: 'wb: that role is taken', rows }))
      await reshow()
      const opener = page.locator('#settings-rows button.set-add-role')
      await until(async () => (await row('add-role').count()) + (await opener.count()) > 0)
      if (await row('add-role').count() === 0) await opener.click()
      await until(async () => (await row('add-role').count()) === 1)
      await row('add-role').locator('[data-field="label"]').fill('Docs')
      await row('add-role').locator('[data-field="about"]').fill('The docs')
      await row('add-role').locator('button.plain').first().click()
      await until(async () => (await row('add-role').locator('.set-refused').count()) === 1)
      await row('add-role').locator('button.set-cancel').click()
      await until(async () => (await row('add-role').count()) === 0 && (await opener.count()) === 1)
      await opener.click()
      await until(async () => (await row('add-role').count()) === 1)
      const left = await row('add-role').locator('.set-refused').count()
      if (left || await row('add-role').locator('[data-field="label"]').inputValue() !== '') throw new Error(`reopened with ${left} refusal(s) or its label`)
      // the open form keeps the button's dashed edge: never one more role card (the review, 2026-12-04)
      const edge = await page.locator('#settings-rows .set-card[data-group="addrole"]').evaluate((c: HTMLElement) => getComputedStyle(c).borderTopStyle)
      if (edge !== 'dashed') throw new Error('the open form\'s edge: ' + edge)
      unmock()
    })

    await ctx.check('the toast hides by its look, never display:none, lasts 60 ms a character (3.5 s at least), and waits while hovered', async () => {
      // the web app's review (2026-11-26): a live region that starts display:none is missed by some
      // screen readers, and a 236-character refusal went in 3.5 s (#1563)
      const got = await page.evaluate(async () => {
        const t = document.getElementById('toast')!, wait = (ms: number) => new Promise(r => setTimeout(r, ms))
        WB.toast('x'.repeat(100))                          // 6 s
        await wait(4500)
        const long = t.classList.contains('on')
        await wait(2500)
        const gone = !t.classList.contains('on') && getComputedStyle(t).display !== 'none' && getComputedStyle(t).visibility !== 'hidden'
        WB.toast('Short.')
        t.dispatchEvent(new MouseEvent('mouseenter'))
        await wait(4000)
        const held = t.classList.contains('on')
        t.dispatchEvent(new MouseEvent('mouseleave'))
        await wait(4000)
        return { long, gone, held, after: t.classList.contains('on') }
      })
      if (JSON.stringify(got) !== JSON.stringify({ long: true, gone: true, held: true, after: false })) throw new Error(JSON.stringify(got))
    })

    await ctx.check('the power groups are folded cards with a line of their state, closed on a phone and open wider, each one\'s state kept on this device', async () => {
      // the web app's review (2026-11-26): Settings ran 6 to 8 phone screens, Notifications 5,000 px down
      unmock()
      mock(async (method: string) => method === 'POST' ? null : answer(200, { rows: MOCK_ROWS.map(r => r.key === 'api-connected' ? { ...r, brief: 'Provider' } : r), ts: 1 }))
      await page.evaluate(() => { try { localStorage.removeItem('wb-settings-open') } catch {} })
      try {
        await reshow()
        await until(async () => (await page.locator('#settings-rows details.set-card[data-group="gpu"]').count()) === 1)
        const got = () => page.evaluate(() => Object.fromEntries([...document.querySelectorAll<HTMLDetailsElement>('#settings-rows details.set-card')]
          .map(d => [d.dataset.group, `${d.open}|${d.querySelector('.set-sum') ? d.querySelector('.set-sum')!.textContent : ''}`])))
        const first = await got()
        const wide = await page.evaluate(() => innerWidth > 600)
        // a section of one card named as it (Terminal) is drawn open with no title of its own: its heading says it (2026-12-04)
        if (first.gpu !== `${wide}|Image generation: Off` || first.api !== `${wide}|Provider` || 'shared' in first || 'terminal' in first
            || first.changes?.startsWith('true'))  // Recent changes closed until opened
          throw new Error(JSON.stringify(first))
        await page.locator('#settings-rows details.set-card[data-group="gpu"] > summary').click()
        await reshow()
        await until(async () => (await got()).gpu === `${!wide}|Image generation: Off`)
          .catch(async () => { throw new Error(JSON.stringify(await got())) })
        if ((await got()).api !== `${wide}|Provider`) throw new Error('another card moved: ' + JSON.stringify(await got()))
      } finally { await openAll() }
    })

    await ctx.check(desktop ? 'the view lays out at 1280 px, two columns of cards, and at 390 px, one, nothing past its edge'
                            : 'the view lays out at the phone\'s width, one column of cards, nothing past its edge', async () => {
      unmock()
      await reshow()                                       // the machine's own rows, or the stand-in's
      await until(async () => (await page.locator('#settings-rows .set-card[data-group]').count()) > 0)
      const vp = page.viewportSize()
      if (desktop) {
        if ((await fits(1280)).cols !== 2) throw new Error('not two columns at 1280')
        await page.setViewportSize({ width: 390, height: 844 })
        try {
          await until(async () => await page.evaluate(() => innerWidth) === 390)
          if ((await fits(390)).cols !== 1) throw new Error('not one column at 390')
        } finally { await page.setViewportSize(vp) }
      } else if ((await fits(vp.width)).cols !== 1) throw new Error('not one column on a phone')
    })
  } finally {
    handlers.length = 0
    await page.evaluate(() => { if (window.__wbFetch) { window.fetch = window.__wbFetch; delete window.__wbFetch } })
  }
}
