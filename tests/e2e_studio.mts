// The Studio view's checks in a real browser (the UX panel's spec, 2026-12-02). e2e_chat.mts calls
// check(page, ctx) once per device, on a page with the key and the server up (E2eCtx, as
// e2e_settings.mts says): the view's layout, its pointer to Asking first (Settings' since the
// owner-approved review, 2026-12-04), a Save of How you work, and a Save over a page Claude
// changed meanwhile (the clash: both texts kept, the user picks). The page is written through the
// server's POST /api/settings, so `wb studio page` runs for real on this run's WB_STUDIO.
import { execFileSync } from 'node:child_process'
import { existsSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { sections } from './e2e_sections.mts'

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..')

export async function check(page: any, ctx: E2eCtx) {
  const { env, until, goTo, desktop, check } = ctx
  // each run's own lines: the devices share one server and one page, and the iPhone's line found by
  // the Pixel's check read as its own Save going through
  const who = `${ctx.engine}, ${ctx.device || 'desktop'}`
  const py = (code: string) => execFileSync(process.env.PYTHON || 'python3', ['-c', code], { cwd: ROOT, env, encoding: 'utf8' })
  const saved = () => JSON.parse(py('import json; from workbench import studio; print(json.dumps(studio.page()))')) as [string, string]
  // Claude's change, as the driver makes one: `wb studio page` from the version it read
  const claudeWrites = (text: string) => execFileSync(join(ROOT, 'bin', 'wb'), ['studio', 'page', '--set-file', '-', '--base', saved()[1]],
    { env: { ...env, CLAUDECODE: '1' }, input: text, encoding: 'utf8' })
  const toast = () => page.evaluate(() => { const t = document.getElementById('toast')!; return t.classList.contains('on') ? t.textContent : '' })
  const pageCard = '#studio-body .sd-card[data-card="page"]'
  // the phone edits in a sheet over the view, the desktop in the card's own box
  const box = desktop ? `${pageCard} .sd-text` : '.sd-sheet-text'
  const saveBtn = desktop ? `${pageCard} .sd-save` : '.sd-sheet-save'
  const startEdit = async () => {
    if (desktop) return
    if (!(await page.locator(pageCard).evaluate((d: HTMLDetailsElement) => d.open))) await page.click(`${pageCard} > summary`)
    await page.click(`${pageCard} .sd-edit`)
    await until(async () => await page.locator('.sd-sheet').isVisible())
  }
  const type = async (more: string) => {
    await page.click(box)
    await page.keyboard.press('Control+End')
    await page.keyboard.type(more)
  }

  await check(desktop ? 'Studio: one column of cards under their sections, How you work and the notes under Your preferences, what Claude can use under Tools; Asking first is a pointer to Settings'
                      : 'Studio on a phone: one column of folded cards under their sections, How you work before what Claude can use; Asking first is a pointer to Settings', async () => {
    await page.evaluate(() => { try { localStorage.removeItem('wb-studio-draft'); localStorage.removeItem('wb-studio-open') } catch {} })
    await goTo('studio')
    await until(async () => await page.locator(pageCard).isVisible())
    const got = await page.evaluate(() => {
      const cards = [...document.querySelectorAll<HTMLElement>('#studio-body .sd-card')].filter(c => c.getClientRects().length)  // shown: a card or its section hidden is none
      return { cards: cards.map(c => c.dataset.card), lefts: cards.map(c => Math.round(c.getBoundingClientRect().left)),
        homes: cards.map(c => c.closest<HTMLElement>('.set-section')?.dataset.section),
        open: cards.map(c => (c as HTMLDetailsElement).open), w: innerWidth, scroll: document.documentElement.scrollWidth,
        fixed: !!document.querySelector('#studio-body .sd-asks'), intro: document.querySelector('#studio-body .sd-intro')?.textContent || '' }
    })
    // the owner-approved Studio vs Settings review (2026-12-04): Asking first and the paid limit are
    // Settings' (a choice from a set, a number); Studio holds what the driver finds and learns
    if (got.fixed || got.cards.includes('asking') || await page.locator('#studio-body input[type="number"], #studio-body [role="switch"]').count())
      throw new Error('Asking first in Studio: ' + JSON.stringify(got))
    if (!got.intro.endsWith('as it finds your tools and learns what you want.')) throw new Error('the opening line: ' + got.intro)
    // the owner, 2026-12-02: Claude keeps How you work as it learns the user, no yes asked, and says so
    const hint = await page.evaluate(() => document.querySelector('#studio-body .sd-hint')?.textContent || '')
    if (!hint.includes('adds what it learns, telling you each change') || /only you change it|unless you ask/.test(hint))
      throw new Error('who keeps How you work: ' + JSON.stringify({ hint }))
    if (got.scroll > got.w) throw new Error('the page scrolls sideways: ' + JSON.stringify(got))
    // the sections (sections.ts, the owner, 2026-12-04): one column at every width, a card's section by what it is
    const home = (c: string) => got.homes[got.cards.indexOf(c)]
    if (new Set(got.lefts).size !== 1 || got.cards.indexOf('page') > got.cards.indexOf('found')) throw new Error('the column: ' + JSON.stringify(got))
    if (home('page') !== 'you' || home('notes') !== 'you' || home('found') !== 'tools') throw new Error('the sections: ' + JSON.stringify(got))
    if (!desktop && got.open.some(Boolean)) throw new Error('a card open on a phone\'s first look: ' + JSON.stringify(got))
  })

  await check('Studio: the bar lists Your preferences and Tools on this computer, each heading with its line, and a click brings it into view (2026-12-04)', async () => {
    await sections(page, ctx, 'studio', ['you', 'tools'])
  })

  await check('How you work points at Asking first in Settings, and its button opens that card there', async () => {
    if (!(await page.locator(pageCard).evaluate((d: HTMLDetailsElement) => d.open))) await page.click(`${pageCard} > summary`)
    const said = await page.locator(`${pageCard} .sd-asking`).textContent()
    if (said !== 'When to ask you before acting is set in Settings; your rules for it go in this text under an Asking heading.') throw new Error('the pointer: ' + said)
    await page.click(`${pageCard} .sd-asking-open`)
    const card = '#settings-rows .set-card[data-group="asking"]'
    await until(async () => await page.locator(card).isVisible())
    await until(async () => await page.locator(card).evaluate((d: HTMLDetailsElement) => d.open))
    await goTo('studio')
  })

  await check('a Save of How you work writes the page through wb studio page, and says so', async () => {
    await startEdit()
    const line = `Sprites are 32x32 (${who}).`
    await type('\n' + line)
    await page.click(saveBtn)
    await until(async () => saved()[0].includes(line))
    await until(async () => (await toast()) === 'How you work saved.')
    if (!desktop) await until(async () => !(await page.locator('.sd-sheet').isVisible()))
    const draft = await page.evaluate(() => { try { return localStorage.getItem('wb-studio-draft') } catch { return null } })
    if (draft) throw new Error('a draft kept after its Save: ' + draft)
  })

  await check('what is typed while a Save is out stays, a draft over the version it saved, and the next Save writes it', async () => {
    // the PR B review (2026-12-02): the Save's answer put the saved text back over what came after the press
    await startEdit()
    const first = `Palettes are 16 colours (${who}).`, later = ` Loops are 8 bars (${who}).`
    await type('\n' + first)
    // the Save's answer held back a second and a half in the page's own fetch (a page route sees no
    // request a service worker makes), so the typing lands while it is out on every device
    await page.evaluate(() => {
      const w = window as any, real = w.fetch
      w.__wbAnswered = false
      w.fetch = async (url: RequestInfo | URL, init: RequestInit = {}) => {
        const res = await real(url, init)
        if (new URL(String(url), location.href).pathname === '/api/settings' && (init.method || 'GET').toUpperCase() === 'POST') {
          w.fetch = real
          await new Promise(r => setTimeout(r, 1500))
          w.__wbAnswered = true
        }
        return res
      }
    })
    await page.click(saveBtn)
    await page.locator(box).evaluate((t: HTMLTextAreaElement) => { t.focus(); t.setSelectionRange(t.value.length, t.value.length) })
    await page.keyboard.type(later)
    await until(() => page.evaluate(() => (window as any).__wbAnswered))
    await until(async () => (await page.locator(saveBtn).textContent()) !== 'Saving…')    // the page has read the answer
    if (!saved()[0].includes(first)) throw new Error('the first Save didn\'t write: ' + JSON.stringify(saved()[0].slice(-80)))
    const kept = await page.locator(box).inputValue()
    if (!kept.includes(later)) throw new Error('lost what came after the press: ' + JSON.stringify(kept.slice(-80)))
    const draft = await page.evaluate(() => { try { return localStorage.getItem('wb-studio-draft') } catch { return null } })
    if (!draft || !draft.includes(later)) throw new Error('no draft kept of it: ' + draft)
    if (saved()[0].includes(later)) throw new Error('the later typing was saved by the first Save')
    await page.click(saveBtn)
    await until(async () => saved()[0].includes(first + later))
    if (!desktop) await until(async () => !(await page.locator('.sd-sheet').isVisible()))
  })

  await check('a Save over a page Claude changed meanwhile keeps both: the switch shows the saved one, and Save yours over it wins', async () => {
    await startEdit()
    const mine = `My line (${who}).`
    await type('\n' + mine)
    const theirs = `Claude's line (${who}).`
    claudeWrites(saved()[0] + theirs + '\n')
    await page.click(saveBtn)
    await until(async () => await page.locator('.sd-clash-box').first().isVisible())
    if (saved()[0].includes(mine)) throw new Error('the clashing Save wrote over Claude\'s change')
    if (!(await page.locator(saveBtn).isDisabled())) throw new Error('a plain Save left on during the clash')
    await page.locator('.sd-seg [role=radio]').nth(1).click()           // Saved now: Claude's line, marked added
    await until(async () => (await page.locator('.sd-saved .sd-add').allTextContents()).some((t: string) => t.includes(theirs)))
    await page.locator('.sd-clash-box button', { hasText: 'Save yours over it' }).first().click()
    await until(async () => saved()[0].includes(mine))
    await until(async () => !(await page.locator('.sd-clash-box').count()))
    if (saved()[0].includes(theirs)) throw new Error('Save yours over it kept Claude\'s line: yours was written from before it')
  })

  await check('Claude\'s own change to How you work, made with no yes asked, is toasted with its line counts and the card says Changed by Claude', async () => {
    // the owner, 2026-12-02: the driver keeps the page as it learns the user, so the toast and the
    // card's line are how the user sees each change it made
    await until(async () => !(await toast()))                          // the last check's toast gone first
    claudeWrites(saved()[0] + `Claude learned this (${who}).\n`)
    // +1 −1 when the page's last line had no newline: wb counts that line as changed
    await until(async () => /^Claude changed How you work \(\+1 −[01] lines?\)\.$/.test(await toast()), 30000)
      .catch(async () => { throw new Error('toast: ' + await toast()) })
    await until(async () => ((await page.textContent(`${pageCard} .sd-changed`)) || '').startsWith('Changed by Claude'), 30000)
  })

  const notesCard = '#studio-body .sd-card[data-card="notes"]', foundCard = '#studio-body .sd-card[data-card="found"]'
  const opened = async (card: string) => {
    if (!(await page.locator(card).evaluate((d: HTMLDetailsElement) => d.open))) await page.click(`${card} > summary`)
  }
  const wbNotes = () => py('from workbench import cli; print("\\n".join(cli._notes()))')

  await check('the notes card lists wb notes, the answers to offers sessions in workbench mode read, each with a Drop that removes it from wb notes (#1751)', async () => {
    // the owner-approved Studio vs Settings review (2026-12-04): Asking's offers answers went to wb notes, which no page showed
    const mine = `Offers: schedules: no (${who}).`
    execFileSync(join(ROOT, 'bin', 'wb'), ['notes', 'add', mine], { env, encoding: 'utf8' })
    await goTo('chat'); await goTo('studio')                           // shown again: read again
    const line = page.locator(`${notesCard} .sd-yours li`, { hasText: mine })
    await until(async () => await line.count() === 1)
    await opened(notesCard)
    if (await page.locator(`${notesCard} .sd-notes-head`).first().textContent() !== 'From you')
      throw new Error('the standing notes\' heading: ' + await page.locator(`${notesCard} .sd-notes-head`).allTextContents())
    await line.locator('.sd-drop').click()
    await until(() => !wbNotes().includes(mine))
    await until(async () => await line.count() === 0)
  })

  await check('what Claude can use marks the default engine Settings › Studio and media has, and the mark opens that row (#1751)', async () => {
    const images = env.WB_IMAGES!, found = join(env.WB_HOME!, 'studio', 'found.json')
    const before = existsSync(found) ? readFileSync(found, 'utf8') : null
    writeFileSync(images, JSON.stringify({ sketch: { command: 'true {out}' }, paint: { command: 'true {out}' }, default: 'paint' }))
    py(`from workbench import store, studio; studio.state_dir().mkdir(parents=True, exist_ok=True); store.write_json(studio.found_path(), {"v": 1, "ts": store.now(), "who": "Claude", "where": "terminal", "cwd": "/p", "sees_images": True, "counts": {"apps": 0, "connected": 0, "commands": 0, "generators": 2, "howtos": 0}, "items": [{"name": n, "group": "pictures", "how": ["generator"], "new": False} for n in ("paint", "sketch")], "howtos_other": 0, "recipes": []})`)
    try {
      await goTo('chat'); await goTo('studio')
      const mark = page.locator(`${foundCard} .sd-default`)
      await until(async () => await mark.count() === 1)
      await opened(foundCard)
      const at = await mark.evaluate((b: HTMLElement) => ({ name: b.closest('.sd-item')?.querySelector('.sd-name')?.textContent, text: b.textContent, key: b.dataset.key }))
      if (at.name !== 'paint' || at.text !== 'default image engine' || at.key !== 'media-image') throw new Error('the mark: ' + JSON.stringify(at))
      await mark.click()
      await until(() => page.evaluate(() => document.body.dataset.view === 'settings'))
      await until(() => page.evaluate(() => !!document.activeElement?.closest('#settings-rows .set-row[data-key="media-image"]')), 30000)
        .catch(async () => { throw new Error('focus: ' + await page.evaluate(() => document.activeElement?.outerHTML.slice(0, 120))) })
    } finally {
      rmSync(images, { force: true })
      if (before === null) rmSync(found, { force: true }); else writeFileSync(found, before)
    }
  })

  await check('Studio: the online services found are a section of their own, listed in the bar, never a group of what Claude can use (2026-12-04)', async () => {
    // the owner, 2026-12-04: the online services a category apart from the local tools
    const found = join(env.WB_HOME!, 'studio', 'found.json')
    const before = existsSync(found) ? readFileSync(found, 'utf8') : null
    py(`from workbench import store, studio; studio.state_dir().mkdir(parents=True, exist_ok=True); store.write_json(studio.found_path(), {"v": 1, "ts": store.now(), "who": "Claude", "where": "terminal", "cwd": "/p", "sees_images": True, "counts": {"apps": 0, "connected": 0, "commands": 1, "generators": 0, "howtos": 0, "services": 1}, "items": [{"name": "ffmpeg", "group": "video", "how": ["command"], "new": False}, {"name": "pixelforge", "label": "PixelForge", "group": "services", "how": ["service"], "online": True, "paid": True, "models": {"image": 3}, "new": False}], "howtos_other": 0, "recipes": []})`)
    try {
      await goTo('chat'); await goTo('studio')
      const sec = '#studio-body .set-section[data-section="services"]'
      await until(async () => await page.locator(`${sec} .sd-item`).count() === 1)
      if (await page.locator(`${sec} .sd-name`).textContent() !== 'PixelForge') throw new Error('the service: ' + await page.locator(sec).textContent())
      if (await page.locator(`${foundCard} .sd-gname`, { hasText: 'Online services' }).count()) throw new Error('the services a group of what Claude can use too')
      // nor counted there, and what wins when instructions disagree ends Your preferences, never under the
      // services (the UX review, 2026-12-04)
      const counts = await page.locator(`${foundCard} .sd-counts`).textContent()
      if (/service/.test(counts ?? '')) throw new Error('the services counted under Tools: ' + counts)
      const foot = await page.evaluate(() => (document.querySelector<HTMLElement>('#studio-body .sd-foot')?.closest<HTMLElement>('.set-section')?.dataset.section) ?? null)
      if (foot !== 'you') throw new Error('the precedence line under ' + foot)
      await sections(page, ctx, 'studio', ['you', 'tools', 'services'])
    } finally {
      if (before === null) rmSync(found, { force: true }); else writeFileSync(found, before)
    }
    await goTo('chat'); await goTo('studio')
    await until(async () => await page.locator('#studio-body .set-section[data-section="services"]').isHidden())
  })

  await check('Settings points to Studio and draws none of its rows; Recent changes says the paid limit first set as off → $N, never started', async () => {
    // the PR B review (2026-12-02): a number row first set is from null, read as an action pressed
    py('from workbench import studio; studio.set_limit(None)')         // off, unlogged: the first set is from null
    const usd = String(2 + Date.now() % 90)                             // this run's own entry: the devices share one log
    execFileSync(join(ROOT, 'bin', 'wb'), ['studio', 'limit', usd], { env, encoding: 'utf8' })
    await goTo('settings')
    const said = `Ask before paid media over: off → $${usd} a request`
    await until(async () => ((await page.locator('#settings-rows .set-changes').textContent().catch(() => '')) || '').includes(said), 30000)
      .catch(async () => { throw new Error('Recent changes: ' + await page.locator('#settings-rows .set-changes').textContent().catch(() => 'none')) })
    execFileSync(join(ROOT, 'bin', 'wb'), ['studio', 'limit', 'off'], { env, encoding: 'utf8' })
    await until(async () => await page.locator('#settings-rows .set-row[data-key="studio-pointer"]').count() > 0, 30000)
    if (await page.locator('#settings-rows .set-row[data-key="studio.page"]').count()) throw new Error('How you work drawn in Settings')
    await page.locator('#settings-rows .set-row[data-key="studio-pointer"] .set-ask').click()
    await until(() => page.evaluate(() => document.body.dataset.view === 'studio'))
    await goTo('chat')
  })
}
