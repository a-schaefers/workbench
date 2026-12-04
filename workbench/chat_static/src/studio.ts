// The Studio view (the UX panel's spec, 2026-12-02; studio.py has the three truths and their owners):
// what the driver makes pictures, sound, video and 3D with, said where the user can see it (the owner:
// "it is described in the dashboard, no secret magic"). Its rows are the settings table's `studio`
// group (GET /api/settings?group=studio, settings.studio_rows): How you work (the user's to edit, the
// driver's to keep up to date as it learns them: the owner, 2026-12-02) and the paid limit go through
// the one write path (POST /api/settings, `wb studio page --set-file`, `wb studio limit`), logged in
// Recent changes, the driver's own writes too; What the driver can use and How it will choose are found.json as
// `wb studio` wrote it from the driver's own shell, never probed by the server; the driver's notes are
// its own, each with a Drop (the click is the yes); Asking first (#1720) is the level and every topic's
// verdict, each topic's toggle writing its line in How you work (`wb studio ask`). Settings skips the
// group and points here.
//
// The cards are built once and filled in place, never redrawn whole: the page's editor and the limit's
// box keep their focus, caret and text through a background read, and a button is never swapped out
// between its press and its click. A card's body is drawn again only when its data changed.
(() => {
  'use strict'
  if (!window.WB) return
  const NOTES_SHOWN = 5          // the newest notes, then "and N more" folded
  const GROUP_SHOWN = 5          // a group's rows, then "and N more in <group>"
  const PREVIEW_LINES = 5        // the phone's read-only preview of How you work
  const POLL_MS = 30000          // read again while shown: a look or a note changes no setting
  const OPEN_KEY = 'wb-studio-open', DRAFT_KEY = 'wb-studio-draft'
  const PAGE = 'studio.page', LIMIT = 'studio.limit', DROP = 'studio.drop'
  const ASKS = 'studio.asks', LEVEL = 'studio.level'   // Asking first's card and its level (#1720)
  const CUSTOM = 'custom'   // every topic's switch unlocked, from the level it was on (#1747)
  const GROUPS: [string, string, string][] = [['pictures', 'Pictures', 'Pictures'], ['3d', '3D', '3D'],
    ['sound', 'Sound and music', 'Sound'], ['video', 'Video', 'Video'], ['other', 'Other', 'Other']]
  const COMMAND_ONLY = new Set(['ffmpeg', 'ffprobe'])  // the lane's two: enough for cuts, not for drawing
  // who changed How you work, as settings-changes.jsonl's `by` says it, in the page's second person
  const BY: Record<string, string> = { web: 'you', terminal: 'you in the terminal', claude: 'Claude', opencode: 'OpenCode', agent: 'an agent', other: 'another driver' }
  // the Ask links' requests: each one a [web chat] prompt the user sends; the write and the merge ask
  // for a change, which the driver makes and says in a line, as it keeps How you work (2026-12-02)
  const ASK = {
    look: 'Look again at what you can use for pictures, sound and video (wb studio), and tell me in one line what changed.',
    add: 'From what I make, what would you add for pictures, sound or video? Pros, cons and cost; change nothing yet.',
    write: 'Bring Studio › How you work up to date with what you know of how I work: ask me only what you can\'t tell, then save it and tell me what you wrote.',
    choose: 'I want to change how you pick tools for media work: ',
    notes: (who: string) => `About ${who}'s notes in Studio: `,
    merge: 'Merge this draft into Studio › How you work, keeping both unless my draft says otherwise, then save it and tell me what changed:',
  }
  const PLACEHOLDER = 'For example:\nI make pixel-art sprites and music for a small 2D game.\nAseprite for sprites, Tiled for maps. ' +
    'Palette: art/main.gpl, sprites 32x32.\nKeep my originals; new versions go next to them.\nNo AI copies of real people\'s voices.'

  // ---- small helpers ----
  const el = <K extends keyof HTMLElementTagNameMap>(tag: K, cls?: string, text?: unknown) => {
    const e = document.createElement(tag)
    if (cls) e.className = cls
    if (text != null) e.textContent = String(text)
    return e
  }
  const button = (cls: string, text: string, fn: () => void) => {
    const b = el('button', cls, text)
    b.type = 'button'
    b.addEventListener('click', fn)
    return b
  }
  const askLink = (label: string, text: () => string) => button('set-ask', label, () => WB.ask(text()))
  // a line whose `…` spans are drawn as code: text nodes and <code>, never markup (notes are the driver's words)
  const para = (cls: string, text: unknown) => {
    const p = el('p', cls)
    String(text).split(/`([^`]+)`/).forEach((part, i) => p.append(i % 2 ? el('code', '', part) : part))
    return p
  }
  const plural = (n: number, word: string) => `${n} ${word}${n === 1 ? '' : 's'}`
  const ago = (ts: number) => {
    const s = Math.max(0, Date.now() / 1000 - ts)
    return s < 60 ? 'just now' : s < 3600 ? `${Math.floor(s / 60)} min ago` : s < 86400 ? `${Math.floor(s / 3600)} h ago` : `${Math.floor(s / 86400)} d ago`
  }
  // the local date and time, for an age's `title`: the age never changes colour or warns
  const when = (ts: number) => new Date(ts * 1000).toLocaleString()
  const day = (ts: number) => new Date(ts * 1000).toLocaleDateString('en-US', { month: 'short', day: 'numeric' })
  const dayWord = (ts: number) => {
    const d = new Date(ts * 1000), today = new Date(), y = new Date(Date.now() - 86400000)
    return d.toDateString() === today.toDateString() ? 'today' : d.toDateString() === y.toDateString() ? 'yesterday' : day(ts)
  }
  const money = (v: number) => Number.isInteger(v) ? `$${v}` : `$${v.toFixed(2)}`
  const bytes = (t: string) => new TextEncoder().encode(t).length
  const lineCount = (t: string) => t ? t.replace(/\n$/, '').split('\n').length : 0
  const wide = () => matchMedia('(min-width: 601px)').matches
  const columns = matchMedia('(min-width: 1100px)')
  const store = {
    get<T>(k: string): T | null { try { const v = localStorage.getItem(k); return v ? JSON.parse(v) as T : null } catch { return null } },
    set(k: string, v: unknown) { try { if (v == null) localStorage.removeItem(k); else localStorage.setItem(k, JSON.stringify(v)) } catch {} },
  }
  // Each card's fold is this device's (a convenience: a page with none still works): open wider than a
  // phone, closed on one, until the user folds it
  let openState: Record<string, boolean> = {}
  const readOpen = () => { const v = store.get<Record<string, boolean>>(OPEN_KEY); openState = v && typeof v === 'object' ? v : {} }
  const isOpen = (k: string) => typeof openState[k] === 'boolean' ? openState[k] : wide()
  // Lines added and dropped from ``a`` to ``b``, in order (a longest common run): the clash's "Saved now"
  function lineDiff(a: string, b: string): { op: ' ' | '+' | '-'; text: string }[] {
    const x = a.split('\n'), y = b.split('\n'), n = x.length, m = y.length
    const L: number[][] = Array.from({ length: n + 1 }, () => new Array<number>(m + 1).fill(0))
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) L[i][j] = x[i] === y[j] ? L[i + 1][j + 1] + 1 : Math.max(L[i + 1][j], L[i][j + 1])
    const out: { op: ' ' | '+' | '-'; text: string }[] = []
    let i = 0, j = 0
    while (i < n && j < m) {
      if (x[i] === y[j]) { out.push({ op: ' ', text: x[i] }); i++; j++ }
      else if (L[i + 1][j] >= L[i][j + 1]) out.push({ op: '-', text: x[i++] })
      else out.push({ op: '+', text: y[j++] })
    }
    while (i < n) out.push({ op: '-', text: x[i++] })
    while (j < m) out.push({ op: '+', text: y[j++] })
    return out
  }

  // ---- what the server said ----
  let rows: SettingRow[] | null = null
  let why = ''                    // the last read's failure, shown while there are no rows
  let reads = 0, wrote = 0        // a read that left before a write was answered is dropped: the write's rows are newer
  let driverWho = ''              // the state's driver.who: one name, or none known
  const row = (key: string) => rows ? rows.find(r => r.key === key) : undefined
  const pageRow = () => row(PAGE)
  const pageText = () => String(pageRow()?.value ?? '')
  const version = () => pageRow()?.version ?? ''
  // the driver as the page names it: the listener's, else the one the rows were written for
  const who = () => driverWho && !driverWho.includes(' or ') ? driverWho : (row(ASKS)?.who || STORY_DRIVERS['any']!.who)

  // ---- the user's edits: one draft for the inline box and the phone's sheet ----
  // `base` the version the edit began from, `baseText` that version's text (the clash's "since your base")
  interface Draft { text: string; base: string; baseText: string; ts?: number }
  let draft: Draft | null = null
  let offer: Draft | null = null          // a draft this device kept (wb-studio-draft), offered back once
  let offered = false                     // looked for it once, at the first rows
  let clash: { now: string; version: string; edited?: { ts: number; by: string } | null; tab: 'mine' | 'saved' } | null = null
  let confirming = false                  // Cancel with changes: "Throw away your changes?"
  let saving = false
  let refusal = ''                        // a Save refused (not a clash), kept under the editor until the next
  let sheetOpen = false
  let limitPending: { value: string | null } | null = null
  let limitRefusal = ''
  let dropping = ''                       // the note whose Drop waits
  let notesRefusal = ''
  let asking = ''                         // Asking first's write out: 'level', or the topic whose line is
  let askRefusal = ''
  let askDrop = ''                        // the level whose inline confirm is shown: what it would drop (#1747)

  function setDraft(text: string) {
    if (text === pageText() && (!draft || draft.base === version())) draft = null
    else draft = { text, base: draft ? draft.base : version(), baseText: draft ? draft.baseText : pageText(), ts: Date.now() }
    store.set(DRAFT_KEY, draft)  // kept on this device: a phone discards a background tab
    refusal = ''
    if (!draft) { confirming = false; clash = null }
    fillPage()
  }
  function forget() {
    draft = null; clash = null; confirming = false; refusal = ''
    store.set(DRAFT_KEY, null)
  }

  // ---- writes: one at a time, through the settings table ----
  let queue: Promise<unknown> = Promise.resolve()
  function write(key: string, value: string | null): Promise<{ ok: boolean; status: number; body: any }> {
    const go = async () => {
      document.dispatchEvent(new CustomEvent('wb-settings-wrote', { detail: true }))  // Settings: this change isn't news
      let r: { ok: boolean; status: number; body: any }
      try {
        const res = await WB.post('/api/settings', { key, value })
        const body = await res.json().catch(() => ({}))
        r = { ok: res.ok && !!body.ok, status: res.status, body }
      } catch { r = { ok: false, status: 0, body: {} } }
      wrote = reads + 1
      if (Array.isArray(r.body.rows)) rows = r.body.rows
      document.dispatchEvent(new CustomEvent('wb-settings-wrote', { detail: false }))
      return r
    }
    const p = queue.then(go, go)
    queue = p.catch(() => {})
    return p
  }
  async function save(text: string, base: string) {
    if (saving) return
    saving = true; refusal = ''
    fillPage()
    const r = await write(PAGE, JSON.stringify({ text, base }))
    saving = false
    if (r.ok) {
      // what was typed while the save was out stays a draft on the saved version: forget() and the
      // fill put the saved text back over it (the PR B review, 2026-12-02)
      const later = draft && draft.text !== text && draft.text !== pageText() ? draft.text : null
      forget()
      if (later === null) closeSheet()
      else { draft = { text: later, base: version(), baseText: pageText(), ts: Date.now() }; store.set(DRAFT_KEY, draft) }
      WB.toast('How you work saved.')
    } else if (r.body.clash && typeof r.body.clash.version === 'string') {
      // changed since this draft's base: the switch between yours and the page as it is now, inline
      if (!draft) draft = { text, base, baseText: pageText() }
      clash = { now: String(r.body.clash.text ?? ''), version: r.body.clash.version, edited: r.body.clash.edited, tab: 'mine' }
    } else {
      refusal = r.status === 0 ? "The computer didn't answer: your draft is kept on this device."
        : `How you work wasn't saved: ${String(r.body.error || `the server said ${r.status}`).replace(/^wb: /, '')}`
    }
    update()
  }
  async function setLimit(value: string | null) {
    limitPending = { value }; limitRefusal = ''
    fillLimit()
    const r = await write(LIMIT, value)
    limitPending = null
    if (!r.ok) limitRefusal = r.body.page || `The limit wasn't changed: ${String(r.body.error || (r.status ? `the server said ${r.status}` : "the computer didn't answer")).replace(/^wb: /, '')}`
    update()
  }
  async function drop(note: StudioNote) {
    if (dropping) return
    dropping = note.id; notesRefusal = ''
    update()
    const r = await write(DROP, note.id)
    dropping = ''
    if (r.ok) WB.toast(`Dropped: ${note.text.length > 48 ? note.text.slice(0, 47).trimEnd() + '…' : note.text}`)
    else notesRefusal = `That note wasn't dropped: ${String(r.body.error || (r.status ? `the server said ${r.status}` : "the computer didn't answer")).replace(/^wb: /, '')}`
    update()
  }

  // Asking first (#1720): the level through its Settings row, a topic's line through the card's own row
  // ({topic, mode, base}: refused over a page changed since it was read, as a Save is)
  async function askWrite(what: string, key: string, value: string, done: string) {
    if (asking) return
    asking = what; askRefusal = ''
    update()
    const r = await write(key, value)
    asking = ''
    if (r.ok) WB.toast(done)
    else askRefusal = r.body.page || `Not changed: ${String(r.body.error || (r.status ? `the server said ${r.status}` : "the computer didn't answer")).replace(/^wb: /, '')}`
    update()
  }
  const setLevel = (v: string) => { askDrop = ''; return askWrite('level', LEVEL, v, `Asking first: ${v}.`) }
  // a switch is its topic's line, never or always; under a level the same write makes it Custom from
  // it (#1747: "if you … try to hit a grayed out slider then it turns on custom and unlocks the grid")
  const setSwitch = (t: AskTopic, ask: boolean, locked: boolean) => askWrite(t.topic, ASKS,
    JSON.stringify({ topic: t.topic, mode: ask ? 'always' : 'never', base: version() }),
    `${locked ? 'Custom: ' : ''}${t.topic} ${ask ? 'asks' : "doesn't ask"}, in How you work.`)

  async function load() {
    const n = ++reads
    try {
      const r = await WB.api('/api/settings?group=studio')
      const body = await r.json().catch(() => ({}))
      if (n < wrote) return
      if (r.ok && Array.isArray(body.rows)) { rows = body.rows; why = '' }
      else why = body.error || `the server said ${r.status}`
    } catch { if (n >= wrote) why = "the computer can't be reached" }
    if (!offered && rows) {
      offered = true
      const kept = store.get<Draft>(DRAFT_KEY)
      if (kept && typeof kept.text === 'string' && typeof kept.base === 'string' && kept.text !== pageText()) {
        offer = { text: kept.text, base: kept.base, baseText: typeof kept.baseText === 'string' ? kept.baseText : '', ts: kept.ts }
        openState.page = true             // where the offer is said
      } else if (kept) store.set(DRAFT_KEY, null)
    }
    update()
  }

  // ---- the view's parts, built once ----
  let root: HTMLElement | null = null
  const head = el('div', 'sd-head')
  const intro = el('p', 'sd-intro')
  const failBox = el('div', 'card sd-fail')
  const cols = el('div', 'sd-cols')
  const left = el('div', 'sd-col'), right = el('div', 'sd-col')
  const foot = el('p', 'small sd-foot')
  head.append(intro)

  // a folded card: <details>, its <summary> the name and, closed, one line of its state
  interface Card { box: HTMLDetailsElement; title: HTMLElement; sum: HTMLElement; body: HTMLElement; sig: string }
  function card(k: string): Card {
    const box = el('details', 'card set-fold sd-card')
    box.dataset.card = k
    const summary = el('summary', 'set-fold-head')
    const title = el('h3', ''), sum = el('span', 'small set-sum')
    summary.append(title, sum)
    const body = el('div', 'sd-body')
    box.append(summary, body)
    box.addEventListener('toggle', () => { if (box.open !== isOpen(k)) { openState[k] = box.open; store.set(OPEN_KEY, openState) } })
    return { box, title, sum, body, sig: '' }
  }
  const chooseCard = card('choose'), pageCard = card('page'), foundCard = card('found'), notesCard = card('notes')
  const askCard = card('asking')
  const CARDS: [string, Card][] = [['choose', chooseCard], ['page', pageCard], ['asking', askCard], ['found', foundCard], ['notes', notesCard]]
  // a card's body drawn again only when what it shows changed: a background read never swaps a button
  // out from under a press
  const fill = (c: Card, sig: string, draw: (body: DocumentFragment) => void) => {
    if (c.sig === sig) return
    c.sig = sig
    const out = document.createDocumentFragment()
    draw(out)
    c.body.replaceChildren(out)
  }
  // an age said in a line ("Found by Claude in the terminal · 2 h ago"): its words kept fresh in place
  // at each read (refreshAges), so a card isn't drawn again only because a minute went by
  const aged = <K extends keyof HTMLElementTagNameMap>(tag: K, cls: string, ts: number, words: (age: string) => string) => {
    const e = el(tag, cls, words(ago(ts)))
    e.title = when(ts)
    agedWords.set(e, () => { e.textContent = words(ago(ts)) })
    return e
  }
  const agedWords = new WeakMap<Element, () => void>()
  const refreshAges = () => { if (root) for (const e of root.querySelectorAll('.sd-aged')) agedWords.get(e)?.() }

  // How you work's parts: the hint, a kept draft's offer, the clash, the inline editor (wider than a
  // phone), the phone's preview and Edit, who changed it, the Ask link, then the paid limit
  const hint = el('p', 'small sd-hint')
  const offerBox = el('div', 'sd-offer')
  const clashBox = el('div', 'sd-clash')
  const inline = el('div', 'sd-inline')
  const ta = el('textarea', 'sd-text')
  ta.rows = 8
  ta.placeholder = PLACEHOLDER
  ta.setAttribute('aria-label', 'How you work')
  ta.spellcheck = true
  const savedView = el('div', 'sd-saved')     // the clash's "Saved now": read-only, its changes since your base
  savedView.setAttribute('role', 'region')
  savedView.setAttribute('aria-label', 'How you work as it is saved now')
  const bar = el('div', 'sd-bar')
  const saveBtn = button('plain sd-save', 'Save', () => { if (draft) save(draft.text, draft.base) })
  const cancelBtn = button('plain', 'Cancel', () => cancel())
  const unsaved = el('span', 'small sd-unsaved', 'Unsaved')
  const sizeLine = el('span', 'small sd-size')
  bar.append(saveBtn, cancelBtn, unsaved, sizeLine)
  const confirmBox = el('div', 'sd-confirm')
  const refusedLine = el('p', 'small set-refused sd-refused')
  inline.append(ta, savedView, bar)
  const preview = el('div', 'sd-preview')
  const editBtn = button('plain sd-edit', 'Edit', () => openSheet())
  const changedLine = el('p', 'small set-changed sd-changed')
  const writeAsk = askLink('', () => ASK.write)  // named at each fill: fillPage, as the driver is
  // the paid limit: the settings table's number row, its unit dollars a request
  const limitBox = el('div', 'sd-limit')
  const limitLabel = el('div', 'set-label', 'Ask before paid media over')
  const limitLine = el('div', 'set-num')
  const limitInput = el('input', 'set-text')
  limitInput.type = 'text'; limitInput.inputMode = 'decimal'; limitInput.placeholder = 'off'
  limitInput.setAttribute('aria-label', 'Ask before paid media over, in dollars a request')
  const limitOff = button('plain set-off', 'Off', () => setLimit(null))
  limitOff.addEventListener('mousedown', e => e.preventDefault())  // the box's blur doesn't send first
  limitLine.append(el('span', 'set-unit', '$'), limitInput, el('span', 'set-unit', 'a request'), limitOff)
  const limitSays = el('p', 'small set-says')
  const limitRefused = el('p', 'small set-refused')
  limitBox.append(limitLabel, limitLine, limitSays, limitRefused)
  let limitWas = ''
  const limitGo = (asked: boolean) => {
    const v = limitInput.value.trim()
    if (v && (asked || v !== limitWas)) setLimit(v)  // empty sends nothing: off is the Off button's
  }
  limitInput.addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); limitGo(true) }
    else if (e.key === 'Escape') { limitInput.value = limitWas; limitInput.blur() }
  })
  limitInput.addEventListener('blur', () => limitGo(false))
  pageCard.body.append(hint, offerBox, clashBox, inline, confirmBox, refusedLine, preview, editBtn, changedLine, writeAsk,
    el('hr', 'sd-rule'), limitBox)

  ta.addEventListener('input', () => { setDraft(ta.value); grow() })
  ta.addEventListener('keydown', e => {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey) && draft) { e.preventDefault(); save(draft.text, draft.base) }
    else if (e.key === 'Escape' && draft) { e.preventDefault(); cancel() }
  })
  // 8 rows at first, growing with the text to 60% of the screen, then scrolling
  function grow() {
    ta.style.height = 'auto'
    ta.style.height = Math.min(ta.scrollHeight + 2, Math.round(innerHeight * 0.6)) + 'px'
  }
  function cancel() {
    if (sheetOpen && !draft) { closeSheet(); return }
    if (!draft) return
    confirming = true
    fillPage()
  }

  // ---- the phone's editor: a sheet over the view (600 px and narrower), Save in its top bar ----
  const sheet = el('div', 'sd-sheet')
  sheet.hidden = true
  sheet.setAttribute('role', 'dialog')
  sheet.setAttribute('aria-modal', 'true')
  sheet.setAttribute('aria-label', 'Edit How you work')
  const sheetBar = el('div', 'sd-sheet-bar')
  const sheetCancel = button('sd-sheet-btn', 'Cancel', () => cancel())
  const sheetSave = button('sd-sheet-btn sd-sheet-save', 'Save', () => { const t = sheetTa.value; save(t, draft ? draft.base : version()) })
  sheetBar.append(sheetCancel, el('b', 'sd-sheet-title', 'How you work'), sheetSave)
  const sheetTop = el('div', 'sd-sheet-top')   // the confirm, the clash and a refusal, over the box
  const sheetTa = el('textarea', 'sd-sheet-text')
  sheetTa.placeholder = PLACEHOLDER
  sheetTa.setAttribute('aria-label', 'How you work')
  const sheetSaved = el('div', 'sd-saved sd-sheet-saved')
  const sheetFoot = el('p', 'small sd-sheet-foot', 'Draft kept on this phone')
  sheet.append(sheetBar, sheetTop, sheetTa, sheetSaved, sheetFoot)
  sheetTa.addEventListener('input', () => setDraft(sheetTa.value))
  sheetTa.addEventListener('keydown', e => { if (e.key === 'Escape') { e.preventDefault(); cancel() } })
  function openSheet() {
    if (wide()) { pageCard.box.open = true; ta.focus(); return }  // wider: the box is inline
    sheetOpen = true
    sheetTa.value = draft ? draft.text : pageText()
    sheet.hidden = false
    document.body.classList.add('sd-sheet-on')
    fillPage()
    sheetTa.focus()
    try { sheetTa.setSelectionRange(sheetTa.value.length, sheetTa.value.length) } catch {}
  }
  function closeSheet() {
    if (!sheetOpen) return
    sheetOpen = false
    sheet.hidden = true
    document.body.classList.remove('sd-sheet-on')
    if (document.activeElement === sheetTa) sheetTa.blur()
    if (WB.current() === 'studio') editBtn.focus({ preventScroll: true })
  }

  // ---- filling the parts ----
  // the clash, the confirm and a refusal: in the sheet while it is open, else in the card
  function fillPage() {
    const p = pageRow(), text = pageText(), ver = version(), w = who()
    const lim = row(LIMIT)?.value
    const lines = p ? Number(p.lines) || 0 : 0
    pageCard.title.textContent = 'How you work'
    // Off is no limit, not "asks for any paid call": spend is Asking first's (#1720's review, 2026-12-03)
    pageCard.sum.textContent = !ver ? 'not written' : `${typeof lim === 'number' ? `asks over ${money(lim)}` : 'no paid limit'} · ${plural(lines, 'line')}`
    // yours and the driver's: it adds what it learns and says each change (the owner, 2026-12-02:
    // "the workbench is automatically molded to him"; the user alone changing it was too rigid)
    hint.textContent = `In your words: what you make, the apps you like, what you'll pay for and when to ask first, and anything never to do. ${w} reads this before media work. Yours and ${w}'s: ${w} adds what it learns about how you work and tells you each change; edit anything.`
    writeAsk.textContent = ver ? `Ask ${w} to bring it up to date` : `Ask ${w} to write it`
    // the inline box: the draft, else the page (its caret kept when the text is the same)
    const want = draft ? draft.text : text
    if (ta.value !== want) {
      const at = document.activeElement === ta ? [ta.selectionStart, ta.selectionEnd] : null
      ta.value = want
      if (at) try { ta.setSelectionRange(Math.min(at[0], want.length), Math.min(at[1], want.length)) } catch {}
    }
    if (sheetOpen && sheetTa.value !== want && document.activeElement !== sheetTa) sheetTa.value = want
    const size = bytes(want), max = Number(p?.max) || 8000, over = size > max
    saveBtn.hidden = cancelBtn.hidden = unsaved.hidden = !draft
    // while a clash shows, its own buttons decide: a plain Save from the old base would only clash again
    const held = !!(clash && draft)
    saveBtn.disabled = saving || over || held
    saveBtn.textContent = saving ? 'Saving…' : 'Save'
    sizeLine.hidden = size < max * 0.9
    sizeLine.textContent = over ? `${(size - max).toLocaleString()} bytes over: How you work holds ${max.toLocaleString()} at most`
      : `${size.toLocaleString()} of ${max.toLocaleString()} bytes`
    sheetSave.disabled = saving || over || held || (sheetTa.value === text && (!draft || draft.base === ver))
    sheetSave.textContent = saving ? 'Saving…' : 'Save'
    sheetFoot.hidden = !draft
    // the phone's read-only preview: its first lines, a faded edge when there are more
    const shown = text.split('\n').slice(0, PREVIEW_LINES).join('\n')
    preview.textContent = shown
    preview.hidden = !ver || !text.trim()
    preview.classList.toggle('sd-more', lineCount(text) > PREVIEW_LINES)
    editBtn.textContent = ver && text.trim() ? 'Edit' : 'Write it'
    const e = p?.edited, t = typeof p?.ts === 'number' ? p.ts : null
    // the log's writer when it is the newest change (a hand edit of the file has none)
    const by = e && (t == null || e.ts >= t - 5) ? BY[e.by] || e.by : ''
    const at = e && by ? e.ts : t
    changedLine.hidden = !ver || at == null
    if (at != null) { changedLine.textContent = `Changed${by ? ` by ${by}` : ''} · ${ago(at)}`; changedLine.title = when(at) }
    // the offer, the clash, the confirm and a refusal, where the user is (the sheet while it is open),
    // drawn again only when one of them changed: typing redraws none of their buttons
    const sig = JSON.stringify([offer && !draft ? offer.ts ?? 0 : null, clash && draft ? [clash.tab, clash.version] : null,
      confirming && !!draft, refusal, sheetOpen])
    if (sig !== boxesSig) { boxesSig = sig; drawBoxes() }
    // the clash's "Saved now" in the box's place
    const showSaved = !!(clash && draft && clash.tab === 'saved')
    ta.hidden = showSaved; sheetTa.hidden = showSaved
    savedView.hidden = !showSaved || sheetOpen; sheetSaved.hidden = !showSaved || !sheetOpen
    if (showSaved) drawSaved(sheetOpen ? sheetSaved : savedView)
    if (!ta.hidden) grow()
  }
  let boxesSig = ''
  function drawBoxes() {
    offerBox.replaceChildren(); sheetTop.replaceChildren(); confirmBox.replaceChildren(); clashBox.replaceChildren()
    if (offer && !draft) {                // a kept draft offered back, once
      const o = offer
      offerBox.append(el('p', 'small', `Unsaved draft from ${o.ts ? ago(o.ts / 1000) : 'earlier'}.`),
        button('plain', 'Keep editing', () => { draft = { text: o.text, base: o.base, baseText: o.baseText }; offer = null; store.set(DRAFT_KEY, draft); fillPage(); openSheet() }),
        button('plain', 'Throw it away', () => { offer = null; store.set(DRAFT_KEY, null); fillPage() }))
    }
    if (clash && draft) drawClash(sheetOpen ? sheetTop : clashBox)
    if (confirming && draft) {
      const box = el('div', 'sd-ask-inline')
      box.append(el('p', 'small', 'Throw away your changes?'),
        button('plain', 'Throw away', () => { forget(); closeSheet(); fillPage() }),
        button('plain', 'Keep editing', () => { confirming = false; fillPage(); (sheetOpen ? sheetTa : ta).focus() }))
      ;(sheetOpen ? sheetTop : confirmBox).append(box)
    }
    refusedLine.hidden = !refusal || sheetOpen
    refusedLine.textContent = refusal
    if (refusal && sheetOpen) sheetTop.append(el('p', 'small set-refused', refusal))
  }
  // "Claude changed How you work 2 min ago, while you were editing." and the switch between the two;
  // its buttons read the draft when pressed, as typing goes on under them
  function drawClash(at: HTMLElement) {
    const c = clash!
    const box = el('div', 'sd-clash-box')
    const by = c.edited ? BY[c.edited.by] || c.edited.by : ''
    const since = c.edited ? ` ${ago(c.edited.ts)}` : ''
    box.append(para('small set-refused', by === 'you' ? `You changed How you work on another device${since}, while you were editing here.`
      : by && by !== 'you in the terminal' ? `${by.charAt(0).toUpperCase()}${by.slice(1)} changed How you work${since}, while you were editing.`
      : `How you work changed${since}, while you were editing.`))
    const seg = el('div', 'seg sd-seg')
    seg.setAttribute('role', 'radiogroup')
    seg.setAttribute('aria-label', 'Which to show')
    for (const [tab, label] of [['mine', 'Yours (not saved)'], ['saved', 'Saved now']] as const) {
      const b = button('', label, () => { if (clash) { clash.tab = tab; fillPage() } })
      b.setAttribute('role', 'radio')
      b.setAttribute('aria-checked', String(c.tab === tab))
      b.tabIndex = c.tab === tab ? 0 : -1
      seg.append(b)
    }
    seg.addEventListener('keydown', e => WB.roving(e, [...seg.querySelectorAll<HTMLElement>('[role="radio"]')]))
    const acts = el('div', 'set-actions')
    acts.append(button('plain', 'Save yours over it', () => { if (draft && clash) save(draft.text, clash.version) }),
      button('plain', 'Use the saved one', () => { forget(); closeSheet(); fillPage() }))
    box.append(seg, acts, askLink(`Ask ${who()} to merge them`, () => `${ASK.merge}\n\n${draft ? draft.text : ''}`))
    at.append(box)
  }
  function drawSaved(at: HTMLElement) {
    at.replaceChildren()
    for (const l of lineDiff(draft!.baseText, clash!.now)) {
      const p = el('div', l.op === '+' ? 'sd-add' : l.op === '-' ? 'sd-del' : 'sd-same')
      if (l.op !== ' ') p.append(el('span', 'sd-mark', l.op === '+' ? '+ ' : '− '))
      p.append(l.text || ' ')
      if (l.op === '-') p.setAttribute('aria-label', `dropped: ${l.text}`)
      if (l.op === '+') p.setAttribute('aria-label', `added: ${l.text}`)
      at.append(p)
    }
  }
  function fillLimit() {
    const r = row(LIMIT)
    const v = limitPending ? limitPending.value : r?.value
    const off = v == null || v === '' || v === 'off'
    limitWas = off ? '' : String(v)
    if (document.activeElement !== limitInput) limitInput.value = limitWas
    limitOff.setAttribute('aria-pressed', String(off))
    limitOff.disabled = !!limitPending
    limitSays.textContent = r?.says || ''
    limitSays.hidden = !r?.says
    limitRefused.textContent = limitRefusal
    limitRefused.hidden = !limitRefusal
  }

  // What the driver can use: rows by what each makes, the most direct first (found.json's order)
  function tags(it: StudioItem) {
    const out: { t: string; cls?: string }[] = []
    for (const h of it.how) {
      if (h === 'generator') out.push({ t: it.online ? 'generator' : 'generator · this computer' })
      else out.push({ t: h === 'howto' ? 'how-to' : h })
    }
    if (it.missing) out.push({ t: 'named in How you work, not found here' })
    if (it.online) out.push({ t: 'online' })
    if (it.paid) out.push({ t: 'paid' })
    if (it.online && it.files_to) out.push({ t: `files go to ${it.files_to}` })
    if (it.only_in) out.push({ t: `only in ${it.only_in}` })
    if (it.new) out.push({ t: 'new', cls: 'sd-new' })
    return out
  }
  function itemRow(it: StudioItem) {
    const li = el('li', 'sd-item')
    li.append(el('span', 'sd-name', it.name))
    const t = el('span', 'small sd-tags')
    tags(it).forEach((x, i) => { if (i) t.append(' · '); t.append(x.cls ? el('span', x.cls, x.t) : x.t) })
    li.append(t)
    return li
  }
  const projectOf = (path: string) => path.replace(/\/\.workbench\/recipe\.md$/, '').replace(/^\/(?:home|Users)\/[^/]+(?=\/|$)/, '~')
  function fillFound() {
    const r = row('studio.found'), f = r?.found || null, w = who()
    foundCard.title.replaceChildren(el('span', 'sd-what', 'What '), `${w} can use`)
    // what it can make, Other aside: a phone's summary truncates at about 30 characters, the age last
    const present = f ? GROUPS.filter(([g]) => g !== 'other' && f.items.some(it => it.group === g)).map(([, , short]) => short) : []
    foundCard.sum.textContent = !f ? 'not looked yet' : `${present.length ? present.join(', ') + ' · ' : ''}${ago(f.ts)}`
    fill(foundCard, JSON.stringify([f, w]), body => {
      if (!f) {
        body.append(para('small', `${w} hasn't looked yet. It looks the first time you ask for a picture, a sound or a video edit.`),
          askLink(`Ask ${w} to look now`, () => ASK.look))
        return
      }
      body.append(aged('p', 'small sd-found sd-aged', f.ts, a => `Found by ${f.who} in the ${f.where || 'terminal'} · ${a}`),
        askLink('Look again', () => ASK.look))
      if (!f.items.length) {
        body.append(para('small', 'Nothing for pictures, sound or video on this computer. That\'s fine for code work: ask when you need something.'))
        return
      }
      const c = f.counts
      const counts = [plural(c.apps, 'app'), `${c.connected} connected`, plural(c.commands, 'command'), plural(c.generators, 'generator'),
        plural(c.howtos, 'how-to')].filter(x => !/^0 /.test(x))
      if (counts.length) body.append(el('p', 'small sd-counts', counts.join(' · ')))
      const legend = el('details', 'sd-legend')
      legend.append(el('summary', 'small', 'What the tags mean'))
      const dl = el('ul', 'small sd-legend-list')
      for (const [t, d] of [['connected', `${w} drives it directly`], ['command', `${w} runs it`], ['how-to', `instructions ${w} follows`],
        ['generator', 'makes files, on this computer or online'], ['app', 'installed: you work in it'],
        ['online · files go to …', 'your files go to that service'], ['new', 'found in this look']]) {
        const li = el('li'); li.append(el('b', '', t), `: ${d}`); dl.append(li)
      }
      legend.append(dl)
      body.append(legend, el('p', 'small sd-dim', `${w} uses these itself; coding agents get only ffmpeg, ffprobe, magick and a connected app you name for them in commands.json.`))
      let first = true
      for (const [g, name] of GROUPS) {
        const items = f.items.filter(it => it.group === g)
        if (!items.length) continue
        const box = el('details', 'sd-group')
        box.open = wide() || first   // on a phone only the first group starts open
        first = false
        const s = el('summary')
        s.append(el('span', 'sd-gname', name), el('span', 'sd-gcount', String(items.length)),
          el('span', 'small sd-gnames', items.slice(0, 3).map(i => i.name).join(', ') + (items.length > 3 ? ' …' : '')))
        box.append(s)
        const list = el('ul', 'sd-items')
        items.slice(0, GROUP_SHOWN).forEach(it => list.append(itemRow(it)))
        box.append(list)
        if (items.length > GROUP_SHOWN) {
          const more = el('details', 'sd-more')
          more.append(el('summary', 'small', `and ${items.length - GROUP_SHOWN} more in ${name}`))
          const rest = el('ul', 'sd-items')
          items.slice(GROUP_SHOWN).forEach(it => rest.append(itemRow(it)))
          more.append(rest)
          box.append(more)
        }
        body.append(box)
      }
      if (f.howtos_other) body.append(el('p', 'small sd-dim', `Other how-tos · ${f.howtos_other}: instructions that pair with no tool here`))
      if (f.items.every(it => COMMAND_ONLY.has(it.name))) {
        body.append(para('small', `Enough for cuts, conversions, captions and loudness. For drawing or generating, tell ${w} what you make and ask what to add.`),
          askLink(`Ask ${w} what to add`, () => ASK.add))
      }
      if (f.sees_images === false) body.append(para('small', `This model can't look at pictures, so ${w} checks them by measuring: size, colours, loudness.`))
      if (f.recipes && f.recipes.length) {
        const p = el('p', 'small sd-recipes')
        p.append('Recipes: ')
        f.recipes.forEach((x, i) => {
          if (i) p.append(', ')
          const s = aged('span', 'sd-aged', x.seen, a => `${projectOf(x.path)} · seen ${a}`)
          s.title = `${x.path} · ${when(x.seen)}`
          p.append(s)
        })
        body.append(p)
      }
    })
  }
  function fillNotes() {
    const r = row('studio.learned'), notes = r?.notes || [], w = who()
    notesCard.title.textContent = `${w}'s notes`
    notesCard.sum.textContent = notes.length ? `${notes.length} · newest ${dayWord(notes[0].ts)}` : 'none'
    fill(notesCard, JSON.stringify([notes, w, dropping, notesRefusal]), body => {
      if (!notes.length) { body.append(para('small', `None yet. When a tool surprises ${w}, it notes it here and tells you.`)); return }
      body.append(el('p', 'small sd-dim', 'Notes about tools only. What you like goes in How you work.'))
      const line = (n: StudioNote, i: number) => {
        const li = el('li', 'sd-note')
        li.dataset.id = n.id
        const d = el('span', 'small sd-day', `${i + 1} · ${day(n.ts)}`)
        d.title = when(n.ts)
        const b = button('plain sd-drop', dropping === n.id ? 'Dropping…' : 'Drop', () => drop(n))
        b.disabled = !!dropping
        b.setAttribute('aria-label', `Drop note ${i + 1}: ${n.text}`)
        li.append(d, para('sd-note-text', n.text), b)
        return li
      }
      const list = el('ol', 'sd-notes')
      notes.slice(0, NOTES_SHOWN).forEach((n, i) => list.append(line(n, i)))
      body.append(list)
      if (notes.length > NOTES_SHOWN) {
        const more = el('details', 'sd-more')
        more.append(el('summary', 'small', `and ${notes.length - NOTES_SHOWN} more`))
        const rest = el('ol', 'sd-notes')
        notes.slice(NOTES_SHOWN).forEach((n, i) => rest.append(line(n, i + NOTES_SHOWN)))
        more.append(rest)
        body.append(more)
      }
      if (notesRefusal) body.append(el('p', 'small set-refused', notesRefusal))
      body.append(askLink(`Ask ${w} about these notes`, () => ASK.notes(w)))
    })
  }
  function fillChoose() {
    const r = row('studio.choose'), lines = r?.choose || [], w = who()
    const by = row('studio.found')?.found?.who || w
    chooseCard.box.hidden = !lines.length   // none yet: the card isn't shown
    chooseCard.title.textContent = `How ${w} will choose`
    const ts = typeof r?.ts === 'number' ? r.ts : null
    chooseCard.sum.textContent = `${lines.length}${ts != null ? ` · ${ago(ts)}` : ''}`
    fill(chooseCard, JSON.stringify([lines, ts, r?.stale, by, w]), body => {
      if (ts != null) body.append(aged('p', 'small sd-found sd-aged', ts,
        a => `Written by ${by} in the terminal · ${a}${r?.stale ? ' · before your last change to How you work' : ''}`))
      const list = el('ul', 'sd-choose')
      for (const l of lines) {
        const m = /^(.*?)\s*(\([^()]+\))$/.exec(l)
        const li = el('li')
        li.append(m ? m[1] : l)
        if (m) li.append(' ', el('span', 'small sd-src', m[2]))
        list.append(li)
      }
      body.append(list, askLink('Change how it chooses', () => ASK.choose))
    })
  }
  function fillHead() {
    const a = row(ASKS)
    intro.textContent = a?.intro || ''
    foot.textContent = a?.precedence || ''
  }
  // a radio group of buttons, as the clash's switch is (a class of its own: the browser test finds the
  // clash's by .sd-seg): the arrows move between them, a click picks one
  function radios(label: string, options: [string, string][], now: string, busy: boolean, pick: (v: string) => void) {
    const seg = el('div', 'seg sd-ask-seg')
    seg.setAttribute('role', 'radiogroup')
    seg.setAttribute('aria-label', label)
    for (const [v, text] of options) {
      const b = button('', text, () => { if (v !== now) pick(v) })
      b.setAttribute('role', 'radio')
      b.setAttribute('aria-checked', String(v === now))
      b.tabIndex = v === now ? 0 : -1
      b.disabled = busy
      seg.append(b)
    }
    seg.addEventListener('keydown', e => WB.roving(e, [...seg.querySelectorAll<HTMLElement>('[role="radio"]')]))
    return seg
  }
  // Asking first (#1720, the owner, 2026-12-03; Custom, #1747, 2026-12-04): the level (Never, Normal,
  // Careful, Custom), then each topic's switch, Ask or Don't ask, and why. Under a level the switches are
  // drawn grayed at its verdicts, and a click on one is Custom from that level and the click, one write;
  // under Custom each is the user's line. A level chosen over lines first says, inline, what it drops
  const ASK_NAMES: Record<string, string> = { never: 'Never', normal: 'Normal', careful: 'Careful', custom: 'Custom' }
  const levelName = (v: string) => ASK_NAMES[v] || v
  function pickLevel(r: SettingRow, v: string) {
    const drops = v === CUSTOM ? [] : (r.drops?.[v] || [])
    if (drops.length) { askDrop = v; update() }
    else setLevel(v)
  }
  function askSwitch(t: AskTopic, locked: boolean, base: string, busy: boolean) {
    const b = button(`sd-switch${locked ? ' sd-locked' : ''}`, t.ask ? 'Ask' : "Don't ask", () => setSwitch(t, !t.ask, locked))
    b.setAttribute('role', 'switch')
    b.setAttribute('aria-checked', String(t.ask))
    b.setAttribute('aria-label', `${t.topic}: ask first`)
    if (locked) b.title = `${levelName(base)} sets this: a click switches to Custom, from ${levelName(base)}`
    b.disabled = busy
    return b
  }
  function fillAsking() {
    const r = row(ASKS), w = who(), topics = r?.topics || [], level = String(r?.level || 'normal'), custom = !!r?.custom
    askCard.box.hidden = !r
    askCard.title.textContent = 'Asking first'
    const on = topics.filter(t => t.before).map(t => t.topic)   // offers and merge aren't stops before acting
    const said = custom ? `Custom (from ${levelName(level)})` : levelName(level)
    askCard.sum.textContent = r ? `${said} · ${on.length ? `asks before ${on.length}` : 'asks before nothing'}` : ''
    if (askDrop && !(r?.drops?.[askDrop] || []).length) askDrop = ''   // nothing left to drop: no confirm
    fill(askCard, JSON.stringify([level, custom, r?.levels, r?.drops, topics, r?.unknown, asking, askRefusal, askDrop, w]), body => {
      if (!r) return
      body.append(el('p', 'small sd-dim', `How often ${w} stops to ask you before it acts.`))
      const levels = (r.levels || []).map(c => [c.value, c.label.replace(/ \(default\)$/, '')] as [string, string])
      body.append(radios('Asking first', levels, custom ? CUSTOM : level, !!asking, v => pickLevel(r, v)))
      if (askDrop) {
        const box = el('div', 'sd-ask-inline sd-drops')
        box.append(el('p', 'small', `${levelName(askDrop)} sets every topic again and drops what you set: ${(r.drops?.[askDrop] || []).join(' · ')}.`),
          button('plain', `Switch to ${levelName(askDrop)}`, () => setLevel(askDrop)),
          button('plain', `Keep ${custom ? 'Custom' : levelName(level)}`, () => { askDrop = ''; update() }))
        body.append(box)
      }
      const says = (r.levels || []).find(c => c.value === (custom ? CUSTOM : level))?.says
      if (says) body.append(para('small set-says', custom ? `${says} You started from ${levelName(level)}.` : says))
      const list = el('ul', `sd-topics${custom ? '' : ' sd-preset'}`)
      for (const t of topics) {
        const li = el('li', 'sd-topic')
        li.dataset.topic = t.topic
        const top = el('div', 'sd-topic-head')
        top.append(el('span', 'sd-tname', t.about), askSwitch(t, !custom, level, !!asking))
        li.append(top, el('p', 'small sd-dim sd-why', `${t.topic} · ${t.why}`))
        list.append(li)
      }
      body.append(list)
      if (r.unknown?.length) body.append(el('p', 'small sd-dim', `In How you work, not a topic (ignored): ${r.unknown.join(', ')}`))
      if (askRefusal) body.append(el('p', 'small set-refused', askRefusal))
      body.append(el('p', 'small sd-dim', custom
        ? `Each switch you set is a line in How you work's Asking section, which beats the level; for github, coding and updates it sets that Settings row too. Choosing a level again drops them. ${w} adds one when you tell it, and says so.`
        : `The grayed switches are ${levelName(level)}'s. Click one, or choose Custom, to set each topic yourself, starting from ${levelName(level)}.`))
    })
  }
  // the cards' places: two columns from 1100 px (How you work and the notes on the left), else one
  // in the phone's order, the answer first
  function layout() {
    const want = columns.matches ? [[pageCard, askCard, notesCard], [chooseCard, foundCard]] : [[chooseCard, pageCard, askCard, foundCard, notesCard]]
    const holders = columns.matches ? [left, right] : [left]
    const same = holders.every((h, i) => h.childElementCount === want[i].length && want[i].every((c, j) => h.children[j] === c.box))
      && cols.childElementCount === holders.length
    if (same) return
    const focus = document.activeElement as HTMLElement | null
    want.forEach((cs, i) => holders[i].replaceChildren(...cs.map(c => c.box)))
    cols.replaceChildren(...holders)
    cols.classList.toggle('sd-two', columns.matches)
    if (focus && focus !== document.activeElement && document.contains(focus)) focus.focus({ preventScroll: true })
  }

  function update() {
    if (!root) return
    if (!rows) {
      failBox.replaceChildren()
      if (why) failBox.append(el('p', 'small', `Studio couldn't load: ${why}`), button('plain set-retry', 'Try again', load))
      root.replaceChildren(...(why ? [failBox] : []))
      return
    }
    if (!root.contains(cols)) {
      root.replaceChildren(head, cols, foot)
      for (const [k, c] of CARDS) c.box.open = isOpen(k)
    }
    layout()
    fillHead(); fillChoose(); fillPage(); fillLimit(); fillAsking(); fillFound(); fillNotes()
    refreshAges()
  }

  // ---- when to read ----
  let shown = false, timer = 0
  const poll = () => { clearInterval(timer); timer = shown ? setInterval(() => { if (!document.hidden) load() }, POLL_MS) : 0 }
  addEventListener('focus', () => { if (shown) load() })
  columns.addEventListener('change', () => { if (rows) update() })
  matchMedia('(min-width: 601px)').addEventListener('change', () => { if (wide()) closeSheet(); if (rows) update() })
  let rev: number | null = null
  WB.on('state', (s: ChatState) => {
    const w = s.driver && s.driver.who ? s.driver.who : ''
    const was = driverWho
    driverWho = w
    const ts = s.settings ? s.settings.ts : 0
    const moved = rev !== null && ts !== rev
    rev = ts
    // a change made anywhere (How you work or the limit moved), or another driver: the rows' own
    // sentences (the asks, the limit's) name the driver too, so they are read again with it
    if (shown && (moved || (w !== was && rows))) load()
    else if (w !== was && rows) update()
  })
  WB.view('studio', {
    mount(at: HTMLElement) { root = at; document.body.append(sheet) },
    show() { shown = true; readOpen(); poll(); load() },
    hide() { shown = false; poll(); closeSheet() },
  })
})()
