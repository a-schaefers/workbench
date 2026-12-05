// The tour's checks in a real browser (tour.ts, the owner's ask of 2026-12-02: a click-through
// splash on a device's first load, a "don't show this again", and Settings to bring it back).
// e2e_chat.mts calls check(page, ctx) once per device; every other page there opens as a device
// that has seen the tour (its contexts' init script), so these open their own, untoured
// (ctx.untoured): a first load, Next, Back and the dots, the focus kept in the card, the ring on
// the element each slide explains and the card beside it at the run's size (1280×800, or the
// phone's), Done and Esc that keep it gone, a refused key's prompt never covered, and This
// device's checkbox and button.

const SLIDES = 8
// what each slide points at: none for the first and last, the header's status, then the tabs
const TARGETS = [null, '#presence', '#tabbar .tab[data-view="chat"]', '#tabbar .tab[data-view="stats"]',
  '#tabbar .tab[data-view="studio"]', '#tabbar .tab[data-view="connect"]', '#tabbar .tab[data-view="settings"]', null]

export async function check(_page: any, ctx: E2eCtx) {
  const { base, token, until, desktop, check, sleep } = ctx
  const shown = (p: any) => p.evaluate(() => { const t = document.getElementById('tour'); return !!t && !t.hidden })
  const slide = (p: any) => p.evaluate(() => ({
    title: document.getElementById('tour-title')!.textContent, text: document.getElementById('tour-text')!.textContent,
    step: document.querySelector('.tour-step')!.textContent,
    dots: [...document.querySelectorAll('.tour-dots i')].map(d => d.classList.contains('on')),
    back: !(document.querySelector('.tour-back') as HTMLElement).hidden, next: document.querySelector('.tour-next')!.textContent,
    focusIn: !!document.activeElement && !!document.activeElement.closest('.tour-card'),
  }))
  const opened = async (opts?: object, key = token) => {
    const c = await ctx.untoured(opts)
    const p = await c.newPage()
    await p.goto(base + '#token=' + key, { waitUntil: 'load' })
    return { c, p }
  }
  // a reload that leaves it gone: the page's first state come, then a while for a tour that would show
  const staysGone = async (p: any, why: string) => {
    await p.reload({ waitUntil: 'load' })
    await until(async () => (await p.textContent('#presence-text')) !== 'Connecting…')
    await sleep(500)
    if (await shown(p)) throw new Error(why)
  }

  await check('a first load shows the tour, focused in its card; Next, Back, the arrows and the dots step through it', async () => {
    const { c, p } = await opened()
    try {
      await until(() => shown(p))
      const dialog = await p.evaluate(() => { const d = document.querySelector('.tour-card')!
        return [d.getAttribute('role'), d.getAttribute('aria-modal'), document.getElementById(d.getAttribute('aria-labelledby')!)?.textContent] })
      if (dialog.join() !== 'dialog,true,Welcome to Workbench') throw new Error('the dialog: ' + dialog)
      let s = await slide(p)
      if (s.dots.length !== SLIDES || !s.dots[0] || s.dots.filter(Boolean).length !== 1 || s.back || !s.focusIn || s.step !== `1 of ${SLIDES}`)
        throw new Error('the first slide: ' + JSON.stringify(s))
      // the driver's name as the page's state gives it, never a field left unfilled
      const said = await p.evaluate(() => (window as any).storyText('tour.welcome', WB.driver()))
      if (s.text !== said || s.text.includes('{')) throw new Error(`the words: ${s.text} / ${said}`)
      await p.click('.tour-next')
      s = await slide(p)
      if (s.title !== 'Start in the terminal' || !s.dots[1] || !s.back || !s.text.includes('/workbench')) throw new Error('Next: ' + JSON.stringify(s))
      await p.keyboard.press('ArrowRight')
      if ((await slide(p)).title !== 'Chat') throw new Error('ArrowRight')
      await p.keyboard.press('ArrowLeft')
      await p.click('.tour-back')
      s = await slide(p)
      if (s.title !== 'Welcome to Workbench' || !s.dots[0] || s.back || !s.focusIn) throw new Error('Back: ' + JSON.stringify(s))
      // the page behind is out of reach: Tab goes round the card's buttons
      for (let i = 0; i < 4; i++) await p.keyboard.press('Tab')
      if (!(await slide(p)).focusIn) throw new Error('Tab left the card')
      // a focused Skip hidden by the arrows on the last slide hands the focus to Done: Chromium dropped
      // it to the body, where Enter did nothing (review, 2026-12-02)
      await p.focus('.tour-skip')
      for (let i = 1; i < SLIDES; i++) await p.keyboard.press('ArrowRight')
      s = await slide(p)
      if (s.next !== 'Done' || !s.focusIn) throw new Error('the last slide from a focused Skip: ' + JSON.stringify(s))
      await p.keyboard.press('Enter')
      await until(async () => !(await shown(p)))
    } finally { await c.close() }
  })

  await check(desktop ? 'at 1280 px each slide rings what it explains, the rail\'s tab or the header\'s status, the card beside it, never over it'
                      : 'on a phone each slide rings what it explains, the bar\'s tab or the header\'s status, the card above the bar, never over it', async () => {
    // reduced motion: the ring and the card where they end at once, not read mid-slide (and that
    // setting's own path, where nothing slides)
    const { c, p } = await opened({ reducedMotion: 'reduce' })
    try {
      await until(() => shown(p))
      for (let i = 0; i < SLIDES; i++) {
        const g = await p.evaluate((sel: string | null) => {
          const r = (e: Element | null) => e ? e.getBoundingClientRect().toJSON() : null
          const ring = document.querySelector<HTMLElement>('.tour-ring')!
          return { ring: ring.hidden ? null : r(ring), card: r(document.querySelector('.tour-card'))!, target: sel ? r(document.querySelector(sel)) : null,
            w: innerWidth, h: innerHeight, scroll: document.documentElement.scrollWidth }
        }, TARGETS[i])
        const say = () => `slide ${i + 1}: ` + JSON.stringify(g)
        if (g.card.left < 0 || g.card.top < 0 || g.card.right > g.w || g.card.bottom > g.h || g.scroll > g.w) throw new Error('off the screen: ' + say())
        if (!TARGETS[i]) { if (g.ring) throw new Error('a ring on a slide with nothing to point at: ' + say()) }
        else {
          const t = g.target!, ring = g.ring
          // around it, but for the 2 px it keeps inside the window's edge (the rail's and the bar's tabs touch it)
          const cut = 3
          if (!ring || ring.left > t.left + cut || ring.top > t.top + cut || ring.right < t.right - cut || ring.bottom < t.bottom - cut) throw new Error('the ring: ' + say())
          const over = g.card.left < t.right && g.card.right > t.left && g.card.top < t.bottom && g.card.bottom > t.top
          if (over) throw new Error('the card covers it: ' + say())
          if (i >= 2 && desktop && !(t.right < 100 && g.card.left >= t.right)) throw new Error('not beside the rail: ' + say())
          if (i >= 2 && !desktop && !(g.card.bottom <= t.top && t.bottom >= g.h - 100)) throw new Error('not above the bar: ' + say())
          if (i === 1 && g.card.top < t.bottom) throw new Error('not under the header: ' + say())
        }
        if (i < SLIDES - 1) await p.click('.tour-next')
      }
      if ((await slide(p)).next !== 'Done') throw new Error('the last button: ' + (await slide(p)).next)
      await p.click('.tour-next')
      await until(async () => !(await shown(p)))
      // Done keeps it gone, as Esc does
      if (await p.evaluate(() => localStorage.getItem('wb-tour-seen')) !== 'true') throw new Error('Done: not kept as seen')
      await staysGone(p, 'it came back after Done and a reload')
    } finally { await c.close() }
  })

  await check('Esc skips it, the focus comes back, and a reload doesn\'t bring it back', async () => {
    const { c, p } = await opened()
    try {
      await until(() => shown(p))
      await p.keyboard.press('Escape')
      await until(async () => !(await shown(p)))
      if (await p.evaluate(() => !!document.activeElement && !!document.activeElement.closest('.tour-card'))) throw new Error('the focus stayed in the card')
      if (await p.evaluate(() => localStorage.getItem('wb-tour-seen')) !== 'true') throw new Error('not kept as seen')
      await staysGone(p, 'it came back after a reload')
      // the page works again: a tab goes where it's told, nothing left inert
      await p.click('#tabbar .tab[data-view="stats"]')
      await until(() => p.evaluate(() => document.body.dataset.view === 'stats'))
    } finally { await c.close() }
  })

  await check('This device\'s checkbox brings it back on every load until unchecked, and Show the tour now opens it at once', async () => {
    const { c, p } = await opened()
    try {
      await until(() => shown(p))
      await p.keyboard.press('Escape')
      await p.click('#tabbar .tab[data-view="settings"]')
      await until(() => p.evaluate(() => document.body.dataset.view === 'settings'))
      if (await p.isChecked('#tour-always')) throw new Error('checked before it was asked for')
      await p.check('#tour-always')
      for (let n = 0; n < 2; n++) {                       // each load, Done or not
        await p.reload({ waitUntil: 'load' })
        await until(() => shown(p))
        if (!(await p.isChecked('#tour-always'))) throw new Error('the checkbox forgot')
        for (let i = 0; i < SLIDES; i++) await p.click('.tour-next')
        await until(async () => !(await shown(p)))
      }
      await p.uncheck('#tour-always')
      await staysGone(p, 'shown with the box unchecked')
      await p.click('#tabbar .tab[data-view="settings"]')
      await until(() => p.evaluate(() => document.body.dataset.view === 'settings'))
      await p.click('#tour-now')
      await until(() => shown(p))
      if ((await slide(p)).title !== 'Welcome to Workbench') throw new Error('not from the start')
      await p.keyboard.press('Escape')
      await until(async () => !(await shown(p)))
      if (await p.evaluate(() => document.activeElement && document.activeElement.id) !== 'tour-now') throw new Error('the focus didn\'t come back to the button')
    } finally { await c.close() }
  })

  await check('a refused key\'s prompt comes first: the tour shows once a key is taken', async () => {
    // it opened over "This page needs its key" for a stale link, before the 401 (review, 2026-12-02)
    const { c, p } = await opened({}, 'x'.repeat(32))
    try {
      await until(() => p.evaluate(() => !!document.querySelector('.keyless')))
      await sleep(800)
      if (await shown(p)) throw new Error('over the key prompt')
      await p.fill('.keyless input', base + '#token=' + token)
      await p.locator('.keyless input').blur()          // its change event takes the key
      await until(() => shown(p))
    } finally { await c.close() }
  })
}
