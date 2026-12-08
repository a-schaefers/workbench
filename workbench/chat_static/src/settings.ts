// The Settings view (#1286): the admin rows the server sends (GET /api/settings, settings.py's
// table, #1279/#1280), drawn by kind into one card per group, above the device cards. A generic
// renderer: a new setting touches only Python. The owner's click is the yes (2026-11-24, "We
// trust Claude"): the choice lights at once and the POST goes, with no confirm step and no
// warning, since the server runs wb ungated, as at the terminal; the answer's rows are drawn
// again, so a refusal puts the control back. One request at a time, clicks made meanwhile wait.
// Who changed what (#1355): a row changed within a week says by whom and when, "Recent changes"
// lists the newest, and a change made anywhere (Claude's `wb settings set`, another device) reaches
// an open page through the chat's state (`settings`, chat/settings-rev.json): the rows are read
// again with no reload, a draft kept, and a change this page didn't make is toasted on any view.
// The Console (2026-12-06) is the first section and the one card this page draws by hand: the server's
// status, its controls and the operator's log (console.py), read from /api/console and its stream.
(() => {
  'use strict'
  // a card per role first, named as routes.LABELS names it (#1553: Couplings), its Runs on on top and
  // the rest of the role under More; then the rows for every role, and the power groups
  // titles in English, as the server's rows name them; each said through t() where it is drawn
  // (the Console's group is known here so it is no card of Experimental's: its section draws it)
  const GROUPS = [['console', i18nKey('Console')], ['significant', i18nKey('Complex coding')], ['trivial', i18nKey('Trivial coding')], ['writing', i18nKey('English writing')],
    ['addrole', i18nKey('Add a role')], ['setup', i18nKey('What every subagent gets')], ['hidden', i18nKey('Hidden from agents')],
    ['sandboxes', i18nKey('This machine')], ['addprofile', i18nKey('Add a profile')],
    ['shared', i18nKey('Orchestrator and subagents')], ['gpu', i18nKey('GPU')], ['api', i18nKey('API')],
    ['asking', i18nKey('Asking first')], ['media', i18nKey('Media engines')], ['workflows', i18nKey('Deep workflows')],
    ['terminal', i18nKey('Terminal')], ['experimental', i18nKey('Experimental')], ['web', i18nKey('Look and chat')]]
  // The page's sections, each a heading over its groups' cards, listed in the bar that stays at the top
  // (the owner, 2026-12-04: "settings is just a bunch of bubble windows with no sections … i cant find
  // anything"; settings.GROUPS keeps this order). A role of the user's own joins Roles after the
  // built-ins, a deep workflow's role (its row's `section`) Deep workflows, a group this page doesn't know
  // Experimental. Web app is last: index.html's device cards (#settings) follow #settings-rows, so they
  // end its section where they stand (moved into it, a view that emptied #settings-rows took them
  // out of the page, and app.ts's drawApp threw on its missing #app)
  // Each with its line under the heading, as Stats', Studio's and Connect's have (the owner, 2026-12-04:
  // "unify it so everything has a menu … with heading descriptions"; the UX review found Settings' bare)
  // Roles holds the role cards alone, Add a role a button after them that opens its form, and what every
  // subagent gets a section of its own (the owner, 2026-12-04: "it almost appears like 'Add a role' is
  // itself a role, or 'What subagents get' is itself a role. This is the most confusing part")
  // The Console is first (the owner, 2026-12-06: "like almost any serious dashboard app for a backend
  // server"): the server's switch, its restart and update, and the log, before anything it runs
  const SECTIONS: [string, string, string[], string][] = [
    ['console', i18nKey('Console'), ['console'],
      i18nKey('The server behind this page: stop, start, restart and update it, and read the log every part of Workbench writes.')],
    ['roles', i18nKey('Roles'), ['significant', 'trivial', 'writing'],
      i18nKey('Who does which work: each role\'s model, on the GPU or an API, and roles of your own.')],
    ['subagents', i18nKey('Every subagent'), ['setup', 'hidden'],
      i18nKey('What every subagent gets, whatever its role: what it is told, its skills, plugins and tools, what is kept from it, and the places your hidden list keeps from it.')],
    // Sandboxes (2026-12-07, the owner: "I should also be able to look at the dashboard and see reality regardless
    // of what you have done for me"): this machine's line, a card per profile (its group `profile:<name>`,
    // its rows' `section`), then Add a profile's button, as Roles' Add a role
    ['sandboxes', i18nKey('Sandboxes'), ['sandboxes'],
      i18nKey('Sandboxed agents with one MCP server each (your mail, a browser): whether each can run, its model, whether it holds your data, and the cards that ask it.')],
    ['models', i18nKey('Models and spending'), ['shared', 'gpu', 'api'],
      i18nKey('Where the orchestrator agent and subagents run, the GPU\'s models and the API\'s, and what a day may cost.')],
    ['asking', i18nKey('Asking first'), ['asking'], i18nKey('What gets asked before it is done, and what just goes ahead.')],
    ['media', i18nKey('Studio and media'), ['media'], i18nKey('The engine each kind of picture, sound and video is made with unless a request names another.')],
    ['workflows', i18nKey('Deep workflows'), ['workflows'], i18nKey('Workflows that run many subagents in a row, and their roles.')],
    ['terminal', i18nKey('Terminal'), ['terminal'], i18nKey('What Workbench shows in the terminal you work in.')],
    ['experimental', i18nKey('Experimental'), ['experimental'], i18nKey('Settings still being tried out, and any this page doesn\'t know yet.')],
    ['web', i18nKey('Web app'), ['web'], i18nKey('This page: its look and language, its chats, and the devices it is open on.')]]
  const BUILT_IN = 3                    // Roles' built-in role cards, before the user's own
  const ADD_ROLE = 'add-role'           // Add a role's row (group addrole): its form behind the Roles button
  // each section's Add button (Add a role; Add a profile, 2026-12-07): its form's row, opened in its place after the cards
  const ADDERS: Record<string, string> = { roles: ADD_ROLE, sandboxes: 'add-profile' }
  const ADDING = new Set(Object.values(ADDERS))
  // where a section's own groups part for the cards a row's `section` puts there: the user's roles after the
  // built-ins (a profile's card goes after Sandboxes' one group, this machine's line, as any section's)
  const SPLIT: Record<string, number> = { roles: BUILT_IN }
  const SEG_MAX = 4                     // a segmented control up to this many choices, a <select> past it
  const OTHER = '\u0000other'           // the select's "Other model…" (never a model id: a NUL)
  const FILTER_AT = 12                  // a select of more choices gets a filter box above it (#1617)
  // an engine list with online services' models gets it sooner: a service lists hundreds, and its own
  // few engines plus a handful of a service's were already a scroll (the services review, 2026-12-04)
  const ENGINE_FILTER_AT = 8
  const UNITS: Record<string, string[]> = { usd: ['$', t('/day')], 'usd-request': ['$', t('a request')] }
  // groups another view draws: Studio's rows (studio.ts), one table and one write path with these
  const ELSEWHERE = new Set(['studio'])
  const PAGE_KEY = 'studio.page'        // How you work: its change said in line counts, never the text
  const THEME_KEY = 'theme'             // the web app's theme (#1719): the page wears a choice at once
  const LANG_KEY = 'lang'               // the web app's language: the page loads again in a choice
  // The page's words are translated where they are drawn (i18n.ts's t): a row's label, sentences and
  // choices too, as the server sent them in English. What goes to the driver (an Ask link's request)
  // and what the code compares (a row's label against its card's title) stay the English
  // the pane's toast, when a choice needs the driver's help: named as the state names it (#1355:
  // OpenCode's user read that Claude would offer), else the story's `any`
  let who = STORY_DRIVERS['any']!.who  // the story's `any`: both named, never "your driver" (#1339)
  // whether it offers or just sets it up is Asking first's `installs` (#1720), which wb wrote into the
  // help as settings.SETUP_ASK ("Offer to set it up, …") or SETUP_DO, as the mod's settingOffers reads
  // it: "will offer" was said where installs aren't asked and the driver set it up unasked
  const helpSaid = (help: unknown) => {
    const name = `${who.charAt(0).toUpperCase()}${who.slice(1)}`
    return String(help ?? '').includes('Offer to set it up') ? t('{who} will offer to set it up.', { who: name }) : t('{who} will set it up.', { who: name })
  }
  // A row with a problem or a request (a note, `help`, `ask`): a link that hands it to the driver in
  // the chat's box, the fix being a terminal's that a phone can't run (the web app's review,
  // 2026-11-26: five findings asked for it). `ask` a string is the request itself
  const askLink = (row: SettingRow, title: string, line: string) => {
    if (!(row.ask || row.help || row.kind === 'note')) return null
    const a = el('button', 'set-ask', t('Ask {who}', { who }))
    a.type = 'button'
    const text = typeof row.ask === 'string' && row.ask ? row.ask : `Help me with Settings › ${title}: ${line}`
    a.addEventListener('click', () => WB.ask(text))
    return a
  }

  let root: HTMLElement | null = null
  let rows: SettingRow[] | null = null  // the last rows the server sent
  let why = ''                          // the last read's failure, shown while there are no rows
  let reads = 0                         // each GET's number: one that left before a write ends is dropped
  let wrote = 0                         // the GET number current when the last write finished
  // [{key, value, then?}] waiting; queue[0] is in flight while busy. `then`, a change sent once this
  // one went through: a role's API after the API model picked for it (#1558)
  interface Change { key: string; value: string | null; then?: { key: string; value: string } }
  const queue: Change[] = []
  let busy = false
  let drawing = false                   // a redraw takes the focused input away: its blur sends nothing
  let changes: SettingChange[] = []     // the newest changes, newest first (GET /api/settings's `changes`)
  let lastWrite = 0                     // when this page's last write was answered (ms): its own change isn't news
  let elsewhere = false                 // another view's write (Studio's) waits: its change isn't news either
  document.addEventListener('wb-settings-wrote', e => { elsewhere = !!(e as CustomEvent).detail; lastWrite = Date.now() })
  // an action's answer to draw under its row (a run's Summary: its report, #1278's S12), by key;
  // agent-written results among it, so text alone, never markup
  const details = new Map<string, string>()
  // a refusal kept under its row until that row's next change goes through: the toast alone was gone
  // before a phone user could read it, and the reverted row said nothing of it (#1563). Its line in
  // the page's words, and wb's whole line for the row's Ask link
  const refused = new Map<string, { line: string; said: string }>()
  let focusGroup = ''                   // a group to bring into view at the next draw (the runs strip's tap)
  let focusRow = ''                     // a row to bring into view and focus at the next draw (Studio's default engine, #1751)
  let picking = ''                      // the row whose choice opened its needed row's list under it (#1558)
  let pickingValue = ''                 // which of its choices did: API or Both, sent after the pick
  // a form's fields as typed, by row, kept through a redraw (another row's change, a state's) until
  // it is sent: Add a role's eight fields lost every one to any redraw (2026-12-04)
  const drafts = new Map<string, Record<string, string>>()
  const OPENED = '\u0000open'           // a draft's mark: its made name opened to be typed
  const filters = new Map<string, string>()  // a filter box's text by its row, kept through a redraw (#1617)
  // an Add form open (its button pressed), by its row, kept through a redraw until Cancel or an add goes through
  const addOpen = new Set<string>()
  // Folded cards (the web app's review, 2026-11-26: Settings ran 6 to 8 phone screens, Notifications
  // and Spend today 4,000 px down): the power groups and Recent changes are <details> cards with a
  // one-line summary of their state, closed on a phone and open on a wider screen until the user
  // folds one; a role's More starts closed everywhere. Each one's state is this device's
  // (localStorage, a convenience: a page with none still works)
  // A section of one card named as the section (Terminal, Experimental…) shows it unfolded, its heading
  // the section's (2026-12-04): the name twice, and a section that was only a folded line; Asking first
  // keeps its fold, whose line says its level
  const FOLD = new Set(['asking', 'gpu', 'api', 'setup', 'hidden', 'workflows', 'terminal', 'experimental', 'changes'])
  const OPEN_KEY = 'wb-settings-open'
  let openState: Record<string, boolean> = {}
  const readOpen = () => {                 // at each show: another tab of this device may have folded one
    try { const v = JSON.parse(localStorage.getItem(OPEN_KEY) || '{}'); openState = v && typeof v === 'object' ? v : {} } catch { openState = {} }
  }
  const wide = () => matchMedia('(min-width: 601px)').matches
  const isOpen = (k: string, fallback: boolean) => typeof openState[k] === 'boolean' ? openState[k] : fallback
  const setOpen = (k: string, on: boolean) => {
    openState[k] = on
    try { localStorage.setItem(OPEN_KEY, JSON.stringify(openState)) } catch {}
  }
  // who made a change, as settings-changes.jsonl's `by` says (store.caller_kind, or the web's click)
  // (an agent's call is a subagent's, WB_TASK; `other` another tool's orchestrator: never a bare "agent", the unslop rules)
  const BY: Record<string, string> = { web: t('the web app'), claude: 'Claude', opencode: 'OpenCode', agy: 'Antigravity', terminal: t('the terminal'), agent: t('a subagent'), other: t('another orchestrator agent') }
  const byWord = (by: string) => BY[by] || by || t('someone')
  const ago = (ts: number) => {
    const s = Math.max(0, Date.now() / 1000 - ts)
    return s < 60 ? t('just now') : s < 3600 ? t('{n} min ago', { n: Math.floor(s / 60) }) : s < 86400 ? t('{n} h ago', { n: Math.floor(s / 3600) }) : t('{n} d ago', { n: Math.floor(s / 86400) })
  }

  const el = <K extends keyof HTMLElementTagNameMap>(tag: K, cls?: string, text?: unknown) => {
    const e = document.createElement(tag)
    if (cls) e.className = cls
    if (text != null) e.textContent = String(text)
    return e
  }
  // a row's line, its `…` a command or an id drawn as code (text nodes and <code>, never markup: the
  // rows carry agent-written and wb's words): three personas saw literal backticks (the web app's
  // review, 2026-11-26), as app.ts's paraCode once fixed the install card's (#1323)
  const para = (cls: string, text: unknown) => {
    const p = el('p', cls)
    String(text).split(/`([^`]+)`/).forEach((part, i) => p.append(i % 2 ? el('code', '', part) : part))
    return p
  }
  // what the page shows for a key: its newest queued value over the server's (the choice lit at once),
  // a change chained after another's too (Asking first's mirrored row under a level, #1747)
  const pending = (key?: string): { key: string; value: string | null } | null => {
    for (let i = queue.length - 1; i >= 0; i--) {
      if (queue[i].key === key) return queue[i]
      if (queue[i].then?.key === key) return queue[i].then!
    }
    return null
  }
  const shown = (row: SettingRow) => { const p = pending(row.key); return p ? p.value : row.value }
  WB.holdTheme(() => !!pending(THEME_KEY))  // a state's theme waits while a click's does (#1719 review)

  async function load() {
    const n = ++reads
    try {
      const r = await WB.api('/api/settings')
      const body = await r.json().catch(() => ({}))
      if (n < wrote) return              // a write's rows came after it left: they are newer
      if (r.ok && Array.isArray(body.rows)) { rows = body.rows; why = '' }
      if (r.ok && Array.isArray(body.changes)) changes = body.changes
      else why = body.error ? t(body.error) : t('the server said {status}', { status: r.status })
    } catch { if (n >= wrote) why = t("the computer can't be reached") }
    draw()
  }

  function send(key: string, value: string | null, then?: Change['then']) {
    const waiting = queue.findIndex((q, i) => q.key === key && (i > 0 || !busy))
    if (waiting >= 0) { queue[waiting].value = value; queue[waiting].then = then }  // the same row clicked again while it waits: its newest
    else queue.push({ key, value, then })
    if (key === THEME_KEY) WB.theme(value)  // worn at once, before wb's answer (#1719, 2026-12-03)
    draw()
    pump()
  }
  // A change as the page says it (the web app's review, 2026-11-26: every toast was wb's stdout, role
  // keys and `wb route …` commands under rows named otherwise): `<label>: <the choice's label>`, the
  // row's new sentence when it changed, the server's note (`page`), and the driver's offer with
  // `help`. wb's own line stays in settings-changes.jsonl, Recent changes and the hosts' relay
  const sentence = (t: string) => t && !/[.!?]$/.test(t) ? t + '.' : t
  const plainLabel = (t: string) => t.replace(/ \(default\)$/, '')
  const valueLabel = (row: SettingRow | undefined, v: unknown) => {
    if (v == null || v === '' || v === 'off' && row && row.kind === 'number') return t('off')
    if (row && row.kind === 'number' && row.unit === 'usd') return t('${amount}/day', { amount: v })
    if (row && row.kind === 'number' && row.unit === 'usd-request') return t('${amount} a request', { amount: v })
    const c = row && Array.isArray(row.choices) && row.choices.find(x => x.value === v)
    // a model list's choice by its name alone: its provider, window and price made a change line of
    // two lines a side (the unslop pass, 2026-12-04)
    return c ? t(plainLabel(row!.other ? c.label.split(' · ')[0] : c.label)) : String(v)
  }
  function okWords(before: SettingRow | undefined, after: SettingRow | undefined, value: unknown, body: any) {
    if (!before) return body.said ? t(body.said) : t('Done.')
    if (before.kind === 'asking') return sentence(body.said ? t(body.said) : t('Done'))  // a topic's line: wb's one line says it
    // a form's value is its fields as one JSON string: "Add a role: {"label":…}" said it (2026-12-04)
    const parts = [before.kind === 'action' ? `${t(before.label)}: ${body.said ? t(body.said) : t('done')}`
      : before.kind === 'form' ? `${t(before.label)}: ${t('done')}` : `${t(before.label)}: ${valueLabel(before, value)}`]
    if (after && after.says && after.says !== before.says) parts.push(t(after.says))
    if (body.page) parts.push(t(body.page))
    if (body.help) parts.push(helpSaid(body.help))
    return parts.map(sentence).join(' ')
  }
  // a change in Recent changes: its values as its row's choices name them, not the raw values
  // (the web app's review, 2026-11-26), the raw value for a row not drawn
  // How you work's edit by its counts (`said`, "How you work saved: +3 −1 lines"), never its text
  const pageCounts = (said?: string) => (/[+]\d+ [−-]\d+ lines?/.exec(said || '') || [''])[0]
  const changeWords = (c: SettingChange) => {
    const row = rows ? rows.find(x => x.key === c.key) : undefined
    // a first write's `from` is "not written" (None in a row logged before the PR A review)
    const named = c.label ? t(c.label) : c.key
    if (c.key === PAGE_KEY) { const n = pageCounts(c.said); return `${c.label ? t(c.label) : t('How you work')}: ${c.from == null || c.from === 'not written' ? t('written') : t('edited')}${n ? `, ${n}` : ''}` }
    // an action pressed (Optimize) has no value it changed from: 'Optimize: started'; a number
    // first set (the paid limit, the day cap) was off: 'off → $2 a request' (the PR B review)
    if ((c.from === null || c.from === undefined) && !(row && row.kind === 'number')) return `${named}: ${t('started')}`
    return `${named}: ${valueLabel(row, c.from)} → ${valueLabel(row, c.to)}`
  }
  async function pump() {
    if (busy || !queue.length) return
    busy = true
    const { key, value, then } = queue[0]
    let said = '', lost = false, went = false
    const before = rows ? rows.find(r => r.key === key) : undefined
    // a press of the Console's bar: its answer goes into the pane too, under its "> restart" (consoleCard)
    const pressed = !!before && before.group === CONSOLE && before.kind === 'action'
    let line = '', detail = ''
    try {
      // given up after the page's POST_MS, into the lost path below: with no deadline a POST that
      // hung kept its value lit as applied and every later click queued behind it (#1391)
      const r = await WB.post('/api/settings', { key, value })
      const body = await r.json().catch(() => ({}))
      if (Array.isArray(body.rows)) rows = body.rows
      if (Array.isArray(body.changes)) changes = body.changes
      if (r.ok && body.ok && typeof body.detail === 'string') { if (pressed) detail = body.detail; else details.set(key, body.detail) }
      went = r.ok && !!body.ok
      if (went) {
        line = String(body.said || '')
        refused.delete(key)
        drafts.delete(key)               // a form's fields as sent: empty again
        if (ADDING.has(key)) addOpen.delete(key)  // the role or profile made: its card is the news, the form closed again
        said = okWords(before, rows ? rows.find(x => x.key === key) : undefined, value, body)
      } else {
        // the server's own words (`page`, settings.page_line), else its error by the row's label, no `wb:`
        const raw = String(body.error || body.said || `the server said ${r.status}`)
        line = raw.replace(/^wb: /, '')
        // a press of the Console's changes nothing it could leave unchanged: its button's name, then why not
        // (pressRefused: ahead of `page`, which the server sends with every refusal, so `page` first left
        // these words unsaid against a real server: the review of 2026-12-07)
        said = pressed ? pressRefused(before!.label, typeof body.page === 'string' ? body.page : '', line)
          : body.page ? t(body.page)
          : t("{label} wasn't changed: {why}", { label: before ? t(before.label) : key, why: sentence(t(raw.replace(/^wb: /, ''))) })
        refused.set(key, { line: said, said: raw })
      }
    } catch {
      said = t("The computer didn't answer. Settings reads what it holds now."); lost = true
      // no refusal: the page stops waiting after its POST_MS, and a press that waits on the network (Check
      // for updates) can outlast that and still end well, its end a line of the log
      line = t('No answer came back. The log says whether it ran.')
    }
    if (pressed) conAnswer(went, line, detail, lost)
    wrote = reads + 1
    lastWrite = Date.now()
    queue.shift()
    busy = false
    // the theme the answer's rows hold: the new one, or after a refusal the one kept (#1719)
    const theme = key === THEME_KEY && rows ? rows.find(x => x.key === THEME_KEY) : undefined
    if (theme && !pending(THEME_KEY)) WB.theme(theme.value, true)  // a later click still queued is worn already
    if (went && key === LANG_KEY) { location.reload(); return }  // the page served again in it
    if (went && then) send(then.key, then.value)  // its toast is the next answer's
    else WB.toast(said, { error: !went })       // a refusal stays to be read (#1624)
    draw()                              // from the answer's rows: a refusal reverts the control
    if (went && ADDING.has(key)) focusAdd(key)  // its form gone with the focus in it: on to its button again
    if (lost && !queue.length) load()   // the change may have landed all the same: ask
    pump()
  }

  // ---- the kinds ----
  // a <select> of ``row``'s choices (and "Other model…" where any id goes), ``pick`` given the value
  // chosen; ``at`` the row it is drawn in (its key on the typed id's box, so a redraw finds it again)
  // Every API model, a group per provider (the choices' `group`, each an <optgroup>), the ones in use
  // first, and past FILTER_AT a box above that narrows them by name, id or provider, the chosen one
  // kept: a cap of 12 cut the user's 111 to Anthropic's (#1617, 2026-11-27). The box's text is kept
  // by row (`filters`) through a redraw, until a pick. An engine list (a role's Engine, Add a role's) has the
  // user's own engines, then each online service's models under it (the choices' `service`), filtered by
  // name or service past ENGINE_FILTER_AT (2026-12-04). ``field``: a form's field the list is drawn for,
  // its box's text kept by row and field: Add a role's engine lists and API model list all keyed by the
  // row, a filter typed in one was put in every one, and the focus went back to the first, hidden (the
  // correctness review, 2026-12-04)
  function selectOf(row: SettingRow, value: unknown, at: string, pick: (v: string) => void, label = row.label, field = '') {
    const fkey = field ? `${at}\u0000${field}` : at
    const choices = Array.isArray(row.choices) ? row.choices : [], lit = choices.find(c => c.value === value)
    const engines = choices.some(c => c.service)
    const sel = el('select', 'set-select')
    sel.setAttribute('aria-label', t(label))
    const fill = (q: string) => {
      const words = q.toLowerCase().split(/\s+/).filter(Boolean)
      const hit = (c: SettingChoice) => c.value === value ||
        words.every(w => `${c.label} ${c.value} ${c.group || ''} ${c.service || ''}`.toLowerCase().includes(w))
      sel.replaceChildren()
      if (!lit) {                      // none chosen (an API role with no model), or one off the list
        // a row's own word for none: a media kind with no default says "None set" (2026-12-04)
        const o = el('option', '', value == null || value === '' ? t(row.none || 'None') : value)
        o.value = value == null ? '' : String(value)
        o.disabled = value == null || value === ''
        sel.append(o)
      }
      let box: HTMLSelectElement | HTMLOptGroupElement = sel, group: string | undefined
      const shownNow = choices.filter(hit)
      for (const c of shownNow) {
        if (c.group !== group) {
          group = c.group
          if (group) { const g = el('optgroup'); g.label = t(group); sel.append(g); box = g } else box = sel
        }
        const o = el('option', '', t(c.label)); o.value = c.value; box.append(o)
      }
      if (words.length && !shownNow.some(c => c.value !== value)) {
        const o = el('option', '', t('No model matches')); o.disabled = true; o.value = '\u0000none'; sel.append(o)
      }
      if (row.other) { const o = el('option', '', t('Other model…')); o.value = OTHER; sel.append(o) }
      sel.value = value == null ? '' : String(value)
    }
    let filter: HTMLInputElement | null = null
    if (choices.length > (engines ? ENGINE_FILTER_AT : FILTER_AT)) {
      filter = el('input', 'set-text set-filter')
      filter.type = 'search'
      filter.dataset.key = at
      filter.dataset.filter = '1'
      if (field) filter.dataset.field = field
      filter.placeholder = engines ? t('Filter {n} models by name or service', { n: choices.length })
        : t('Filter {n} models by name or provider', { n: choices.length })
      filter.setAttribute('aria-label', t('{label}: filter the list', { label: t(label) }))
      filter.autocapitalize = 'off'; filter.autocomplete = 'off'; filter.spellcheck = false
      filter.value = filters.get(fkey) || ''
      const f = filter
      f.addEventListener('input', () => { filters.set(fkey, f.value); fill(f.value) })
      f.addEventListener('keydown', e => {
        if (e.key === 'Escape' && f.value) { e.preventDefault(); f.value = ''; filters.delete(fkey); fill('') }
        else if (e.key === 'Enter') { e.preventDefault(); sel.focus() }  // on to the list it narrowed
      })
    }
    fill(filter ? filter.value : '')
    sel.addEventListener('change', () => {
      if (sel.value !== OTHER) { filters.delete(fkey); pick(sel.value); return }
      const input = el('input', 'set-text')
      input.type = 'text'
      input.dataset.key = at
      input.dataset.other = '1'
      input.placeholder = t('provider/model-id, then Enter')
      input.setAttribute('aria-label', t("{label}: another model's id", { label: t(label) }))
      input.autocapitalize = 'off'; input.autocomplete = 'off'; input.spellcheck = false
      input.addEventListener('keydown', e => {
        if (e.key === 'Enter') { e.preventDefault(); const v = input.value.trim(); if (v) pick(v) }
        // blurred first: draw() keeps a focused input's text and would open it again
        else if (e.key === 'Escape') { e.preventDefault(); input.blur(); draw() }
      })
      sel.after(input)
      input.focus()
    })
    if (!filter) return sel
    const both = document.createDocumentFragment()
    both.append(filter, sel)
    return both
  }
  // A choice that needs another row's value first (`needs`: a role's API, its api-<role> with no
  // model): its tap opens that row's list under this one, and a pick sends it, then this choice.
  // The tap was refused with a terminal command, the list 2,000 px away under another card (#1558);
  // with the list not in the rows, its row (under More) is opened and focused instead
  function needed(row: SettingRow, c: SettingChoice) {
    const want = c.needs && rows && rows.find(r => r.key === c.needs)
    if (!c.needs) return false
    if (!want) return false                              // no such row here: sent, and the server says why
    if (want.value != null && want.value !== '') return false
    if (!Array.isArray(want.choices) || (!want.choices.length && !want.other)) {
      setOpen(`more:${want.group}`, true); draw()
      const at = root && root.querySelector<HTMLElement>(`.set-row[data-key="${CSS.escape(want.key)}"]`)
      if (at) { at.scrollIntoView({ block: 'center' }); const f = at.querySelector<HTMLElement>('select, input, button'); if (f) f.focus() }
      return true
    }
    picking = picking === row.key && pickingValue === c.value ? '' : row.key
    pickingValue = c.value
    draw()
    const sel = root && root.querySelector<HTMLSelectElement>(`.set-row[data-key="${CSS.escape(row.key)}"] .set-pick select`)
    if (sel) sel.focus()
    return true
  }
  function choice(row: SettingRow, box: HTMLElement, via?: (key: string, value: string) => void) {
    // `only`: a role's engines of the kind it makes, of every kind's (2026-12-04), the one it has kept
    const value = shown(row), every = Array.isArray(row.choices) ? row.choices : []
    const choices = row.only ? every.filter(c => c.kind === row.only || c.value === value) : every
    const lit = choices.find(c => c.value === value)
    // an engine list with a service's models is a list however short: its None set (no default named) is
    // its first line, and a service's long names never squeezed into segments (2026-12-04)
    if (choices.length && choices.length <= SEG_MAX && !row.other && !choices.some(c => c.service)) {
      const seg = el('div', 'seg set-seg')
      seg.setAttribute('role', 'radiogroup')
      seg.setAttribute('aria-label', t(row.label))
      seg.style.setProperty('--n', String(choices.length))
      // one Tab stop, the checked radio (else the first), the arrows moving within: 45 Tab stops, and
      // arrows that did nothing in what was announced as a radio group (the web app's review, 2026-11-26)
      const stop = lit ? lit.value : choices[0].value
      seg.addEventListener('keydown', e => WB.roving(e, [...seg.querySelectorAll<HTMLElement>('[role="radio"]')]))
      for (const c of choices) {
        const b = el('button', '', t(c.label))
        b.type = 'button'
        b.setAttribute('role', 'radio')
        b.dataset.value = c.value
        b.tabIndex = c.value === stop ? 0 : -1
        b.setAttribute('aria-checked', String(c.value === value))
        // sent even when lit: what's shown may be stale (a change made at the terminal), and a
        // click to put it back sent nothing while the setting stayed changed (#1392, 2026-11-25)
        b.addEventListener('click', () => { if (!needed(row, c)) { if (picking === row.key) picking = ''; (via || send)(row.key, c.value) } })
        if (c.needs) b.setAttribute('aria-expanded', String(picking === row.key && pickingValue === c.value))
        seg.append(b)
      }
      box.append(seg)
      const c = picking === row.key && (choices.find(x => x.needs && x.value === pickingValue) || choices.find(x => x.needs))
      const want = c && rows && rows.find(r => r.key === c.needs)
      if (c && want) {                   // the needed row's list, under this one (#1558)
        const pick = el('div', 'set-pick')
        if (c.says) pick.append(para('small set-says', t(c.says)))  // Both's too: its API model, picked first
        pick.append(selectOf(want, shown(want), row.key, v => { picking = ''; send(want.key, v, { key: row.key, value: c.value }) }, want.label))
        box.append(pick)
      }
    } else if (choices.length || row.other) {
      // `only`'s choices, not the row's every kind: a role that makes images listed the audio engines too
      box.append(selectOf(row.only ? { ...row, choices } : row, value, row.key, v => send(row.key, v)))
    }
    const says = lit && pending(row.key) ? lit.says : row.says
    if (says) box.append(para('small set-says', t(says)))
  }

  function number(row: SettingRow, box: HTMLElement) {
    const value = shown(row), off = value == null || value === '' || value === 'off'
    const [pre, post] = UNITS[row.unit as string] || ['', row.unit || '']
    const line = el('div', 'set-num')
    if (pre) line.append(el('span', 'set-unit', pre))
    const input = el('input', 'set-text')
    input.type = 'text'
    input.inputMode = 'decimal'
    input.dataset.key = row.key
    input.setAttribute('aria-label', t(row.label))
    input.placeholder = t('off')
    const was = off ? '' : String(value)
    input.value = was
    const go = (asked: boolean) => {               // empty sends nothing: off is the Off button's
      const v = input.value.trim()      // Enter sends the value shown too, as a click does (#1392)
      if (!drawing && v && (asked || v !== was)) send(row.key, v)
    }
    input.addEventListener('keydown', e => {
      if (e.key === 'Enter') { e.preventDefault(); go(true) }
      else if (e.key === 'Escape') { input.value = was; input.blur() }
    })
    input.addEventListener('blur', () => go(false))
    line.append(input)
    if (post) line.append(el('span', 'set-unit', post))
    const b = el('button', 'plain set-off', t('Off'))
    b.type = 'button'
    b.setAttribute('aria-pressed', String(off))
    b.addEventListener('mousedown', e => e.preventDefault())  // the input's blur doesn't send first
    b.addEventListener('click', () => send(row.key, null))
    line.append(b)
    box.append(line)
    if (row.says) box.append(para('small set-says', t(row.says)))
  }

  // The name Add a role makes from its label: routes.name_from's rules, which wb applies (Couplings)
  function nameFrom(label: string, taken: string[]) {
    const text = label.normalize('NFKD').replace(/[^\x00-\x7f]/g, '').toLowerCase()
    const words = text.split(/[^a-z0-9]+/).filter(Boolean)
    while (words.length && !/^[a-z]/.test(words[0]!)) words.shift()  // "3D art" is art: a name starts with a letter
    const base = words.join('-').slice(0, 24).replace(/-+$/, '')
    if (!/^[a-z][a-z0-9-]{1,23}$/.test(base)) return ''
    const used = new Set(taken)
    let name = base, n = 1
    while (used.has(name)) { n += 1; name = `${base.slice(0, 24 - String(n).length - 1).replace(/-+$/, '')}-${n}` }
    return name
  }
  // Add a role (#1625), a role's Used for and skill upload (#1652): its fields, sent as one JSON
  // string by its button; a field left wrong says why under the form, nothing sent
  // ``shown``: the label the row is drawn under: a lone field of that name is labelled by it, never
  // again above its box ("Used for" twice under a role's, the unslop pass, 2026-12-04)
  // Add a role (the owner, 2026-12-04: "hard to tell whats required and whats optional"): an optional
  // field says so, the rest are needed and its button waits for them; a field's `when` shows it only
  // for those values of another (Runs on's pickers, a kind's engine), and one not shown isn't sent; the
  // name is made from the label (`from`) and shown, changed only if the user wants
  function form(row: SettingRow, box: HTMLElement, shown = '') {
    if (row.text) box.append(para('small set-says', t(row.text)))
    const fields = row.fields ?? []
    const d = drafts.get(row.key) ?? {}
    drafts.set(row.key, d)
    const val = (name: string) => {
      const f = fields.find(x => x.name === name)
      return f ? d[name] ?? f.value ?? '' : ''
    }
    const showing = (f: SettingField): boolean => !f.when || Object.entries(f.when).every(([k, vs]: [string, string[]]) => {
      const o = fields.find(x => x.name === k)
      return (!o || showing(o)) && vs.includes(val(k))
    })
    const namer = fields.find(f => f.from)
    const made = () => namer ? nameFrom(val(namer.from!), namer.taken ?? []) : ''
    // the name's box: opened by Change, or when the label gives no name to make
    const opened = () => !!namer && (d[OPENED] === '1' || (!!val(namer.from!).trim() && !made()))
    const value = (f: SettingField) => f === namer && !(opened() && val(f.name).trim()) ? made() : val(f.name).trim()
    const missing = () => fields.find(f => showing(f) && !f.optional && !value(f)) ||
      (namer && !value(namer) ? namer : undefined)
    const line = el('div', `set-form${namer || fields.some(f => f.kind === 'choice') ? ' set-stack' : ''}`)
    const lone = fields.length === 1 && fields[0].label === shown
    const drawn: [SettingField, HTMLElement][] = []
    const first = (row.choices ?? [])[0]?.label
    const b = el('button', 'plain', first ? t(first) : t('Add'))
    // what the button waits for, named under it: disabled alone it looked and clicked as enabled and
    // said nothing (the UX review, 2026-12-04)
    const waits = para('small set-says set-waits', '')
    let nameLine: HTMLElement | null = null, nameCode: HTMLElement | null = null
    const refresh = () => {
      for (const [f, lab] of drawn) lab.hidden = !showing(f) || (f === namer && !opened())
      if (nameLine && nameCode) { nameLine.hidden = opened(); nameCode.textContent = made() || t('made from the label') }
      const need = fields.filter(f => showing(f) && !f.optional && !value(f))
      // the name only once there is a label it can't be made from: with none, Label is what's needed
      if (namer && val(namer.from!).trim() && !value(namer) && !need.includes(namer)) need.push(namer)
      b.disabled = !!pending(row.key) || need.length > 0
      waits.textContent = need.length ? t('Needed first: {fields}.', { fields: need.map(f => t(f.label)).join(', ') }) : ''
      waits.hidden = !need.length || fields.length < 2  // a lone field's box is what it waits for
    }
    const set = (name: string, v: string) => { d[name] = v; refresh() }
    for (const f of fields) {
      if (f === namer) {                 // "Its name: docs-fr  Change", the box under Change
        nameLine = el('div', 'set-name small')
        nameCode = el('code', '')
        const change = el('button', 'set-ask', t('Change'))
        change.type = 'button'
        change.dataset.field = `${f.name}-change`
        change.addEventListener('click', () => {
          d[OPENED] = '1'
          if (!d[f.name]) d[f.name] = made()
          refresh()
          const input = line.querySelector<HTMLInputElement>(`input[data-field="${CSS.escape(f.name)}"]`)
          if (input) { input.value = d[f.name] || ''; input.focus() }
        })
        nameLine.append(`${t(f.label)}: `, nameCode, ' ', change)
        line.append(nameLine)
      }
      // a choice's buttons in a <div>: a <label> clicked on its words pressed its first button
      const lab = el(f.kind === 'choice' ? 'div' : 'label', 'set-field')
      const named = f.optional ? t('{label} (optional)', { label: t(f.label) }) : t(f.label)
      if (lone) lab.setAttribute('aria-label', t(f.label))
      else lab.append(el('span', 'small', named))
      if (f.kind === 'choice') {         // What it does, Runs on: a segmented control, as a row's choice
        const seg = el('div', 'seg set-seg')
        seg.setAttribute('role', 'radiogroup')
        seg.setAttribute('aria-label', named)
        const choices = f.choices ?? []
        seg.style.setProperty('--n', String(choices.length))
        seg.addEventListener('keydown', e => WB.roving(e, [...seg.querySelectorAll<HTMLElement>('[role="radio"]')]))
        const says = para('small set-says', '')
        const light = () => {
          const now = val(f.name)
          for (const x of seg.querySelectorAll<HTMLElement>('[role="radio"]')) {
            x.setAttribute('aria-checked', String(x.dataset.value === now)); x.tabIndex = x.dataset.value === now ? 0 : -1
          }
          const c = choices.find(x => x.value === now)
          says.textContent = c?.says ? t(c.says) : ''
          says.hidden = !says.textContent
        }
        for (const c of choices) {
          const x = el('button', '', t(c.label))
          x.type = 'button'
          x.setAttribute('role', 'radio')
          x.dataset.value = c.value
          x.dataset.field = f.name
          x.addEventListener('click', () => { set(f.name, c.value); light() })
          seg.append(x)
        }
        light()
        lab.append(seg, says)
      } else if (f.kind === 'select') {  // a model or an engine: the rows' list, its filter past FILTER_AT
        const list = { key: row.key, group: row.group, kind: 'choice', label: f.label, choices: f.choices ?? [] } as SettingRow
        lab.append(selectOf(list, val(f.name) || null, row.key, v => set(f.name, v), f.label, f.name))
        const sel = lab.querySelector('select')
        if (sel) sel.dataset.field = f.name
      } else if (f.kind === 'file') {
        // a SKILL.md (#1652): its text, read when chosen; one past `max` is said, never sent
        const input = el('input', 'set-file')
        input.type = 'file'
        input.accept = '.md,text/markdown,text/plain'
        input.dataset.field = f.name
        input.addEventListener('change', async () => {
          const file = input.files?.[0]
          let text = file ? await file.text() : ''
          if (f.max && text.length > f.max) { text = ''; WB.toast(t('{label}: up to {max} characters', { label: t(f.label), max: f.max.toLocaleString(i18nLocales()) }), { error: true }) }
          set(f.name, text)
        })
        lab.append(input)
      } else {
        // `lines`: a box that tall, its text shown whole where one line cut it (a role's Used for);
        // still one line of text, as the input it replaced kept it: Enter adds none, and a pasted
        // line break is a space (the unslop judge, 2026-12-04: a multi-line Used for reached routes.json)
        const input = f.lines ? el('textarea', 'set-text set-area') : el('input', 'set-text')
        if (input instanceof HTMLTextAreaElement) {
          input.rows = f.lines!
          input.addEventListener('keydown', e => { if (e.key === 'Enter') e.preventDefault() })
          input.addEventListener('input', () => {
            if (!input.value.includes('\n')) return
            const at = input.selectionStart
            input.value = input.value.replace(/\n/g, ' ')  // one for one: the caret stays where it was
            input.setSelectionRange(at, at)
          })
        } else input.type = 'text'
        input.dataset.field = f.name
        if (f.max) input.maxLength = f.max
        if (f.hint) input.placeholder = t(f.hint)
        input.value = val(f.name)          // a role's Used for as it is (#1652), or as typed
        if (f === namer) { input.autocapitalize = 'off'; input.spellcheck = false }
        input.addEventListener('input', () => set(f.name, input.value.replace(/[\r\n]+/g, ' ')))
        lab.append(input)
      }
      drawn.push([f, lab])
      line.append(lab)
    }
    const why = el('p', 'small set-note')
    why.hidden = true
    b.type = 'button'
    b.addEventListener('click', () => {
      const v: Record<string, string> = {}
      for (const f of fields) if (showing(f) || f === namer) v[f.name] = value(f)
      const bad = missing() || fields.find(f => f.pattern && v[f.name] && !new RegExp(f.pattern).test(v[f.name]!))
      why.hidden = !bad
      // a value given but refused by its pattern says the rule (`rule`); one missing, that it's needed
      if (bad) { why.textContent = `${t(bad.label)}: ${v[bad.name] && (bad.rule || bad.hint) ? `${t((bad.rule || bad.hint)!)}.` : t('needed.')}`; return }
      send(row.key, JSON.stringify(v))
    })
    refresh()
    line.append(b, waits)
    // the form behind Roles' button: Cancel closes it, its fields and a refusal of them dropped (a reopened
    // form showed an empty form under the old refusal: the review, 2026-12-04)
    if (ADDING.has(row.key)) {
      const no = el('button', 'plain set-cancel', t('Cancel'))
      no.type = 'button'
      no.addEventListener('click', () => { addOpen.delete(row.key); drafts.delete(row.key); refused.delete(row.key); filters.forEach((_, k) => { if (k.startsWith(row.key)) filters.delete(k) }); draw(); focusAdd(row.key) })
      const btns = el('div', 'set-actions set-form-btns')
      b.remove(); waits.remove()
      btns.append(b, no)
      line.append(btns, waits)
    }
    box.append(line, why)
  }

  function action(row: SettingRow, box: HTMLElement) {
    if (row.text) box.append(para('small set-says', t(row.text)))
    const line = el('div', 'set-actions')
    for (const c of Array.isArray(row.choices) ? row.choices : []) {
      const b = el('button', 'plain', t(c.label))
      b.type = 'button'
      b.dataset.value = c.value
      if (c.says) b.title = t(c.says)
      b.disabled = !!pending(row.key)
      b.addEventListener('click', () => send(row.key, c.value))
      line.append(b)
    }
    box.append(line)
    const detail = details.get(row.key)
    if (detail) box.append(el('pre', 'small set-detail', detail))
  }

  // ``via``: where a choice's click goes instead of send (Asking first's card: a mirrored row under a level, #1747)
  // A row on a role's card named without the role (``base``, its label): "Complex coding skills" under
  // the card "Complex coding" said the role on every row (the unslop pass, 2026-12-04). The label
  // kept whole for the screen reader's name, the toasts and Recent changes
  const ownName = (label: string, base: string) =>
    base && label.startsWith(base + ' ') ? label.charAt(base.length + 1).toUpperCase() + label.slice(base.length + 2) : label
  function drawRow(row: SettingRow, title = '', via?: (key: string, value: string) => void, base = '') {
    const box = el('div', 'set-row')
    box.dataset.key = row.key
    box.dataset.kind = row.kind
    const ask = (line: string) => { const a = askLink(row, title, line); if (a) box.append(a); return box }
    if (row.kind === 'info') {
      box.append(para('small set-info', t(row.text || row.label)))
      if (row.view) {                    // a pointer to another view (Agents and roles' "see Studio")
        const go = el('button', 'set-ask', t('Open {name}', { name: t(row.label) }))
        go.type = 'button'
        go.addEventListener('click', () => { location.hash = row.view! })
        box.append(go)
      }
      return ask(row.text || row.label)
    }
    // a line in its place, the group's other rows drawn too: with the routes unreadable the shared
    // group's note sits beside Claude coding and the rest, still the owner's to change (#1286's review)
    if (row.kind === 'note') { box.append(para('small set-note', t(row.text || row.label))); return ask(row.text || row.label) }
    // a role's GPU|API with no API provider: its sentence alone (the shared group's line says how to add one)
    if (row.fixed) { if (row.says) box.append(para('small set-says', t(row.says))); return box }
    // `caption`: a role card's row by what it sets (Runs on, What it does, Engine, 2026-12-04), its
    // label kept whole for the screen reader, the toasts and Recent changes; `aside`, Both's word on it
    const named = row.caption || ownName(row.label, base)
    if (row.caption || row.label && row.label !== title) {  // a role's own row: its card's name
      const lab = el('div', 'set-label', t(named))
      if (row.aside) lab.append(' ', el('span', 'set-aside', t(row.aside)))
      box.append(lab)
    }
    if (row.kind === 'choice') choice(row, box, via)
    else if (row.kind === 'number') number(row, box)
    else if (row.kind === 'action') action(row, box)
    else if (row.kind === 'form') form(row, box, named)
    else if (row.text) box.append(para('small', t(row.text)))
    if (row.changed) box.append(el('p', 'small set-changed', t('Changed by {who}', { who: byWord(row.changed.by) }) + ` · ${ago(row.changed.ts)}`))
    const no = refused.get(row.key)
    if (no) {                            // kept until its next change goes through (#1563)
      box.append(para('small set-refused', no.line))
      const a = askLink({ ...row, ask: true }, title, `${row.label}: ${no.said}`)
      if (a) box.append(a)
      return box
    }
    return ask(`${row.label}: ${row.says || row.text || ''}`)
  }

  // ---- Asking first (#1720; Custom, #1747): its own card after the role cards (the owner-approved Studio vs
  // Settings review, 2026-12-04). The level (Never, Normal, Careful, Custom), then each topic: its switch,
  // Ask or Don't ask, or for github, coding and updates the Settings row that mirrors it (its stops say
  // more), its why, and the rows drawn under it (Waiting to post, the paid limit). Under a level the
  // controls are the level's, grayed: a click on one is Custom from that level and that click (a
  // switch's line in one write; a mirrored row's choice after Custom, chained). A level chosen over
  // what the user set first says, inline, what it drops (the row's `drops`), never a browser dialog
  const ASKS = 'studio.asks', LEVEL = 'studio.level', CUSTOM = 'custom'
  const ASK_NAMES: Record<string, string> = { never: t('Never'), normal: t('Normal'), careful: t('Careful'), custom: t('Custom') }
  const levelName = (v: string) => ASK_NAMES[v] || v
  let askDrop = ''                         // the level whose inline confirm is shown
  function askingCard(mine: SettingRow[], title: string) {
    const r = mine.find(x => x.key === ASKS), lv = mine.find(x => x.key === LEVEL)
    if (!r || !lv) return null
    const by = (k: string) => mine.find(x => x.key === k && !x.hidden)
    const level = String(r.level || 'normal'), chosen = String(shown(lv) ?? (r.custom ? CUSTOM : level))
    const custom = chosen === CUSTOM, locked = !custom
    const busy = !!pending(ASKS) || !!pending(LEVEL)
    const card = foldCard('asking', t(title), r.brief ? t(String(r.brief)) : '')
    if (askDrop && !(r.drops?.[askDrop] || []).length) askDrop = ''
    if (lv.about) card.append(para('small set-says set-ask-about', t(lv.about)))
    // the level: a radio group as a choice row's, its click checked for drops first
    const head = el('div', 'set-row')
    head.dataset.key = LEVEL
    head.dataset.kind = 'choice'
    const seg = el('div', 'seg set-seg')
    seg.setAttribute('role', 'radiogroup')
    seg.setAttribute('aria-label', t(lv.label))
    const choices = lv.choices || []
    seg.style.setProperty('--n', String(choices.length))
    seg.addEventListener('keydown', e => WB.roving(e, [...seg.querySelectorAll<HTMLElement>('[role="radio"]')]))
    for (const c of choices) {
      const b = el('button', '', t(plainLabel(c.label)))
      b.type = 'button'
      b.setAttribute('role', 'radio')
      b.dataset.value = c.value
      b.tabIndex = c.value === chosen ? 0 : -1
      b.setAttribute('aria-checked', String(c.value === chosen))
      b.addEventListener('click', () => {
        if (c.value !== CUSTOM && (r.drops?.[c.value] || []).length && c.value !== chosen) { askDrop = c.value; draw(); return }
        askDrop = ''
        send(LEVEL, c.value)
      })
      seg.append(b)
    }
    head.append(seg)
    if (askDrop) {
      const box = el('div', 'set-drops')
      box.append(para('small', t('{level} sets every topic again and drops what you set: {drops}.', { level: levelName(askDrop), drops: (r.drops?.[askDrop] || []).join(' · ') })))
      const go = el('button', 'plain', t('Switch to {level}', { level: levelName(askDrop) })), keep = el('button', 'plain', t('Keep {level}', { level: levelName(chosen) }))
      go.type = keep.type = 'button'
      go.addEventListener('click', () => { const v = askDrop; askDrop = ''; send(LEVEL, v) })
      keep.addEventListener('click', () => { askDrop = ''; draw() })
      const line = el('div', 'set-actions')
      line.append(go, keep)
      box.append(line)
      head.append(box)
    }
    const says = choices.find(c => c.value === chosen)?.says
    if (says) head.append(para('small set-says', custom ? t(says) + ' ' + t('You started from {level}.', { level: levelName(level) }) : t(says)))
    const no = refused.get(LEVEL) || refused.get(ASKS)
    if (no) head.append(para('small set-refused', no.line))
    card.append(head)
    const list = el('ul', `set-topics${locked ? ' set-preset' : ''}`)
    // a mirrored row's click under a level: Custom first, then the choice (pump sends `then` once it went)
    const unlock = (key: string, value: string) => send(LEVEL, CUSTOM, { key, value })
    for (const tp of r.topics || []) {
      const li = el('li', 'set-row set-topic')
      li.dataset.topic = tp.topic
      li.dataset.key = `asks:${tp.topic}`
      const top = el('div', 'set-topic-head')
      top.append(el('span', 'set-tname', t(tp.about)))
      const mirror = r.mirror?.[tp.topic] ? by(r.mirror[tp.topic]!) : undefined
      if (!mirror) {
        const b = el('button', `set-switch${locked ? ' set-locked' : ''}`, tp.ask ? t('Ask') : t("Don't ask"))
        b.type = 'button'
        b.setAttribute('role', 'switch')
        b.setAttribute('aria-checked', String(tp.ask))
        b.setAttribute('aria-label', t('{topic}: ask first', { topic: t(tp.about) }))
        b.dataset.value = tp.topic
        if (locked) b.title = t('{level} sets this: a click switches to Custom, from {level}', { level: levelName(level) })
        b.disabled = busy
        b.addEventListener('click', () => send(ASKS, JSON.stringify({ topic: tp.topic, mode: tp.ask ? 'never' : 'always', base: r.version || '' })))
        top.append(b)
      }
      li.append(top)
      if (mirror) {
        const m = drawRow(mirror, mirror.label, locked ? unlock : undefined)
        m.classList.add('set-mirror')
        if (locked) m.classList.add('set-locked')
        li.append(m)
      }
      // the why alone (the unslop pass, 2026-12-04): the topic's key read as code ("github · …"), under a
      // mirrored row it repeated the choice drawn above it ("Settings › Posting to GitHub: Automatic"), and the level's
      // own name ("normal level") under every switch said the level drawn above them all
      const why = String(tp.why || '').replace(new RegExp(`^${level} level(?:: |; |$)`), '')
      if (!mirror && why) li.append(el('p', 'small set-why', why.charAt(0).toUpperCase() + why.slice(1)))
      for (const k of r.under?.[tp.topic] || []) { const u = by(k); if (u) li.append(drawRow(u, '')) }
      list.append(li)
    }
    card.append(list)
    if (r.unknown?.length) card.append(para('small set-why', t('In How you work, not a topic (ignored): {topics}', { topics: r.unknown.join(', ') })))
    card.append(para('small set-why set-ask-foot', custom
      ? t('Each switch you set is saved as a line in How you work (Studio) and beats the level. Choosing a level again clears them. {who} adds a line when you tell it to.', { who: r.who || who })
      : t("The grayed controls are {level}'s. Click one, or choose Custom, to set each topic yourself, starting from {level}.", { level: levelName(level) })))
    return card
  }

  // a folded card: <details> whose <summary> holds its name and a line of its state
  function foldCard(k: string, title: string, sum: string, open = wide()) {
    const card = el('details', 'card set-fold')
    card.open = isOpen(k, open)
    const head = el('summary', 'set-fold-head')
    head.append(el('h3', '', title))
    if (sum) head.append(el('span', 'small set-sum', sum))
    card.append(head)
    // only the user's: the toggle a drawn-open card fires matches its state, and storing it would
    // pin the wide screen's default on this device
    card.addEventListener('toggle', () => { if (card.open !== isOpen(k, open)) setOpen(k, card.open) })
    return card
  }
  // a folded card's line: each row's `brief` ("" for none), else a choice's `<label>: <its choice>`
  function brief(mine: SettingRow[]) {
    const parts: string[] = []
    for (const r of mine) {
      if (typeof r.brief === 'string') { if (r.brief) parts.push(t(r.brief)); continue }
      if (r.kind !== 'choice' || r.more) continue
      const c = Array.isArray(r.choices) && r.choices.find(x => x.value === shown(r))
      if (c) parts.push(`${t(r.label)}: ${t(plainLabel(c.label))}`)
    }
    return parts.slice(0, 3).join(' · ')
  }
  // A group's card: its rows by kind, its More; a role's only the rows its Runs on shows (`on`, by the
  // value shown, so a click shows its picker(s) at once, 2026-12-04). ``solo``: the one card of a
  // section named as it, unfolded and untitled, the section's heading its name
  function groupCard(g: string, title: string, solo: boolean): HTMLElement | null {
    const every = rows!.filter(r => r && r.group === g && !r.hidden)
    const runsRow = every.find(r => r.key === `role-${g}`)
    const runs = runsRow ? String(shown(runsRow) ?? '') : ''
    const mine = every.filter(r => !r.on || !runsRow || r.on.includes(runs))
    if (!mine.length) return null
    // Asking first stays a fold however alone: its line (Custom (from Normal) · asks before 3) is its state
    const asking = g === 'asking' ? askingCard(mine, title) : null
    if (asking) { asking.dataset.group = g; asking.classList.add('set-card'); return asking }
    const fold = FOLD.has(g) && !solo
    const card = fold ? foldCard(g, t(title), brief(mine)) : el('section', 'card set-card')
    card.classList.add('set-card')
    card.dataset.group = g
    if (!fold && !solo) card.append(el('h3', '', t(title)))
    const base = rows!.find(r => r.key === `role-${g}`)?.label || ''  // a role's card: its rows by their own names
    for (const r of mine) if (!r.more) card.append(drawRow(r, title, undefined, base))
    const more = mine.filter(r => r.more)
    if (more.length) {
      const k = `more:${g}`, fold = el('details', 'set-more')
      fold.open = isOpen(k, false)
      fold.append(el('summary', '', t('More')))
      fold.addEventListener('toggle', () => { if (fold.open !== isOpen(k, false)) setOpen(k, fold.open) })
      for (const r of more) fold.append(drawRow(r, title, undefined, base))
      card.append(fold)
    }
    return card
  }
  // Roles' Add a role (the owner, 2026-12-04: it "almost appears like 'Add a role' is itself a role"): a
  // button after the role cards, drawn as no card is, that opens the form in its place; the form's Cancel,
  // or an add that went through, closes it again (`addOpen`, kept through a live redraw)
  // (Add a profile the same, 2026-12-07: ``key`` its row; the button's `data-add` names it)
  const focusAdd = (key = ADD_ROLE) => root?.querySelector<HTMLElement>(`.set-add-role[data-add="${CSS.escape(key)}"]`)?.focus({ preventScroll: true })
  function addBox(all: SettingRow[], key: string): HTMLElement | null {
    const r = all.find(x => x.key === key && !x.hidden)
    if (!r) return null
    const box = el('div', 'set-addrole')
    if (!addOpen.has(key)) {
      const b = el('button', 'set-add-role')
      b.type = 'button'
      b.dataset.add = key
      b.setAttribute('aria-expanded', 'false')
      const plus = el('span', 'set-plus', '+')
      plus.setAttribute('aria-hidden', 'true')
      b.append(plus, t(r.label))
      b.addEventListener('click', () => {
        addOpen.add(key)
        draw()
        root?.querySelector<HTMLElement>(`.set-row[data-key="${key}"] input, .set-row[data-key="${key}"] textarea`)?.focus()
      })
      box.append(b)
      return box
    }
    const card = groupCard(r.group, r.label, false)
    if (!card) return null
    card.classList.add('set-addrole-card')
    box.append(card)
    return box
  }
  // ---- the Console (the owner, 2026-12-06: Settings gets a first section, "like almost any serious
  // dashboard app for a backend server": stop, start, restart, update, a text console and its log). One
  // card the width of the view, never in the two columns: a status line, the group's action rows as one
  // bar of buttons in a fixed order, its choices (starts at boot, the log's level) drawn as any row's,
  // and the log, console.py's one file that every wb process writes. The status and the log come from
  // GET /api/console and then its stream, read only while Settings shows; the buttons and choices go
  // through send and pump as every row's do.
  // draw() makes the whole tree anew on each read, click and answer, so what must outlive a draw is made
  // once (conMount) and put into each new tree: the log (its lines, where the reader is, what they
  // selected), its Follow toggle and the status line. A line is a text node and nothing else: the log
  // holds what every part of wb said, on a page that holds the user's key, and none of it goes through
  // t() (a line is no string of the page's: the matcher would run on, and cache, each one)
  type ConsoleLine = import('../../../mod/types/wire.js').ConsoleLine
  type ConsoleStatus = import('../../../mod/types/wire.js').ConsoleStatus
  type ConsoleRead = import('../../../mod/types/wire.js').ConsoleRead
  const CONSOLE = 'console'
  const CON_KEEP = 2000                 // lines the pane keeps, the oldest dropped: the file has the rest (`wb logs`)
  const CON_PAGE = 500                  // lines asked for at once (GET /api/console takes 1 to 500)
  const CON_PAGES = 8                   // reads in a row after a long break, before the stream takes over
  const CON_END_PX = 24                 // within this of the end the reader is at it, as the task sheet's Log has it
  const CON_USER_MS = 3000              // a scroll this soon after the reader's wheel, touch or key is theirs
  const CON_HAND_MS = 400               // and this soon after, their hand is on the pane: a new line doesn't move it
  const CON_RETRY_MS = [1000, 2000, 4000, 8000, 15000, 30000, 60000]  // a feed that failed, again
  const CON_LIVED_MS = 5000             // a stream up this long was a line that worked: the next break starts over
  const CON_SILENT_MS = 45000           // three of the server's pings (chat.PING_EVERY) unheard: a dead line, dialled again
  const CON_START = 'console-start', CON_STOP = 'console-stop'
  // the bar's order: Start or Stop, Restart, Update, Check for updates; a button this page doesn't know after them
  const CON_ORDER = ['console-start:start', 'console-stop:stop', 'web-restart:restart', 'console-update:update', 'console-update:check']
  const CON_ROWS = ['console-start', 'console-stop', 'web-restart', 'console-update']
  // an action row whose `text` is news (how far behind the code is), drawn under the bar; another's says what
  // its button does, which the button's title has
  const CON_SAYS = new Set(['console-update'])
  // what the rows say too: a status that moved one of these (a stop at the terminal, an update) reads them again
  // (`version`: console-update's text names it, "Workbench 2.6.5-1. Up to date as of …")
  const CON_ROWS_FROM: (keyof ConsoleStatus)[] = ['state', 'boot', 'level', 'behind', 'newer_on_disk', 'version']
  const KEPT: Record<string, string> = { systemd: t('kept running by systemd'), launchd: t('kept running by launchd'),
    wb: t('started by wb'), hand: t('started by hand') }
  let con!: { stat: HTMLElement; box: HTMLElement; log: HTMLPreElement; follow: HTMLButtonElement; foot: HTMLElement }
  let conStatus: ConsoleStatus | null = null
  let conCursor: string | null = null   // where the log was read to: the last answer's `next`
  let conDown = ''                      // why the status can't be read: '' while it can, 'net' no answer, 'http' a refusal
  let conGap = ''                       // what the pane has said of a break not yet over: 'net' no answer, 'http' a refusal
  let conAsked = false                  // a first read was answered or failed: the pane's empty line says which
  let conFollow = true                  // the pane stays at its newest line
  let conTop = 0                        // where the reader left it, when not following
  let conLaid = false                   // the pane is on screen and placed: its scroll is the reader's
  let conUser = 0                       // when the reader last wheeled, touched or keyed in the pane (ms)
  let conCtrl: AbortController | null = null, conTimer = 0, conFails = 0
  const conAtEnd = () => con.log.scrollHeight - con.log.scrollTop - con.log.clientHeight < CON_END_PX
  const conSave = () => { if (conLaid && con.log.isConnected && con.log.clientHeight) conTop = con.log.scrollTop }
  // the pane where it was: at its newest line while following, else where the reader left it (a node
  // taken out of the page and put back, as each draw does, starts again at its top)
  // ``grown``: placed for new lines. While the reader's hand is on the pane those don't pull it to the end:
  // at verbose a line comes many times a second, and a slow drag up never got 24 px away from the end
  // between two (the scroll that follows is theirs, and stops Follow)
  function conPlace(grown = false) {
    conLaid = con.log.isConnected && con.log.clientHeight > 0
    if (!conLaid || (grown && conFollow && Date.now() - conUser < CON_HAND_MS)) return
    const to = conFollow ? con.log.scrollHeight : conTop
    if (Math.abs(con.log.scrollTop - to) > 1) con.log.scrollTop = to  // only when it moved: a set stops a scroll under way
  }
  function conSetFollow(on: boolean) { conFollow = on; con.follow.setAttribute('aria-pressed', String(on)) }
  function conMount() {
    const stat = el('div', 'con-status')
    const box = el('div', 'con-box'), head = el('div', 'con-head'), title = el('span', 'con-title', t('Log'))
    title.id = 'settings-console-log'
    const follow = el('button', 'plain con-follow', t('Follow'))
    follow.type = 'button'
    follow.title = t('Keep the newest line in view')
    const log = el('pre', 'con-log')
    log.setAttribute('role', 'log')
    log.setAttribute('aria-labelledby', title.id)
    log.tabIndex = 0                    // a box that scrolls is reached and scrolled by keyboard
    log.dataset.empty = t('Reading the log…')
    const foot = el('div', 'con-foot')
    foot.hidden = true
    head.append(title, follow)
    box.append(head, log, foot)
    con = { stat, box, log, follow, foot }
    conSetFollow(true)
    // The toggle says what the pane does: the reader scrolling up to read stops it, scrolling back to the
    // end (or the button) starts it again. Only a scroll of theirs counts: placing the pane after a draw
    // scrolls it too, and that put Follow back on under a reader who had turned it off at the end
    for (const ev of ['wheel', 'touchmove', 'pointerdown', 'keydown']) log.addEventListener(ev, () => { conUser = Date.now() }, { passive: true })
    log.addEventListener('scroll', () => {
      if (!conLaid || !log.clientHeight) return
      conTop = log.scrollTop
      if (Date.now() - conUser < CON_USER_MS && conAtEnd() !== conFollow) conSetFollow(!conFollow)
    }, { passive: true })
    follow.addEventListener('click', () => { conSave(); conSetFollow(!conFollow); conPlace() })
    conDrawStatus()
  }
  // a line of the log: `<clock> <src> <text>`, the clock the file's own (the machine's time), its title the
  // line's head as the file has it; a verbose line dimmed
  function conLine(l: ConsoleLine | string) {
    const line: Partial<ConsoleLine> = typeof l === 'string' ? { text: l } : l || {}
    const s = el('span', line.level === 'verbose' ? 'con-line con-v' : 'con-line')
    const ts = String(line.ts || ''), clock = /T(\d\d:\d\d:\d\d)/.exec(ts)
    if (ts) {
      const c = el('span', 'con-ts', clock ? clock[1] : ts)
      c.title = line.src ? `${ts} ${line.src}[${line.pid ?? '?'}]` : ts
      s.append(c, ' ')
    }
    s.append(`${line.src ? `${line.src} ` : ''}${line.text ?? ''}\n`)
    return s
  }
  // lines into the pane, the oldest past CON_KEEP dropped; a reader up the log stays on the line they were reading
  function conAppend(nodes: Node[], reset = false) {
    conSave()
    if (reset) con.log.replaceChildren()
    con.log.append(...nodes)
    const over = con.log.childElementCount - CON_KEEP
    if (over > 0) {
      const was = con.log.scrollHeight, cut = document.createRange()
      cut.setStartBefore(con.log.firstChild!)
      cut.setEndBefore(con.log.children[over]!)
      cut.deleteContents()
      if (!conFollow) conTop = Math.max(0, conTop - (was - con.log.scrollHeight))
    }
    conPlace(!reset)
  }
  // a line of the page's own in the pane, so it reads as a console: a press ("> restart"), its answer,
  // a break in the feed. One line each, the moment in its title
  function conLocal(text: unknown, cls = '') {
    const s = el('span', `con-line con-local${cls ? ` ${cls}` : ''}`, `${String(text).replace(/\s*[\r\n]+\s*/g, ' ')}\n`)
    s.title = new Date().toLocaleString(i18nLocales())
    conAppend([s])
  }
  // ``lost``: no answer at all (pump's lost path), which is no refusal: said in the colour of a break
  function conAnswer(ok: boolean, line: string, detail: string, lost = false) {
    conLocal(line || (ok ? t('done') : t('refused')), ok ? 'con-said' : lost ? 'con-said con-away' : 'con-said con-bad')
    for (const l of detail.split('\n').filter(x => x.trim()).slice(0, 40)) conLocal(l, 'con-said')
  }
  // A refused press in the Console's words, "<button's row>: <why>.", for the toast and the line kept under
  // the bar. The server words every refusal for the page (`page`, settings.page_line: "<label> wasn't
  // changed: <why>.", wb's words cut at its first command), the Console's rows as any row: the why is
  // taken from that, since a press changes nothing it could leave unchanged; a `page` that is another
  // sentence is said as it is, and with none (a 400: no such row, not one of its choices) the error is the why
  function pressRefused(label: string, page: string, line: string) {
    const lead = `${label} wasn't changed`
    if (page && !page.startsWith(lead)) return t(page)
    const why = page.slice(lead.length).replace(/^:\s*/, '').replace(/\.$/, '')
    return `${t(label)}: ${sentence(why ? t(why) : page ? t('refused') : t(line))}`
  }
  // the status line: a dot, Running or Stopped, then what is known, each key drawn only when it came
  function conDrawStatus() {
    const s = conStatus || {}
    const state = conDown ? 'away' : s.state === 'running' || s.state === 'stopped' ? s.state : 'unknown'
    const word = conDown === 'net' ? t('Not reachable') : state === 'running' ? t('Running') : state === 'stopped' ? t('Stopped')
      : conAsked ? t('Not known') : t('Reading…')
    const dot = el('span', 'dot')
    dot.setAttribute('aria-hidden', 'true')
    const kids: (Node | string)[] = [dot, el('b', 'con-state', word)]
    // a space between two, for a screen reader and a copy: in the line's flex box it draws nothing
    const fact = (text: string, cls = 'con-fact', title = '') => { const f = el('span', cls, text); if (title) f.title = title; kids.push(' ', f) }
    if (!conDown) {
      if (s.version) fact(t('version {version}', { version: s.version }))
      if (s.port != null) fact(t('port {port}', { port: s.port }))
      if (s.pid != null) fact(t('pid {pid}', { pid: s.pid }))
      // seconds, as every time the server sends is; one in ms or as a date's string is read too
      const ms = typeof s.since === 'number' ? (s.since > 1e11 ? s.since : s.since * 1000) : typeof s.since === 'string' ? Date.parse(s.since) : NaN
      if (Number.isFinite(ms) && ms > 0) {
        const d = new Date(ms), today = d.toDateString() === new Date().toDateString()
        fact(t('up since {when}', { when: today ? d.toLocaleTimeString(i18nLocales(), { hour: 'numeric', minute: '2-digit' })
          : d.toLocaleString(i18nLocales(), { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) }), 'con-fact', d.toLocaleString(i18nLocales()))
      }
      if (s.kept_by && KEPT[s.kept_by]) fact(KEPT[s.kept_by]!)
      if (s.boot === true) fact(t('starts at boot'))
      else if (s.boot === false) fact(t('not started at boot'))
      if (typeof s.tasks === 'number' && s.tasks > 0) fact(tn('{count} task|{count} tasks', s.tasks))
      const sub = conSubagents(s)
      if (sub) fact(sub.text, sub.paused ? 'con-fact con-flag con-sub' : 'con-fact con-sub')
      if (s.newer_on_disk) fact(t('newer code on disk'), 'con-fact con-flag', t('Restart runs the code installed now'))
      if (typeof s.behind === 'number' && s.behind > 0) fact(tn('{count} commit behind|{count} commits behind', s.behind), 'con-fact con-flag')
    }
    con.stat.dataset.state = state
    con.stat.replaceChildren(...kids)
    const path = !conDown && s.log && typeof s.log.path === 'string' ? s.log.path : ''
    con.foot.hidden = !path
    con.foot.replaceChildren(...(path ? [para('small', t('The whole log is `{path}`; in a terminal, `wb logs`.', { path }))] : []))
  }
  // The Agents switch's pause (Orchestrator only, 2026-12-07), as the status says it: "Subagents: Running",
  // or "Paused until <its time>" while `until` is ahead by this page's clock (an expiry writes nothing, so
  // the page judges it, and draws the line again when that time comes)
  let conSubTimer = 0
  function conSubagents(s: ConsoleStatus): { text: string; paused: boolean } | null {
    clearTimeout(conSubTimer); conSubTimer = 0
    const p = s.subagents
    if (!p || typeof p !== 'object') return null
    const until = typeof p.until === 'number' ? p.until * 1000 : null
    if (!p.paused || (until !== null && until <= Date.now())) return { text: t('Subagents: Running'), paused: false }
    if (until === null) return { text: t('Subagents: Paused until turned back on'), paused: true }
    conSubTimer = setTimeout(conDrawStatus, Math.min(until - Date.now() + 500, 2 ** 31 - 1)) as unknown as number
    const d = new Date(until), today = d.toDateString() === new Date().toDateString()
    const when = today ? d.toLocaleTimeString(i18nLocales(), { hour: 'numeric', minute: '2-digit' })
      : d.toLocaleString(i18nLocales(), { weekday: 'short', hour: 'numeric', minute: '2-digit' })
    return { text: t('Subagents: Paused until {when}', { when }), paused: true }
  }
  function conTakeStatus(s: unknown) {
    if (!s || typeof s !== 'object') return
    const was = conStatus, now = s as ConsoleStatus
    conStatus = now
    conDrawStatus()
    if (was && showing && CON_ROWS_FROM.some(k => was[k] !== now[k])) load()
  }
  function conTakeLines(d: Partial<ConsoleRead> | null) {
    if (!d || typeof d !== 'object') return 0
    const lines = Array.isArray(d.lines) ? d.lines : []
    if (typeof d.next === 'string' || typeof d.next === 'number') conCursor = String(d.next)
    // `reset`: the cursor was no use (the file two rotations on), and these start at its oldest line
    if (d.reset || lines.length) conAppend(lines.map(conLine), !!d.reset)
    return lines.length
  }
  async function conRefusal(r: Response) {
    try { const j = await r.json(); if (j && j.error) return t(String(j.error)) } catch {}
    return t('the server said {status}', { status: r.status })
  }
  // The feed: the tail once (the last lines, or after a break those since the cursor, with the status),
  // then the stream from there. Read with fetch, as Stats reads /api/top, since the key goes in a header.
  // A break (the server restarting under its own Restart, a phone asleep) is said in the pane in one
  // line, then dialled again, slower each time; back, it asks from its cursor, so nothing is shown twice
  // and nothing missed
  function conOpen(now = false) {
    if (!showing || conCtrl) return
    if (conTimer) { if (!now) return; clearTimeout(conTimer); conTimer = 0 }
    conFeed()
  }
  function conClose() {
    const c = conCtrl
    conCtrl = null
    if (c) c.abort()
    clearTimeout(conTimer); conTimer = 0; conFails = 0
    conSave()
    conLaid = false
  }
  async function conFeed() {
    const ctrl = new AbortController()
    conCtrl = ctrl
    let net = true, read = false, opened = 0, why = '', watch = 0
    const pet = () => { clearTimeout(watch); watch = setTimeout(() => ctrl.abort(), CON_SILENT_MS) }
    try {
      for (let i = 0; i < CON_PAGES; i++) {
        pet()
        const q = conCursor === null ? `?n=${CON_PAGE}` : `?after=${encodeURIComponent(conCursor)}&n=${CON_PAGE}`
        const r = await WB.api(`/api/console${q}`, { signal: ctrl.signal })
        if (!r.ok) { net = false; throw new Error(await conRefusal(r)) }
        const body: ConsoleRead | null = await r.json().catch(() => null)
        if (conCtrl !== ctrl) return
        if (!body || typeof body !== 'object') { net = false; throw new Error(t('its answer was not read')) }
        read = true
        if (conDown || !conAsked) { conDown = ''; conAsked = true; con.log.dataset.empty = t('Nothing logged yet.'); conDrawStatus() }
        conTakeStatus(body.status)
        if (conTakeLines(body) < CON_PAGE) break
      }
      pet()
      const r = await WB.api(`/api/console/stream${conCursor === null ? '' : `?after=${encodeURIComponent(conCursor)}`}`, { signal: ctrl.signal })
      if (!r.ok || !r.body) { net = false; throw new Error(await conRefusal(r)) }
      opened = Date.now()
      // said once the stream is open, never at the read alone: a stream refused while the reads go through
      // (too many live views open) would have said it at every dial
      if (conGap) { conGap = ''; conLocal(t('Connected again.')) }
      const reader = r.body.getReader(), dec = new TextDecoder()
      // aborting the fetch alone can leave WebKit's socket open, and the server's slot with it
      ctrl.signal.addEventListener('abort', () => { reader.cancel().catch(() => {}) }, { once: true })
      let buf = ''
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        pet()                           // a ping counts: the line is alive
        buf += dec.decode(value, { stream: true }).replace(/\r\n/g, '\n')
        let cut
        while ((cut = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, cut); buf = buf.slice(cut + 2)
          let event = 'message', data = ''
          for (const line of block.split('\n')) {
            if (line.startsWith('event:')) event = line.slice(6).trim()
            else if (line.startsWith('data:')) data += (data ? '\n' : '') + line.slice(5).replace(/^ /, '')
          }
          if (conCtrl !== ctrl || !data) continue
          let d: Json
          try { d = JSON.parse(data) } catch { continue }
          if (event === 'lines') conTakeLines(d)
          else if (event === 'status') conTakeStatus(d && d.state === undefined && d.status ? d.status : d)
        }
      }
      why = t('the stream ended')
    } catch (e) {
      why = net ? t("the computer can't be reached") : String((e && (e as Error).message) || e || '').split('\n')[0]!.slice(0, 200)
    } finally { clearTimeout(watch) }
    if (conCtrl !== ctrl) return        // left (hide): that call's over
    conCtrl = null
    const lived = !!opened && Date.now() - opened >= CON_LIVED_MS
    conFails = lived ? 0 : conFails + 1
    if (!read) {                        // the status can't be read: the line says so, never the last one as now
      conDown = net ? 'net' : 'http'
      conAsked = true
      conDrawStatus()
    }
    // once a break, however many dials it takes; and once more when a break that began with no answer (a
    // restart ends the stream) goes on as a refusal (the reads answered again, the stream's four slots taken
    // by views that dialled first): "isn't answering" stayed the pane's last word beside a status of Running
    if (!conGap || (conGap === 'net' && !net)) {
      conGap = net ? 'net' : 'http'
      conLocal(net ? t("The computer isn't answering. Waiting for it to come back…") : t("The console can't be read: {why}. Trying again…", { why }), 'con-away')
    }
    conTimer = setTimeout(() => { conTimer = 0; conOpen() }, CON_RETRY_MS[Math.min(conFails, CON_RETRY_MS.length) - 1] ?? CON_RETRY_MS[0])
  }
  // The card. Which of Start and Stop is the server's to say (it sends the one that applies); sent both,
  // the status picks. A press is written into the pane before it goes, its answer after (pump)
  function consoleCard(mine: SettingRow[], title: string) {
    const card = el('div', 'card set-console')
    card.dataset.group = CONSOLE
    card.append(con.stat)
    const acts = mine.filter(r => r.kind === 'action')
    const state = conDown ? undefined : conStatus?.state
    const not = acts.some(r => r.key === CON_START) && acts.some(r => r.key === CON_STOP)
      ? state === 'running' ? CON_START : state === 'stopped' ? CON_STOP : '' : ''
    const rank = (key: string, value: string) => {
      const at = CON_ORDER.indexOf(`${key}:${value}`), row = CON_ROWS.indexOf(key)
      return at >= 0 ? at : row >= 0 ? CON_ORDER.findIndex(x => x.startsWith(`${key}:`)) + 0.5 : CON_ORDER.length
    }
    const btns = acts.filter(r => r.key !== not).flatMap(r => (Array.isArray(r.choices) ? r.choices : []).map(c => ({ r, c, at: rank(r.key, c.value) })))
    btns.sort((a, b) => a.at - b.at)    // stable: a row's own order within a rank
    if (btns.length) {
      const box = el('div', 'set-row con-acts'), line = el('div', 'set-actions')
      box.dataset.key = 'console-actions'  // one row for the focus a redraw gives back (draw's `held`)
      box.dataset.kind = 'action'
      line.setAttribute('role', 'group')
      line.setAttribute('aria-label', t('Server controls'))
      for (const { r, c } of btns) {
        const b = el('button', 'plain', t(c.label)), wait = pending(r.key)
        b.type = 'button'
        b.dataset.row = r.key
        b.dataset.value = c.value
        if (c.says || r.text) b.title = t((c.says || r.text)!)
        b.disabled = !!wait
        if (wait && wait.value === c.value) b.setAttribute('aria-busy', 'true')
        b.addEventListener('click', () => { conLocal(`> ${c.value}`, 'con-cmd'); send(r.key, c.value) })
        line.append(b)
      }
      box.append(line)
      for (const r of acts) if (r.text && CON_SAYS.has(r.key)) box.append(para('small set-says', t(r.text)))
      for (const r of acts) {
        const no = refused.get(r.key)    // kept until its next press goes through (#1563)
        if (!no) continue
        box.append(para('small set-refused', no.line))
        const a = askLink({ ...r, ask: true }, title, `${r.label}: ${no.said}`)
        if (a) box.append(a)
      }
      card.append(box)
    }
    const rest = mine.filter(r => r.kind !== 'action')
    if (rest.length) {
      const opts = el('div', 'con-opts')
      for (const r of rest) opts.append(drawRow(r, title))
      card.append(opts)
    }
    card.append(con.box)
    return card
  }

  // The section bar (sections.ts, shared with Stats, Studio and Connect since 2026-12-04): index.html's
  // #settings-bar, beside #settings-rows, so its sticky box is the whole view's, the device cards'
  // under Web app too; made at mount
  let bar: WbSections | null = null
  let refocus: { key?: string; tag: string; value?: string; field?: string; at?: number | null } | null = null  // a control the last redraw couldn't focus (disabled while it waits)
  function draw() {
    if (!root) return
    // an id being typed elsewhere survives the redraw: only the row it was sent for is drawn anew
    const a = document.activeElement as HTMLInputElement | null
    const typing = a && root.contains(a) && a.tagName === 'INPUT' && a.dataset.key && !pending(a.dataset.key)
      ? { key: a.dataset.key, other: a.dataset.other, filter: a.dataset.filter, field: a.dataset.field, value: a.value, at: a.selectionStart } : null
    // and any other control keeps the focus, found again by its row and value: the redraw took it,
    // a choice made by keyboard left the focus on the page, and the next Tab began again at the
    // first row (#1409, 2026-11-25)
    const row = !typing && a && root.contains(a) && a.closest<HTMLElement>('.set-row')
    // a form's field by its name, its caret where it was (Add a role's, 2026-12-04)
    const caret = (x: Element | null) => x instanceof HTMLInputElement || x instanceof HTMLTextAreaElement ? x.selectionStart : null
    const held = row ? { key: row.dataset.key, tag: a.tagName, value: a.dataset.value, field: a.dataset.field, at: caret(a) }
      : !a || a === document.body ? refocus : null
    const onAdd = a && a.classList.contains('set-add-role') ? a.dataset.add || ADD_ROLE : ''  // an Add button, in no row: found again by its row
    // the Console's log goes into the new tree as it is, and a node taken out of the page loses where it
    // was scrolled, the focus in it and what was selected in it (a line being copied): each put back below
    const inCon = a && con.box.contains(a) ? a as HTMLElement : null
    const sel = getSelection()
    const picked = sel && sel.rangeCount && !sel.isCollapsed && sel.anchorNode && sel.focusNode && con.log.contains(sel.anchorNode) && con.log.contains(sel.focusNode)
      ? { a: sel.anchorNode, ao: sel.anchorOffset, f: sel.focusNode, fo: sel.focusOffset } : null
    conSave()
    conLaid = false
    refocus = null
    const out = el('div', 'set-page')
    if (!rows) {
      if (why) {
        const c = el('div', 'card set-card'), again = el('button', 'plain set-retry', t('Try again'))
        again.type = 'button'
        again.addEventListener('click', load)  // the line back, and nothing has said so (#1412)
        c.append(el('p', 'small', t("Settings couldn't load: {why}", { why })), again)
        const cards = el('div', 'cards')
        cards.append(c)
        out.append(cards)
      }
    } else {
      const all = rows
      const known = GROUPS.map(g => g[0])
      const extra = [...new Set(all.map(r => r.group))].filter(g => !known.includes(g) && !ELSEWHERE.has(g))
      // a role of the user's own (#1625) or a deep workflow's: its card titled by its label
      const titled = (g: string) => all.find(r => r.group === g && r.card)
      const titleOf = (g: string) => GROUPS.find(x => x[0] === g)?.[1] ?? titled(g)?.card ?? g
      const home = (g: string) => titled(g)?.section || (titled(g) ? 'roles' : 'experimental')
      if (changes.length) {              // closed until opened: who changed what, above every section
        const c0 = changes[0]
        const card = foldCard('changes', t('Recent changes'), `${changes.length} · ` + t('newest {name}, {ago}', { name: c0.label ? t(c0.label) : c0.key, ago: ago(c0.ts) }), false)
        card.classList.add('set-changes')
        const list = el('ul', 'set-change-list')
        for (const c of changes) list.append(el('li', 'small', `${changeWords(c)}, ` + t('by {who}', { who: byWord(c.by) }) + ` · ${ago(c.ts)}`))
        card.append(list)
        out.append(card)
      }
      const listed: WbSection[] = []
      for (const [id, name, base, desc] of SECTIONS) {
        if (id === CONSOLE) {            // its one card, drawn with no row too: the status and the log are its own
          const s = { id, title: t(name), blurb: t(desc) }
          out.append(bar!.section(s, consoleCard(all.filter(r => r && r.group === CONSOLE && !r.hidden), name)))
          listed.push(s)
          continue
        }
        const split = SPLIT[id] ?? base.length
        const groups = [...base.slice(0, split), ...extra.filter(g => home(g) === id), ...base.slice(split)]
        const drawn = groups.filter(g => all.some(r => r && r.group === g && !r.hidden))
        const cards = el('div', 'cards')
        const made = drawn.map(g => groupCard(g, titleOf(g), drawn.length === 1 && titleOf(g) === name)).filter(c => c) as HTMLElement[]
        cards.prepend(...made)
        // Roles with no role card still has Add a role's button (the routes unreadable: no role rows); Sandboxes Add a profile's
        const add = ADDERS[id] ? addBox(all, ADDERS[id]!) : null
        if (!cards.children.length && !add && id !== 'web') continue  // Web app has the device cards after it
        const s = { id, title: t(name), blurb: t(desc) }
        out.append(add ? bar!.section(s, cards, add) : bar!.section(s, cards))
        listed.push(s)
      }
      bar?.list(listed)
    }
    if (!rows) bar?.list([])
    drawing = true
    try { root.replaceChildren(out) } finally { drawing = false }
    conPlace()
    if (inCon && inCon.isConnected) inCon.focus({ preventScroll: true })
    if (picked && sel && picked.a.isConnected && picked.f.isConnected) try { sel.setBaseAndExtent(picked.a, picked.ao, picked.f, picked.fo) } catch {}
    bar?.mark()
    if (onAdd) focusAdd(onAdd)
    if (typing && typing.key) {
      const field = typing.field ? `[data-field="${CSS.escape(typing.field)}"]` : ''
      let input = root.querySelector<HTMLInputElement>(`.set-row[data-key="${CSS.escape(typing.key)}"] input${typing.other ? '[data-other]' : typing.filter ? `[data-filter]${field}` : ''}`)
      if (!input && typing.other) {
        const sel = root.querySelector<HTMLSelectElement>(`.set-row[data-key="${CSS.escape(typing.key)}"] select`)
        if (sel) { sel.value = OTHER; sel.dispatchEvent(new Event('change')); input = sel.nextElementSibling as HTMLInputElement | null }
      }
      if (input) { input.value = typing.value; input.focus(); try { input.setSelectionRange(typing.at, typing.at) } catch {} }
    }
    if (focusRow && rows) {              // its card is the row's group, opened as the runs strip's is
      const want = rows.find(r => r.key === focusRow)
      if (!want) focusRow = ''           // no such row now (an engine taken out): Settings as it is
      else if (!focusGroup) focusGroup = want.group
    }
    if (focusGroup) {                    // opened too, when it is folded (the runs strip's tap)
      const card = root.querySelector<HTMLElement>(`.set-card[data-group="${CSS.escape(focusGroup)}"], .set-console[data-group="${CSS.escape(focusGroup)}"]`)
      if (card) {
        if (card instanceof HTMLDetailsElement && !card.open) { card.open = true; setOpen(focusGroup, true) }
        focusGroup = ''; bar?.scrollTo(card)
      }
    }
    if (focusRow) {
      // a row of the Console's bar is a button of the bar's one row (consoleCard), found by its key there:
      // looked for as a .set-row alone it was never found, and stayed asked for at every draw
      const press = root.querySelector<HTMLElement>(`.con-acts button[data-row="${CSS.escape(focusRow)}"]`)
      const at = press || root.querySelector<HTMLElement>(`.set-row[data-key="${CSS.escape(focusRow)}"]`)
      if (press) { focusRow = ''; press.scrollIntoView({ block: 'center' }); press.focus({ preventScroll: true }) }
      else if (at) {
        const more = at.closest('details.set-more') as HTMLDetailsElement | null
        if (more && !more.open) more.open = true
        focusRow = ''; at.scrollIntoView({ block: 'center' })
        const f = at.querySelector<HTMLElement>('select, input, button')
        if (f) f.focus({ preventScroll: true })
      } else if (rows && rows.find(r => r.key === focusRow)?.group === CONSOLE) focusRow = ''  // its button isn't drawn now (Start while running)
    }
    if (held) {
      const box = root.querySelector(`.set-row[data-key="${CSS.escape(held.key!)}"]`)
      const scope = held.field ? `[data-field="${CSS.escape(held.field)}"]` : ''
      const to = box && ((held.value != null && box.querySelector<HTMLElement>(`${held.tag}${scope}[data-value="${CSS.escape(held.value)}"]`))
        || box.querySelector<HTMLElement>(`${held.tag}${scope}`) || box.querySelector<HTMLElement>('button, select, input'))
      if (to) to.focus({ preventScroll: true })
      if (to && held.at != null && (to instanceof HTMLInputElement || to instanceof HTMLTextAreaElement)) try { to.setSelectionRange(held.at, held.at) } catch {}
      if (to && document.activeElement !== to) refocus = held
    }
  }

  // read again when the page takes the focus: beside the terminal it stays shown, and a change
  // made there (by the user or Claude) was never drawn (#1392, 2026-11-25)
  let showing = false
  addEventListener('focus', () => { if (showing) load() })
  // a change made anywhere: the state's `settings` moved (the first state only sets the mark)
  let rev: number | null = null
  WB.on('state', (s: ChatState) => {
    if (s.driver && s.driver.who) who = s.driver.who
    const r = s.settings, ts = r ? r.ts : 0
    if (rev === null) { rev = ts; return }
    if (ts === rev) return
    rev = ts
    if (showing) load()
    const mine = r && r.by === 'web' && (busy || elsewhere || Date.now() - lastWrite < 5000)
    if (r && !mine) {
      const row = rows ? rows.find(x => x.key === r.key) : undefined
      const n = pageCounts(r.said), counts = n ? ` (${n})` : ''
      // How you work by its line counts: "Claude changed How you work (+3 −1 lines)." (the UX panel's spec)
      const what = r.key === PAGE_KEY ? (r.label ? t(r.label) : t('How you work')) : r.label ? t(r.label) : r.key
      WB.toast(r.key === PAGE_KEY ? (BY[r.by] && r.by !== 'web' && r.by !== 'terminal'
        ? t('{who} changed {what}{counts}.', { who: BY[r.by], what, counts }) : t('{what} changed by {who}{counts}.', { what, who: byWord(r.by), counts }))
        : row && row.kind === 'action' ? `${t(row.label)}: ${valueLabel(row, r.to)}, ` + t('by {who}', { who: byWord(r.by) })
        : t('{what} set to {value} by {who}', { what, value: valueLabel(row, r.to), who: byWord(r.by) }))

    }
  })
  // the runs strip's tap (app.ts): Settings at the workflows group, where each run's row is.
  // Drawn now only when Settings shows: the tap's go('settings') shows it on a later hashchange,
  // and a draw while it was hidden spent focusGroup on a scrollIntoView that did nothing, so a
  // second visit landed at the top, the card 2,000 px down (#1527, 2026-11-26); show() draws it
  document.addEventListener('wb-settings-group', e => { focusGroup = String((e as CustomEvent).detail || ''); if (showing) draw() })
  // Studio's default engine mark (#1751): Settings at that row, as the runs strip's tap brings its group
  document.addEventListener('wb-settings-row', e => { focusRow = String((e as CustomEvent).detail || ''); if (showing) draw() })
  WB.view('settings', {
    mount(r: HTMLElement) {
      root = r
      bar = wbSections('settings', t('Settings sections'), document.getElementById('settings-bar'))
      conMount()
    },
    // the Console's feed runs only while Settings shows (and so the page is visible): leaving aborts it,
    // and the server's stream slot is free again
    show() { showing = true; readOpen(); conPlace(); load(); conOpen(true) },
    hide() { showing = false; conClose() },
  })
})()
