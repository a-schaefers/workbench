// A card view's sections and the bar that jumps between them, one for every tab but Chat (the owner,
// 2026-12-04: "The connect tab also needs a top bar menu and natural headings with divisions to figure
// out what the hell is going on there, same with studio, stats is better, just unify it so everything
// has a menu naturally on desktop in the topbar with heading descriptions and natural divisions").
// Settings' bar, made first ("no sections … i cant find anything", the same day), moved here whole so
// Stats, Studio and Connect draw theirs the same way: a heading over each section with a divider above
// it and a line under it saying what the section is for; the bar sticks to the top of the scrolled view
// (under the page's header), lights the section in view, and on a phone is one row that scrolls
// sideways. A view of one section has no bar. A plain script, as the pages are: wbSections is a page
// global, read by settings.ts, stats.ts, studio.ts and connect.ts (index.html loads this before them).
interface WbSection { id: string; title: string; blurb?: string }
interface WbSections {
  // the <nav>: index.html's (Settings'), or one made here for the view to place above its sections
  readonly bar: HTMLElement
  // a section: <section class="set-section"> holding its <h2 id="<prefix>-<id>"> and its line, then ``kids``
  section(s: WbSection, ...kids: Node[]): HTMLElement
  // the bar's buttons, one per section listed (in their order); fewer than two hide the bar
  list(sections: WbSection[]): void
  // a section's line, said again (a driver's name in it changed)
  blurb(id: string, text: string): void
  // the button of the section in view lit (aria-current); a view calls it after it draws
  mark(): void
  // ``at`` brought to the top of the view, under the bar
  scrollTo(at: HTMLElement): void
}

function wbSections(prefix: string, label: string, given?: HTMLElement | null): WbSections {
  const bar = given || document.createElement('nav')
  bar.classList.add('set-bar')
  bar.setAttribute('aria-label', label)
  if (!given) bar.hidden = true
  // a jump's section, lit while the view stays where it left it: a short last section, which can't reach
  // the top, lit its neighbour below by the rule for the bottom
  let here = '', hereTop = -1, said = '', listening: HTMLElement | null = null
  const scroller = () => bar.closest<HTMLElement>('.view')
  const height = () => bar.isConnected && !bar.hidden ? bar.offsetHeight : 0
  // the view's headings in order, those of sections shown (a hidden one, Stats' Now with Live view off, has no place)
  const heads = () => [...(bar.parentElement?.querySelectorAll<HTMLElement>('.set-section > .set-h2') ?? [])]
    .filter(h => h.id.startsWith(`${prefix}-`) && h.getClientRects().length)
  const idOf = (h: HTMLElement) => (h.parentElement as HTMLElement).dataset.section || ''
  function listen() {                    // one mark a frame while the view scrolls, from the first draw it is in
    const view = scroller()
    if (!view || listening === view) return
    listening = view
    let queued = false
    view.addEventListener('scroll', () => {
      if (queued) return
      queued = true
      requestAnimationFrame(() => { queued = false; mark() })
    }, { passive: true })
  }
  function scrollTo(at: HTMLElement) {
    const view = scroller()
    if (!view) { at.scrollIntoView({ block: 'start' }); return }
    view.scrollTop += at.getBoundingClientRect().top - view.getBoundingClientRect().top - height() - 8
  }
  function mark() {
    listen()
    const view = scroller()
    if (!view || bar.hidden) return
    const hs = heads()
    const line = view.getBoundingClientRect().top + height() + 24
    let now = hs.length ? idOf(hs[0]) : ''
    for (const h of hs) if (h.getBoundingClientRect().top <= line) now = idOf(h)
    // the last section, short, can't reach the top: at the bottom, it is the one in view; only once the
    // view has scrolled, as a page too short to scroll is at its bottom from the start, and Stats with no
    // results lit Spend with Now at the top (the UX review, 2026-12-04)
    if (hs.length && view.scrollTop > 0 && view.scrollTop + view.clientHeight >= view.scrollHeight - 2) now = idOf(hs[hs.length - 1])
    if (here && Math.abs(view.scrollTop - hereTop) < 2 && hs.some(h => idOf(h) === here)) now = here
    else here = ''
    for (const b of bar.querySelectorAll<HTMLElement>('.set-jump')) {
      const lit = b.dataset.section === now
      if (lit) b.setAttribute('aria-current', 'true'); else b.removeAttribute('aria-current')
      if (lit && bar.scrollWidth > bar.clientWidth) {  // a phone's row: the lit one in sight
        const l = b.offsetLeft - bar.offsetLeft, r = l + b.offsetWidth
        if (l < bar.scrollLeft || r > bar.scrollLeft + bar.clientWidth) bar.scrollLeft = l - 16
      }
    }
  }
  function section(s: WbSection, ...kids: Node[]) {
    const sec = document.createElement('section')
    sec.className = 'set-section'
    sec.dataset.section = s.id
    const h = document.createElement('h2')
    h.className = 'set-h2'
    h.id = `${prefix}-${s.id}`
    h.textContent = s.title
    sec.setAttribute('aria-labelledby', h.id)
    sec.append(h)
    if (s.blurb != null) {
      const p = document.createElement('p')
      p.className = 'set-blurb'
      p.textContent = s.blurb
      sec.append(p)
    }
    sec.append(...kids)
    return sec
  }
  function list(sections: WbSection[]) {
    // the same list keeps its buttons: a redraw (Connect's, a live read) never takes a focused one away
    const sig = JSON.stringify(sections.map(s => [s.id, s.title]))
    bar.hidden = sections.length < 2
    if (sig === said) return
    said = sig
    bar.replaceChildren(...sections.map(s => {
      const b = document.createElement('button')
      b.type = 'button'
      b.className = 'set-jump'
      b.id = `${prefix}-go-${s.id}`
      b.dataset.section = s.id
      b.textContent = s.title
      b.addEventListener('click', () => {
        const at = document.getElementById(`${prefix}-${s.id}`)
        if (!at) return
        scrollTo(at)
        here = s.id; hereTop = scroller()?.scrollTop ?? -1  // lit while the view stays where the jump left it
        mark()
      })
      return b
    }))
  }
  function blurb(id: string, text: string) {
    const h = document.getElementById(`${prefix}-${id}`)
    const p = h && h.nextElementSibling
    if (p && p.classList.contains('set-blurb') && p.textContent !== text) p.textContent = text
  }
  return { bar, section, list, blurb, mark, scrollTo }
}
