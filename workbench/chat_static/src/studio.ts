// The Studio view (the UX panel's spec, 2026-12-02; studio.py has the three truths and their owners):
// what the driver makes pictures, sound, video and 3D with, said where the user can see it (the owner:
// "it is described in the dashboard, no secret magic"). Its rows are the settings table's `studio`
// group (GET /api/settings?group=studio, settings.studio_rows): How you work (the user's to edit, the
// driver's to keep up to date as it learns them: the owner, 2026-12-02) goes through
// the one write path (POST /api/settings, `wb studio page --set-file`), logged in
// Recent changes, the driver's own writes too; What the driver can use and How it will choose are found.json as
// `wb studio` wrote it from the driver's own shell, never probed by the server, each media kind's default
// engine marked as Settings › Studio and media has it, a link to that row (#1751); the notes card holds the user's
// standing notes (wb notes: Asking's answers to offers, every declined one too, #1751) and the driver's
// notes on tools, each line with a Drop (the click is the yes). Asking first and the paid limit are Settings' (the
// owner-approved Studio vs Settings review, 2026-12-04: a choice from a set or a number is Settings', what
// the driver finds and learns is Studio's): How you work's card points there, as its Asking lines live in
// its Asking section. Settings skips the group and points here.
//
// The cards are built once and filled in place, never redrawn whole: the page's editor keeps its focus, caret and text through a background read, and a button is never swapped out
// between its press and its click. A card's body is drawn again only when its data changed.
(() => {
  'use strict'
  if (!window.WB) return
  const NOTES_SHOWN = 5          // the newest notes, then "and N more" folded
  const GROUP_SHOWN = 5          // a group's rows, then "and N more in <group>"
  const PREVIEW_LINES = 5        // the phone's read-only preview of How you work
  const POLL_MS = 30000          // the cards' ages again while shown (their data: the stream's `changed`, app.ts)
  const OPEN_KEY = 'wb-studio-open', DRAFT_KEY = 'wb-studio-draft'
  const PAGE = 'studio.page', DROP = 'studio.drop', USER_DROP = 'studio.user-drop'
  const GROUPS: [string, string, string][] = [['pictures', t('Pictures'), t('Pictures')], ['3d', '3D', '3D'],
    ['sound', t('Sound and music'), t('Sound')], ['video', t('Video'), t('Video')], ['other', t('Other'), t('Other')],
    // the online services the driver can use, a category apart from the local tools, last (the owner, 2026-12-04)
    ['services', t('Online services'), t('Services')]]
  const COMMAND_ONLY = new Set(['ffmpeg', 'ffprobe'])  // the lane's two: enough for cuts, not for drawing
  // who changed How you work, as settings-changes.jsonl's `by` says it, in the page's second person
  // what goes to the driver (ASK, the asks' texts) stays in English: the page's words alone are translated
  const BY: Record<string, string> = { web: t('you'), terminal: t('you in the terminal'), claude: 'Claude', opencode: 'OpenCode', agy: 'Antigravity', agent: t('a subagent'), other: t('another AI tool') }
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
  const PLACEHOLDER = [t('For example:'), t('I make pixel-art sprites and music for a small 2D game.'),
    t('Aseprite for sprites, Tiled for maps. Palette: art/main.gpl, sprites 32x32.'),
    t('Keep my originals; new versions go next to them.'), t("No AI copies of real people's voices.")].join('\n')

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
  const ago = (ts: number) => {
    const s = Math.max(0, Date.now() / 1000 - ts)
    return s < 60 ? t('just now') : s < 3600 ? t('{n} min ago', { n: Math.floor(s / 60) }) : s < 86400 ? t('{n} h ago', { n: Math.floor(s / 3600) }) : t('{n} d ago', { n: Math.floor(s / 86400) })
  }
  // a found item's kinds (found.json's `how`), the tags its row shows
  const TAGS: Record<string, string> = { connected: t('connected'), command: t('command'), howto: t('how-to'), service: t('service'), app: t('app') }
  // the local date and time, for an age's `title`: the age never changes colour or warns
  const when = (ts: number) => new Date(ts * 1000).toLocaleString(i18nLocales())
  const day = (ts: number) => new Date(ts * 1000).toLocaleDateString(lang() === 'en' ? 'en-US' : lang(), { month: 'short', day: 'numeric' })
  const dayWord = (ts: number) => {
    const d = new Date(ts * 1000), today = new Date(), y = new Date(Date.now() - 86400000)
    return d.toDateString() === today.toDateString() ? t('today') : d.toDateString() === y.toDateString() ? t('yesterday') : day(ts)
  }
  const bytes = (t: string) => new TextEncoder().encode(t).length
  const lineCount = (t: string) => t ? t.replace(/\n$/, '').split('\n').length : 0
  const wide = () => matchMedia('(min-width: 601px)').matches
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
  const who = () => driverWho && !driverWho.includes(' or ') ? driverWho : (pageRow()?.who || STORY_DRIVERS['any']!.who)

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
  let dropping = ''                       // the note whose Drop waits: its row's key and its id
  let notesRefusal = ''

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
      WB.toast(t('How you work saved.'))
    } else if (r.body.clash && typeof r.body.clash.version === 'string') {
      // changed since this draft's base: the switch between yours and the page as it is now, inline
      if (!draft) draft = { text, base, baseText: pageText() }
      clash = { now: String(r.body.clash.text ?? ''), version: r.body.clash.version, edited: r.body.clash.edited, tab: 'mine' }
    } else {
      refusal = r.status === 0 ? t("The computer didn't answer: your draft is kept on this device.")
        : t("How you work wasn't saved: {why}", { why: r.body.error ? t(String(r.body.error).replace(/^wb: /, '')) : t('the server said {status}', { status: r.status }) })
    }
    update()
  }
  async function drop(key: string, note: { id: string; text: string }) {
    if (dropping) return
    dropping = `${key}:${note.id}`; notesRefusal = ''
    update()
    const r = await write(key, note.id)
    dropping = ''
    if (r.ok) WB.toast(t('Dropped: {note}', { note: note.text.length > 48 ? note.text.slice(0, 47).trimEnd() + '…' : note.text }))
    else notesRefusal = t("That note wasn't dropped: {why}", { why: r.body.error ? t(String(r.body.error).replace(/^wb: /, ''))
      : r.status ? t('the server said {status}', { status: r.status }) : t("the computer didn't answer") })
    update()
  }

  async function load() {
    const n = ++reads
    try {
      const r = await WB.api('/api/settings?group=studio')
      const body = await r.json().catch(() => ({}))
      if (n < wrote) return
      if (r.ok && Array.isArray(body.rows)) { rows = body.rows; why = '' }
      else why = body.error ? t(body.error) : t('the server said {status}', { status: r.status })
    } catch { if (n >= wrote) why = t("the computer can't be reached") }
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
  const CARDS: [string, Card][] = [['choose', chooseCard], ['page', pageCard], ['found', foundCard], ['notes', notesCard]]
  // the online services, a card of their own under their own heading (the owner, 2026-12-04: "Online
  // services" a category apart from the local tools): not folded, the heading names it, a line a service
  const servicesBox = el('section', 'card sd-card sd-services')
  servicesBox.dataset.card = 'services'
  servicesBox.setAttribute('aria-labelledby', 'studio-services')
  let servicesSig = ''
  // The sections (sections.ts; the owner, 2026-12-04: "same with studio … natural headings with
  // divisions"): what the driver knows of how you work, the tools on this computer, the online
  // services; each a heading and a line saying what it is for, its driver named (said again at each fill)
  const S = wbSections('studio', t('Studio sections'))
  const cardsOf = (...cs: HTMLElement[]) => { const d = el('div', 'cards sd-cards'); d.append(...cs); return d }
  const SECTIONS = {
    you: () => ({ id: 'you', title: t('Your preferences'),
      blurb: t('What {who} knows about the pictures, sound and video you make: your own words, and the notes it keeps as it learns.', { who: who() }) }),
    tools: () => ({ id: 'tools', title: t('Tools on this computer'),
      blurb: t('The apps, commands and generators {who} found here, and how it picks one for a job.', { who: who() }) }),
    services: () => ({ id: 'services', title: t('Online services'),
      blurb: t('Services on the internet {who} can make pictures, sound and video with. They charge for what they make.', { who: who() }) }),
  }
  // what wins when they disagree (`foot`) is about these, so it ends this section: last on the page it sat
  // under Online services and read as theirs (the UX review, 2026-12-04)
  const youSec = S.section({ ...SECTIONS.you(), blurb: '' }, cardsOf(pageCard.box, notesCard.box), foot)
  const toolsSec = S.section({ ...SECTIONS.tools(), blurb: '' }, cardsOf(chooseCard.box, foundCard.box))
  const servicesSec = S.section({ ...SECTIONS.services(), blurb: '' }, cardsOf(servicesBox))
  // a card's body drawn again only when what it shows changed: a background read never swaps a button
  // out from under a press
  const fill = (c: Card, sig: string, draw: (body: DocumentFragment) => void) => {
    if (c.sig === sig) return
    c.sig = sig
    const out = document.createDocumentFragment()
    draw(out)
    c.body.replaceChildren(out)
  }
  // an age said in a line ("Found by Claude · 2 h ago"): its words kept fresh in place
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
  // phone), the phone's preview and Edit, who changed it, the Ask link, then Asking first's pointer
  const hint = el('p', 'small sd-hint')
  const offerBox = el('div', 'sd-offer')
  const clashBox = el('div', 'sd-clash')
  const inline = el('div', 'sd-inline')
  const ta = el('textarea', 'sd-text')
  ta.rows = 8
  ta.placeholder = PLACEHOLDER
  ta.setAttribute('aria-label', t('How you work'))
  ta.spellcheck = true
  const savedView = el('div', 'sd-saved')     // the clash's "Saved now": read-only, its changes since your base
  savedView.setAttribute('role', 'region')
  savedView.setAttribute('aria-label', t('How you work as it is saved now'))
  const bar = el('div', 'sd-bar')
  const saveBtn = button('plain sd-save', t('Save'), () => { if (draft) save(draft.text, draft.base) })
  const cancelBtn = button('plain', t('Cancel'), () => cancel())
  const unsaved = el('span', 'small sd-unsaved', t('Unsaved'))
  const sizeLine = el('span', 'small sd-size')
  bar.append(saveBtn, cancelBtn, unsaved, sizeLine)
  const confirmBox = el('div', 'sd-confirm')
  const refusedLine = el('p', 'small set-refused sd-refused')
  inline.append(ta, savedView, bar)
  const preview = el('div', 'sd-preview')
  const editBtn = button('plain sd-edit', t('Edit'), () => openSheet())
  const changedLine = el('p', 'small set-changed sd-changed')
  const writeAsk = askLink('', () => ASK.write)  // named at each fill: fillPage, as the driver is
  // Asking first lives in Settings (the owner-approved review, 2026-12-04); its lines in this page's
  // Asking section: one line and a link that opens Settings at its card
  const askPointer = el('p', 'small sd-dim sd-asking')
  const askOpen = button('set-ask sd-asking-open', t('Open Asking first'), () => {
    location.hash = 'settings'
    document.dispatchEvent(new CustomEvent('wb-settings-group', { detail: 'asking' }))
  })
  pageCard.body.append(hint, offerBox, clashBox, inline, confirmBox, refusedLine, preview, editBtn, changedLine, writeAsk,
    el('hr', 'sd-rule'), askPointer, askOpen)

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
  sheet.setAttribute('aria-label', t('Edit How you work'))
  const sheetBar = el('div', 'sd-sheet-bar')
  const sheetCancel = button('sd-sheet-btn', t('Cancel'), () => cancel())
  const sheetSave = button('sd-sheet-btn sd-sheet-save', t('Save'), () => { save(sheetTa.value, draft ? draft.base : version()) })
  sheetBar.append(sheetCancel, el('b', 'sd-sheet-title', t('How you work')), sheetSave)
  const sheetTop = el('div', 'sd-sheet-top')   // the confirm, the clash and a refusal, over the box
  const sheetTa = el('textarea', 'sd-sheet-text')
  sheetTa.placeholder = PLACEHOLDER
  sheetTa.setAttribute('aria-label', t('How you work'))
  const sheetSaved = el('div', 'sd-saved sd-sheet-saved')
  const sheetFoot = el('p', 'small sd-sheet-foot', t('Draft kept on this phone'))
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
    const lines = p ? Number(p.lines) || 0 : 0
    pageCard.title.textContent = t('How you work')
    pageCard.sum.textContent = !ver ? t('not written') : tn('{count} line|{count} lines', lines)
    askPointer.textContent = p?.pointer ? t(String(p.pointer)) : ''
    // yours and the driver's: it adds what it learns and says each change (the owner, 2026-12-02:
    // "the workbench is automatically molded to him"; the user alone changing it was too rigid)
    hint.textContent = t('In your words: what you make and the tools you prefer. {who} reads this before media work and adds what it learns, telling you each change.', { who: w })
    writeAsk.textContent = ver ? t('Ask {who} to bring it up to date', { who: w }) : t('Ask {who} to write it', { who: w })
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
    saveBtn.textContent = saving ? t('Saving…') : t('Save')
    sizeLine.hidden = size < max * 0.9
    const num = (n: number) => n.toLocaleString(i18nLocales())
    sizeLine.textContent = over ? t('{n} bytes over: How you work holds {max} at most', { n: num(size - max), max: num(max) })
      : t('{n} of {max} bytes', { n: num(size), max: num(max) })
    sheetSave.disabled = saving || over || held || (sheetTa.value === text && (!draft || draft.base === ver))
    sheetSave.textContent = saving ? t('Saving…') : t('Save')
    sheetFoot.hidden = !draft
    // the phone's read-only preview: its first lines, a faded edge when there are more
    const shown = text.split('\n').slice(0, PREVIEW_LINES).join('\n')
    preview.textContent = shown
    preview.hidden = !ver || !text.trim()
    preview.classList.toggle('sd-more', lineCount(text) > PREVIEW_LINES)
    editBtn.textContent = ver && text.trim() ? t('Edit') : t('Write it')
    const e = p?.edited, ts = typeof p?.ts === 'number' ? p.ts : null
    // the log's writer when it is the newest change (a hand edit of the file has none)
    const by = e && (ts == null || e.ts >= ts - 5) ? BY[e.by] || e.by : ''
    const at = e && by ? e.ts : ts
    changedLine.hidden = !ver || at == null
    if (at != null) { changedLine.textContent = (by ? t('Changed by {who}', { who: by }) : t('Changed')) + ` · ${ago(at)}`; changedLine.title = when(at) }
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
      offerBox.append(el('p', 'small', t('Unsaved draft from {when}.', { when: o.ts ? ago(o.ts / 1000) : t('earlier') })),
        button('plain', t('Keep editing'), () => { draft = { text: o.text, base: o.base, baseText: o.baseText }; offer = null; store.set(DRAFT_KEY, draft); fillPage(); openSheet() }),
        button('plain', t('Throw it away'), () => { offer = null; store.set(DRAFT_KEY, null); fillPage() }))
    }
    if (clash && draft) drawClash(sheetOpen ? sheetTop : clashBox)
    if (confirming && draft) {
      const box = el('div', 'sd-ask-inline')
      box.append(el('p', 'small', t('Throw away your changes?')),
        button('plain', t('Throw away'), () => { forget(); closeSheet(); fillPage() }),
        button('plain', t('Keep editing'), () => { confirming = false; fillPage(); (sheetOpen ? sheetTa : ta).focus() }))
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
    box.append(para('small set-refused', by === BY['web'] ? t('You changed How you work on another device{since}, while you were editing here.', { since })
      : by && by !== BY['terminal'] ? t('{who} changed How you work{since}, while you were editing.', { who: `${by.charAt(0).toUpperCase()}${by.slice(1)}`, since })
      : t('How you work changed{since}, while you were editing.', { since })))
    const seg = el('div', 'seg sd-seg')
    seg.setAttribute('role', 'radiogroup')
    seg.setAttribute('aria-label', t('Which to show'))
    for (const [tab, label] of [['mine', t('Yours (not saved)')], ['saved', t('Saved now')]] as const) {
      const b = button('', label, () => { if (clash) { clash.tab = tab; fillPage() } })
      b.setAttribute('role', 'radio')
      b.setAttribute('aria-checked', String(c.tab === tab))
      b.tabIndex = c.tab === tab ? 0 : -1
      seg.append(b)
    }
    seg.addEventListener('keydown', e => WB.roving(e, [...seg.querySelectorAll<HTMLElement>('[role="radio"]')]))
    const acts = el('div', 'set-actions')
    acts.append(button('plain', t('Save yours over it'), () => { if (draft && clash) save(draft.text, clash.version) }),
      button('plain', t('Use the saved one'), () => { forget(); closeSheet(); fillPage() }))
    box.append(seg, acts, askLink(t('Ask {who} to merge them', { who: who() }), () => `${ASK.merge}\n\n${draft ? draft.text : ''}`))
    at.append(box)
  }
  function drawSaved(at: HTMLElement) {
    at.replaceChildren()
    for (const l of lineDiff(draft!.baseText, clash!.now)) {
      const p = el('div', l.op === '+' ? 'sd-add' : l.op === '-' ? 'sd-del' : 'sd-same')
      if (l.op !== ' ') p.append(el('span', 'sd-mark', l.op === '+' ? '+ ' : '− '))
      p.append(l.text || ' ')
      if (l.op === '-') p.setAttribute('aria-label', t('dropped: {line}', { line: l.text }))
      if (l.op === '+') p.setAttribute('aria-label', t('added: {line}', { line: l.text }))
      at.append(p)
    }
  }
  // What the driver can use: rows by what each makes, the most direct first (found.json's order)
  function tags(it: StudioItem) {
    const out: { t: string; cls?: string }[] = []
    for (const h of it.how) {
      if (h === 'generator') out.push({ t: it.online ? t('generator') : t('generator') + ' · ' + t('this computer') })
      else out.push({ t: TAGS[h] ?? h })
    }
    // set nowhere: here, nor in the login shell wb asks (services.key_value, 2026-12-04)
    if (it.how.includes('service') && it.key_set === false)
      out.push({ t: t("needs {key}: export it in your shell's startup file", { key: it.key || t('its key') }) })
    // a service's models by kind (services.json's, its cached list), and each one a role makes with, marked
    const models = it.models ?? {}
    if (models.image) out.push({ t: tn('{count} image model|{count} image models', models.image) })
    if (models.audio) out.push({ t: tn('{count} audio model|{count} audio models', models.audio) })
    if (models.video) out.push({ t: tn('{count} video model|{count} video models', models.video) })
    // a role whose model the service no longer lists can't run (wb route says so): a warning, never the
    // working role's accent (the review, 2026-12-04)
    for (const u of it.used ?? []) out.push(u.listed === false
      ? { t: t('role {role} uses {model}, no longer listed', { role: u.role, model: u.model }), cls: 'sd-warn' }
      : { t: t('role {role} uses {model}', { role: u.role, model: u.model }), cls: 'sd-new' })
    if (it.error) out.push({ t: t('its last model list failed') })
    // services.json's service with no models yet: what to run, not only in wb services (the review, 2026-12-04)
    if (it.engine && !models.image && !models.audio && !models.video)
      out.push({ t: it.listed ? t('no models in its list') : t('no models listed yet: wb services refresh') })
    if (it.engine === false) out.push({ t: t('not set up as an engine yet: ask {who} to add it', { who: who() }) })
    if (it.missing) out.push({ t: t('named in How you work, not found here') })
    if (it.online) out.push({ t: t('online') })
    if (it.paid) out.push({ t: t('paid') })
    if (it.online && it.files_to) out.push({ t: t('files go to {where}', { where: it.files_to }) })
    if (it.only_in) out.push({ t: t('only in {where}', { where: it.only_in }) })
    if (it.new) out.push({ t: t('new'), cls: 'sd-new' })
    return out
  }
  // Settings › Studio and media's row for a default engine (#1751): Settings opened, the row brought into view
  const openRow = (key: string) => {
    location.hash = 'settings'
    document.dispatchEvent(new CustomEvent('wb-settings-row', { detail: key }))
  }
  // a kind's default engine, read-only here: its words a link to the Settings row that sets it
  const defaultMark = (d: MediaDefault) => {
    const b = button('plain sd-default', t('default {what}', { what: t(d.label).toLowerCase() }), () => openRow(d.key))
    b.dataset.key = d.key
    b.title = t('Set in Settings › Studio and media › {row}', { row: t(d.label) })
    return b
  }
  const ofService = (it: StudioItem, d: MediaDefault) => !!it.engine && d.name.startsWith(it.name + '/')
  function itemRow(it: StudioItem, defaults: MediaDefault[]) {
    const li = el('li', 'sd-item')
    const name = el('span', 'sd-name', it.label || it.name)
    if (it.label) name.title = it.name
    li.append(name)
    const said = el('span', 'small sd-tags')
    tags(it).forEach((x, i) => { if (i) said.append(' · '); said.append(x.cls ? el('span', x.cls, x.t) : x.t) })
    for (const d of defaults) {
      if (d.name === it.name) { if (said.childNodes.length) said.append(' · '); said.append(defaultMark(d)) }
      // a service's model the user named a default: on its service's row, the model before the mark (2026-12-04)
      else if (ofService(it, d)) { if (said.childNodes.length) said.append(' · '); said.append(`${d.name.slice(it.name.length + 1)}: `, defaultMark(d)) }
    }
    li.append(said)
    return li
  }
  const projectOf = (path: string) => path.replace(/\/\.workbench\/recipe\.md$/, '').replace(/^\/(?:home|Users)\/[^/]+(?=\/|$)/, '~')
  function fillFound() {
    const r = row('studio.found'), f = r?.found || null, w = who(), defaults = r?.defaults || []
    // "What " folds away on a phone (its CSS): two strings, so a translation keeps the fold
    foundCard.title.replaceChildren(el('span', 'sd-what', t('What') + ' '), t('{who} can use', { who: w }))
    // what it can make, Other aside, then the age: a phone's summary fits about 30 characters, so there
    // the age (said again inside, Found by) folds away rather than end cut ("1 d a…", the unslop judge, 2026-12-04)
    const present = f ? GROUPS.filter(([g]) => g !== 'other' && g !== 'services' && f.items.some(it => it.group === g)).map(([, , short]) => short) : []
    if (!f) foundCard.sum.textContent = t('not looked yet')
    else if (!present.length) foundCard.sum.textContent = ago(f.ts)
    else foundCard.sum.replaceChildren(present.join(', '), el('span', 'sd-sum-age', ' · ' + ago(f.ts)))
    fill(foundCard, JSON.stringify([f, w, defaults]), body => {
      if (!f) {
        body.append(para('small', t("{who} hasn't looked yet. It looks the first time you ask for a picture, a sound or a video edit.", { who: w })),
          askLink(t('Ask {who} to look now', { who: w }), () => ASK.look))
        return
      }
      // where it looked said only when it wasn't the terminal, where a look always runs today
      body.append(aged('p', 'small sd-found sd-aged', f.ts, a => (f.where && f.where !== 'terminal' ? t('Found by {who} in the {where}', { who: f.who, where: t(f.where) })
        : t('Found by {who}', { who: f.who })) + ` · ${a}`),
        askLink(t('Ask {who} to look again', { who: w }), () => ASK.look))
      if (!f.items.length) {
        body.append(para('small', t('No tools for pictures, sound or video on this computer. {who} can suggest some when you need them.', { who: w })))
        return
      }
      const c = f.counts
      const counts = [[c.apps, tn('{count} app|{count} apps', c.apps)], [c.connected, t('{n} connected', { n: c.connected })],
        [c.commands, tn('{count} command|{count} commands', c.commands)], [c.generators, tn('{count} generator|{count} generators', c.generators)],
        // no count of the services: they are Online services' card, not this one's (the UX review, 2026-12-04)
        [c.howtos, tn('{count} how-to|{count} how-tos', c.howtos)]].filter(([n]) => n).map(([, said]) => said)
      if (counts.length) body.append(el('p', 'small sd-counts', counts.join(' · ')))
      const legend = el('details', 'sd-legend')
      legend.append(el('summary', 'small', t('What the tags mean')))
      const dl = el('ul', 'small sd-legend-list')
      for (const [tag, d] of [[t('connected'), t('{who} drives it directly', { who: w })], [t('command'), t('{who} runs it', { who: w })],
        [t('how-to'), t('instructions {who} follows', { who: w })],
        [t('service'), t('an online service {who} can use: its models, or a how-to and its API key', { who: w })],
        [t('generator'), t('makes files, on this computer or online')], [t('app'), t('installed for you to work in')],
        [t('online') + ' · ' + t('files go to {where}', { where: '…' }), t('runs on that service')], [t('new'), t('found in the latest look')]]) {
        const li = el('li'); li.append(el('b', '', tag), `: ${d}`); dl.append(li)
      }
      legend.append(dl)
      // the lane's tools (context.py); a subagent's connected app is the user's own choice, never one the driver
      // suggests or adds (SKILL.md), so the line names no one to ask (the unslop judge, 2026-12-04)
      body.append(legend, el('p', 'small sd-dim', t("Subagents can use only ffmpeg, ffprobe and magick, plus any connected app you've given them.")))
      let first = true
      for (const [g, name] of GROUPS) {
        if (g === 'services') continue   // their own section's card (fillServices)
        const items = f.items.filter(it => it.group === g)
        if (!items.length) continue
        const box = el('details', 'sd-group')
        box.open = wide() || first   // on a phone only the first group starts open
        first = false
        const s = el('summary')
        s.append(el('span', 'sd-gname', name), el('span', 'sd-gcount', String(items.length)),
          el('span', 'small sd-gnames', items.slice(0, 3).map(i => i.label || i.name).join(', ') + (items.length > 3 ? ' …' : '')))
        box.append(s)
        const list = el('ul', 'sd-items')
        items.slice(0, GROUP_SHOWN).forEach(it => list.append(itemRow(it, defaults)))
        box.append(list)
        if (items.length > GROUP_SHOWN) {
          const more = el('details', 'sd-more')
          more.append(el('summary', 'small', t('and {n} more in {group}', { n: items.length - GROUP_SHOWN, group: name })))
          const rest = el('ul', 'sd-items')
          items.slice(GROUP_SHOWN).forEach(it => rest.append(itemRow(it, defaults)))
          more.append(rest)
          box.append(more)
        }
        body.append(box)
      }
      // a default this look didn't find (an engine added since): said with its link all the same
      const unseen = defaults.filter(d => !f.items.some(it => it.name === d.name || ofService(it, d)))
      if (unseen.length) {
        const p = el('p', 'small sd-dim sd-defaults sd-after')
        unseen.forEach((d, i) => { if (i) p.append(' · '); p.append(`${d.name}: `, defaultMark(d)) })
        body.append(p)
      }
      if (f.howtos_other) body.append(el('p', 'small sd-dim sd-after', tn('{count} how-to goes with no tool listed here|{count} how-tos go with no tool listed here', f.howtos_other)))
      if (f.items.every(it => COMMAND_ONLY.has(it.name))) {
        body.append(para('small', t('Enough for cuts, conversions, captions and loudness. Drawing or generating needs more.')),
          askLink(t('Ask {who} what to add', { who: w }), () => ASK.add))
      }
      if (f.sees_images === false) body.append(para('small', t("This model can't look at pictures, so {who} checks them by measuring: size, colours, loudness.", { who: w })))
      if (f.recipes && f.recipes.length) {
        const p = el('p', 'small sd-recipes')
        p.append(t('Recipes:') + ' ')
        f.recipes.forEach((x, i) => {
          if (i) p.append(', ')
          const s = aged('span', 'sd-aged', x.seen, a => `${projectOf(x.path)} · ` + t('seen {ago}', { ago: a }))
          s.title = `${x.path} · ${when(x.seen)}`
          p.append(s)
        })
        body.append(p)
      }
    })
  }
  // the online services found (found.json's `services` group), a line each as What <who> can use draws one,
  // a default engine that is one of a service's models marked on its line; none: the section isn't shown
  function fillServices() {
    const r = row('studio.found'), f = r?.found || null, defaults = r?.defaults || []
    const items = f ? f.items.filter(it => it.group === 'services') : []
    servicesSec.hidden = !items.length
    const sig = JSON.stringify([items, defaults, who()])
    if (sig === servicesSig) return
    servicesSig = sig
    const list = el('ul', 'sd-items')
    items.forEach(it => list.append(itemRow(it, defaults)))
    servicesBox.replaceChildren(list)
  }
  function fillNotes() {
    const r = row('studio.learned'), notes = r?.notes || [], yours = r?.user_notes || [], w = who()
    const n = notes.length + yours.length
    notesCard.title.textContent = t("{who}'s notes", { who: w })
    notesCard.sum.textContent = !n ? t('none') : tn('{count} note|{count} notes', n) + (notes.length ? ' · ' + t('newest {day}', { day: dayWord(notes[0].ts) }) : '')
    fill(notesCard, JSON.stringify([notes, yours, w, dropping, notesRefusal]), body => {
      if (!n) { body.append(para('small', t('What {who} learns about tools as it works, and your answers to its offers, will show here.', { who: w }))); return }
      // a line: its number and (a tool note's) day, its text, and a Drop sent at once by its id; `label`, the Drop's
      // accessible name (a whole sentence each, so a translation words it whole)
      type Label = (n: number, note: string) => string
      const line = (key: string, x: { id: string; text: string; ts?: number }, i: number, label: Label) => {
        const li = el('li', 'sd-note')
        li.dataset.id = x.id
        const d = el('span', 'small sd-day', x.ts != null ? `${i + 1} · ${day(x.ts)}` : String(i + 1))
        if (x.ts != null) d.title = when(x.ts)
        const b = button('plain sd-drop', dropping === `${key}:${x.id}` ? t('Dropping…') : t('Drop'), () => drop(key, x))
        b.disabled = !!dropping
        b.setAttribute('aria-label', label(i + 1, x.text))
        li.append(d, para('sd-note-text', x.text), b)
        return li
      }
      // the first NOTES_SHOWN, then "and N more" folded
      const list = <T extends { id: string; text: string; ts?: number }>(cls: string, xs: T[], key: string, label: Label) => {
        const ol = el('ol', `sd-notes ${cls}`)
        xs.slice(0, NOTES_SHOWN).forEach((x, i) => ol.append(line(key, x, i, label)))
        body.append(ol)
        if (xs.length > NOTES_SHOWN) {
          const more = el('details', 'sd-more')
          more.append(el('summary', 'small', t('and {n} more', { n: xs.length - NOTES_SHOWN })))
          const rest = el('ol', `sd-notes ${cls}`)
          xs.slice(NOTES_SHOWN).forEach((x, i) => rest.append(line(key, x, i + NOTES_SHOWN, label)))
          more.append(rest)
          body.append(more)
        }
      }
      // wb notes (#1751): what sessions in workbench mode read (the mod and the OpenCode plugin hand them to no
      // other session), Asking's answers to offers and the declined ones among them, which wb studio prints too
      if (yours.length) {
        body.append(el('h4', 'sd-notes-head', t('From you')),
          el('p', 'small sd-dim', t("Your answers to {who}'s offers and how you want work handed out, kept so it doesn't ask again.", { who: w })))
        list('sd-yours', yours, USER_DROP, (n, note) => t('Drop standing note {n}: {note}', { n, note }))
      }
      if (notes.length) {
        if (yours.length) body.append(el('h4', 'sd-notes-head', t('From {who}', { who: w })))
        body.append(el('p', 'small sd-dim', t('What {who} has learned about tools. What you like goes in How you work.', { who: w })))
        list('sd-tools', notes, DROP, (n, note) => t('Drop note {n}: {note}', { n, note }))
      }
      if (notesRefusal) body.append(el('p', 'small set-refused', notesRefusal))
      body.append(askLink(t('Ask {who} about these notes', { who: w }), () => ASK.notes(w)))
    })
  }
  function fillChoose() {
    const r = row('studio.choose'), lines = r?.choose || [], w = who()
    const by = row('studio.found')?.found?.who || w
    chooseCard.box.hidden = !lines.length   // none yet: the card isn't shown
    chooseCard.title.textContent = t('How {who} will choose', { who: w })
    const ts = typeof r?.ts === 'number' ? r.ts : null
    chooseCard.sum.textContent = tn('{count} line|{count} lines', lines.length) + (ts != null ? ` · ${ago(ts)}` : '')
    fill(chooseCard, JSON.stringify([lines, ts, r?.stale, by, w]), body => {
      if (ts != null) body.append(aged('p', 'small sd-found sd-aged', ts,
        a => t('Written by {who}', { who: by }) + ` · ${a}${r?.stale ? ', ' + t('before your last change to How you work') : ''}`))
      const list = el('ul', 'sd-choose')
      for (const l of lines) {
        const m = /^(.*?)\s*(\([^()]+\))$/.exec(l)
        const li = el('li')
        li.append(m ? m[1] : l)
        if (m) li.append(' ', el('span', 'small sd-src', m[2]))
        list.append(li)
      }
      body.append(list, askLink(t('Tell {who} how to choose', { who: w }), () => ASK.choose))
    })
  }
  function fillHead() {
    const a = pageRow()
    // the story's sentences, filled by the server (story.SERVED): translated as they come
    intro.textContent = a?.intro ? t(a.intro) : ''
    foot.textContent = a?.precedence ? t(a.precedence) : ''
  }
  function update() {
    if (!root) return
    if (!rows) {
      failBox.replaceChildren()
      if (why) failBox.append(el('p', 'small', t("Studio couldn't load: {why}", { why })), button('plain set-retry', t('Try again'), load))

      root.replaceChildren(...(why ? [failBox] : []))
      return
    }
    if (!root.contains(youSec)) {
      root.replaceChildren(head, S.bar, youSec, toolsSec, servicesSec)
      for (const [k, c] of CARDS) c.box.open = isOpen(k)
    }
    fillHead(); fillChoose(); fillPage(); fillFound(); fillServices(); fillNotes()
    const listed = [SECTIONS.you(), SECTIONS.tools(), ...(servicesSec.hidden ? [] : [SECTIONS.services()])]
    for (const x of listed) S.blurb(x.id, x.blurb)
    S.list(listed)
    S.mark()
    refreshAges()
  }

  // ---- when to read ----
  let shown = false, timer = 0
  const poll = () => { clearInterval(timer); timer = shown ? setInterval(refreshAges, POLL_MS) : 0 }
  addEventListener('focus', () => { if (shown) load() })
  matchMedia('(min-width: 601px)').addEventListener('change', () => { if (wide()) closeSheet(); if (rows) update() })
  let rev: number | null = null
  WB.on('state', (s: ChatState) => {
    const w = s.driver && s.driver.who ? s.driver.who : ''
    const was = driverWho
    driverWho = w
    const ts = s.settings ? s.settings.ts : 0
    const moved = rev !== null && ts !== rev
    rev = ts
    // a change made anywhere (How you work moved), or another driver: the rows' own sentences name
    // the driver too, so they are read again with it
    if (shown && (moved || (w !== was && rows))) load()
    else if (w !== was && rows) update()
  })
  WB.view('studio', {
    mount(at: HTMLElement) { root = at; document.body.append(sheet) },
    show() { shown = true; readOpen(); poll(); load() },
    hide() { shown = false; poll(); closeSheet() },
  })
})()
