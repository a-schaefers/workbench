// A card view's section bar in a real browser (sections.ts; the owner, 2026-12-04: "just unify it so
// everything has a menu naturally on desktop in the topbar with heading descriptions and natural
// divisions"). e2e_stats.mts, e2e_studio.mts and e2e_connect.mts call sections(page, ctx, view, ids) on
// their view: the bar lists each section shown, in order, by its heading's words; every heading has its
// line saying what the section is for; a click on each brings its heading into view under the bar,
// which stays at the view's top and lights it; and the view never scrolls sideways (a phone's bar is one
// row that scrolls itself). Settings' own check (e2e_settings.mts) holds its bar to the same.
export async function sections(page: any, { until, goTo, desktop }: E2eCtx, view: string, ids: string[]) {
  await goTo(view)
  const bar = `#view-${view} .set-bar`
  await until(async () => (await page.locator(`${bar} .set-jump`).count()) >= 2 && await page.locator(bar).isVisible())
    .catch(async () => { throw new Error(`no bar on ${view}: ` + await page.locator(`#view-${view}`).innerHTML().then((h: string) => h.slice(0, 300))) })
  const got = await page.evaluate((view: string) => {
    const v = document.getElementById(`view-${view}`)!
    const secs = [...v.querySelectorAll<HTMLElement>('.set-section')].filter(s => !s.hidden)
    return {
      sections: secs.map(s => `${s.dataset.section}:${s.querySelector(':scope > .set-h2')?.textContent ?? ''}`),
      blurbs: secs.map(s => (s.querySelector(':scope > .set-h2 + .set-blurb')?.textContent ?? '').trim()),
      ids: secs.map(s => s.querySelector(':scope > .set-h2')?.id ?? ''),
      listed: [...v.querySelectorAll<HTMLElement>('.set-bar .set-jump')].map(b => `${b.dataset.section}:${b.textContent}`),
      // a phone's bar one row, scrolling sideways in itself; the page and the view never do
      wrap: getComputedStyle(v.querySelector('.set-bar')!).flexWrap,
      page: document.documentElement.scrollWidth - innerWidth, side: v.scrollWidth - v.clientWidth,
    }
  }, view)
  const say = () => JSON.stringify(got)
  if (got.sections.join() !== got.listed.join()) throw new Error(`the bar isn't the sections: ${say()}`)
  for (const id of ids) if (!got.listed.some((x: string) => x.startsWith(id + ':'))) throw new Error(`no ${id}: ${say()}`)
  if (got.blurbs.some((b: string) => b.length < 20)) throw new Error(`a heading with no line under it: ${say()}`)
  if (got.ids.some((id: string) => !id.startsWith(`${view}-`))) throw new Error(`a heading's id: ${say()}`)
  if (got.page > 0 || got.side > 0) throw new Error(`the view scrolls sideways: ${say()}`)
  if (!desktop && got.wrap !== 'nowrap') throw new Error(`a phone's bar wraps: ${say()}`)
  // each section from the last back to the first: its heading in view under the bar, its button lit
  for (const id of got.listed.map((x: string) => x.split(':')[0]).reverse()) {
    await page.locator(`${bar} .set-jump[data-section="${id}"]`).click()
    const where = () => page.evaluate(({ view, id }: { view: string; id: string }) => {
      const v = document.getElementById(`view-${view}`)!.getBoundingClientRect()
      const h = document.getElementById(`${view}-${id}`)!.getBoundingClientRect()
      const b = document.querySelector(`#view-${view} .set-bar`)!.getBoundingClientRect()
      return { h: [Math.round(h.top), Math.round(h.bottom)], bar: [Math.round(b.top), Math.round(b.bottom)], view: [Math.round(v.top), Math.round(v.bottom)] }
    }, { view, id })
    await until(async () => { const w = await where(); return w.h[0] >= w.bar[1] - 1 && w.h[1] <= w.view[1] && w.bar[0] >= w.view[0] - 1 })
      .catch(async () => { throw new Error(`${view}: ${id} not in view under the bar: ${JSON.stringify(await where())}`) })
    const lit = await page.locator(`${bar} .set-jump[aria-current="true"]`).getAttribute('data-section')
    if (lit !== id) throw new Error(`${view}: ${id} clicked, ${lit} lit`)
  }
  // the bar stayed at the view's top as it scrolled (the first section's jump scrolls back up). A view
  // whose whole scroll is shorter than the title and intro above the bar never brings the bar up to
  // its top: there it only has to stay where it was (Studio's longer intro, #1840's CI, 2026-12-04)
  const stuck = await page.evaluate((view: string) => {
    const v = document.getElementById(`view-${view}`)!
    const bar = document.querySelector(`#view-${view} .set-bar`)!
    v.scrollTop = 0
    const above = bar.getBoundingClientRect().top - v.getBoundingClientRect().top
    v.scrollTop = v.scrollHeight
    const top = bar.getBoundingClientRect().top - v.getBoundingClientRect().top
    return Math.abs(top) <= 1 || v.scrollHeight <= v.clientHeight || (v.scrollTop < above - 1 && Math.abs(top - (above - v.scrollTop)) <= 1)
  }, view)
  if (!stuck) throw new Error(`${view}: the bar scrolled away with the view`)
  await page.evaluate((view: string) => { document.getElementById(`view-${view}`)!.scrollTop = 0 }, view)
}
