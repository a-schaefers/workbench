// The Studio view's checks in a real browser (the UX panel's spec, 2026-12-02). e2e_chat.mts calls
// check(page, ctx) once per device, on a page with the key and the server up (E2eCtx, as
// e2e_settings.mts says): the view's layout, a Save of How you work, and a Save over a page Claude
// changed meanwhile (the clash: both texts kept, the user picks). The page is written through the
// server's POST /api/settings, so `wb studio page` runs for real on this run's WB_STUDIO.
import { execFileSync } from 'node:child_process'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'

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

  const askCard = '#studio-body .sd-card[data-card="asking"]'
  await check(desktop ? 'Studio: How you work, Asking first and the notes left, what Claude can use right'
                      : 'Studio on a phone: one column of folded cards, How you work and Asking first before what Claude can use', async () => {
    await page.evaluate(() => { try { localStorage.removeItem('wb-studio-draft'); localStorage.removeItem('wb-studio-open') } catch {} })
    await goTo('studio')
    await until(async () => await page.locator(pageCard).isVisible())
    const got = await page.evaluate(() => {
      const cards = [...document.querySelectorAll<HTMLElement>('#studio-body .sd-card')].filter(c => !c.hidden)
      return { cards: cards.map(c => c.dataset.card), lefts: cards.map(c => Math.round(c.getBoundingClientRect().left)),
        open: cards.map(c => (c as HTMLDetailsElement).open), w: innerWidth, scroll: document.documentElement.scrollWidth,
        fixed: !!document.querySelector('#studio-body .sd-asks') }
    })
    // #1720 (2026-12-03): the fixed "What always asks" block went; Asking first's card says what asks
    if (got.fixed || !got.cards.includes('asking')) throw new Error('Asking first: ' + JSON.stringify(got))
    // the owner, 2026-12-02: Claude keeps How you work as it learns the user, no yes asked, and says so
    const hint = await page.evaluate(() => document.querySelector('#studio-body .sd-hint')?.textContent || '')
    if (!hint.includes('adds what it learns about how you work and tells you each change') || /only you change it|unless you ask/.test(hint))
      throw new Error('who keeps How you work: ' + JSON.stringify({ hint }))
    if (got.scroll > got.w) throw new Error('the page scrolls sideways: ' + JSON.stringify(got))
    const at = (c: string) => got.lefts[got.cards.indexOf(c)]
    if (desktop) {
      if (!(at('page') < at('found')) || at('page') !== at('notes') || at('asking') !== at('page')) throw new Error('the columns: ' + JSON.stringify(got))
    } else {
      if (new Set(got.lefts).size !== 1 || got.cards.indexOf('page') > got.cards.indexOf('found')
          || got.cards.indexOf('asking') !== got.cards.indexOf('page') + 1) throw new Error('the column: ' + JSON.stringify(got))
      if (got.open.some(Boolean)) throw new Error('a card open on a phone\'s first look: ' + JSON.stringify(got))
    }
  })

  await check('Asking first: a grayed switch clicked is Custom from the level and that click, and a level again says what it drops first', async () => {
    // #1747 (the owner, 2026-12-04): under a level each topic's one switch is the level's, grayed; a
    // click on one unlocks the grid from that level and writes the topic's line, in one write; a
    // level chosen over lines first says inline what it drops. The devices share one page: Normal first
    py('from workbench import studio; studio.choose_level("normal")')
    await page.evaluate(() => dispatchEvent(new Event('focus')))  // the view reads its rows again
    if (!(await page.locator(askCard).evaluate((d: HTMLDetailsElement) => d.open))) await page.click(`${askCard} > summary`)
    const topic = `${askCard} .sd-topic[data-topic="gpu-time"]`
    const sw = `${topic} [role=switch]`
    await until(async () => (await page.locator(`${askCard} [role=radio][aria-checked=true]`).textContent()) === 'Normal')
    if ((await page.locator(`${askCard} .sd-topic`).count()) !== 13) throw new Error('not every topic shown')
    const state = () => page.locator(sw).evaluate((b: HTMLElement) => [b.textContent, b.getAttribute('aria-checked'), b.classList.contains('sd-locked')].join('|'))
    await until(async () => (await state()) === "Don't ask|false|true")
    await page.click(sw)
    await until(async () => /^- always ask: gpu-time\b/m.test(saved()[0]))
    await until(async () => (await state()) === 'Ask|true|false')
    await until(async () => (await page.locator(`${askCard} [role=radio][aria-checked=true]`).textContent()) === 'Custom')
    if (!/^Custom \(from Normal\) · /.test(await page.locator(`${askCard} > summary .set-sum`).textContent() || ''))
      throw new Error('the summary: ' + await page.locator(`${askCard} > summary .set-sum`).textContent())
    // back to Normal: the confirm names the line, inline (never a browser dialog), and Keep changes nothing
    let dialog = ''
    const onDialog = (d: any) => { dialog = d.message(); d.dismiss() }
    page.on('dialog', onDialog)
    await page.locator(`${askCard} [role=radio]`, { hasText: 'Normal' }).click()
    const drops = `${askCard} .sd-drops`
    await until(async () => await page.locator(drops).isVisible())
    page.off('dialog', onDialog)
    if (dialog) throw new Error('a browser dialog: ' + dialog)
    if (!(await page.locator(drops).textContent() || '').includes('always ask: gpu-time')) throw new Error('the drops: ' + await page.locator(drops).textContent())
    await page.locator(`${drops} button`, { hasText: 'Keep Custom' }).click()
    await until(async () => (await page.locator(drops).count()) === 0)
    if (!/ask: gpu-time\b/.test(saved()[0])) throw new Error('Keep dropped the line')
    await page.locator(`${askCard} [role=radio]`, { hasText: 'Normal' }).click()
    await page.locator(`${drops} button`, { hasText: 'Switch to Normal' }).click()
    await until(async () => !/ask: gpu-time\b/.test(saved()[0]))
    await until(async () => (await state()) === "Don't ask|false|true")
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
