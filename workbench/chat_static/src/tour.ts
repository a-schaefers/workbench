// The tour (the owner, 2026-12-02: "a popup splash click through next next next and a dont show me
// this again", the primary features only, and how the work in the terminal connects with this page;
// re-triggerable from Settings: its lead line's Show the tour and This device's button): a card over the dimmed page, a slide at a time, shown on a device's
// first load. Not interactive: each slide points at the real element it explains ("if you look over
// here"), a ring around it and the card beside it, and never switches the view. The words are the
// story's `tour.*` (workbench/story.py), naming the orchestrator as the page's state does.
// What it keeps is this device's (localStorage, inside try/catch): `wb-tour-seen` once it was ended
// (Done, Skip or Esc), `wb-tour-always` from Settings' This device. A localStorage that throws or
// won't keep it falls back to sessionStorage (#1720, 2026-12-03: such a browser showed the tour at
// every load), so it shows once per tab at most; one that throws too shows it once per load, and
// never breaks the page.
(() => {
  'use strict'
  const SEEN = 'wb-tour-seen', ALWAYS = 'wb-tour-always'
  const stores = (): Storage[] => {
    const out: Storage[] = []
    for (const get of [() => localStorage, () => sessionStorage]) { try { out.push(get()) } catch {} }
    return out
  }
  const load = (k: string) => stores().some(s => { try { return s.getItem(k) === 'true' } catch { return false } })
  const save = (k: string, on: boolean) => {
    for (const s of stores()) {
      try {
        if (on) s.setItem(k, 'true'); else s.removeItem(k)
        if (on && s.getItem(k) === 'true') return  // kept: the first that keeps it is enough
      } catch {}
    }
  }

  // A slide: its title, its story key and what it points at. The tabs by their data-view (index.html's
  // #tabbar: the rail on a desktop, the bar on a phone), the terminal's by the header's status
  // (Couplings: these keys ↔ story.py's PAGE, these ids ↔ index.html)
  const tab = (view: string) => () => document.querySelector<HTMLElement>(`#tabbar .tab[data-view="${view}"]`)
  interface Slide { title: string; key: string; at?: () => HTMLElement | null }
  const SLIDES: Slide[] = [
    { title: t('Welcome to Workbench'), key: 'tour.welcome' },
    { title: t('Start in the terminal'), key: 'tour.terminal', at: () => document.getElementById('presence') },
    { title: t('Chat'), key: 'tour.chat', at: tab('chat') },
    { title: t('Stats'), key: 'tour.stats', at: tab('stats') },
    { title: t('Studio'), key: 'tour.studio', at: tab('studio') },
    { title: t('Connect'), key: 'tour.connect', at: tab('connect') },
    { title: t('Settings'), key: 'tour.settings', at: tab('settings') },
    { title: t("You're all set"), key: 'tour.done' },
  ]
  const PAD = 6       // the ring's room around its element (its accent drawn inside it: kept on screen at an edge)
  const GAP = 12      // between the ring and the card
  const EDGE = 16     // the card's least distance from the window's edge: the page's gutter, as its CSS width assumes

  const el = <K extends keyof HTMLElementTagNameMap>(tag: K, cls?: string, text?: string) => {
    const e = document.createElement(tag)
    if (cls) e.className = cls
    if (text != null) e.textContent = text
    return e
  }
  const button = (cls: string, text: string) => { const b = el('button', cls, text); b.type = 'button'; return b }

  let root: HTMLElement | null = null
  let card!: HTMLElement, ring!: HTMLElement, dim!: HTMLElement, title!: HTMLElement, text!: HTMLElement,
    step!: HTMLElement, dots!: HTMLElement, back!: HTMLButtonElement, next!: HTMLButtonElement, skip!: HTMLButtonElement
  let at = 0
  let returnTo: HTMLElement | null = null
  let inerted: Element[] = []

  function build() {
    root = el('div', 'tour'); root.id = 'tour'; root.hidden = true
    dim = el('div', 'tour-dim')
    ring = el('div', 'tour-ring'); ring.setAttribute('aria-hidden', 'true')
    card = el('div', 'tour-card')
    card.setAttribute('role', 'dialog'); card.setAttribute('aria-modal', 'true')
    card.setAttribute('aria-labelledby', 'tour-title'); card.setAttribute('aria-describedby', 'tour-text')
    step = el('p', 'tour-step')
    title = el('h2', 'tour-title'); title.id = 'tour-title'
    text = el('p', 'tour-text'); text.id = 'tour-text'
    dots = el('div', 'tour-dots'); dots.setAttribute('aria-hidden', 'true')
    for (let i = 0; i < SLIDES.length; i++) dots.append(el('i'))
    const btns = el('div', 'tour-btns')
    skip = button('tour-skip', t('Skip'))
    back = button('tour-back', t('Back'))
    next = button('tour-next', t('Next'))
    skip.addEventListener('click', () => end())
    back.addEventListener('click', () => go(at - 1))
    next.addEventListener('click', () => at === SLIDES.length - 1 ? end() : go(at + 1))
    btns.append(skip, el('span', 'tour-fill'), back, next)
    card.append(step, title, text, dots, btns)
    root.append(dim, ring, card)
    // a press on the dim keeps the focus in the card (none lands on the page's body, out of the keys' reach)
    root.addEventListener('mousedown', e => { if (!card.contains(e.target as Node)) e.preventDefault() })
    document.addEventListener('keydown', e => { if (root && !root.hidden) onKey(e) })
    document.body.append(root)
  }

  // The keys: Esc skips, the arrows move, Tab goes round the card's buttons (the focus never leaves it)
  function onKey(e: KeyboardEvent) {
    if (e.key === 'Escape') { e.preventDefault(); end() }
    // the arrows go the reading way: right to left (i18n), ← is the next slide
    else if (e.key === (dir() === 'rtl' ? 'ArrowLeft' : 'ArrowRight') && at < SLIDES.length - 1) { e.preventDefault(); go(at + 1) }
    else if (e.key === (dir() === 'rtl' ? 'ArrowRight' : 'ArrowLeft') && at > 0) { e.preventDefault(); go(at - 1) }
    else if (e.key === 'Tab') {
      const items = [skip, back, next].filter(b => !b.hidden)
      const i = items.indexOf(document.activeElement as HTMLButtonElement)
      e.preventDefault()
      items[(i + (e.shiftKey ? -1 : 1) + items.length) % items.length]!.focus()
    }
  }
  // a focus that got out (a click on the dim, a script's focus) goes back to the card
  document.addEventListener('focusin', e => {
    if (root && !root.hidden && !card.contains(e.target as Node)) next.focus()
  })

  // the slide's words for the driver now, its backticks as code (as app.ts's storyInto draws them)
  function words() {
    const said = storyText(SLIDES[at]!.key, WB.driver() || 'any')
    text.replaceChildren(...said.split('`').map((part, i) => i % 2 ? el('code', '', part) : document.createTextNode(part)))
  }

  function go(i: number) {
    if (!root || i < 0 || i >= SLIDES.length) return
    at = i
    const s = SLIDES[i]!
    step.textContent = t('{n} of {of}', { n: i + 1, of: SLIDES.length })
    title.textContent = s.title
    words()
    dots.querySelectorAll('i').forEach((d, n) => d.classList.toggle('on', n === i))
    const had = document.activeElement
    back.hidden = i === 0
    skip.hidden = i === SLIDES.length - 1         // the last slide's Done says the same
    next.textContent = i === SLIDES.length - 1 ? t('Done') : t('Next')
    // a focused button hidden here hands the focus to Next: Chromium dropped it to the body when the
    // arrows reached the last slide from a focused Skip, out of the dialog (review, 2026-12-02)
    if ((had === back || had === skip) && (had as HTMLElement).hidden) next.focus()
    place()
  }

  // The ring around the slide's element and the card beside it, never over it: on the side the
  // element leaves room on (right of the rail, above the phone's bar, below the header), else the
  // roomiest side. Read again on every resize and state (the status's words change its width)
  function place() {
    if (!root || root.hidden) return
    const vw = document.documentElement.clientWidth, vh = innerHeight
    const target = SLIDES[at]!.at?.()
    const r = target ? target.getBoundingClientRect() : null
    const cw = card.offsetWidth, ch = card.offsetHeight
    const clamp = (v: number, lo: number, hi: number) => Math.max(lo, Math.min(v, Math.max(lo, hi)))
    // the desktop's rail (the tab bar standing upright) is the next slides' subject: the card stays
    // right of it, as the header's slide had it over the rail's labels (review, 2026-12-02)
    const tb = document.getElementById('tabbar')?.getBoundingClientRect()
    // right to left (i18n), the rail stands on the right: the card stays left of it
    const upright = !!tb && tb.height > tb.width, rtl = dir() === 'rtl'
    const lo = upright && !rtl ? Math.max(EDGE, tb!.right + GAP) : EDGE
    const hi = (w: number) => (upright && rtl ? Math.min(vw - EDGE, tb!.left - GAP) : vw - EDGE) - w
    if (!r || !r.width || !r.height) {             // the first and last slides, or an element not shown
      ring.hidden = true; dim.hidden = false
      card.style.left = `${Math.round((vw - cw) / 2)}px`
      card.style.top = `${Math.round(clamp((vh - ch) / 2, EDGE, vh - ch - EDGE))}px`
      card.dataset.side = 'center'
      return
    }
    const box = { left: Math.max(2, r.left - PAD), top: Math.max(2, r.top - PAD),
      right: Math.min(vw - 2, r.right + PAD), bottom: Math.min(vh - 2, r.bottom + PAD) }
    ring.hidden = false; dim.hidden = true
    Object.assign(ring.style, { left: `${box.left}px`, top: `${box.top}px`,
      width: `${box.right - box.left}px`, height: `${box.bottom - box.top}px` })
    const midX = clamp((box.left + box.right) / 2 - cw / 2, lo, hi(cw))
    const midY = clamp((box.top + box.bottom) / 2 - ch / 2, EDGE, vh - ch - EDGE)
    const sides: Record<string, [number, number, boolean]> = {
      right: [box.right + GAP, midY, box.right + GAP + cw <= vw - EDGE],
      left: [box.left - GAP - cw, midY, box.left - GAP - cw >= EDGE],
      below: [midX, box.bottom + GAP, box.bottom + GAP + ch <= vh - EDGE],
      above: [midX, box.top - GAP - ch, box.top - GAP - ch >= EDGE],
    }
    const rail = vw > 600 && (rtl ? box.left > vw * 0.8 : box.right < vw * 0.2)
    const order = rail ? (rtl ? ['left', 'below', 'above', 'right'] : ['right', 'below', 'above', 'left'])
      : box.top < vh * 0.3 ? ['below', 'right', 'left', 'above']
      : box.bottom > vh * 0.7 ? ['above', 'right', 'left', 'below']
      : ['right', 'left', 'below', 'above']
    let side = order.find(k => sides[k]![2])
    if (!side) side = vh - box.bottom > box.top ? 'below' : 'above'   // a window too small: the roomier way
    const [x, y] = sides[side]!
    card.style.left = `${Math.round(clamp(x, lo, hi(cw)))}px`
    card.style.top = `${Math.round(clamp(y, EDGE, vh - ch - EDGE))}px`
    card.dataset.side = side
  }
  addEventListener('resize', () => place())
  // shown on the first state the server sends (a key it took), at once if one came before this
  // script: at load it opened over the key prompt of a stale or mistyped link, before the 401 (review,
  // 2026-12-02); a key pasted there shows it once that key is taken
  let due = false
  WB.on('state', () => {
    if (due) { due = false; open() }
    else if (root && !root.hidden) { words(); place() }
  })

  function open() {
    if (!root) build()
    if (!root!.hidden) return
    returnTo = document.activeElement instanceof HTMLElement && document.activeElement !== document.body ? document.activeElement : null
    root!.hidden = false
    // the page behind is out of reach while the card is up: no tab, click or screen reader lands there
    inerted = [...document.body.children].filter(c => c !== root && !(c as HTMLElement).inert)
    for (const c of inerted) (c as HTMLElement).inert = true
    go(0)
    next.focus()
  }
  function end() {
    if (!root || root.hidden) return
    // the focus out of the card first: a button hidden while focused stayed the page's active element
    if (card.contains(document.activeElement)) (document.activeElement as HTMLElement).blur()
    root.hidden = true
    for (const c of inerted) (c as HTMLElement).inert = false
    inerted = []
    save(SEEN, true)
    if (returnTo && returnTo.isConnected) returnTo.focus()
    returnTo = null
  }

  // Settings' This device: show it on each load, or now
  const always = document.getElementById('tour-always') as HTMLInputElement | null
  let alwaysOn = load(ALWAYS)
  if (always) {
    always.checked = alwaysOn
    always.addEventListener('change', () => { alwaysOn = always.checked; save(ALWAYS, alwaysOn) })
  }
  // and Settings' lead line's link (`data-tour-now`, the owner, 2026-12-04): This device's button alone
  // was a screen down, under Web app
  for (const b of document.querySelectorAll<HTMLElement>('#tour-now, [data-tour-now]')) b.addEventListener('click', () => open())

  if (alwaysOn || !load(SEEN)) { if (WB.driver() !== null) open(); else due = true }
})()
