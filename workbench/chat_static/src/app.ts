/* The web chat's page. Three promises, kept the way merecat keeps them:
   - Nothing half-received. Every (re)connect starts with the whole thread in a `state` event,
     then each change comes as a `patch` of what changed (#755), so a dropped connection loses
     nothing; replies are written
     whole by `wb chat reply`, and the paced reveal is only paint, finished instantly if the page
     is hidden or the reader prefers less motion.
   - Nothing sent twice or lost. A message goes into a local outbox with its own id first and is
     retried until the server has it; the server ignores an id it already holds.
   - Always reconnecting. A fetch-streamed event stream (it carries the key as a header, which
     EventSource can't), a heartbeat watchdog, jittered backoff, a pause while hidden and an
     instant resync on return or when the network comes back.
   - Never a reload for data. The stream's `changed` names the views whose files moved (live.py); the
     one on screen reads its data again (liveView), and a reconnect reads it again too. New page
     files (the server's `build`) are the one reload, by itself (reloadOnce). */
(() => {
  'use strict'
  const K = { token: 'wb-chat-token', proof: 'wb-chat-proof', seen: 'wb-chat-seen', outbox: 'wb-chat-outbox', draft: 'wb-chat-draft', thread: 'wb-chat-thread', about: 'wb-chat-about', hint: 'wb-chat-hint', grant: 'wb-chat-grant' }
  const BACKOFF = [500, 1000, 2000, 4000, 8000, 15000, 30000]
  // the page knows sandboxed conversations (sandbox phase 4, PLAN 4.1's C3, 2026-12-07): said on every
  // GET that returns threads or their text (state, stream, thread/new), so the server lists them to
  // it. A page without it is shown none: it would draw a sandboxed reply's links
  const PROFILES = 'profiles=1'
  let viewing: string | null = null, sweeping = false  // the photo the viewer shows; a sweep of object URLs queued (#746)
  let nearView: IntersectionObserver | null = null  // loads the thread's thumbnails as they near the view (#754)
  const nearLater = new Set<HTMLElement>()  // thumbnails seen near the view before the server's thread was in
  let drawnAt = 0  // when render() last drew the thread (performance.now()): an older nearness is stale
  const DEAD_MS = 40000          // the server pings every 15 s: this long silent means the line is dead
  const CONNECT_MS = 12000       // a connection that never answers: dial again
  const HIDDEN_GRACE_MS = 60000  // a hidden page keeps its stream this long, then lets go
  const STALE_MS = 20000         // back on screen with nothing heard this long: the line is likely dead
  const AWAY_MS = 3000           // off screen this long: a phone may have let the line die, so dial again
  const POST_MS = 15000          // a send silent this long (no headers yet, or no more of its reply) is tried again
  const FLOW_MS = 40

  const $ = <T extends HTMLElement = HTMLElement>(id: string) => document.getElementById(id) as T
  // ---- the page's own words in its language (i18n.ts; docs/translations.md): index.html's, found
  // as scripts/web.py's `build` finds them (its _Page): an element whose words are text and <code>
  // alone is one string, its code in backticks; else each of its text nodes; and the attributes a
  // person reads or hears. Never the story's (`data-story`: storyInto says them), nor code, nor
  // `translate="no"`. Only in another language: in English the page is as written
  const I18N_ATTRS = ['aria-label', 'title', 'placeholder', 'alt']
  const I18N_SKIP = new Set(['SCRIPT', 'STYLE', 'svg', 'CODE', 'HEAD', 'TITLE'])
  const squeeze = (s: string) => s.split(/\s+/).join(' ').trim()
  function i18nDom(el: Element) {
    if (I18N_SKIP.has(el.tagName) || el.hasAttribute('data-story') || el.getAttribute('translate') === 'no') return
    for (const a of I18N_ATTRS) {
      const v = el.getAttribute(a), was = v ? squeeze(v) : ''
      if (was && t(was) !== was) el.setAttribute(a, t(was))
    }
    const kids = [...el.childNodes].filter(k => k.nodeType === Node.TEXT_NODE || k.nodeType === Node.ELEMENT_NODE)
    const words = kids.some(k => k.nodeType === Node.TEXT_NODE && (k.textContent || '').trim())
    if (words && kids.every(k => k.nodeType === Node.TEXT_NODE || (k as Element).tagName === 'CODE')) {
      const was = squeeze(kids.map(k => k.nodeType === Node.TEXT_NODE ? k.textContent : '`' + k.textContent + '`').join(''))
      const said = t(was)
      if (said !== was) el.replaceChildren(...said.split('`').map((part, i) => i % 2 ? Object.assign(document.createElement('code'), { textContent: part }) : document.createTextNode(part)))
      return
    }
    for (const k of kids) {
      if (k.nodeType === Node.ELEMENT_NODE) { i18nDom(k as Element); continue }
      const was = squeeze(k.textContent || '')
      if (was && t(was) !== was) k.textContent = t(was)
    }
  }
  if (lang() !== 'en') i18nDom(document.body)
  const scroller = $('scroll'), thread = $('thread'), net = $('net'), input = $<HTMLTextAreaElement>('input'),
    sendBtn = $<HTMLButtonElement>('send'), jump = $('jump'), presence = $('presence'), presenceText = $('presence-text')

  const load = (k: string, d: any): any => { try { const v = localStorage.getItem(k); return v == null ? d : JSON.parse(v) } catch { return d } }
  const save = (k: string, v: unknown) => { try { localStorage.setItem(k, JSON.stringify(v)); return true } catch { return false } }

  // what the chat is for (#1341), one wording: the empty state's, and over a thread the same words
  // as a hint until dismissed on this device. load and save catch a storage that throws: there the
  // hint shows on each open, and a dismissal holds until the page is left
  // It gives the thread its screen back (#1339, 2026-11-26): hidden while the state line shows,
  // which says the same, and for good once a message is sent from here (send)
  let hintGone = load(K.hint, false) === true
  function drawHint() { $('hint').hidden = hintGone || !$('intro').hidden || !!document.querySelector('.keyless') || !$('driver-state').hidden }
  $('hint-x').onclick = () => { hintGone = true; save(K.hint, true); drawHint() }

  // ---- the key (#1707) ----
  // The link's token (its fragment, or an older installed app's start_url `?token=`) or the
  // installed app's install key (its start_url `?install=`, from the keyed manifest: keyManifest,
  // taken only while the app has no proof of its own) is held only until its first answer, which
  // sets the page's session,
  // an HttpOnly cookie no script reads, and says the session's proof (PROOF), which the page keeps
  // in this origin's storage and sends from then on in place of the token. The token is never in
  // localStorage (an older page's stored one is taken to a session once, then dropped), so this
  // origin's storage holds only a proof, nothing without the browser's own cookie. Scripts, curl and the
  // agents keep their bearer. A proof refused (a new key on the computer, or 400 days unused)
  // asks for the link again (refused), but in the installed app, whose start_url's install key
  // opens a new session (keyedFetch: a holiday away asked for the link, #1707's second review).
  // Until its first answer the token is held in this tab's sessionStorage too (UNTAKEN), never
  // localStorage: a tab opened in the background, or a reload before any answer, kept nothing
  // and asked for the link (over plain http to a proxy name, where only a POST used to answer
  // with the session, 2026-12-04); it goes once a proof is said.
  const PROOF = 'X-WB-Session'  // chat.SESSION_HEADER
  const ASK = 'new'             // chat.SESSION_ASK: said beside the token while there is no proof
  const UNTAKEN = 'wb-chat-held'   // sessionStorage: {token, installing} not yet taken
  let token = '', proof: string = load(K.proof, ''), installing = false, appKey = ''
  const hold = () => { try { token ? sessionStorage.setItem(UNTAKEN, JSON.stringify({ token, installing })) : sessionStorage.removeItem(UNTAKEN) } catch {} }
  {
    const m = location.hash.match(/token=([\w-]+)/) || location.search.match(/[?&]token=([\w-]+)/)
    const app = location.search.match(/[?&]install=([\w-]+)/)
    let untaken: any = null
    try { untaken = JSON.parse(sessionStorage.getItem(UNTAKEN) || 'null') } catch {}
    if (m || app) history.replaceState(null, '', location.pathname)
    if (app) appKey = app[1]
    if (m) token = m[1]
    else if (app && !proof) { token = app[1]; installing = true }
    else if (untaken && typeof untaken.token === 'string') { token = untaken.token; installing = !!untaken.installing }
    else if (!proof) token = load(K.token, '')
    hold()
  }
  const keyed = () => !!(token || proof)
  // the one request that carries the token, until its answer: two at once would each set a
  // session, and the proof kept could be the one whose cookie the browser dropped
  let keying: Promise<void> | null = null
  function tookKey(said: string | null, ok: boolean, sent: string, sentProof: string) {
    if (said && said !== proof) { proof = said; save(K.proof, said); keepKey() }
    // a new session's proof, or the proof sent beside the token taken: the session is live, the token goes
    if (sent && sent === token && (said || (ok && sentProof))) { token = ''; hold(); try { localStorage.removeItem(K.token) } catch {} }
  }
  // fetch with the key: the token while there is no session yet, else the session's proof (its
  // cookie the browser's); any answer may say a new proof
  async function keyedFetch(path: string, init: RequestInit = {}): Promise<Response> {
    while (token && keying) await keying
    const headers = new Headers(init.headers || {}), sent = token, sentProof = proof
    if (sent) headers.set('Authorization', 'Bearer ' + sent)
    if (sentProof || sent) headers.set(PROOF, sentProof || ASK)
    const r = fetch(path, { ...init, headers })
    if (sent) {
      // held at most CONNECT_MS: one that never answers (a computer that takes calls and says
      // nothing) must not hold every later request; the next then carries the token itself
      const k: Promise<void> = keying = Promise.race([
        r.then(a => tookKey(a.headers.get(PROOF), a.ok, sent, sentProof), () => {}),
        new Promise<void>(done => setTimeout(done, CONNECT_MS))])
        .finally(() => { if (keying === k) keying = null })
    }
    const a = await r
    if (!sent) tookKey(a.headers.get(PROOF), a.ok, sent, sentProof)
    if (a.status === 401 && !sent && appKey) {
      // the installed app's session ended (unused past chat.SESSION_DAYS): its start_url's install
      // key opens a new one, as at its first launch; a key refused too asks for the link (refused)
      if (!token && sentProof === proof) { token = appKey; installing = true; hold() }
      if (token || sentProof !== proof) return keyedFetch(path, init)
    }
    return a
  }
  // a 401: the token, if one went, was not taken; else the page's session ended, unless another
  // tab of this page took a new one meanwhile (its proof stored): then that one, and on
  function refused() {
    const kept: string = load(K.proof, '')
    if (!token && kept && kept !== proof) { proof = kept; setTimeout(() => { connect(); flush(true) }, 0); return }
    keyless(token ? (installing ? t("This app's key has ended (the computer has a new key).")
      : t('That key was not accepted.'))
      : t("This page's session ended (the computer has a new key, or the page went 400 days unused)."))
  }
  addEventListener('storage', e => { if (e.key === K.proof && !token) { const p = load(K.proof, ''); if (p) proof = p } })
  // The app installs only from https. http://localhost is a secure context too, so Chromium
  // offered the install there as well, and one computer ended up with two apps of the same name,
  // the localhost one useless away from it (the user, 2026-11-18): over http the page has no
  // manifest, so no browser offers it
  const https = location.protocol === 'https:'
  function keyManifest() {
    // An installed app on iPhone has its own storage and cookies, not Safari's: the manifest it's
    // installed from names an install key (chat.install_key: it opens a session, never the
    // token), so the app opens keyed (the user, 2026-11-18: no key to paste in the app). Every
    // keyed load asks for one, the token or the session alike: the page keeps no token past its
    // first answer, and an install from a later visit opened keyless (#1707's review, 2026-12-04)
    const link = document.querySelector<HTMLLinkElement>('link[rel=manifest]')
    if (!link) return
    if (!https) { link.remove(); return }
    const point = (k: string) => { link.href = '/manifest.webmanifest' + (k ? '?k=' + encodeURIComponent(k) : '') }
    point('')
    if (!keyed()) return
    keyedFetch('/api/install', { cache: 'no-store' }).then(r => r.ok ? r.json() : null)
      .then(d => { if (d && typeof d.key === 'string' && keyed()) point(d.key) }, () => {})
  }
  keyManifest()

  // ---- state ----
  // Until the first live state, the thread this page last had, so a reload shows it at once
  let state: ChatState = { messages: keyed() ? load(K.thread, []) : [], push: {}, listener: null }
  let live = false
  // the computer answering: not while the stream fails past its first tries, or offline. Without
  // it the header said "Claude · listening" in green under "Can't reach the computer" (#1415,
  // 2026-11-25); apart from `live`, which says only that a state came once
  let reachable = true
  let skew = 0                                  // server clock − ours, seconds
  // The outbox: one localStorage key per message (OUT + its cid), read afresh whenever it is
  // used. A single shared array was each tab's own copy saved over the others': two tabs offline,
  // and only the second tab's message ever reached the server (#199, the 2026-11-19 audit).
  const OUT = 'wb-chat-out-'
  // this tab, across its reloads (sessionStorage is the tab's own): a message held from All is
  // addressed by the tab it was typed in when the user must pick (`address`, #1795)
  const TAB = (() => {
    let t = ''
    try { t = sessionStorage.getItem('wb-chat-tab') || '' } catch {}
    if (!t) { t = crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2); try { sessionStorage.setItem('wb-chat-tab', t) } catch {} }
    return t
  })()
  const outItems = () => {
    const out: Outgoing[] = []
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i)
        if (k && k.startsWith(OUT)) { const o = load(k, null); if (o && o.cid) out.push(o) }
      }
    } catch {}
    return out.sort((x, y) => x.ts - y.ts)
  }
  const keep = (o: Outgoing) => { save(OUT + o.cid, o); outbox = outItems() }
  const drop = (cid: string) => { try { localStorage.removeItem(OUT + cid) } catch {} outbox = outbox.filter(o => o.cid !== cid) }
  for (const o of load(K.outbox, [])) if (o && o.cid) save(OUT + o.cid, o)  // the one array, before #199
  try { localStorage.removeItem(K.outbox) } catch {}
  let outbox = outItems()                       // [{cid, text, ts, error?}]
  // A message the browser wouldn't store (its storage full, or denied): it stays in the composer
  // until the server has it. Send cleared the composer, the outbox read back empty, and the
  // message was gone, with no pending bubble (#245, the audit of 1.2)
  let held: Outgoing | null = null
  let seen = new Set<string>(load(K.seen, null) || [])  // Claude's messages already shown in full
  let firstVisit = load(K.seen, null) === null  // the backlog shows whole; what comes after flows
  const nodes = new Map<string, HTMLElement>()                       // key → row element
  const flows = new Map<string, { text: string; shown: number; el: HTMLElement; plain?: boolean }>()      // message id → {text, shown, el, plain}
  let unread = 0
  let curView: string | null = null                            // the view shown (#1284): 'chat', 'stats', 'studio', 'connect' or 'settings'

  const now = () => Date.now() / 1000 + skew
  const reduced = matchMedia('(prefers-reduced-motion: reduce)')

  // ---- sticky follow (stays at the newest line unless the reader scrolls up) ----
  let follow = true, lastTop = 0, lastHeight = 0, touchY = 0
  const nearEnd = () => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 60
  const release = () => { follow = false; jump.hidden = nearEnd() }
  scroller.addEventListener('scroll', () => {
    const top = scroller.scrollTop, height = scroller.scrollHeight
    // A scroll that came with the thread's height changing is the layout's, not the reader's:
    // the saved thread's images loading after a reload grew it and moved scrollTop up 24 px, that
    // read as the reader going up, and the server's thread was then drawn with the view left mid-
    // thread, far from the newest line (#1223, under load; CI saw its photo fetched). A wheel or a
    // finger still releases at once
    if (top > lastTop + 2 && nearEnd()) follow = true       // the reader came back down
    else if (top < lastTop - 2 && !nearEnd() && height === lastHeight) follow = false // the reader went up
    lastTop = top; lastHeight = height
    jump.hidden = follow || nearEnd()
  }, { passive: true })
  scroller.addEventListener('wheel', e => { if (e.deltaY < 0) release() }, { passive: true })
  scroller.addEventListener('touchstart', e => { touchY = e.touches[0]?.clientY ?? 0 }, { passive: true })
  scroller.addEventListener('touchmove', e => {
    const y = e.touches[0]?.clientY ?? 0
    if (y > touchY + 8) release()                           // finger down = view up
    touchY = y
  }, { passive: true })
  const toEnd = (force?: boolean) => {
    // another view shown: the thread has no box to scroll, so it is put at its end on return (#1284)
    if (curView && curView !== 'chat') { if (force) follow = true; return }
    if (force || follow) { scroller.scrollTop = scroller.scrollHeight; lastTop = scroller.scrollTop; lastHeight = scroller.scrollHeight; follow = true; jump.hidden = true }
  }
  // at once for a reader who prefers less motion: the one motion the stylesheet's reduce block
  // can't reach, 2.5 s over a long thread (#1339, 2026-11-26)
  jump.addEventListener('click', () => scroller.scrollTo({ top: scroller.scrollHeight, behavior: reduced.matches ? 'auto' : 'smooth' }))

  // ---- text → DOM, never HTML from the thread ----
  function inline(parent: HTMLElement, text: string) {
    const re = /(`[^`\n]+`)|(\*\*[^*\n]+\*\*)|(https?:\/\/[^\s<>()]+[^\s<>().,;:!?'"])/g
    let i = 0, m: RegExpExecArray | null
    while ((m = re.exec(text))) {
      if (m.index > i) parent.append(text.slice(i, m.index))
      let el
      if (m[1]) { el = document.createElement('code'); el.textContent = m[1].slice(1, -1) }
      else if (m[2]) { el = document.createElement('strong'); el.textContent = m[2].slice(2, -2) }
      else { el = document.createElement('a'); el.href = m[3]; el.textContent = m[3]; el.target = '_blank'; el.rel = 'noopener noreferrer' }
      parent.append(el); i = re.lastIndex
    }
    if (i < text.length) parent.append(text.slice(i))
  }
  // a reply's body: rich (code, bold, lists, links), or for a sandboxed conversation's plain text,
  // made by textContent alone: no link, no markdown (sandbox phase 4, PLAN 4.1, 2026-12-07). Its agent
  // reads pages or mail it was handed, so a URL in its reply is theirs, and a tap on it is no one's
  // to make easy
  function body(el: HTMLElement, text: string, plain: boolean) {
    if (plain) { el.textContent = text; return }
    rich(el, text)
  }
  function rich(el: HTMLElement, text: string) {
    el.replaceChildren()
    const parts = text.split(/^```[^\n]*\n?/m)
    parts.forEach((part, n) => {
      if (n % 2) { const pre = document.createElement('pre'), c = document.createElement('code'); c.textContent = part.replace(/\n$/, ''); pre.append(c); el.append(pre); return }
      for (const block of part.split(/\n{2,}/)) {
        if (!block.trim()) continue
        // each run of bullet lines a list, each run of others a paragraph: a block was a list only
        // when every line was a bullet, so Claude's usual lead-in line, then its bullets with no
        // blank line between, showed as one paragraph of '- ' lines (#1416, 2026-11-25)
        const lines = block.split('\n')
        const bullet = /^\s*(?:[-*•]|\d+[.)])\s+/
        for (let i = 0; i < lines.length;) {
          const listed = bullet.test(lines[i])
          let j = i
          while (j < lines.length && bullet.test(lines[j]) === listed) j++
          const run = lines.slice(i, j); i = j
          if (listed) {
            const list = document.createElement(/^\s*\d/.test(run[0]) ? 'ol' : 'ul')
            for (const l of run) { const li = document.createElement('li'); inline(li, l.replace(bullet, '')); list.append(li) }
            el.append(list)
          } else {
            const p = document.createElement('p')
            run.forEach((l, k) => { if (k) p.append(document.createElement('br')); inline(p, l) })
            el.append(p)
          }
        }
      }
    })
  }

  // What a screen reader hears of the thread: each new message from Claude once, whole. The
  // thread was the live region, and every update read out each row's time and `copy` again, and
  // a reply in its reveal's growing fragments (#1408, 2026-11-25)
  function say(text: string) {
    const log = $('say')
    log.append(Object.assign(document.createElement('p'), { textContent: text.replace(/\*\*|`/g, '') }))
    while (log.childElementCount > 20) log.firstElementChild!.remove()
  }

  // ---- the paced reveal ----
  let flowTimer = 0
  function flowTick() {
    let busy = false
    for (const [id, f] of flows) {
      const backlog = f.text.length - f.shown
      if (backlog > 0) {
        f.shown = Math.min(f.text.length, f.shown + Math.max(2, Math.ceil(backlog / 15)))
        f.el.textContent = f.text.slice(0, f.shown)
        busy = true
      } else finishFlow(id)
    }
    toEnd()
    if (!busy && !flows.size) { clearInterval(flowTimer); flowTimer = 0 }
  }
  function finishFlow(id: string) {
    const f = flows.get(id)
    if (!f) return
    flows.delete(id)
    f.el.classList.remove('flowing')
    body(f.el, f.text, !!f.plain)
    say(f.text)
    seen.add(id); save(K.seen, [...seen].slice(-500))
    if (threadsOn()) drawThreads()  // its conversation's unread (#1703)
  }
  const finishAll = () => { for (const id of [...flows.keys()]) finishFlow(id); toEnd() }

  // ---- drawing ----
  const clock = (ts: number) => new Date(ts * 1000).toLocaleTimeString(i18nLocales(), { hour: 'numeric', minute: '2-digit' })
  function dayName(ts: number) {
    const d = new Date(ts * 1000), today = new Date()
    const y = new Date(today); y.setDate(today.getDate() - 1)
    if (d.toDateString() === today.toDateString()) return t('Today')
    if (d.toDateString() === y.toDateString()) return t('Yesterday')
    return d.toLocaleDateString(i18nLocales(), { weekday: 'long', month: 'short', day: 'numeric' })
  }
  // an error row's reset: a bare time of day read as today's, and a seven-day limit four days out
  // said "resets at 3:10 PM" (the batch's fifth review, 2026-12-05), so one on another day says it
  function resetWhen(ts: number) {
    const d = new Date(ts * 1000)
    if (d.toDateString() === new Date().toDateString()) return clock(ts)
    return d.toLocaleString(i18nLocales(), { weekday: 'short', month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' })
  }
  // navigator.clipboard exists only in a secure context: over plain http through a tunnel's
  // address it is undefined and every copy said "copy failed" (#745). There a selected textarea
  // and execCommand('copy') still work, inside the tap's user gesture.
  async function copyText(text: string) {
    if (navigator.clipboard && window.isSecureContext) {
      try { await navigator.clipboard.writeText(text); return true } catch {}
    }
    const t = document.createElement('textarea')
    t.value = text; t.readOnly = true
    t.style.cssText = 'position:fixed;top:0;left:0;width:1px;height:1px;opacity:0'
    document.body.append(t)
    try { t.select(); t.setSelectionRange(0, text.length); return document.execCommand('copy') }
    catch { return false }
    finally { t.remove() }
  }
  const span = (cls: string, text?: string | null) => { const s = document.createElement('span'); if (cls) s.className = cls; s.textContent = text as string; return s }
  const since = (ts: number) => { const s = Math.max(0, Math.round(now() - ts)); return s < 60 ? `${s}s` : `${Math.floor(s / 60)}m ${String(s % 60).padStart(2, '0')}s` }

  function items(): Msg[] {
    const onServer = new Set(state.messages.map(m => m.cid).filter(Boolean))
    const pending = outbox.filter(o => !onServer.has(o.cid))
      .map(o => ({ id: 'local-' + o.cid, cid: o.cid, from: 'user', text: o.text, ts: o.ts, local: true, error: o.error, about: o.about, files: o.files,
        ...(o.thread ? { thread: o.thread } : {}) }))
    // a notice (a dialog waiting in the terminal) is no row: the strip at the top says it (#1355)
    return state.messages.filter(m => m.from !== 'notice').sort((x, y) => x.ts - y.ts).concat(pending)
  }

  // A reply Claude wrote to agents alone (`to` without "user", #1042) is no news for the user, as
  // the server keeps it from their pushes (chat._for_user): it read as a reply to them, counted
  // in the tab's unread, with no addressee (#1128, 2026-11-23)
  const forUser = (m: Msg) => !Array.isArray(m.to) || !m.to.length || m.to.includes('user')
  // news for the user: a row to them that is neither a mirrored answer nor a host's note (a change
  // of the driver's model or effort, `note: "driver"`), which the server never pushes either
  // (chat._for_user). The driver's twenty-second review, 2026-12-06: a commander's POST
  // /api/driver put its note in the conversation's and the title's unread, the Chat tab's badge,
  // and read it aloud
  const news = (m: Msg) => forUser(m) && !m.mirror && !m.note

  // Whom the chat talks to (#1319): the driver, Claude Code ("Claude") or OpenCode. A reply is
  // named by its own row's `driver`, the rest by the listener's; with none listening, by the
  // driver that wrote last (a row's or a waiting line's `driver`), else the story's `any`, both
  // named: it fell back to Claude (the owner, 2026-12-02: "the orchestrator may be anything").
  // OpenCode's user read "Waiting for a Claude session" and "Read by Claude" of their own driver.
  // A conversation the page shows (#2029) is named by its own driver first: Antigravity's are UUIDs,
  // so a receipt's `by` read "Claude", and a Claude session listening in another repository named
  // the strip and the box of an Antigravity conversation
  const DRIVER_NAMES: Record<string, string> = { claude: 'Claude', 'claude-code': 'Claude', opencode: 'OpenCode', agy: 'Antigravity' }
  const nameOf = (d?: Driver | null) => (d && DRIVER_NAMES[d.tool]) || ''
  // the story's kind for a conversation's driver: `state.threads` says `claude`, the story `claude-code`
  const STORY_KIND: Record<string, string> = { claude: 'claude-code', 'claude-code': 'claude-code', opencode: 'opencode', agy: 'agy' }
  // whose a conversation is: its own row's `driver`, else its id's kind (`agy:<uuid>`)
  function threadDriverName(id?: string): string {
    if (!id) return ''
    const th = threadOf(id)
    if (th?.driver && DRIVER_NAMES[th.driver]) return DRIVER_NAMES[th.driver]!
    const prefix = id.split(':')[0] || ''
    return DRIVER_NAMES[prefix] || ''
  }
  // whose a session id is, when the row or its conversation names neither: its own `<kind>:<id>`
  // in the list (`agy:<conversationId>`, `claude:<session>`), else `by` itself a conversation or
  // an `agy:<uuid>`
  function byDriver(by: string): string {
    if (!by) return ''
    const th = (state.threads || []).find(x => x.thread.endsWith(':' + by))
    if (th?.driver && DRIVER_NAMES[th.driver]) return DRIVER_NAMES[th.driver]!
    return threadDriverName(by) || (by.startsWith('ses_') ? DRIVER_NAMES['opencode']! : '')
  }
  function driverName() {
    const open = openThread()  // the conversation shown, over any other session listening
    if (open) { const w = threadDriverName(open); if (w) return w }
    const l = state.listener
    if (l) return nameOf(l.driver) || (l.tool && DRIVER_NAMES[l.tool]) || 'Claude'
    for (let i = state.messages.length - 1; i >= 0; i--) {
      const m = state.messages[i]!
      if ((m.from === 'claude' || m.from === 'notice') && nameOf(m.driver)) return nameOf(m.driver)
    }
    return STORY_DRIVERS['any']!.who
  }
  // a reply's writer: its `driver`; none, Claude Code's before 2.2 (its session or pid), else
  // unnamed (a terminal's `wb chat reply`, another driver's), which read "Claude" (2026-12-02)
  const writerOf = (m: Msg) => nameOf(m.driver) || (m.claude_pid || m.session ? 'Claude' : t('The driver'))
  // English's article by the name's sound: one sentence each, so a translation has its own
  const waitingFor = (n: string) => /^[AEIOU]/.test(n) ? t('Waiting for an {who} session', { who: n }) : t('Waiting for a {who} session', { who: n })
  // who read it (#2029): its conversation's driver first, then the conversation shown's, then the
  // receipt's `by` — its own conversation in the list, or OpenCode's `ses_…`, else Claude Code's
  // UUID; so an Antigravity receipt (a UUID too) never reads "Claude", and yesterday's receipt
  // from Claude Code never reads as today's listener's
  function readBy(m: Msg) {
    const mine = threadDriverName(m.received?.thread || m.thread)
    if (mine) return mine
    const by = typeof m.received?.by === 'string' ? m.received.by : ''
    if (by) {
      const whose = byDriver(by)
      if (whose) return whose
      // a bare UUID in the conversation shown as Antigravity's: its receipt is Antigravity's
      // (Antigravity's conversation ids are UUIDs, Claude Code's session ids too); else Claude's
      if (threadOf(openThread())?.driver === 'agy') return DRIVER_NAMES['agy']!
      return 'Claude'
    }
    return driverName()
  }

  function metaFor(m: Msg) {
    const meta = document.createElement('div'); meta.className = 'meta'
    if (m.from === 'notice') {  // the server leaves it out once its dialog settles: the line clears (#1350)
      meta.append(span('', clock(m.ts)))
      return meta
    }
    if (m.role === 'agent') return agentMeta(meta, m)
    if (m.from === 'claude') {
      const who = writerOf(m)
      if (forUser(m)) meta.append(span('', who + ' · ' + clock(m.ts) + ' · '))
      else meta.append(span('', t('{who} to', { who }) + ' '), span('agent-name', m.to!.join(', ')), span('', ' · ' + clock(m.ts) + ' · '))
      // named for a screen reader: 'copy copy copy' said nothing of what each copies (#1339)
      const c = document.createElement('button'); c.textContent = t('Copy'); c.setAttribute('aria-label', t('Copy this reply'))
      c.onclick = async () => {
        c.textContent = await copyText(m.text) ? t('Copied') : t('Copy failed')
        setTimeout(() => { c.textContent = t('Copy') }, 1500)
      }
      meta.append(c)
      return meta
    }
    if (m.local) {
      if (m.error) {
        meta.append(span('', t('Not sent: {why}', { why: t(m.error) }) + ' · '))
        const b = document.createElement('button'); b.textContent = t('Retry')
        b.onclick = () => { const o = outbox.find(x => x.cid === m.cid); if (o) { delete o.error; keep(o) } flush(true); render() }
        const d = document.createElement('button'); d.textContent = t('Delete')
        d.onclick = () => { forgetFiles(outbox.find(x => x.cid === m.cid)); drop(m.cid!); render() }
        const ed = document.createElement('button'); ed.textContent = t('Edit')
        ed.onclick = () => {
          // taken back already (another tab's Edit) or retried (its error gone, sending): a row this
          // one drew before, stale, so nothing. Run, it put the file in a second conversation's tray,
          // or back in a tray while the message landed (the thirteenth and fourteenth reviews)
          const now = load(OUT + m.cid, null) as { error?: string } | null
          if (!now || !now.error) { outbox = outItems(); render(); return }
          drop(m.cid!)
          if (m.about) setAbout(m.about)  // what it was about comes back with it (#843)
          const back = (m.files || []).map(f => f.id)
          unmark(back); own(back); syncDraft()  // sent ids, in this tab's tray again
          const waits: Promise<void>[] = []
          for (const f of m.files || []) {
            if (draft.some(d => d.id === f.id)) continue
            // the same file picked again since (a new id): that copy, this tab's now (the fourteenth review)
            const mod = (f as DraftFile).mod, live = mod ? claim(f.name, f.size, mod) : null
            if (live) { waits.push(handOver(f.id, live)); continue }
            draft.push({ mod: 0, ...f, state: 'up' }); picked.add(f.id)
          }
          keepDraft(); drawTray(); Promise.all(waits).then(() => pump())  // the bytes handed over first
          // what the box holds now is kept after the old words, never replaced: typed after the
          // refusal, it was lost, the undo history with it (2026-11-21, the audit of #958)
          const typed = input.value.trim()
          const text = !typed || typed === m.text ? m.text : m.text ? m.text + '\n\n' + input.value : input.value
          input.value = text; save(K.draft, text); grow(); armSend()
          render(); input.focus()
        }
        meta.append(b, span('', ' · '), ed, span('', ' · '), d)
      } else {
        // held from All in another tab, the list here now: where it goes is the user's (#1795)
        const o = outbox.find(x => x.cid === m.cid)
        if (o && o.wait && live && !asksHere(o) && heldTo(o) === null) {
          meta.append(span('', t('Not sent yet: to which conversation?') + ' · '))
          const c = document.createElement('button'); c.textContent = t('Choose')
          c.onclick = () => askTo(t => { settleTo(o, t); render(); flush(true) })
          meta.append(c)
        } else meta.append(span('', online ? t('Sending…') : t('Waiting for the connection…')))
      }
      return meta
    }
    if (m.withdrawn) { meta.append(span('', t('Withdrawn') + ' · ' + clock(m.withdrawn))); return meta }  // taken back (#1704)
    if (m.thread && !m.received) return addressedMeta(meta, m)
    // one short line, one time: the receipt's once the driver has it (#103)
    const who = driverName()
    if (m.received) meta.append(tick('✓✓'), span('', receipt(m) + ' · ' + clock(m.received.ts)))
    else if (m.expired) {  // unread too long: no session is given it, so never "Delivered" (#536);
      // the addressed row's words (one state, one wording: the unslop review, 2026-12-04)
      meta.append(span('', t('Expired before {to} read it', { to: who }) + ' · ' + clock(m.ts) + ' · '))
      const b = document.createElement('button'); b.textContent = t('Send again')
      b.onclick = () => { b.disabled = true; b.dataset.cid = newId(); resend(m, b.dataset.cid) }
      meta.append(b)
    } else meta.append(tick('✓'), span('', delivered(who) + clock(m.ts)))
    return meta
  }
  // A message sent to one conversation (#1704) and not read yet: where it waits, with Withdraw
  // while no conversation has it; past MESSAGE_EXPIRE, "Expired before {to} read it · Send again".
  // Each an end state the page shows, so nothing sent with the user's authority waits unseen
  function addressedMeta(meta: HTMLElement, m: Msg) {
    const to = threadOf(m.thread!) ? threadLabel(m.thread!) : t('its conversation')
    if (m.expired) {
      meta.append(span('', t('Expired before {to} read it', { to }) + ` · ${clock(m.ts)} · `))
      const b = btn('', t('Send again'), () => { b.disabled = true; b.dataset.cid = newId(); resend(m, b.dataset.cid) })
      b.setAttribute('aria-label', t('Send it again'))
      meta.append(b)
      return meta
    }
    meta.append(tick('✓'), span('', (liveThread(m.thread!) ? t('Sent to {to}', { to }) : t('Waiting for {to}', { to })) + ' · ' + clock(m.ts) + ' · '))
    const w = btn('', t('Withdraw'), async () => {
      w.disabled = true
      const r = await post('/api/withdraw', { id: m.id }).catch(() => null)
      const j = r ? await r.json().catch(() => ({})) : {}
      if (r && r.ok) { if (j.state) apply(withSandboxed(j.state)); return }
      w.disabled = false
      toast(j.error ? t(j.error) : t("Not withdrawn: the computer didn't take it."), { error: true })
    })
    w.setAttribute('aria-label', t('Withdraw this message: {to} never gets it', { to }))
    meta.append(w)
    return meta
  }
  // the ticks are the words beside them, drawn: a screen reader hears the words alone (#1339)
  const tick = (mark: string) => { const s = span('tick', mark); s.setAttribute('aria-hidden', 'true'); return s }
  // the driver's receipt: queued for it, or read
  const receipt = (m: Msg) => m.received!.how === 'queued' ? t('Queued for {who}', { who: readBy(m) }) : t('Read by {who}', { who: readBy(m) })
  // whose a row is and when, for a screen reader (#1339): the user's messages were never named theirs
  const rowName = (m: Msg) => (m.role === 'agent' ? m.from : m.from === 'user' ? t('You') : writerOf(m)) + ', ' + clock(m.ts)
  // an unread message's line: delivered, behind a prompt in the terminal (the driver can't read it
  // until that is answered, #1355), or waiting for a session
  const delivered = (who: string) => !state.listener ? waitingFor(who) + ' · '
    : state.driver && state.driver.state === 'waiting' ? storyText('receipt.blocked', driverKind()) + ' · ' : t('Delivered') + ' · '

  // another agent's message (#1042): its name, then the driver's receipt; never the user's to send again
  function agentMeta(meta: HTMLElement, m: Msg) {
    const who = driverName()
    meta.append(span('agent-name', m.from), span('', ' · ' + (m.received
      ? receipt(m) + ' · ' + clock(m.received.ts)
      : m.expired ? t('Expired before {to} read it', { to: who }) + ' · ' + clock(m.ts)
      : delivered(who) + clock(m.ts))))
    return meta
  }

  for (const chip of document.querySelectorAll('.chip')) {
    chip.addEventListener('click', () => fill(chip.textContent as string))  // after what is typed, saved (#1779)
  }

  // The open tasks in one line over the thread (chat.open_tasks, #1016): which model each runs on,
  // GPU or API and whose, as the pane's row says it. A server without `tasks` (an older wb): none.
  // At most TASKS_SHOWN named, the running first, then those waiting on Claude, then the queued,
  // with the counts said apart: a 25-task backlog was 22 lines of "Running: …", the queued read
  // as running, and the thread a sliver on a phone (#1097, 2026-11-23). `asking` waits on Claude
  // (store.NEEDS_CLAUDE): counted running, a task blocked on its question told the away user that
  // nothing needed Claude (the #1097 review, 2026-11-23)
  const RUNNING = ['running', 'testing'], TASKS_SHOWN = 3
  const rank = (t: OpenTask) => RUNNING.includes(t.phase) ? 0 : t.phase === 'queued' ? 2 : 1
  // a task's or a run's phase in the page's words (store's phases; another as it comes)
  const PHASES: Record<string, string> = { queued: t('queued'), starting: t('starting'), running: t('running'), testing: t('testing'),
    asking: t('asking'), review: t('review'), stuck: t('stuck'), failed: t('failed'), done: t('done'), stopped: t('stopped') }
  const phaseWord = (p: string) => PHASES[p] || p
  const ranked = (tasks?: OpenTask[]) => Array.isArray(tasks) ? [...tasks].sort((a, b) => rank(a) - rank(b)) : []
  // The model a task runs on, by the one name the web app gives it (#1339, 2026-11-26): the
  // server's `label` (chat.model_label: a GPU model's label, as Stats names it; an API model's
  // catalog name), else the id's last part. `GPU Qwen 27B`, `API · DeepSeek V4.1 Flash`; the
  // provider goes in the note (`taskNote`) on the sheet, never the strip: the raw ids and their
  // providers were most of what pushed a phone's strip to three lines
  type OnModel = { model?: string; label?: string; via?: string; provider_name?: string }
  const taskOn = (t: OnModel) => {
    const name = t.label || String(t.model || '').split('/').pop()
    return t.via === 'api' ? `API · ${name}` : `GPU ${name}`
  }
  const taskNote = (t: OnModel) => taskOn(t) + (t.via === 'api' && t.provider_name ? ` · ${t.provider_name}` : '')
  // with conversations, whose a task is (#1703): its conversation, else its repository; the
  // server names them only then, so with one the strip reads as before
  const taskFrom = (x: { repo?: string; thread?: string }) => x.thread ? ` · ${threadLabel(x.thread)}` : x.repo ? ` · ${repoName(x.repo)}` : ''
  function tasksLine(tasks?: OpenTask[]) {
    const all = ranked(tasks)
    if (!all.length) return ''
    // every open task on one model: said once, at the end, not after each name
    const one = all.every(t => t.via === all[0]!.via && t.model === all[0]!.model)
    const named = all.slice(0, TASKS_SHOWN).map(x => `${x.name}${RUNNING.includes(x.phase) ? '' : ` (${phaseWord(x.phase)})`}${one ? '' : ` · ${taskOn(x)}`}${taskFrom(x)}`)
    if (all.length > TASKS_SHOWN) named.push(t('+{n} more', { n: all.length - TASKS_SHOWN }))
    const n = (r: number) => all.filter(x => rank(x) === r).length
    const counts = [n(0) ? t('{n} running', { n: n(0) }) : '', n(1) ? t('{n} waiting on {who}', { n: n(1), who: driverName() }) : '',
      n(2) ? t('{n} queued', { n: n(2) }) : ''].filter(Boolean)
    const head = counts.length === 1 && n(0) && all.length <= TASKS_SHOWN ? t('Running') : counts.join(', ')
    return head + ': ' + named.join('; ') + (one ? ` · ${taskOn(all[0]!)}` : '')
  }
  // On a phone, below about 500 px of height and with the keyboard up, one line: the counts and
  // the names, `4 need Claude: fix-parser, add-login, rename-flag +1`, the models left to the
  // sheet. Three lines of it left the thread 26 to 34% of a portrait phone, and none in landscape
  // with the keyboard up (#1339, 2026-11-26)
  const narrow = matchMedia('(max-width: 600px), (max-height: 500px)')
  // The strip and the sheet's list show the conversation shown's tasks alone (#2030): with Beta's
  // view open, Alpha's tasks sat over its thread and in its sheet. All (or one conversation alone,
  // which the page draws as it always did) shows every one
  function tasksInView(tasks?: OpenTask[]): OpenTask[] {
    const all = Array.isArray(tasks) ? tasks : []
    const open = openThread()
    return open ? all.filter(x => x.thread === open) : all
  }
  function tasksShort(tasks?: OpenTask[]) {
    const all = ranked(tasks)
    if (!all.length) return ''
    const n = (r: number) => all.filter(x => rank(x) === r).length
    const head = [n(0) ? t('{n} running', { n: n(0) }) : '', n(1) ? tn('{count} needs {who}|{count} need {who}', n(1), { who: driverName() }) : '',
      n(2) ? t('{n} queued', { n: n(2) }) : ''].filter(Boolean).join(', ')
    return `${head}: ${all.slice(0, TASKS_SHOWN).map(x => x.name).join(', ')}${all.length > TASKS_SHOWN ? ` +${all.length - TASKS_SHOWN}` : ''}`
  }
  function drawTasks() {
    const el = $('tasks'), view = tasksInView(state.tasks), short = narrow.matches || kbOpen,
      text = short ? tasksShort(view) : tasksLine(view)
    el.classList.toggle('short', short)
    if (el.textContent !== text) el.replaceChildren(span('tasks-text', text))
    // the whole line waits off screen for a screen reader: the short one is cut to the thread's width
    if (text) el.setAttribute('aria-label', t('Background tasks: {text}', { text: tasksLine(view) }))
    el.hidden = !text
    // a task opened from Stats' sheet stays open though the conversation shown lists none of its own
    if (!text && !tsTask) showTaskSheet(false)
    sheetNews()
  }

  // The runs strip (#1278's S12): each deep workflow not closed (chat.open_runs), over the tasks':
  // its name and flow, its phase, each stage's items done of all, and the budget spent. A tap opens
  // Settings at its group, where each run has its Stop and its Summary. A server without `runs`
  // (an older wb): none. At most RUNS_SHOWN named, the rest counted.
  const RUNS_SHOWN = 2
  const usdWord = (x: number) => x === 0 ? '$0' : x < 0.01 ? t('under $0.01') : '$' + x.toFixed(2)
  function runLine(r: OpenRun) {
    const stages = Object.entries(r.stages || {}).flatMap(([id, c]) => {
      const counts = Object.values(c || {}).map(Number).filter(n => n > 0)
      const all = counts.reduce((a, b) => a + b, 0)
      return all ? [`${id} ${Number((c || {}).done || 0)}/${all}`] : []
    })
    const spent = usdWord(Number(r.spent_usd) || 0) + (typeof r.budget_usd === 'number' ? ' ' + t('of {budget}', { budget: usdWord(r.budget_usd) }) : '')
    return [`${r.run}${r.flow ? ` (${r.flow})` : ''}`, phaseWord(r.phase || 'running'), ...stages, spent].join(' · ')
  }
  function runsLine(runs?: OpenRun[]) {
    const all = Array.isArray(runs) ? runs.filter(r => r && r.run) : []
    if (!all.length) return ''
    const named = all.slice(0, RUNS_SHOWN).map(runLine)
    if (all.length > RUNS_SHOWN) named.push(t('+{n} more', { n: all.length - RUNS_SHOWN }))
    return tn('Run:|{count} runs:', all.length) + ' ' + named.join('; ')
  }
  function drawRuns() {
    const el = $('runs'), text = runsLine(state.runs)
    el.textContent = text
    el.hidden = !text
  }
  const runsStrip = $('runs')
  const toRuns = () => { go('settings'); document.dispatchEvent(new CustomEvent('wb-settings-group', { detail: 'workflows' })) }
  runsStrip.onclick = toRuns
  runsStrip.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toRuns() } }

  // ---- the task sheet (#1201): a tap on the strip lists the open tasks; a tap on one shows its
  // summary (GET /api/task: wb status's row and wb report), its Diff and Log tabs fetched when
  // opened. Nothing polls: a change in the stream's `tasks` re-fetches only the view that is open,
  // and Refresh asks again. The server wakes the stream on a task's own status write (#1559, the
  // hub's TASK_NEWS), each row carrying its `updated_at`, so the strip and the open sheet follow a
  // task as it moves, and a running task's Log follows its steps. Its report, diff and log are agent-written text, drawn with
  // textContent alone, never as markup: this page holds the user's key and changes their
  // Settings, so markup an agent wrote would be a way to both. Steering is Claude's: "Reply about this task" tags the
  // next message with the task (`about: {task}`), and Claude decides on wb steer.
  // a phone turned to a desktop's window or back: the terminal's fold drawn again (#2030), then
  // the strip stays whole (tasksLine) or short (tasksShort) as this says
  narrow.addEventListener('change', () => { thKey = ''; drawThreads() })
  narrow.addEventListener('change', drawTasks)
  const strip = $('tasks'), tsheet = $('task-sheet'), tsBody = $('ts-body')
  let tsTask: string | null = null, tsPart = 'summary', tsDiff: { path: string } | null = null, tsSeen = '', tsAsked = 0  // tsDiff: null (the stat) or {path}
  // At 1100 px and wider the sheet docks beside the chat as a column (#1554, 2026-11-26: over the
  // chat it covered the thread, the screen empty on both sides): `body.ts-open` pads the chat for
  // it, and a tap in the chat leaves it open, as the thread and the sheet are both in view
  const docked = matchMedia('(min-width: 1100px)')
  function showTaskSheet(on: boolean | string) {  // string: `hidden`'s 'until-found', never set here
    if (on === !tsheet.hidden) return
    tsheet.hidden = !on; strip.setAttribute('aria-expanded', String(on))
    document.body.classList.toggle('ts-open', !!on)
    if (on) { tsTask = null; drawTaskSheet() }
  }
  strip.onclick = () => showTaskSheet(tsheet.hidden)
  strip.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); showTaskSheet(tsheet.hidden) } }
  // Focus stays where the user is (#1561, 2026-11-26): it fell to <body> on opening a task, going
  // back, a redraw and Escape, and a screen reader said nothing. Escape from inside the sheet
  // hands it to the strip that opened it
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || tsheet.hidden) return
    const inside = tsheet.contains(document.activeElement)
    showTaskSheet(false)
    if (inside) strip.focus()
  })
  document.addEventListener('pointerdown', e => { if (!tsheet.hidden && !docked.matches && !tsheet.contains(e.target as Node) && !strip.contains(e.target as Node)) showTaskSheet(false) })
  const mk = <K extends keyof HTMLElementTagNameMap>(tag: K, cls?: string | null, text?: string | null) => { const x = document.createElement(tag); if (cls) x.className = cls; if (text != null) x.textContent = text; return x }
  const btn = (cls: string | null, text: string | null, fn: () => void) => { const b = mk('button', cls, text); b.type = 'button'; b.onclick = fn; return b }
  const agoSecs = (s: number) => s < 60 ? `${Math.round(s)}s` : s < 3600 ? `${Math.floor(s / 60)}m` : s < 86400 ? `${Math.floor(s / 3600)}h ${Math.floor(s % 3600 / 60)}m` : `${Math.floor(s / 86400)}d`
  // the stream's `tasks` changed: the list redrawn, or the open task's view fetched again, only
  // for a change of its own row: another task's steps fetched this one's diff again (#1559).
  // `updated_at` (a write on every tool call) counts only with the Log open, the one view that
  // follows each step: in the rest it re-ran git diff and redrew the Summary and Diff on every
  // tool call, and in the list re-focused the row a screen reader then announced again (#1559's
  // review, 2026-11-26)
  const rowKey = (t: OpenTask) => tsTask && tsPart === 'log' ? t : { ...t, updated_at: undefined }
  const sheetKey = () => {
    if (!tsTask) return JSON.stringify(tasksInView(state.tasks).map(rowKey))
    const t = (state.tasks || []).find(x => x.name === tsTask)
    return JSON.stringify(t ? rowKey(t) : null)
  }
  function sheetNews() {
    const key = sheetKey()
    if (key === tsSeen) return
    tsSeen = key
    if (!tsheet.hidden) drawTaskSheet({ quiet: true })
  }
  // focusOn: the task whose row takes the focus once drawn (the one just left); else the row that
  // had it before a quiet redraw keeps it
  function drawTaskSheet({ quiet = false, focusOn = null as string | null } = {}) {
    tsSeen = sheetKey()
    $('ts-list').hidden = !!tsTask; $('ts-one').hidden = !tsTask
    if (tsTask) return loadPart({ quiet })
    const list = $('ts-list'), had = list.contains(document.activeElement) ? (document.activeElement as HTMLElement).dataset.task : null
    const rows = ranked(tasksInView(state.tasks)).map(t => {
      const row = btn('ts-row', null, () => { tsTask = t.name; tsPart = 'summary'; tsDiff = null; drawTaskSheet(); $('ts-back').focus() })
      row.dataset.task = t.name
      row.append(mk('b', '', t.name), mk('span', 'ts-phase', ' · ' + phaseWord(t.phase)), mk('small', '', taskNote(t) + taskWhere(t)))
      return row
    })
    list.replaceChildren(...rows)
    const back = focusOn || had
    if (back) rows.find(r => r.dataset.task === back)?.focus()
  }
  $('ts-back').onclick = () => { const left = tsTask; tsTask = null; tsAsked++; drawTaskSheet({ focusOn: left }) }
  $('ts-refresh').onclick = () => loadPart({ quiet: true })
  $('ts-reply').onclick = () => { setAbout({ task: tsTask }); showTaskSheet(false); input.focus() }
  // Under Reply, the next steps a task's phase offers (#1339, 2026-11-26): each fills the box,
  // tagged with the task, for the user to send or change; what to do stays Claude's call. The
  // words go after what the box holds, and a pending about stays while words were typed under it:
  // a tap replaced both the typed message and its saved draft, and the images' about with them (#1779).
  // Kept under another task's about (or an images' one), the words name their own task: plain, a
  // `Try it again` tapped on B's sheet under A's reply went as `(about task A) … Try it again`, and
  // the driver retried A (the #1779 review, 2026-12-04)
  const NEXT: Record<string, string[]> = { failed: [t('Why did it fail?'), t('Try it again'), t('Discard it')],
    stuck: [t('Why did it fail?'), t('Try it again'), t('Discard it')], review: [t('Review it')] }
  function drawNext() {
    const box = $('ts-next'), open = (state.tasks || []).find(x => x.name === tsTask), says = (open && NEXT[open.phase]) || []
    box.hidden = !says.length
    if (box.dataset.key === tsTask + ':' + says.join()) return
    box.dataset.key = tsTask + ':' + says.join()
    box.replaceChildren(...says.map(text => btn('chip', text, () => {
      const task = tsTask
      if (!about || (!input.value.trim() && about.task !== task)) setAbout({ task })
      showTaskSheet(false); fill(about!.task === task ? text : t('{text} (task {task})', { text, task }))
    })))
  }
  const tsTabs = [...document.querySelectorAll<HTMLElement>('#ts-tabs [data-part]')]
  for (const b of tsTabs) b.onclick = () => { tsPart = b.dataset.part as string; tsDiff = null; loadPart() }
  // the tabs one Tab stop, the arrows (and Home, End) moving the focus between them (`roving`, as
  // Settings' radio groups: every tab was a stop of its own and the arrows did nothing, the web
  // app's review, 2026-11-26), and here showing each, as a tablist does (#1339)
  $('ts-tabs').addEventListener('keydown', e => {
    const was = document.activeElement
    roving(e, tsTabs)
    const now = document.activeElement as HTMLElement
    if (now !== was && tsTabs.includes(now)) now.click()
  })
  // Another view opens a task's sheet (#1339: Stats' Running rows, stats.ts): a window event
  // `wb:open-task` {task}, the Chat view shown and the sheet open on that task, as a tap on the
  // strip and then its row would leave it; a task no longer open says so there
  function openTask(name: string) {
    go('chat'); setView('chat')
    showTaskSheet(true)
    tsTask = name; tsPart = 'summary'; tsDiff = null; drawTaskSheet(); $('ts-back').focus()
  }
  addEventListener('wb:open-task', e => { const name = e.detail && e.detail.task; if (typeof name === 'string' && name) openTask(name) })
  async function loadPart({ quiet = false } = {}) {  // quiet: the view stays until the new one comes
    const asked = ++tsAsked, name = tsTask
    tsSeen = sheetKey()  // a tab's own key: the Log's has `updated_at`, the rest not
    // a ts-link or ts-file pressed: the new view's first button takes the focus; a quiet redraw
    // gives it back to the button of the same words (#1561)
    const focused = tsBody.contains(document.activeElement) ? document.activeElement!.textContent : null
    $('ts-name').textContent = name
    drawNext()
    for (const b of tsTabs) { b.setAttribute('aria-selected', String(b.dataset.part === tsPart)); b.tabIndex = b.dataset.part === tsPart ? 0 : -1 }
    if (!quiet || !tsBody.childElementCount) tsBody.replaceChildren(mk('span', 'ts-note', t('Loading…')))
    const extra = tsPart === 'diff' && tsDiff ? '&full=1' + (tsDiff.path ? '&path=' + encodeURIComponent(tsDiff.path) : '') : ''
    let r: Response | null, j!: TaskPart
    try {
      r = await keyedFetch(`/api/task?name=${encodeURIComponent(name as string)}&part=${tsPart}${extra}`, { cache: 'no-store' })
      j = await r.json().catch(() => ({}))
    } catch { r = null }
    if (asked !== tsAsked) return  // another view was asked for meanwhile
    if (!r) return tsBody.replaceChildren(mk('span', 'ts-note', t('Not loaded: try again')))
    if (r.status === 404 && !tsDiff) return tsBody.replaceChildren(mk('span', 'ts-note', t('{name} is no longer open (accepted, discarded or parked).', { name })))
    if (!r.ok) return tsBody.replaceChildren(mk('span', 'ts-note', j.error ? t(j.error) : t('Not loaded (HTTP {status}): try again', { status: r.status })))
    // the Log opens at its newest row, and a quiet refetch keeps it there unless the reader
    // scrolled up: "now" is at the bottom, six rows of a screen away on a phone (#1339, 2026-11-26).
    // A quiet redraw (the same view) keeps where the reader was in each box, the Log, the diff,
    // the report, and an opened 'Full report': the new <pre>s started at the top, and a reader
    // scrolled up the Log was thrown to its oldest row on each step (#1559's review, 2026-11-26)
    const was = tsBody.querySelector<HTMLElement>('.ts-log')
    const atEnd = !quiet || !was || was.scrollHeight - was.scrollTop - was.clientHeight < 24
    const tops = quiet ? [...tsBody.querySelectorAll('pre')].map(x => x.scrollTop) : []
    const opened = quiet ? [...tsBody.querySelectorAll('details')].map(x => x.open) : []
    tsBody.replaceChildren(...(tsPart === 'summary' ? drawSummary(j) : tsPart === 'diff' ? drawDiff(j) : drawLog(j)))
    tsBody.querySelectorAll('details').forEach((x, i) => { if (i < opened.length) x.open = opened[i]! })  // before the tops: a closed box has none
    tsBody.querySelectorAll('pre').forEach((x, i) => { if (i < tops.length) x.scrollTop = tops[i]! })
    const log = tsBody.querySelector<HTMLElement>('.ts-log')
    if (log && atEnd) log.scrollTop = log.scrollHeight
    if (focused !== null && !tsBody.contains(document.activeElement)) {
      const all = [...tsBody.querySelectorAll<HTMLElement>('button, summary')]
      ;(all.find(b => b.textContent === focused) || all[0])?.focus()
    }
  }
  // What the sheet leads with (#1339, 2026-11-26): the phase, for a failed or stuck task one plain
  // line of what happened, then the report's own lines (the agent's summary, the files it changed,
  // the tests' PASS or FAIL: chat.report_lead), the rest under "Full report". It showed only
  // `opencode exited 1 (see <path>/runner.log)`, with Reply below the fold. Never runner.log's
  // tail: OpenCode's raw stderr, which Claude reads when asked "Why did it fail?"
  // the sheet's: its repository and its conversation, both, when the server names them (#1703)
  const taskWhere = (x: { repo?: string; thread?: string }) => (x.repo ? ' · ' + t('in {repo}', { repo: repoName(x.repo) }) : '')
    + (x.thread ? ' · ' + t('from {name}', { name: threadLabel(x.thread) }) : '')
  function drawSummary(j: TaskPart) {
    const out: HTMLElement[] = [mk('p', '', [phaseWord(String(j.phase)), t('round {n}', { n: j.round }), ...(j.step! > 1 ? [t('step {n}', { n: j.step })] : []), taskNote(j)].join(' · '))]
    if (j.repo || j.thread) out.push(mk('p', 'ts-dim', [j.repo ? t('In {repo}', { repo: j.repo.replace(/^\/home\/[^/]+/, '~') }) : '', j.thread ? t('from {name}', { name: threadLabel(j.thread) }) : ''].filter(Boolean).join(', ')))
    const times = [j.created_at && t('started {ago} ago', { ago: agoSecs(j.now - j.created_at) }), j.updated_at && t('last change {ago} ago', { ago: agoSecs(j.now - j.updated_at) })].filter(Boolean)
    if (times.length) out.push(mk('p', 'ts-dim', times.join(' · ')))
    // `last` only when it says more than what happened does: `opencode exited 1` under "The agent
    // stopped … (OpenCode exited)." said the cause twice (#1339)
    if (j.happened) out.push(mk('p', 'ts-happened', t(j.happened)))
    if (j.last && !(j.happened && (j.happened.includes(j.last) || /^opencode exited /.test(j.last)))) out.push(mk('p', '', j.last))
    const lead = !!(j.agent_summary || j.changed || j.tests)
    if (j.agent_summary) out.push(mk('h4', '', t("The subagent's summary")), mk('p', 'ts-said', j.agent_summary))
    if (j.changed) out.push(mk('p', '', j.changed.length ? t('Files changed: {files}', { files: j.changed.join(', ') }) : t('No files changed.')))
    if (j.tests) out.push(mk('p', /^tests: FAIL/.test(j.tests) ? 'ts-fail' : '', j.tests))
    // a report with none of those lines (a round still running, an older server's): open
    const full = mk('details', 'ts-full'); full.open = !lead
    full.append(mk('summary', '', t('Full report, round {n}', { n: j.round })), mk('pre', '', j.report))
    if (j.report_cut) full.append(mk('span', 'ts-note', t('Cut short here: ask {who} for the rest.', { who: driverName() })))
    if (j.verify && j.verify.length) full.append(mk('h4', '', t('Regression check')), mk('pre', '', j.verify.join('\n')))
    out.push(full)
    return out
  }
  function drawDiff(j: TaskPart) {
    const out: HTMLElement[] = [], against = j.base === 'HEAD' ? t('this step') : t('base {base}', { base: j.base })
    if (j.note) return [mk('span', 'ts-note', t(j.note))]
    if (!j.files.length) return [mk('span', 'ts-note', t('No changes yet (against {against}).', { against }))]
    const files = () => {
      const list = mk('div', 'ts-files')
      for (const f of j.files) {
        const what = `${f.path}  ${f.added == null ? t('binary') : `+${f.added} −${f.deleted}`}`
        list.append(f.path.includes(' => ') ? mk('div', 'ts-file', what) : btn('ts-file', what, () => { tsDiff = { path: f.path }; loadPart() }))
      }
      return list
    }
    if (!tsDiff) {
      out.push(mk('pre', '', j.stat), btn('ts-link', t('Show the whole diff'), () => { tsDiff = { path: '' }; loadPart() }))
      return out
    }
    if (tsDiff.path) out.push(btn('ts-link', t('‹ All files'), () => { tsDiff = null; loadPart() }))
    if (j.cut) {
      out.push(mk('span', 'ts-note', t('{what} is too long to show here.', { what: tsDiff.path || t('The whole diff') })
        + (tsDiff.path ? '' : ' ' + t('One file at a time:'))))
      if (!tsDiff.path) out.push(files())
      return out
    }
    const pre = mk('pre', 'ts-diff')
    for (const line of j.diff.split('\n')) {  // each line its own span, coloured by its first character
      const cls = /^(\+\+\+|---) /.test(line) || line.startsWith('diff ') ? 'meta' : line[0] === '+' ? 'add' : line[0] === '-' ? 'del' : line.startsWith('@@') ? 'hunk' : ''
      pre.append(mk('span', cls, line + '\n'))
    }
    out.push(pre)
    if (j.lines_cut) out.push(mk('span', 'ts-note', tn('{count} long line cut short (…).|{count} long lines cut short (…).', j.lines_cut)))
    if (!tsDiff.path) out.push(btn('ts-link', t('Show the stat'), () => { tsDiff = null; loadPart() }))
    return out
  }
  function drawLog(j: TaskPart) {
    if (!j.rows.length) return [mk('span', 'ts-note', t('Nothing logged yet.'))]
    const pre = mk('pre', 'ts-log')
    for (const r of j.rows) pre.append(mk('span', r.ok === false ? 'del' : '', `${r.ts ? clock(r.ts) : ''} r${r.round ?? '?'} ${r.text}\n`))
    const out: HTMLElement[] = [pre]
    if (j.more) out.unshift(mk('span', 'ts-note', t('The last {n} rows.', { n: j.rows.length })))

    return out
  }

  // ---- the conversations (#1703, 2026-12-03): with two or more that can take a message, the
  // server's `threads` (chat.thread_list) lists them over the chat, each with its status and the
  // rows of its own not yet seen here, and a tap shows its rows alone (the address's #t/<id>, so a
  // push opens its own); All is the one stream as before. With one or none the server sends no
  // `threads` and none of this is made: the page is as it was (the GPU-only guarantee, #1694).
  // The box sends to the conversation shown, or asks which from All (#1704, *Addressed sending*
  // below); in one that can't take a message now it gives way to a line that says so.
  // Unread is this device's `seen` (the rows drawn here), so opening one conversation marks only
  // its own rows seen; Mute is the computer's (POST /api/thread): no push for its news.
  let thView = ''  // the conversation the address names ('' for All)
  // The open conversation as drawn in the tasks strip and the story (#2029): All, a conversation,
  // or one the server no longer lists, and whom it is (the listener's word changes the story with
  // no conversation open, as a first state or a new listener does); a change redraws both, whichever
  // drew it (a tap, a push's address, or the list collapsing back to none)
  let openDrawn = '\u0000'
  const openNow = () => JSON.stringify([openThread(), driverKind(), driverName()])
  function drawOpenDependent() {
    const k = openNow()
    if (k === openDrawn) return
    openDrawn = k
    drawTasks(); drawStory()
  }
  const threadsOn = () => Array.isArray(state.threads) && state.threads.length > 0
  const threadOf = (id: string) => (state.threads || []).find(t => t.thread === id) || null
  const openThread = () => thView && threadsOn() && threadOf(thView) ? thView : ''
  // a row's conversation: its own, else (the user's or an agent's message) the one whose receipt it has
  const rowThread = (m: Msg) => m.thread || (m.received && m.received.thread) || ''
  // a sandboxed conversation (sandbox phase 4, 2026-12-07): the server lists one, with its `profile`,
  // only to a request that says `profiles=1` (every GET of the page's does). Keyed on the THREAD, never
  // on the row's kind: every row of one is plain text, a note or a mirror's too
  const sandboxed = (id: string) => !!id && !!threadOf(id)?.profile
  const plainRow = (m: Msg) => sandboxed(rowThread(m))
  // the rows shown: All's every one; a conversation's its own, and while it listens the messages
  // still on their way to it (sent here, not yet read: they go to whichever session listens)
  function inView<T extends Msg>(list: T[]): T[] {
    const open = openThread()
    if (!open) return list
    const listens = !!threadOf(open)!.listens
    return list.filter(m => rowThread(m) === open
      || (listens && (m.from === 'user' || m.role === 'agent') && !rowThread(m) && !m.received && !m.expired))
  }
  const unreadIn = (id: string) => state.messages.filter(m => m.from === 'claude' && m.role !== 'agent' && news(m)
    && rowThread(m) === id && !seen.has(m.id)).length
  // the title's count with conversations: the rows of each unmuted one not seen here
  const threadsUnread = () => threadsOn() ? state.threads!.filter(t => !t.muted).reduce((n, t) => n + unreadIn(t.thread), 0) : 0
  const TH_STATUS: Record<string, string> = { terminal: t('waiting in the terminal'), working: t('working'), gpu: t('waiting for the GPU'),
    api: t('waiting for an API slot'), you: t('waiting for you'), gone: t("can't take a message now") }
  const repoName = (path: string) => path.replace(/\/+$/, '').split('/').pop() || ''
  const threadLabel = (id: string) => (threadOf(id) || { title: '' }).title || id.split(':').pop()!.replace(/^ses_/, '').slice(0, 6)
  const toThread = (id: string) => go(id ? 't/' + id : 'chat')
  // Addressed sending (#1704): with two or more conversations that can take a message, every send
  // names one (`thread`): the open conversation's, from its own view; the row a reply is about (a
  // kept take or image, a pair of screenshots, a task: it inherits that row's conversation); else
  // the box asks "To which conversation?". With one or none it names none, and the message goes to
  // whichever session listens, byte for byte as before.
  const liveThread = (id?: string) => !!id && !!threadOf(id)?.live
  function aboutThread(a?: About | null): string {
    if (!a) return ''
    const r = a.audio ? state.messages.find(m => m.audio?.batch === a.audio)
      : a.images ? state.messages.find(m => m.images?.batch === a.images)
      : a.n != null ? state.messages.find(m => m.shots?.task === a.task && m.shots?.n === a.n) : undefined
    if (r) return rowThread(r)
    return (a.task && (state.tasks || []).find(k => k.name === a.task)?.thread) || ''
  }
  // the conversation a send goes to: '' for none (one or none can take a message), null: the user
  // picks. Before the server's first state the list isn't known, and a send from the address's
  // conversation went out with none, for another project's listener to take (#1795, 2026-12-04):
  // then WAIT, held in the outbox with the view it was typed in (`view`) until that state settles
  // it by this same rule (`address`, `heldTo`). Addressed to the address's conversation unseen, it
  // went to one whose terminal had exited (an old link, a push's #t/), which the server takes and
  // no host delivers, where after the state it went to the one listener (the review of #1795)
  const WAIT = '\u0000wait'
  const toFields = (to: string) => to === WAIT ? { wait: true, tab: TAB, ...(thView ? { view: thView } : {}) } : to ? { thread: to } : {}
  function destFor(view: string, pref: string): string | null {
    if (!threadsOn()) return ''
    const open = view && threadOf(view) ? view : ''
    if (open) return liveThread(open) ? open : null
    return liveThread(pref) ? pref : null
  }
  const sendTo = (pref = ''): string | null => live ? destFor(openThread(), pref) : WAIT
  // "To which conversation?": one button for each that can take a message, over the box
  function askTo(then: (to: string) => void, cancel?: () => void) {
    let box = document.getElementById('th-pick')
    if (!box) {
      box = mk('div', 'th-pick'); box.id = 'th-pick'; box.setAttribute('role', 'group'); box.setAttribute('aria-label', t('To which conversation?'))
      $('view-chat').insertBefore(box, $('composer'))
    }
    const done = () => { box!.hidden = true; box!.replaceChildren() }
    const live = (state.threads || []).filter(th => th.live)
    box.replaceChildren(mk('span', 'th-pick-text', t('To which conversation?')),
      ...live.map(th => { const b = btn('th-all', th.title, () => { done(); then(th.thread) }); b.dataset.thread = th.thread; return b }),
      btn('th-all', t('Cancel'), () => { done(); if (cancel) cancel(); else input.focus() }))
    box.hidden = false
    ;(box.querySelector('button') as HTMLElement | null)?.focus()
  }
  const askGone = () => { const b = document.getElementById('th-pick'); if (b && !threadsOn()) { b.hidden = true; b.replaceChildren() } }
  let thNav: HTMLElement | null = null, thKey = '', roOn = false
  // a phone's terminal command open (#2030): shut on another conversation or one with none
  let resumeOpen = false, resumeFor = ''
  function threadsDom() {  // made the first time two conversations can take a message, never before
    thNav = mk('nav', 'threads'); thNav.id = 'threads'; thNav.setAttribute('aria-label', t('Conversations'))
    const list = mk('div', 'th-list'); list.id = 'th-list'; list.setAttribute('role', 'tablist')
    list.addEventListener('keydown', e => {
      const chips = [...list.querySelectorAll<HTMLElement>('.th')], was = document.activeElement
      roving(e, chips)
      if (document.activeElement !== was && chips.includes(document.activeElement as HTMLElement)) (document.activeElement as HTMLElement).click()
    })
    const head = mk('div', 'th-head'); head.id = 'th-head'
    const mute = btn('th-mute', t('Mute alerts'), () => {
      const th = threadOf(openThread())
      if (!th) return
      const to = !th.muted
      th.muted = to; thKey = ''; drawThreads()
      post('/api/thread', { thread: th.thread, muted: to }).then(r => { if (!r.ok) throw new Error() })
        .catch(() => { const now = threadOf(th.thread); if (now) { now.muted = !to; thKey = ''; drawThreads() } toast(t("Not changed: the computer didn't take it."), { error: true }) })
    })
    mute.id = 'th-mute'
    // the way back into it in a terminal (#1711): every conversation's command, copied by a tap. On a
    // phone the command waits behind this toggle (#2030): the line under the head took the thread's
    // screen. Hidden even so where there is no command (no conversation, or a sandboxed one)
    const term = btn('th-term', t('Terminal'), () => {
      resumeOpen = !resumeOpen; thKey = ''; drawThreads()
    })
    term.id = 'th-resume-toggle'; term.hidden = true
    term.setAttribute('aria-controls', 'th-resume'); term.setAttribute('aria-expanded', 'false')
    term.setAttribute('aria-label', t('Show or hide the terminal resume command'))
    head.append(mk('span', 'th-head-text'), mute, term)
    const back = mk('div', 'th-resume'); back.id = 'th-resume'; back.hidden = true
    const copy = btn('th-copy', t('Copy command'), async () => {
      const cmd = back.querySelector('code')!.textContent || ''
      copy.textContent = await copyText(cmd) ? t('Copied') : t('Copy failed')
      setTimeout(() => { copy.textContent = t('Copy command') }, 1500)
    })
    copy.setAttribute('aria-label', t('Copy the command that continues this conversation in a terminal'))
    back.append(mk('span', 'th-resume-text', t('In a terminal:')), mk('code', 'th-cmd'), copy)
    thNav.append(list, head, back)
    $('view-chat').insertBefore(thNav, $('runs'))
    const ro = mk('div', 'th-ro'); ro.id = 'th-ro'; ro.hidden = true
    ro.append(mk('span', 'th-ro-text'), btn('th-all', t('Show all'), () => toThread('')))
    $('view-chat').insertBefore(ro, $('composer'))
  }
  function drawThreads() {
    const on = threadsOn()
    // the list gone (one conversation left, the server's word): the address's conversation goes
    // with it, or a second one live again later filtered the page to it, the box hidden mid-draft
    // (the review, #1703, 2026-12-03). Only on the server's state, never the cached rows' first draw
    if (!on && thView && live) { thView = ''; if (location.hash.startsWith('#t/')) history.replaceState(null, '', '#chat') }
    drawOpenDependent()  // the strip and the story before the early returns below too (#2029)
    if (live) trayTo()  // the draft's files: a conversation's only while it can take a message (#1793)
    if (!on && !thNav) return  // one conversation, or none: nothing of this is made
    if (!thNav) threadsDom()
    const open = openThread(), all = state.threads || []
    const key = JSON.stringify([on, thView, all, all.map(t => unreadIn(t.thread))])
    drawReadOnly()
    if (key === thKey) return
    thKey = key
    thNav!.hidden = !on
    document.body.classList.toggle('threaded', on)
    drawTitle()  // the threaded count goes with the list too (the review, #1703)
    if (!on) return
    const list = $('th-list'), had = list.contains(document.activeElement) ? (document.activeElement as HTMLElement).dataset.thread : null
    const chip = (id: string, label: string, parts: HTMLElement[], aria: string) => {
      const b = btn('th' + (id ? '' : ' th-every'), null, () => toThread(id))
      b.dataset.thread = id; b.setAttribute('role', 'tab')
      b.setAttribute('aria-selected', String(id === open)); b.tabIndex = id === open ? 0 : -1
      b.setAttribute('aria-label', aria)
      // a conversation's dot, beside its title (#2030): drawn and lit by drawThreads, never heard
      // (the chip's label says its state); All has none
      if (id) { const d = mk('span', 'th-dot'); d.setAttribute('aria-hidden', 'true'); b.append(d) }
      b.append(mk('span', 'th-title', label), ...parts)
      return b
    }
    const chips = [chip('', t('All'), [], t('All conversations'))]
    for (const th of all) {
      const n = unreadIn(th.thread), driver = DRIVER_NAMES[th.driver] || th.driver
      // a headless one (#1710): said so, with what its turns cost (spend, outside the day cap)
      const spent = th.headless ? [t('in the background'), th.spend_usd ? '$' + th.spend_usd.toFixed(2) : ''] : []
      // a sandboxed one says its profile (sandbox phase 4, 2026-12-07)
      const box = th.profile ? t('sandbox: {profile}', { profile: th.profile }) : ''
      const parts = [mk('span', 'th-sub', [box, TH_STATUS[th.status] || th.status, repoName(th.repo), driver, ...spent, th.muted ? t('muted') : ''].filter(Boolean).join(' · '))]
      if (n && !th.muted) parts.unshift(mk('span', 'th-n', n > 99 ? '99+' : String(n)))
      const c = chip(th.thread, th.title, parts, `${th.title}${box && box !== th.title ? ', ' + box : ''}, ${TH_STATUS[th.status] || th.status}, ${driver}${th.repo ? ' ' + t('in {repo}', { repo: repoName(th.repo) }) : ''}`
        + `${n && !th.muted ? ', ' + t('{n} unread', { n }) : ''}${th.muted ? ', ' + t('muted') : ''}`)
      c.classList.add('st-' + th.status)
      if (th.live) c.classList.add('th-live')
      if (th.profile) { c.classList.add('sandboxed'); c.dataset.profile = th.profile }
      chips.push(c)
    }
    list.replaceChildren(...chips)
    if (had != null) chips.find(c => c.dataset.thread === had)?.focus()
    const head = $('th-head'), th = threadOf(open), back = $('th-resume'), term = $<HTMLButtonElement>('th-resume-toggle')
    head.hidden = !th
    // a sandboxed one never has a way into it in a terminal (the server sends it no `resume`; the
    // page shows none even so: sandbox phase 4, 2026-12-07)
    const back_ = th && !th.profile ? th.resume || '' : ''
    // on a phone the command waits behind Terminal (#2030), shut on another conversation; a desktop's
    // window shows it as it always did
    if (open !== resumeFor || !back_) { resumeOpen = false; resumeFor = open }
    term.hidden = !back_ || !narrow.matches
    term.setAttribute('aria-expanded', String(resumeOpen))
    back.hidden = !back_ || (narrow.matches && !resumeOpen)
    back.querySelector('code')!.textContent = back_
    if (th) {
      head.querySelector('.th-head-text')!.textContent = [th.profile ? t('sandbox: {profile}', { profile: th.profile }) : '',
        th.repo.replace(/^\/home\/[^/]+/, '~'), DRIVER_NAMES[th.driver] || th.driver,
        TH_STATUS[th.status] || th.status].filter(Boolean).join(' · ')
      const m = $('th-mute')
      m.textContent = th.muted ? t('Unmute alerts') : t('Mute alerts'); m.setAttribute('aria-pressed', String(!!th.muted))
      m.setAttribute('aria-label', th.muted ? t('Unmute {title}: its news is pushed again', { title: th.title })
        : t('Mute {title}: no notifications for its news', { title: th.title }))
    }
  }
  // a conversation that can't take a message now shown: the box gives way to a line saying so (what
  // was sent to it waits, and can be withdrawn); one that can takes a message from its own view (#1704)
  function drawReadOnly() {
    askGone()
    const open = openThread(), th = threadOf(open)
    const ro = !!th && !th.live, keyed = !document.querySelector('.keyless')
    const box = $('th-ro')
    if (box) {
      box.hidden = !ro || !keyed
      box.querySelector('.th-ro-text')!.textContent = t("{title} can't take a message now: what you sent it waits, and you can withdraw it. Write from All to another conversation.",
        { title: th ? th.title : '' })
    }
    // enforced while it holds: a key given again showed the box (keyless)
    if (keyed && (ro || ro !== roOn)) $('composer').hidden = ro
    roOn = ro
  }

  // New chat (#1713): a conversation started from here, in a project Workbench knows, that wb runs
  // headless (no terminal shows it; its resume command opens it in one). Made only while Settings'
  // New chat is on (the state's `new_chat`): off, the default, nothing of it is in the page. Each
  // one is the user's own click (Start); a driver that can't run (OpenCode's orchestrator model
  // local: no second orchestrator on the GPU) is listed off, with the computer's reason.
  let ncBtn: HTMLButtonElement | null = null, ncDlg: HTMLDialogElement | null = null
  function drawNewChat() {
    const on = !!state.new_chat
    if (!on && !ncBtn) return
    if (!ncBtn) {
      ncBtn = btn('newchat', t('New chat'), () => { void openNewChat() }); ncBtn.id = 'newchat'
      ncBtn.setAttribute('aria-haspopup', 'dialog')
      document.querySelector('header.top')!.append(ncBtn)
    }
    ncBtn.hidden = !on
    if (!on && ncDlg && ncDlg.open) ncDlg.close()
  }
  function newChatDom() {
    const d = mk('dialog', 'nc'); d.id = 'nc'; d.setAttribute('aria-labelledby', 'nc-h')
    const f = mk('form', 'nc-form')
    const h = mk('h2', 'nc-h', t('New chat')); h.id = 'nc-h'
    const field = (label: string, el: HTMLElement) => { const l = mk('label', 'nc-field'); l.append(mk('span', 'nc-label', label), el); return l }
    const repo = mk('select'); repo.id = 'nc-repo'
    const driver = mk('select'); driver.id = 'nc-driver'
    const text = mk('textarea'); text.id = 'nc-text'; text.rows = 4; text.placeholder = t('Its first message'); text.maxLength = 8000
    const why = mk('p', 'nc-why'); why.id = 'nc-why'; why.hidden = true
    const start = mk('button', 'nc-start', t('Start')); start.type = 'submit'; start.id = 'nc-start'
    const row = mk('div', 'nc-row'); row.append(btn('nc-cancel', t('Cancel'), () => d.close()), start)
    f.append(h, mk('p', 'nc-lead', t('Workbench runs it in the background, with no terminal open. You can open it in a terminal later.')),
      field(t('Project'), repo), field(t('Driver'), driver), why, field(t('Message'), text), row)
    f.addEventListener('submit', e => { e.preventDefault(); void startNewChat() })
    driver.addEventListener('change', () => ncReady())
    text.addEventListener('input', () => ncReady())
    d.append(f); document.body.append(d)
    return d
  }
  let ncOpts: NewChatOptions | null = null
  function ncReady() {  // Start only with a project, a driver that can run and a message
    const drv = ncOpts?.drivers.find(d => d.driver === ($('nc-driver') as HTMLSelectElement).value)
    ;($('nc-start') as HTMLButtonElement).disabled = !(ncOpts?.projects.length && drv?.ok && ($('nc-text') as HTMLTextAreaElement).value.trim())
  }
  async function openNewChat() {
    ncDlg ||= newChatDom()
    try {
      const r = await keyedFetch('/api/thread/new?' + PROFILES, { cache: 'no-store' })
      if (!r.ok) throw new Error(String(r.status))
      ncOpts = await r.json() as NewChatOptions
    } catch { toast(t("New chat: the computer didn't answer. Try again."), { error: true }); return }
    const o = ncOpts!, repo = $('nc-repo') as HTMLSelectElement, driver = $('nc-driver') as HTMLSelectElement
    const had = { repo: repo.value, driver: driver.value }  // what the user chose last time, kept while still offered
    repo.replaceChildren(...o.projects.map(p => { const x = mk('option', null, p.name + ' · ' + p.repo.replace(/^\/home\/[^/]+/, '~')); x.value = p.repo; return x }))
    driver.replaceChildren(...o.drivers.map(d => {
      const x = mk('option', null, (DRIVER_NAMES[d.driver] || d.driver) + (d.ok ? '' : ' ' + t("(can't run here)"))); x.value = d.driver; x.disabled = !d.ok; return x
    }))
    if (o.driver) driver.value = o.driver
    if (o.projects.some(p => p.repo === had.repo)) repo.value = had.repo
    if (o.drivers.some(d => d.driver === had.driver && d.ok)) driver.value = had.driver
    const why = $('nc-why'), said = [
      ...(o.projects.length ? [] : [t('No projects yet. A project shows here once a conversation or a task has run in it.')]),
      ...(o.drivers.length ? o.drivers.filter(d => !d.ok).map(d => `${DRIVER_NAMES[d.driver] || d.driver}: ${t(d.why || '')}.`)
        : [t('Neither Claude Code nor OpenCode is installed here.')])]
    why.textContent = said.join(' '); why.hidden = !said.length
    repo.disabled = !o.projects.length; driver.disabled = !o.drivers.some(d => d.ok)
    ncReady()
    if (!ncDlg.open) ncDlg.showModal()
    ;($('nc-text') as HTMLTextAreaElement).focus()
  }
  async function startNewChat() {
    const repo = ($('nc-repo') as HTMLSelectElement).value, driver = ($('nc-driver') as HTMLSelectElement).value
    const box = $('nc-text') as HTMLTextAreaElement, text = box.value.trim(), start = $('nc-start') as HTMLButtonElement
    if (!text || start.disabled) return
    start.disabled = true
    // one id for one request: Start again on the same project, driver and words is a retry, answered
    // with the conversation it opened, never a second. Anything else is a new request with a new id:
    // the first one's id again, after an answer lost, reopened the first conversation and the page
    // said it started in the other project (#1796, 2026-12-04). Keyed on the request itself, not on
    // `change` events: reopening the dialog set the Project select back with none, the kept id met
    // another project, and the toast said "that cid was another request's" (its review, 2026-12-04)
    const ask = JSON.stringify([repo, driver, text])
    if (!start.dataset.cid || start.dataset.ask !== ask) { start.dataset.cid = newId(); start.dataset.ask = ask }
    try {
      let r = await post('/api/thread/new', { repo, driver, text, cid: start.dataset.cid }), j = await r.json()
      if (r.status === 409 && j.code === 'cid_reused') {  // never the user's to act on: a new id, once
        start.dataset.cid = newId()
        r = await post('/api/thread/new', { repo, driver, text, cid: start.dataset.cid }); j = await r.json()
      }
      if (!r.ok) { if (j.code === 'cid_reused') delete start.dataset.cid; toast(j.error ? t(j.error) : t('Not started.'), { error: true }); return }
      delete start.dataset.cid; delete start.dataset.ask; box.value = ''
      ncDlg!.close()
      if (j.state) apply(withSandboxed(j.state), { reply: true })
      if (j.thread) toThread(j.thread)
      // the project and driver the server opened it in, as its message and conversation say (#1796)
      const where = (j.message && j.message.repo) || repo, ran = (j.thread || '').split(':')[0] || driver
      toast(t('Started in {repo}: {driver} runs it in the background.', { repo: repoName(where), driver: DRIVER_NAMES[ran] || ran }))
    } catch { toast(t("Not started: the computer didn't answer. Try again."), { error: true }) }
    finally { ncReady() }
  }

  function render() {
    drawOpenDependent()  // All, a conversation, or one gone from the list (#2029)
    const all = items(), list = inView(all)
    // a first visit with conversations: the backlog is seen, every conversation's, not only the shown one's (#1703)
    if (firstVisit && threadsOn()) { for (const m of all) if (m.from === 'claude') seen.add(m.id); save(K.seen, [...seen].slice(-500)) }
    $('intro').hidden = list.length > 0
    drawHint()
    const want: { key: string; day?: string; m?: Msg; same?: boolean | null }[] = []
    let prev: Msg | null = null
    for (const m of list) {
      const day = dayName(m.ts)
      if (!prev || dayName(prev.ts) !== day) want.push({ key: 'day-' + day, day })
      want.push({ key: m.local ? 'local-' + m.cid : (m.cid && nodes.has('local-' + m.cid) ? 'local-' + m.cid : m.id), m,
                  same: prev && prev.from === m.from && m.ts - prev.ts < 120 })
      prev = m
    }
    const keep = new Set(want.map(w => w.key))
    for (const [k, el] of nodes) if (!keep.has(k)) { el.remove(); nodes.delete(k) }
    let anchor = $('intro')
    for (const w of want) {
      let el = nodes.get(w.key)
      // a row drawn before its conversation was known as sandboxed (a state that didn't list it yet)
      // is made again: one drawn rich kept its links (sandbox phase 4, 2026-12-07)
      if (el && w.m && el.dataset.plain !== (plainRow(w.m) ? '1' : '')) {
        flows.delete(w.m.id); el.remove(); nodes.delete(w.key); el = undefined
      }
      if (!el) {
        if (w.day) { el = span('day', w.day); el.className = 'day' }
        else el = makeRow(w.m!)
        nodes.set(w.key, el)
      }
      if (w.m) {
        if (el.getAttribute('aria-label') !== rowName(w.m)) { el.setAttribute('role', 'group'); el.setAttribute('aria-label', rowName(w.m)) }
        el.className = `row ${w.m.role === 'agent' ? 'agent' : w.m.from}${w.m.from === 'claude' && !forUser(w.m) && !w.m.mirror ? ' to-agent' : ''}${w.m.mirror ? ' mirrored' : ''}${w.m.note ? ' note' : ''}${w.same ? ' same' : ''}${w.m.local ? ' pending' : ''}${w.m.error ? ' failed' : ''}${w.m.kind === 'error' ? ' host-error' : ''}`
        // a row's line made anew only when it says something new: one made on every update was
        // read out again and took the focus from its buttons (#1408, #1409)
        const meta = metaFor(w.m), was = el.querySelector<HTMLElement>('.meta')!, key = meta.textContent + '\n' + (w.m.text || '')
        // and once a "send again" it waits on has settled (landed, or deleted): kept, its button
        // stayed disabled until a reload (the #1408 review)
        const waits = was.querySelector<HTMLElement>('button[data-cid]:disabled')
        if (was.dataset.said !== key || (waits && !outbox.some(o => o.cid === waits.dataset.cid))) { meta.dataset.said = key; was.replaceWith(meta) }
      }
      if (anchor.nextSibling !== el) anchor.after(el)
      anchor = el
    }
    drawWorking(list, anchor)
    drawKept(list)
    drawPresence()
    sweepSoon()
    toEnd()
    if (all.length) firstVisit = false
    drawnAt = performance.now()
    drawThreads()  // the rows just drawn are seen: each conversation's unread
  }

  // ---- wb shot's pairs (#99): images behind the key, so fetched with it, shown as blobs ----
  const shotOf = (s: Shots) => `${s.task} · ${t('step {n}', { n: s.step })} · ${t('round {n}', { n: s.round })}`
  function shotImage(s: Shots, side: 'base' | 'candidate', fig: HTMLElement) {
    // a capture that exited nonzero failed, whatever it wrote (#268)
    // dropped with its archived task, months on (#821)
    const expired = t('This screenshot has expired: an archived task keeps its screenshots 90 days.')
    if (s[side].pruned) { fig.prepend(span('missing', expired)); return }
    if (!s[side].image) {
      fig.prepend(span('missing', s[side].exit != null ? t('No image: the capture failed (exit {exit}). The code review stands on its own.', { exit: s[side].exit })
        : t('No image: the capture failed. The code review stands on its own.'))); return
    }
    const img = document.createElement('img')
    img.alt = t('{side} of {shot}', { side: side === 'base' ? t('Base') : t('Candidate'), shot: shotOf(s) })
    fig.prepend(img)
    keyedFetch(`/api/shot?task=${encodeURIComponent(s.task)}&n=${s.n}&side=${side}`,
          { cache: 'no-store' })
      .then(r => r.ok ? r.blob() : Promise.reject(r.status))
      .then(b => { img.src = URL.createObjectURL(b) })
      .catch(st => img.replaceWith(span('missing', st === 410 ? expired : t('This image could not be loaded.'))))
  }
  function makeShots(s: Shots) {
    const box = document.createElement('div')
    const grid = document.createElement('div'); grid.className = 'shots'
    for (const side of ['base', 'candidate'] as const) {
      const fig = document.createElement('figure')
      const cap = document.createElement('figcaption')
      cap.append(Object.assign(document.createElement('b'), { textContent: side === 'base' ? t('Base') : t('Candidate') }),
                 span('', ' · ' + String(s[side].rev || '').slice(0, 10)))
      fig.append(cap); shotImage(s, side, fig); grid.append(fig)
    }
    const of = document.createElement('div'); of.className = 'shots-of'
    const reply = document.createElement('button'); reply.type = 'button'; reply.textContent = t('Reply about these')
    reply.onclick = () => { setAbout({ task: s.task, n: s.n, step: s.step }); input.focus() }
    of.append(span('', `${shotOf(s)} · ${s.viewport} · `), reply)
    box.append(grid, of)
    return box
  }
  // ---- Claude's shortlist of wb audio's takes (#397): Claude can't hear, so the user picks by
  // ear. Each take is fetched with the key and played from a blob; Keep sends the pick at once.
  function makeListen(l: Listen) {
    const box = document.createElement('div'); box.className = 'takes'; box.dataset.batch = l.batch
    for (const c of l.clips || []) {
      const take = document.createElement('figure'); take.className = 'take'
      const cap = document.createElement('figcaption')
      cap.append(Object.assign(document.createElement('b'), { textContent: t('Take {n}', { n: c.n }) }), span('', ' · ' + c.name))
      take.append(cap)
      const player = document.createElement('audio'); player.controls = true; player.preload = 'metadata'
      player.setAttribute('aria-label', t('Take {n}', { n: c.n }) + ', ' + c.name)
      take.append(player)
      keyedFetch(`/api/audio?batch=${encodeURIComponent(l.batch)}&n=${c.n}`,
            { cache: 'no-store' })
        .then(r => r.ok ? r.blob() : Promise.reject(r.status))
        .then(b => { player.src = URL.createObjectURL(b) })
        .catch(() => player.replaceWith(span('missing', t('This take is no longer kept.'))))
      if (c.line) take.append(span('take-line', c.line))
      take.append(keepButton(t('Keep this one'), c.n, { audio: l.batch, n: c.n, name: c.name }))
      box.append(take)
    }
    return box
  }
  // A shortlist's Keep: what it says comes from the thread (drawKept), so a take or image already
  // kept reads "Kept" and the rest "Keep this instead". It said "Keep this one" on every take after
  // a pick, the kept one too, and a reload lost which (Studio, images on the phone, 2026-12-02)
  function keepButton(first: string, n: number, a: About) {
    const keep = btn('keep', first, () => pick(a))
    keep.dataset.n = String(n); keep.dataset.first = first
    return keep
  }
  // the take or image kept from each shortlist: the user's newest Keep in the thread, a message
  // still in the outbox included (it shows at once), one refused not
  function drawKept(list: Msg[]) {
    const kept = new Map<string, number>()
    for (const m of list) {
      const a = m.about, batch = a && (a.audio || a.images)
      if (batch && a.n != null && m.from === 'user' && m.role !== 'agent' && !m.error) kept.set(batch, a.n)
    }
    for (const box of document.querySelectorAll<HTMLElement>('#thread [data-batch]')) {
      const k = kept.get(box.dataset.batch!)
      for (const b of box.querySelectorAll<HTMLButtonElement>('button.keep')) {
        const mine = k != null && k === Number(b.dataset.n)
        const text = k == null ? b.dataset.first! : mine ? t('Kept') : t('Keep this instead')
        if (b.textContent !== text) b.textContent = text
        b.disabled = mine; b.setAttribute('aria-pressed', String(mine))
        b.closest('figure')?.classList.toggle('kept', mine)
      }
    }
  }

  // ---- Claude's shortlist of images (Studio, 2026-12-02): a look is the user's to pick, and a
  // text-only driver can't see at all. A grid of tiles, each numbered as Claude's message numbers
  // them, its alpha over a checkerboard; one of 256 px or less scaled by a whole number with its
  // pixels kept square, so pixel art reads as drawn, never blurred or unevenly doubled ----
  const PIXEL_ART = 256
  function fitPick(img: HTMLImageElement, frame: HTMLElement) {
    const w = img.naturalWidth, h = img.naturalHeight
    if (!w || !h || !frame.clientWidth) return
    const k = Math.max(w, h) <= PIXEL_ART ? Math.floor(Math.min(frame.clientWidth / w, frame.clientHeight / h)) : 0
    img.classList.toggle('pixelated', k >= 1)
    // the grid gives pixel art a tile it fits at 1x (--pix, in makePicks), so k is 0 here only on a
    // screen narrower than the sprite itself: then it fits as a big one does, smoothed
    img.style.width = k >= 1 ? w * k + 'px' : ''
    img.style.height = k >= 1 ? h * k + 'px' : ''
  }
  // a tile resized (a turned phone, a wider window): its whole-number scale again
  const picksSized = typeof ResizeObserver === 'function' ? new ResizeObserver(es => {
    for (const e of es) { const img = e.target.querySelector('img'); if (img) fitPick(img, e.target as HTMLElement) }
  }) : null
  function makePicks(l: Listen) {
    const clips = l.clips || []
    const box = document.createElement('div'); box.className = 'picks'; box.dataset.batch = l.batch
    box.style.setProperty('--cols', String(Math.min(4, clips.length) || 1))
    box.style.setProperty('--cols-phone', String(Math.min(2, clips.length) || 1))
    // a tile at least as wide as the shortlist's biggest pixel art (and its 2 px border), so fewer
    // across rather than a fraction: a 200 px sprite in a phone's 170 px tile was shrunk and
    // blurred (the PR D review, 2026-12-02)
    const pix = Math.max(0, ...clips.map(c => Math.max(c.w || 0, c.h || 0)).filter(x => x <= PIXEL_ART))
    if (pix) box.style.setProperty('--pix', pix + 2 + 'px')
    const grid = mk('div', 'pick-grid')
    for (const c of clips) {
      const tile = mk('figure', 'pick')
      const frame = mk('div', 'pick-frame')
      const img = mk('img', 'pick-img')
      img.alt = t('Image {n}', { n: c.n }) + ', ' + c.name
      img.onload = () => fitPick(img, frame)
      const badge = mk('span', 'pick-n', String(c.n)); badge.setAttribute('aria-hidden', 'true')
      frame.append(img, badge)
      picksSized?.observe(frame)
      keyedFetch(`/api/image?batch=${encodeURIComponent(l.batch)}&n=${c.n}`,
            { cache: 'no-store' })
        .then(r => r.ok ? r.blob() : Promise.reject(r.status))
        .then(b => { img.src = URL.createObjectURL(b) })
        .catch(() => img.replaceWith(span('missing', t('This image is no longer kept.'))))
      const cap = mk('figcaption')
      cap.append(mk('b', '', String(c.n)), span('', ' · ' + c.name))
      tile.append(frame, cap)
      if (c.line) tile.append(span('pick-line', c.line))
      tile.append(keepButton(t('Keep'), c.n, { images: l.batch, n: c.n, name: c.name }))
      grid.append(tile)
    }
    const of = mk('div', 'shots-of')
    of.append(btn('', t('Reply about these'), () => { setAbout({ images: l.batch, count: clips.length }); input.focus() }))
    box.append(grid, of)
    return box
  }
  // a task alone (`{task}`): from the task sheet (#1201); a whole image shortlist (`{images}`): its
  // Reply about these
  const aboutBody = (a: About) => a.audio ? { audio: a.audio, n: a.n } : a.images ? (a.n == null ? { images: a.images } : { images: a.images, n: a.n })
    : a.n == null ? { task: a.task } : { task: a.task, n: a.n }
  const imagesOf = (a: About) => tn('{count} image|{count} images', a.count ?? (a.paths || []).length)
  const aboutTag = (a: About) => a.audio ? t('Kept take {n}', { n: a.n }) + ' · ' + a.name
    : a.images ? (a.n == null ? t('About {what}', { what: imagesOf(a) }) : t('Kept image {n}', { n: a.n }) + ' · ' + a.name)
    : a.n == null ? t('About {task}', { task: a.task }) : t('About {task}, step {step}', { task: a.task, step: a.step })
  // a Keep: sent as its own message, never through the box (pick)
  const isKeep = (a?: About | null) => !!a && (!!a.audio || (!!a.images && a.n != null))

  // what the next message is about: a pair of screenshots, so the reply reaches its task and step
  let about: About | null = load(K.about, null)
  function setAbout(a: About | null) {
    about = a; save(K.about, a)
    $('about').hidden = !a
    $('about-text').textContent = !a ? '' : isKeep(a) ? aboutTag(a) : a.images ? t('Replying about these {what}', { what: imagesOf(a) })
      : a.n == null ? t('Replying about {task}', { task: a.task }) : t('Replying about {task}, step {step}', { task: a.task, step: a.step })
  }
  $('about-x').onclick = () => setAbout(null)
  setAbout(about)

  // A mirrored answer (#1706) folded under its first line: the conversation is all here, and what
  // the driver sent the chat stands out from what it said in the terminal
  const MIRROR_PEEK = 90
  // the first line of a row's text as a peek: its markdown's punctuation off, cut at MIRROR_PEEK
  const peek = (text: string) => {
    const first = (text.split('\n').find(l => l.trim()) || '').replace(/[*`#>_]/g, '').trim()
    return first.length > MIRROR_PEEK ? first.slice(0, MIRROR_PEEK - 1).trimEnd() + '…' : first
  }
  function folded(m: Msg, b: HTMLElement) {
    const d = document.createElement('details'); d.className = 'mirror'
    const sum = document.createElement('summary')
    sum.append(span('mirror-tag', t('In the terminal')), span('mirror-peek', peek(m.text)))
    d.append(sum, b)
    return d
  }
  // Agent-to-agent traffic folded under its own line (#2030): another agent's message, and the
  // driver's reply to it alone, stood as tall as a reply to the reader and crowded the thread. Its
  // meta row stays the row's (render draws it), so a reply's receipt and copy are where they were
  function foldedAgent(m: Msg, b: HTMLElement) {
    const d = document.createElement('details'); d.className = 'agent-fold'
    const sum = document.createElement('summary')
    const tag = m.role === 'agent' ? t('Agent · {name}', { name: m.from })
      : (m.to || []).length ? t('{who} → {to}', { who: writerOf(m), to: m.to!.join(', ') }) : t('Agent reply')
    sum.append(span('agent-tag', tag), span('agent-peek', peek(m.text || '')))
    d.append(sum, b)
    return d
  }

  function makeRow(m: Msg) {
    const row = document.createElement('div')
    const b = document.createElement('div'); b.className = 'bubble'
    if (m.about) row.append(span('about-tag', aboutTag(m.about)))
    // a turn that failed on its host (2026-12-05): said as an error, with when its limit resets.
    // Its class, host-error, is draw()'s: one added here was wiped by draw()'s className on the
    // first draw, and the red border never showed (the batch's fifth review, 2026-12-05)
    if (m.kind === 'error') {
      const resets = m.resets_at ? resetWhen(m.resets_at) : ''
      row.append(span('error-tag', resets ? t('The turn failed ({code}); the limit resets at {time}.', { code: m.code || 'unknown', time: resets })
        : m.retry === 'auto' ? t('The turn failed ({code}); it will run again by itself.', { code: m.code || 'unknown' })
        : t('The turn failed ({code}): send it again.', { code: m.code || 'unknown' })))
    }
    if (m.files && m.files.length) row.append(makeFiles(m.files))
    const plain = plainRow(m)
    row.dataset.plain = plain ? '1' : ''
    if (m.from === 'user' || m.role === 'agent') b.textContent = m.text
    else if (m.mirror || m.note) {  // a turn's answer from the terminal (#1706), a host's note: quiet, never counted, read out or paced
      body(b, m.text, plain)
      seen.add(m.id); save(K.seen, [...seen].slice(-500))
    } else if (seen.has(m.id) || firstVisit || document.hidden || reduced.matches) {
      if (!seen.has(m.id) && !firstVisit && document.hidden && news(m)) { unread++; drawTitle() }
      body(b, m.text, plain)
      if (!seen.has(m.id) && !firstVisit) say(m.text)
      seen.add(m.id); save(K.seen, [...seen].slice(-500))
    } else {
      b.classList.add('flowing'); flows.set(m.id, { text: m.text, shown: 0, el: b, plain })
      if (!flowTimer) flowTimer = setInterval(flowTick, FLOW_MS)
    }
    if (m.mirror) row.append(folded(m, b))
    else if (m.role === 'agent' && m.text) row.append(foldedAgent(m, b))
    else if (m.from === 'claude' && !forUser(m) && !m.mirror && !m.note) row.append(foldedAgent(m, b))
    else if ((m.from !== 'user' && m.role !== 'agent') || m.text) row.append(b)
    if (m.shots) row.append(makeShots(m.shots))
    if (m.audio) row.append(makeListen(m.audio))
    if (m.images) row.append(makePicks(m.images))
    row.append(document.createElement('div'))
    ;(row.lastChild as HTMLElement).className = 'meta'
    return row
  }

  // the driver has the latest message and is mid-turn: say so, counting from when it was read
  let working: HTMLElement | null = null, workTimer = 0
  function drawWorking(list: Msg[], anchor: HTMLElement) {
    const last = [...list].reverse().find(m => !m.local)
    // only for the listener's rows: another conversation shown isn't the one at work (#1703)
    const shown = openThread()
    const on = last && (last.from === 'user' || last.role === 'agent') && last.received && state.listener && state.listener.busy
      && (!shown || !!threadOf(shown)!.listens)
    if (!on) { if (working) { working.remove(); working = null; clearInterval(workTimer); workTimer = 0 } return }
    if (!working) {
      working = document.createElement('div'); working.className = 'working'
      const dots = document.createElement('span'); dots.className = 'dots'; dots.append(document.createElement('i'), document.createElement('i'), document.createElement('i'))
      working.append(dots, span('', ''))
      workTimer = setInterval(() => { if (working) working.lastChild!.textContent = t('{who} is on it', { who: driverName() }) + ' · ' + since(Number(working.dataset.from)) }, 1000)
      say(t('{who} is on it', { who: driverName() }))  // once, not its count each second (#1408)
    }
    working.dataset.from = String(last.received!.ts)
    working.lastChild!.textContent = t('{who} is on it', { who: driverName() }) + ' · ' + since(last.received!.ts)
    if (anchor.nextSibling !== working) anchor.after(working)
  }

  function drawPresence() {
    const l = state.listener
    const where = l ? l.cwd.replace(/^\/home\/[^/]+/, '~') : ''
    const waits = !!l && !!state.driver && state.driver.state === 'waiting'
    presence.className = 'presence ' + (live && !reachable ? 'down' : !l ? 'away' : waits ? 'waiting' : l.busy ? 'working' : 'listening')
    // each state a plain sentence, the driver by name (#103: a notification opened on "Claude";
    // #1319), never jargon fragments: it read "no session listening · messages wait" (the owner's
    // unslop request, 2026-12-04)
    const who = l ? driverName() : ''
    presenceText.textContent = !keyed() ? t('Not connected') : !live ? t('Connecting…')
      // short enough for a phone's header, which cuts the line with an ellipsis; the none state
      // in the server's own words (story.py state.none)
      : !reachable ? t("Can't reach the computer: messages wait")
      : !l ? t('No session is listening: messages wait')
      : waits ? t('{who} is waiting for you in the terminal', { who }) : l.busy ? t('{who} is working in {where}', { who, where })
      : t('{who} is listening in {where}', { who, where })
    drawState()
  }

  // The state line (#1355): the driver's state at the top of the chat, the server's (chat.driver_state,
  // in the story's words), while it asks something of the user: waiting on a prompt in the
  // terminal (what it is, what to do, and for a permission the way to run with permissions granted,
  // which Copy copies), no session listening (how to start one), or the chat switched off (how
  // to turn it on: starting a driver can't make it listen then, #1526). Only the terminal answers a
  // prompt (#1350): Copy is its one button. It took the waiting line's place in the thread.
  const stateLine = $('driver-state')
  let grantSaid = load(K.grant, false) === true, grantAt = ''
  function drawState() {
    const d = state.driver
    const show = keyed() && live && reachable && !!d && (d.state === 'waiting' || d.state === 'none' || d.state === 'off')
    stateLine.hidden = !show
    drawHint()
    if (!show || !d) { stateLine.dataset.key = ''; return }
    const key = JSON.stringify([d.state, d.line, d.next, d.waiting && d.waiting.what, d.grant && d.grant.line])
    if (stateLine.dataset.key === key) return
    stateLine.dataset.key = key
    stateLine.className = 'dstate ' + d.state
    const parts: HTMLElement[] = []
    // the server's sentences, the story's (chat.driver_state), in the page's language as they come
    if (d.state === 'waiting' || d.state === 'off') parts.push(span('dstate-line', t(d.line)))
    if (d.waiting && d.waiting.what) { const c = document.createElement('code'); c.className = 'dstate-what'; c.textContent = d.waiting.what; parts.push(c) }
    const next = span('dstate-next', ''); storyInto(next, t(d.next)); parts.push(next)  // off's names `wb server on`
    // the way to run with permissions granted, said on the first permission on this device and
    // then never again (#1720, 2026-12-03: it was on every waiting permission and every push); a
    // storage that throws says it once per page load
    if (d.grant && (!grantSaid || grantAt === key)) {
      grantSaid = true
      grantAt = key  // a redraw of the same wait keeps it
      save(K.grant, true)
      const g = document.createElement('span'); g.className = 'dstate-grant'
      storyInto(g, t(d.grant.line))
      const b = document.createElement('button'); b.type = 'button'; b.className = 'plain dstate-copy'; b.textContent = t('Copy')
      b.setAttribute('aria-label', t('Copy {command}', { command: d.grant.command }))
      const cmd = d.grant.command
      b.onclick = async () => { b.textContent = await copyText(cmd) ? t('Copied') : t('Copy failed'); setTimeout(() => { b.textContent = t('Copy') }, 1500) }
      parts.push(g, b)
    }
    stateLine.replaceChildren(...parts)
    if (d.state === 'waiting' && !firstVisit) say(t(d.line) + (d.waiting && d.waiting.what ? ' ' + d.waiting.what : ''))
  }

  // The story's sentences on the page (#1355, story.ts, generated from workbench/story.py): each
  // element with `data-story="<key>"` says that sentence for the driver listening (else the last
  // that wrote, else any driver), its `code` spans as code
  function driverKind() {
    const open = openThread()  // the conversation shown: its story, not another session's
    if (open) {
      const raw = threadOf(open)?.driver || open.split(':')[0] || ''
      if (STORY_KIND[raw]) return STORY_KIND[raw]!
    }
    return (state.driver && (STORY_KIND[state.driver.driver] || state.driver.driver)) || 'any'
  }
  function storyInto(el: HTMLElement, text: string) {
    el.replaceChildren(...text.split('`').map((part, i) => {
      if (i % 2 === 0) return document.createTextNode(part)
      const c = document.createElement('code'); c.textContent = part; return c
    }))
  }
  let storyFor = ''
  function drawStory() {
    const kind = driverKind()
    if (kind === storyFor) return
    storyFor = kind
    for (const el of document.querySelectorAll<HTMLElement>('[data-story]')) storyInto(el, storyText(el.dataset.story!, kind))
    // the box names whom it messages in the story's word: `Message Claude or OpenCode` before a
    // driver is known, beside the story's own (#1339, 2026-11-26: "your driver" beside "Message Claude")
    input.placeholder = t('Message {who}', { who: (STORY_DRIVERS[kind] || STORY_DRIVERS['any']!).who })
  }

  // ---- the connection ----
  let online = navigator.onLine, conn: AbortController | null = null, failures = 0, retryTimer = 0, lastRx = 0, hiddenTimer = 0
  let dials = 0  // the stream's whole states taken: each after the first is a reconnect
  // the page's files when this page loaded: the server's `build`, served in index.html's wb-build meta,
  // so files that changed between this page's load and its first state reload it too (2026-12-04)
  let build = (document.querySelector('meta[name="wb-build"]') as HTMLMetaElement | null)?.content || ''
  const HELD = t("This browser's storage is full, so your message stays in the box until it's sent: keep this page open.")
  function banner(text: string, bad?: boolean) {
    if (held) { text = text ? text + ' ' + HELD : HELD; bad = true }  // said for as long as it waits
    if (!text) { net.hidden = true; return }
    net.textContent = text; net.className = 'net' + (bad ? ' bad' : ''); net.hidden = false
  }
  // The server's `now` of the newest state taken. A POST's reply (`reply`) older than it is
  // skipped: the stream's patches build on what the stream sent, so a row the stream had sent
  // that an older reply lacked would never come again (#755)
  let stamp = 0
  // The theme (#1719, 2026-12-03): <html data-theme>, which the server writes into the page for the
  // first paint, and the theme-color and color-scheme metas, read from the theme's own --bg and
  // color-scheme so app.css stays their one source. A state's theme is taken only when it moved
  // from the one the server was last known to hold (`kept`: the last state's, or a Settings answer's
  // row), and never while Settings has a theme write queued or in flight (`themeHeld`): a state
  // that came while a click waited put the old theme back for a moment, and one that kept a theme
  // a click had changed and another device then put back was never taken (the #1719 review,
  // 2026-12-03). A direct call (the e2e's contrast probes) changes neither
  const THEMES = ['opencode-dark', 'claude-light', 'claude-dark']
  let kept: string | undefined
  let langKept: string | undefined  // the language setting of the first state this page took
  let themeHeld = () => false
  function setTheme(name: unknown, taken = false) {
    if (taken && typeof name === 'string') kept = name
    const to = typeof name === 'string' && THEMES.includes(name) ? name : THEMES[0]
    const root = document.documentElement
    if (root.dataset.theme === to) return
    root.dataset.theme = to
    const cs = getComputedStyle(root)
    const meta = (n: string) => document.querySelector<HTMLMetaElement>(`meta[name="${n}"]`)
    const bg = cs.getPropertyValue('--bg').trim(), color = meta('theme-color'), scheme = meta('color-scheme')
    if (color && bg) color.content = bg
    if (scheme && cs.colorScheme) scheme.content = cs.colorScheme
  }
  function apply(s: Snapshot, { reply = false, quiet = false } = {}) {
    if (reply && typeof s.now === 'number' && s.now < stamp) return render()
    if (typeof s.now === 'number') { skew = s.now - Date.now() / 1000; stamp = Math.max(stamp, s.now) }
    if (s.build && build && s.build !== build && reloadOnce('build:' + s.build)) return  // updated: the new page
    if (s.build) build = s.build
    if (s.theme && s.theme !== kept && !themeHeld()) setTheme(s.theme, true)
    const first = !live
    // the language setting moved (Settings' Language row here or on another device, `wb server lang`):
    // the page loads again, served in it; the draft and the outbox are in localStorage already
    // (absent: auto, the default; every state and patch carries `build`, so one without it is no word on it)
    const sl = typeof s.lang === 'string' ? s.lang : s.build ? 'auto' : undefined
    if (sl !== undefined) { if (langKept === undefined) langKept = sl; else if (sl !== langKept) { if (reloadOnce('lang:' + sl)) return; langKept = sl } }
    live = true; reachable = true
    // a patch without messages: no rewrite (#755). A sandboxed conversation's rows are never kept on
    // the device: its text stays in Workbench's state alone (PLAN 4.1), and a row drawn from this copy
    // before the server's list said whose it is was drawn rich, its links live (sandbox phase 4, 2026-12-07)
    if (!quiet) {
      const boxes = new Set((s.threads || []).filter(th => th.profile).map(th => th.thread))
      save(K.thread, (s.messages || []).filter(m => !boxes.has(rowThread(m))).slice(-50))
    }
    state = { messages: s.messages || [], push: s.push || {}, listener: s.listener || null, spend: s.spend || null, expire: s.expire || 0, uploads: s.uploads || null, tasks: s.tasks || [], runs: s.runs || [], commands: s.commands || [], dictate: !!s.dictate,
      driver: s.driver || null, settings: s.settings || null, ...(s.threads ? { threads: s.threads } : {}),
      ...(s.new_chat ? { new_chat: true } : {}),
      ...(s.asks ? { asks: s.asks } : {}) }  // OpenCode's prompts' cards (#1708): asks.ts draws them
    drawTasks(); drawRuns(); drawMic(); drawStory(); drawNewChat()
    openDrawn = openNow()  // drawn above with this state: the story's kind is the listener's now (#2029)
    drawShown()
    if (state.push.key && !pushSynced) { pushSynced = true; syncPush() }
    reportSeen()
    const onServer = new Set(state.messages.map(m => m.cid).filter(Boolean))
    for (const o of outItems()) if (onServer.has(o.cid)) { forgetFiles(o); drop(o.cid) }
    render()
    nearAgain()
    drawBadge()
    emit('state', state)
    if (first && (held?.wait || outItems().some(o => o.wait))) flush(true)  // held for this state (#1795)
  }
  // A patch (chat.patch, #755): for messages, `put` (rows new or changed, by id: replaced
  // where they are, else added at the end, as the server's lists grow) and `drop` (ids gone); every
  // other field whole
  const merge = (list: Msg[], d: Patch['messages']) => {
    if (!d) return list
    const gone = new Set(d.drop || []), put = new Map((d.put || []).map(r => [r.id, r] as [string, Msg]))
    const out = list.filter(r => !gone.has(r.id)).map(r => { const n = put.get(r.id); put.delete(r.id); return n || r })
    return out.concat([...put.values()])
  }
  // A POST's answer carries a state built without `profiles=1` (C3: the POSTs take no flag), so it
  // lists no sandboxed conversation and none of its rows; with only one non-sandboxed conversation
  // beside sandboxed ones, hiding those collapses the snapshot to the unstamped single-thread shape
  // (no `threads`, `thread` stripped from replies, `received.thread` stripped from read inbound
  // messages, `repo`/`thread` omitted from `tasks`). Taken whole, it dropped the list or hid the
  // normal thread's history until reload, and the stream never put unchanged rows back: its patches
  // send only what changed since ITS last state. So when `s.threads` is missing we keep the prior
  // `threads` and restore stripped row/receipt/task stamps, and always splice missing sandboxed
  // conversations and rows from the page's own state until the stream says otherwise (#1958).
  function withSandboxed(s: Snapshot): Snapshot {
    const boxes = (state.threads || []).filter(th => th.profile)
    if (!boxes.length) return s
    const ids = new Set(boxes.map(th => th.thread)), had = new Set((s.messages || []).map(m => m.id))
    const threads = s.threads ? [...s.threads] : [...(state.threads || [])]
    if (s.threads) {
      const listed = new Set(s.threads.map(th => th.thread))
      ;(state.threads || []).forEach((th, i) => { if (th.profile && !listed.has(th.thread)) threads.splice(Math.min(i, threads.length), 0, th) })
    }
    const prevById = !s.threads ? new Map(state.messages.map(m => [m.id, m] as [string, Msg])) : null
    const messages = (s.messages || []).map(m => {
      const p = prevById?.get(m.id)
      if (!p) return m
      const thread = !m.thread && p.thread ? p.thread : undefined
      const received = m.received && !m.received.thread && p.received?.thread
        ? { ...m.received, thread: p.received.thread } : undefined
      return thread || received ? { ...m, ...(thread ? { thread } : {}), ...(received ? { received } : {}) } : m
    })
    let tasks = s.tasks
    if (!s.threads && s.tasks?.length && state.tasks?.length) {
      const taskByName = new Map(state.tasks.map(k => [k.name, k] as [string, OpenTask]))
      tasks = s.tasks.map(k => {
        const p = taskByName.get(k.name)
        if (!p) return k
        const repo = k.repo === undefined && p.repo !== undefined ? p.repo : undefined
        const thread = k.thread === undefined && p.thread !== undefined ? p.thread : undefined
        return repo !== undefined || thread !== undefined
          ? { ...k, ...(repo !== undefined ? { repo } : {}), ...(thread !== undefined ? { thread } : {}) } : k
      })
    }
    return { ...s, threads, ...(tasks ? { tasks } : {}), messages: [...messages, ...state.messages.filter(m => ids.has(rowThread(m)) && !had.has(m.id))] }
  }
  const applyPatch = (p: Patch) => apply({ ...p, messages: merge(state.messages, p.messages) },
    { quiet: !p.messages })
  // The page reloads itself onto a new build or language (2026-12-04, the owner: "nobody should ever
  // have to manually hit refresh, for any reason"; `wb server restart`, which wb update runs). Once for
  // each (`to`, kept in sessionStorage): the page it loads is that one, so it never loops. At most once
  // every RELOAD_GAP_MS, a sooner one waiting out the gap: dropped, as the once-a-minute limit dropped
  // it, an update writing its files one by one left the page on the first files' build for good. And
  // never under a form of a view being filled in (Settings' role forms), whose values live only on the
  // page: it waits while a field of one has the focus, and EDIT_HOLD_MS after its last edit, as a form's
  // choices and selects take the focus from its text (the review, 2026-12-04). The chat box's draft and
  // the outbox are in localStorage.
  const RELOAD_GAP_MS = 15000, EDIT_HOLD_MS = 60000, RELOADED = 'wb-chat-reloaded'
  let reloadTimer = 0, editedAt = 0
  const edited = (e: Event) => {
    const el = e.target instanceof Element ? e.target : null
    if (el?.closest('[data-field]')) editedAt = Date.now()  // a form's field: its text, choice, select or file
  }
  for (const k of ['input', 'change', 'click']) document.addEventListener(k, edited, true)
  function typingInAView() {
    if (Date.now() - editedAt < EDIT_HOLD_MS) return true
    const el = document.activeElement as HTMLInputElement | null
    if (!el || el.id === 'input') return false
    return el.tagName === 'TEXTAREA' || el.tagName === 'SELECT' || el.isContentEditable
      || (el.tagName === 'INPUT' && !['checkbox', 'radio', 'button', 'submit', 'range', 'file', 'color'].includes(el.type))
  }
  function reloadOnce(to: string) {
    let last: { to?: string, at?: number } = {}
    try { last = JSON.parse(sessionStorage.getItem(RELOADED) || '{}') || {} } catch {}
    if (last.to === to) return false  // this page is the reload for it: carry on, taking it
    const go = () => {
      reloadTimer = 0
      if (typingInAView()) { reloadTimer = setTimeout(go, 5000); return false }
      try { sessionStorage.setItem(RELOADED, JSON.stringify({ to, at: Date.now() })) } catch {}
      location.reload()
      return true
    }
    clearTimeout(reloadTimer); reloadTimer = 0
    const wait = (Number(last.at) || 0) + RELOAD_GAP_MS - Date.now()
    if (wait > 0) { reloadTimer = setTimeout(go, wait); return false }  // carry on until then
    return go()
  }
  async function post(path: string, body: unknown): Promise<Posted> {  // a POST that gives up after POST_MS silent, so a dead line can't hold it
    const ctrl = new AbortController()
    let timer = 0
    const pet = () => { clearTimeout(timer); timer = setTimeout(() => ctrl.abort(), POST_MS) }
    pet()
    try {
      const r = await keyedFetch(path, { method: 'POST', cache: 'no-store', signal: ctrl.signal,
        headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      // the body is read under the timer too: cleared at the headers, a reply whose body stalled
      // (a phone changing networks between the two) held flush, and every later send, for as long
      // as TCP took to give up (#935). But re-armed at each chunk, as an upload's STALL_MS is: one
      // deadline for the whole body cut off a reply's snapshot on a slow link every time, so a
      // held message, which only its reply clears, stayed in the box for good (the review of #935)
      let text = ''
      if (r.body) {
        const reader = r.body.getReader(), dec = new TextDecoder()
        ctrl.signal.addEventListener('abort', () => { reader.cancel().catch(() => {}) }, { once: true })
        for (;;) {
          pet()
          const { value, done } = await reader.read()
          if (done) break
          text += dec.decode(value, { stream: true })
        }
        // a cancelled read can end as done rather than throw: half a reply is no reply
        if (ctrl.signal.aborted) throw new DOMException('the reply stalled', 'AbortError')
        text += dec.decode()
      } else text = await r.text()
      return { ok: r.ok, status: r.status, headers: r.headers, json: async () => JSON.parse(text) }
    } finally { clearTimeout(timer) }
  }
  // "try again later", from whatever is in front of the chat (a proxy, a tunnel): never a refusal,
  // for an upload or a send (#936)
  const transient = (status: number) => status === 408 || status === 425 || status === 429
  // a Retry-After (seconds or a date) in ms, held under BACKOFF's last step; 0 when it says nothing
  function retryAfter(r: { headers?: Headers }) {
    const v = (r.headers && r.headers.get('Retry-After')) || ''
    const ms = /^\d+$/.test(v.trim()) ? Number(v) * 1000 : Date.parse(v) - Date.now()
    return ms > 0 ? Math.min(ms, BACKOFF[BACKOFF.length - 1]) : 0
  }
  async function connect() {
    if (conn || !keyed() || document.hidden) return
    clearTimeout(retryTimer)
    const ctrl = new AbortController(); conn = ctrl
    lastRx = Date.now()  // the watchdog judges this dial from now, not from the last line's silence
    const dialTimer = setTimeout(() => ctrl.abort(), CONNECT_MS)
    if (failures) banner(t('Reconnecting…'))
    try {
      const r = await keyedFetch('/api/stream?' + PROFILES, { signal: ctrl.signal, cache: 'no-store' })
      clearTimeout(dialTimer)
      if (r.status === 401) { conn = null; refused(); return }
      if (!r.ok || !r.body) throw new Error('HTTP ' + r.status)
      const reader = r.body.getReader(), dec = new TextDecoder()
      // aborting the fetch alone can leave WebKit's socket open, and the server's stream slot
      // with it: cancel the body too
      ctrl.signal.addEventListener('abort', () => { reader.cancel().catch(() => {}) }, { once: true })
      let buf = ''
      lastRx = Date.now()
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        lastRx = Date.now()
        buf += dec.decode(value, { stream: true })
        let cut
        while ((cut = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, cut); buf = buf.slice(cut + 2)
          let event = 'message', data = ''
          for (const line of block.split('\n')) {
            if (line.startsWith('event:')) event = line.slice(6).trim()
            else if (line.startsWith('data:')) data += (data ? '\n' : '') + line.slice(5).replace(/^ /, '')
          }
          if ((event === 'state' || event === 'patch') && data) {
            try { event === 'state' ? apply(JSON.parse(data)) : applyPatch(JSON.parse(data)) } catch {}
            // a reconnect's whole state, or the first after failures: what changed while the line
            // was down said nothing, and a view opened before the line was up couldn't load (#1412),
            // so the view on screen reads again (the first state's view read at its show)
            const back = failures > 0
            if (failures) { failures = 0; banner('') }
            if (event === 'state' && (dials++ || back)) liveView(VIEWS)
            flush()
          } else if (event === 'changed' && data) {
            try { liveView(JSON.parse(data).topics) } catch {}
          }
        }
      }
    } catch (e) { /* dropped, aborted or refused: retried below */ }
    clearTimeout(dialTimer)
    if (conn === ctrl) { conn = null; retry() }
  }
  function retry() {
    if (document.hidden) return  // the return resyncs
    // offline: still try, slowly, since a phone doesn't always say when it's back online
    const base = online ? BACKOFF[Math.min(failures, BACKOFF.length - 1)] : BACKOFF[BACKOFF.length - 1]
    failures++
    const wait = Math.round(base * (0.8 + Math.random() * 0.4))
    if (!online) banner(t('Offline. Messages will send when the connection is back.'), true)
    else if (failures > 2) banner(t("Can't reach the computer. Trying again in {seconds}s…", { seconds: Math.ceil(wait / 1000) }), true)
    if (reachable && (!online || failures > 2)) { reachable = false; drawPresence() }
    retryTimer = setTimeout(connect, wait)
  }
  const reconnectNow = () => { if (conn) { conn.abort(); conn = null } failures = Math.min(failures, 1); connect() }
  // A silent line counts as a failure (its own retry, backing off): reconnecting at once kept
  // failures at 1, so a server that took the call and never answered left "Reconnecting…" up for
  // ever, never the banner that says the computer can't be reached (2026-11-18)
  setInterval(() => { if (conn && Date.now() - lastRx > DEAD_MS) conn.abort() }, 5000)
  // back on screen (or from the back-forward cache) with a line that's likely dead from the sleep:
  // dial now rather than wait out the watchdog
  // A phone asleep a few seconds after the last ping came back to a line heard from under
  // STALE_MS ago, kept it, and showed nothing until the watchdog gave up on it, 10 to 40 s while
  // the push had already arrived (the owner, 2026-11-20): off screen past AWAY_MS, dial again
  let hiddenAt = 0
  const freshen = () => {
    const away = hiddenAt && Date.now() - hiddenAt > AWAY_MS
    hiddenAt = 0
    if (conn && (away || Date.now() - lastRx > STALE_MS)) reconnectNow()
  }
  // another tab queued, sent or dropped a message: show it, and send it if this tab can
  addEventListener('storage', e => { if (e.key === null || e.key.startsWith(OUT)) { outbox = outItems(); render(); flush(true) } })
  addEventListener('online', () => { online = true; banner(''); reconnectNow(); flush(true); render(); reshowView() })
  addEventListener('offline', () => { online = false; reachable = false; banner(t('Offline. Messages will send when the connection is back.'), true); render() })
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      finishAll()
      hiddenAt = Date.now()
      hiddenTimer = setTimeout(() => { if (document.hidden && conn) { conn.abort(); conn = null } }, HIDDEN_GRACE_MS)
    } else {
      clearTimeout(hiddenTimer)
      unread = 0; drawTitle()
      if (!conn) { failures = 0; connect() } else freshen()
      flush(true)
    }
  })

  const letGo = () => { finishAll(); if (conn) { conn.abort(); conn = null } }
  // the worker's push: news this page hasn't shown, so its line is likely dead
  if ('serviceWorker' in navigator) navigator.serviceWorker.addEventListener('message', e => {
    if (e.data && e.data.kind === 'push' && !document.hidden && keyed()) reconnectNow()
    if (e.data && e.data.kind === 'view') go(e.data.view)   // a notification's click: the thread (#1284)
  })
  const comeBack = () => {
    if (document.hidden || !keyed()) return
    if (!conn) { failures = 0; connect() } else freshen()
    flush(true)
  }
  addEventListener('pagehide', letGo)
  document.addEventListener('freeze', letGo)
  addEventListener('pageshow', comeBack)
  document.addEventListener('resume', comeBack)

  // ---- the phone keyboard: keep the composer above it (iOS ignores dvh for the keyboard) ----
  // As merecatholicity.com's DM composer does it (2026-11-19, the owner: the swipe didn't put the
  // keyboard away, a tap outside didn't either, and once the composer stayed halfway up the app).
  const vv = window.visualViewport
  // Typing in any text field, the composer's or a view's (a Settings box, Studio's How you work): the
  // keyboard up hid the nav only for the composer, so a Settings field's caret sat under the keyboard
  // behind the tab bar (the UX panel's spec, 2026-12-02: "Used for" too)
  const TEXT_INPUTS = new Set(['text', 'search', 'number', 'email', 'url', 'tel', 'password', ''])
  const isTextField = (e: Element | null): e is HTMLElement => !!e && (e === input || e.tagName === 'TEXTAREA'
    || e.tagName === 'INPUT' && TEXT_INPUTS.has((e as HTMLInputElement).type)) && !!e.closest('.view, .sd-sheet')
  const typing = () => isTextField(document.activeElement)
  let kbOpen = false
  // The page's height with no keyboard: the tallest seen at this width. Android's Chrome, under the
  // page's interactive-widget=resizes-content, shrinks innerHeight with the keyboard as well as the
  // visual viewport, so their difference never said it was up and the nav stayed over it (#1414,
  // 2026-11-25). Only while typing on a touch screen: a desktop window made shorter isn't a keyboard
  let full = innerHeight, fullW = innerWidth
  let fitBox = 0  // the thread's box at the last fit that saw it (another view shown: no box)
  function fit() {
    if (!vv) return
    if (innerWidth !== fullW) { full = innerHeight; fullW = innerWidth }   // turned: another height
    full = Math.max(full, innerHeight)
    kbOpen = innerHeight - vv.height > 120     // a keyboard is tall; a toolbar showing is not
      || (touch && typing() && full - vv.height > 120)
    if (kbOpen) {
      // the body is the visible part of the page: pageTop counts iOS's own scroll of the document
      // on focus as well as the visual viewport's, where offsetTop alone left the composer
      // stranded mid-screen once that scroll outlived the keyboard
      document.body.style.height = vv.height + 'px'
      document.body.style.transform = vv.pageTop ? `translateY(${vv.pageTop}px)` : ''
    } else {
      document.body.style.height = document.body.style.transform = ''
      if (scrollX || scrollY) scrollTo(0, 0)    // the page never scrolls: its thread does
    }
    if (document.body.classList.contains('kb-open') !== kbOpen) { document.body.classList.toggle('kb-open', kbOpen); drawTasks() }
    // The thread is put at its end again only when this fit left its box shorter (the keyboard stood
    // over its newest lines): one as tall or taller hides nothing. Put there at every fit, a thread
    // a little short of its end (under 60 px: still following) moved under a button being pressed in
    // it: the press takes the focus from the box, the page fits again at once, and the release
    // landed on what had been under the button, so its click was lost. Playwright scrolls a thread
    // so to reach a shortlist's Keep where its top row is cut: WebKit's iPhone, the thread 56 px
    // shorter with no session listening (CI's browsers, 2026-12-07)
    const box = scroller.clientHeight
    if (box) { if (box < fitBox) toEnd(); fitBox = box }
  }
  // the keyboard takes ~300 ms to stand or fall, and iOS scrolls the page after it has: fit again
  // on a ladder, and once more when it all settles
  let ladder: number[] = []
  const settle = () => { ladder.forEach(clearTimeout); ladder = [0, 120, 300, 520, 800, 1200].map(ms => setTimeout(fit, ms)) }
  if (vv) {
    vv.addEventListener('resize', fit)
    vv.addEventListener('scroll', fit)
    addEventListener('scroll', fit, { passive: true })
    document.addEventListener('focusin', e => { if (isTextField(e.target as Element)) settle() })
    document.addEventListener('focusout', e => { if (isTextField(e.target as Element)) settle() })
    addEventListener('orientationchange', settle)
  }
  // with the keyboard up: a downward swipe outside the composer puts it away, and so does a tap
  // that lands on nothing that takes one. Measured on the screen: iOS pans the page with the
  // finger, so clientY barely moved and the swipe never counted
  const TAPPABLE = 'button, a, input, textarea, select, label, summary, [contenteditable], [role=button], .composer'
  const unfocus = () => { const a = document.activeElement; if (isTextField(a)) a.blur() }
  let touch0: { y: number; x: number; at: number; target: EventTarget | null; moved?: boolean } | null = null
  document.addEventListener('touchstart', e => {
    const t = e.touches[0]
    // never inside Studio's editor sheet: a swipe down there scrolls the text being written
    touch0 = typing() && e.touches.length === 1 && !(e.target as Element).closest('.composer, .sd-sheet')
      ? { y: t.screenY, x: t.screenX, at: Date.now(), target: e.target } : null
  }, { passive: true })
  document.addEventListener('touchmove', e => {
    const t = e.touches[0]
    if (!touch0 || !t) return
    // the swipe puts away only the composer's keyboard: a view's number box saves on blur, so a
    // scroll while typing $15 saved $1 (the integrated review, 2026-12-02)
    if (t.screenY - touch0.y > 48) { if (document.activeElement === input) input.blur(); touch0 = null }
    else if (Math.abs(t.screenY - touch0.y) > 10 || Math.abs(t.screenX - touch0.x) > 10) touch0.moved = true
  }, { passive: true })
  document.addEventListener('touchend', () => {
    const t = touch0; touch0 = null
    if (t && !t.moved && Date.now() - t.at < 500 && typing() && !(t.target as Element).closest?.(TAPPABLE)) unfocus()
  }, { passive: true })

  // ---- attachments (#623): picked, uploaded once by the id each got when picked, sent by id ----
  // The owner (2026-11-20, from the phone): simple, and never a file uploaded twice by a refresh.
  // The draft's files (wb-chat-files, a conversation's wb-chat-files:<thread>: [{id, name, size, type,
  // mod, state: up|retry|done|refused, why?}]) outlive a reload, their bytes in IndexedDB until the message carrying them lands; before
  // it sends a byte the page asks whether the computer has the id, and the computer stores an id
  // once whatever is sent again (chat.save_upload)
  const FILES = 'wb-chat-files'
  const MiB = 1 << 20
  const STALL_MS = 30000  // an upload with no progress this long is dropped and tried again
  const limits = () => state.uploads || { file: 25 * MiB, message: 50 * MiB, files: 10 }
  const fmtSize = (n: number) => n < 1024 ? n + ' B' : n < MiB ? Math.round(n / 1024) + ' KB' : (n / MiB).toFixed(n < 10 * MiB ? 1 : 0) + ' MB'
  const isPic = (t?: string) => /^image\/(png|jpeg|gif|webp|avif)$/.test(t || '')
  const extOf = (name?: string) => ((/\.([A-Za-z0-9]{1,4})$/.exec(name || '') || [])[1] || 'file')
  const bytes = new Map<string, Blob>()  // id → the picked File, while this page holds it
  const db = (() => {      // the bytes across a reload; where IndexedDB is missing, memory alone
    let opened: Promise<IDBDatabase> | null = null
    const open = () => opened || (opened = new Promise<IDBDatabase>((res, rej) => {
      const r = indexedDB.open('wb-chat', 1)
      r.onupgradeneeded = () => r.result.createObjectStore('files')
      r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error)
    }))
    const run = async (mode: IDBTransactionMode, fn: (s: IDBObjectStore) => IDBRequest) => {
      const t = (await open()).transaction('files', mode), req = fn(t.objectStore('files'))
      return new Promise<any>((res, rej) => { t.oncomplete = () => res(req.result); t.onerror = t.onabort = () => rej(t.error) })
    }
    return {
      put: (k: string, v: Blob) => run('readwrite', s => s.put(v, k)).catch(() => {}),
      get: (k: string) => run('readonly', s => s.get(k)).catch(() => undefined),
      del: (k: string) => run('readwrite', s => s.delete(k)).catch(() => {}),
    }
  })()
  // Saved under the conversation the tab shows (#1793, 2026-12-04): one list for every tab, synced
  // on each change, sent a file picked in Alpha's tab with the message typed in Beta's. Tabs on one
  // conversation share its list; a tab that moves to another takes along the files it picked itself
  // (trayTo), as the box keeps its words, and leaves the rest. It took the whole shared list: a
  // second tab on Alpha, its tray synced from the first's pick, moved to Beta, emptied Alpha's tray
  // and sent the file with Beta's message (the review of #1793, 2026-12-04). Read at the address's
  // first view (setView), never before. A conversation's list is kept only while its conversation
  // can take a message (listed and live, the server's word, `trayThread`); else its files go to
  // All's (`rehome`), as the one list kept them: a file picked from a tab since closed (or, while
  // `picked` was memory alone, before a reload) sat under Alpha's key once the list went (Beta's
  // terminal exited), no view read it, and Alpha's next message went without it (the second
  // review of #1793, 2026-12-04)
  const trayThread = () => !live ? thView : liveThread(openThread()) ? thView : ''
  const filesKey = () => { const t = trayThread(); return t ? FILES + ':' + t : FILES }
  const loadFiles = (k: string): DraftFile[] => (load(k, []) || []).filter((d: DraftFile) => d && d.id)
  const saveFiles = (k: string, list: DraftFile[]): boolean => { if (list.length) return save(k, list); try { localStorage.removeItem(k) } catch {} return true }
  let draftKey = '', draft: DraftFile[] = []
  // the ids this tab put in a tray (picked, or an unsent message's taken back), in sessionStorage:
  // this tab's alone, and kept across its reload. In memory only, a reload emptied it, so this
  // tab's own file whose bytes were gone read as another tab's, waited for (the second review of
  // #1793's flake fix, 2026-12-05). An id leaves it when its file leaves the tray (unpick,
  // clearTray, GONE): kept, a tab that sent a file still claimed it after another tab took the
  // message back with Edit, and a conversation switch left it in two trays (the same review)
  // A duplicated tab copies sessionStorage, so it claimed the original's picks and took them to
  // its own conversation (the fourth review): each tab has an id kept beside them, and a tab that
  // finds its id answered by a live tab (BroadcastChannel) is a copy, and starts with none
  const PICKED = 'wb-chat-picked'
  const tabId = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2))
  const picked = (() => {
    let have: any = {}
    try { have = JSON.parse(sessionStorage.getItem(PICKED) || '{}') } catch {}
    let tab = typeof have.tab === 'string' ? have.tab : ''
    const set = new Set<string>(Array.isArray(have.ids) ? have.ids.filter((x: unknown) => typeof x === 'string') : [])
    const asked = tab
    if (!tab) tab = tabId()
    const keep = () => { try { sessionStorage.setItem(PICKED, JSON.stringify({ tab, ids: [...set] })) } catch {} }
    keep()
    try {
      const ch = new BroadcastChannel('wb-chat-tabs')
      ch.onmessage = e => {
        const m = e.data || {}
        if (m.ask === tab && m.from !== tab) ch.postMessage({ have: tab })
        else if (asked && m.have === asked && tab === asked) { tab = tabId(); set.clear(); keep() }  // a copy: the original answered
      }
      if (asked) ch.postMessage({ ask: asked, from: '' })
    } catch {}
    return {
      tab: () => tab,
      has: (id: string) => set.has(id),
      add: (id: string) => { set.add(id); keep() },
      drop: (ids: Iterable<string>) => { let n = 0; for (const id of ids) if (set.delete(id)) n++; if (n) keep() },
    }
  })()
  let strays = false
  // out: the files this tab just sent or removed, gone from every list. While strays, a refused
  // move's copy in the old list too: left there, with its mark dropped or skipped on a full
  // storage, it came back in that conversation's tray (the ninth review)
  const keepDraft = (out: string[] = []): boolean => {
    if (!draftKey) return true
    const ok = saveFiles(draftKey, draft)
    if (!ok && out.length) {  // refused (a file of this tab's own the list lacks made it longer): the stored list without them, a shrink that fits (the eleventh review)
      const l = loadFiles(draftKey), set = new Set(out)
      if (l.some(d => set.has(d.id))) saveFiles(draftKey, l.filter(d => !set.has(d.id)))
    }
    // this tab's picks, wherever a refused move or a rehome left them: here alone now, once this
    // list holds them. The ids sent or removed go even when it doesn't: a shrink fits, and kept for
    // a later save they were forgotten, the file back in the old list (the tenth review)
    // the ids sent or removed leave every other list too, whatever strays: a held send's tab
    // moved on before it landed, and the file stayed in the list it was sent from (the twelfth review)
    if ((strays && ok) || out.length) {
      const mine = new Set(ok && strays ? draft.filter(d => picked.has(d.id)).map(d => d.id) : []), drop = new Set([...mine, ...out]), lists: string[] = []
      try {
        for (let i = 0; i < localStorage.length; i++) {
          const k = localStorage.key(i)
          if (k && k !== draftKey && (k === FILES || k.startsWith(FILES + ':'))) lists.push(k)
        }
      } catch { return ok }
      let all = true
      for (const k of lists) {
        const l = loadFiles(k), ids = l.filter(d => mine.has(d.id)).map(d => d.id)
        if (!l.some(d => drop.has(d.id))) continue
        markLeft(k, ids)
        all = saveFiles(k, l.filter(d => !drop.has(d.id))) && all
      }
      if (ok && strays) strays = !all
    }
    return ok
  }
  // Marks, for every tab: GONE, {id, at, key?}, a day's worth, at most 500. Without a key: a file
  // removed (✕) or sent, gone from every list. With one: a file a tab took along to another
  // conversation (trayTo, rehome), gone from that list alone. Without them a file missing from
  // the stored list could be one another tab removed, sent or moved, or only a read older than
  // that tab's write, and a tab with an older list wrote it back: a removed file went with the
  // next message, a sent one twice (the review of #1793's flake fix, 2026-12-05), a moved one sat
  // in two conversations' trays (the third review). A storage too full for a new mark drops moves'
  // marks first (no tab writes a moved file back into the list it left), then removals and sends
  // older than an hour (dropped younger, a frozen tab woke and wrote back a file already sent: the
  // seventh review), and past that the new mark is not kept: the list is still written without the
  // file. Marks once kept in a tab's memory instead outlived other tabs' Edit and rehome, and set
  // off loops and losses in the fourth, fifth and sixth reviews
  type Mark = { id: string, at: number, key?: string, owner?: string }
  const GONE = FILES + '-gone', GONE_MS = 86400000
  const fresh = (l: Mark[]) => { const now = Date.now(); return l.filter(g => g && typeof g.id === 'string' && now - g.at < GONE_MS) }
  // owner: a file put back in a tray by Edit, gone from every other tab's picks but no list: the
  // tab that sent it, frozen meanwhile, still held it and wrote it into its own conversation's list
  // once the unmark erased the only mark it would have read (the twelfth review)
  const goneFrom = (key?: string) => new Set(fresh(load(GONE, []) || [])
    .filter(g => (!g.key && !g.owner) || g.key === key).map(g => g.id))  // key undefined: the marks of every list alone
  const pickGone = () => new Set(fresh(load(GONE, []) || [])
    .filter(g => (!g.key && !g.owner) || (g.owner && g.owner !== picked.tab())).map(g => g.id))
  const putMarks = (l: Mark[]) => { if (l.length) return save(GONE, l); try { localStorage.removeItem(GONE) } catch {} return true }
  const KEEP_MS = 3600000
  function addMarks(add: Mark[]): boolean {
    const stored = fresh(load(GONE, []) || []), young = (g: Mark) => Date.now() - g.at < KEEP_MS
    for (const keep of [stored, stored.filter(g => !g.key), stored.filter(g => !g.key && young(g))])
      if (putMarks([...keep, ...add].slice(-500))) return true
    return false
  }
  function dropMarks(hit: (g: Mark) => boolean) {  // the stored list alone, smaller: it fits where an addition wouldn't
    const stored = load(GONE, []) || []
    if (stored.some(hit)) putMarks(fresh(stored.filter((g: Mark) => !hit(g))).slice(-500))
  }
  const markGone = (ids: string[]) => addMarks(ids.map(id => ({ id, at: Date.now() })))
  const unmark = (ids: string[]) => { const d = new Set(ids); dropMarks(g => d.has(g.id)) }  // an unsent message taken back (Edit): its files in a tray again
  const markLeft = (key: string, ids: string[]) => { if (ids.length) addMarks(ids.map(id => ({ id, at: Date.now(), key }))) }
  const unmarkLeft = (key: string, ids: string[]) => { const d = new Set(ids); dropMarks(g => g.key === key && d.has(g.id)) }  // taken back to a list it left
  // Before each change and on each storage event: the stored list, with this tab's own picks the
  // read lacks (one older than this tab's write) unless marked gone from it. A chip this tab
  // finished is never set back: done; refused, when this tab picked it (a storage too full to save
  // the refusal had it uploaded again: the second review). A file this tab picked and still holds
  // the bytes of keeps uploading whatever refusal another tab without them stored, and that tab's
  // refusal gives way to the picker's state. An upload that finished in one tab saved its older
  // list over a file just picked in another, and that file left the tray (the #1793 browser
  // check's flake, seen three times, 2026-12-04). True when it kept one of this tab's the stored
  // list lacks, or dropped one marked gone: it is written back then.
  const syncDraft = (): boolean => {
    if (!draftKey) return false
    const stored = loadFiles(draftKey), gone = goneFrom(draftKey)
    picked.drop([...pickGone()])
    const next = stored.filter(x => !gone.has(x.id)).map(x => {
      const mine = draft.find(d => d.id === x.id)
      if (!mine || x.state === 'done') return x
      if (mine.state === 'done') return mine
      if (mine.state === 'refused') return x.state === 'refused' || !picked.has(x.id) ? x : mine
      if (x.state === 'refused' && picked.has(x.id) && bytes.has(x.id)) return mine  // up or retry here, the bytes in hand
      return x
    })
    const kept = draft.filter(d => picked.has(d.id) && !gone.has(d.id) && !next.some(x => x.id === d.id))
    draft = [...next, ...kept]
    return kept.length > 0 || stored.some(x => gone.has(x.id))
  }
  // every conversation's list whose conversation can't take a message now, into All's: on the
  // server's state, each time the set that can changes (`homes`)
  let homes: string | null = null
  function rehome(): Promise<void>[] {  // the bytes it hands over: a pump waits for them
    const can = (state.threads || []).filter(t => t.live).map(t => FILES + ':' + t.thread), key = can.join('\n')
    if (key === homes) return []
    homes = key
    const lists: string[] = []
    try {
      for (let i = 0; i < localStorage.length; i++) {
        const k = localStorage.key(i)
        if (k && k.startsWith(FILES + ':') && !can.includes(k)) lists.push(k)
      }
    } catch { return [] }
    if (!lists.length) return []
    const left = goneFrom(FILES), all = loadFiles(FILES).filter(d => !left.has(d.id)), from = new Map<string, string[]>()
    const twins: [DraftFile, DraftFile][] = []  // the same file in All's list under another id: one copy (the sixteenth review)
    for (const k of lists) {
      const off = goneFrom(k), moved = loadFiles(k).filter(d => !off.has(d.id))
      from.set(k, moved.map(d => d.id))
      for (const d of moved) {
        if (all.some(x => x.id === d.id)) continue
        const t = twin(all, d)
        if (!t) { all.push(d); continue }
        if (better(d, t)) { all[all.indexOf(t)] = d; twins.push([t, d]) } else twins.push([d, t])
      }
    }
    // All's list saved before the sources are emptied: a storage too full to save it had them
    // emptied and marked, and a tab's own files left every tray (the fourth review)
    const back = all.map(d => d.id)
    unmarkLeft(FILES, back)
    if (!saveFiles(FILES, all)) { homes = null; return [] }  // tried again at the next state
    for (const [k, ids] of from) { markLeft(k, ids); saveFiles(k, []) }  // a tab still showing that list never writes them back
    const waits = twins.map(([d, t]) => { if (picked.has(d.id)) { own([t.id]); picked.drop([d.id]) } return handOver(d.id, t) })
    if (twins.length) markGone(twins.map(([d]) => d.id))
    if (draftKey === FILES) { syncDraft(); drawTray(); armSend(); Promise.all(waits).then(() => pump()) }  // this tab's own write: no storage event here
    return waits
  }
  function trayTo() {
    const waits = live ? rehome() : []  // its hand-overs too: a pump before them refused the kept copy (the seventeenth review)
    const k = filesKey(), was = draftKey
    if (k === was) return
    syncDraft()  // the files it takes along: as they are now, none another tab sent, removed or moved
    const mine = draft.filter(d => picked.has(d.id))
    draftKey = k; draft = []; syncDraft()
    if (was && mine.length) {  // moved here: this tab's own files come along, after what this conversation's list held
      const set = new Set(mine.map(d => d.id)), twins: string[] = [], swapped: [DraftFile, DraftFile][] = []
      // the same file already in this list under another id: that copy is this tab's, one copy, not
      // two (the sixteenth review: merged by id, the message sent it twice)
      for (const d of mine) {
        if (draft.some(x => x.id === d.id)) continue
        const t = twin(draft, d)
        if (!t) draft.push(d)
        else if (better(d, t)) { draft[draft.indexOf(t)] = d; swapped.push([d, t]) }  // the uploaded one kept (the seventeenth review)
        else { twins.push(d.id); own([t.id]); waits.push(handOver(d.id, t)) }
      }
      if (twins.length) {  // gone from the old list too, refused save or not: a shrink fits (the seventeenth review)
        markGone(twins); picked.drop(twins)
        saveFiles(was, loadFiles(was).filter(d => !twins.includes(d.id)))
      }
      const ids = mine.map(d => d.id).filter(id => !twins.includes(id))
      unmarkLeft(k, ids)
      // the new list saved before the old one loses them, as rehome: emptying first left them in no
      // stored list (the fifth review). Refused (a full storage), they stay shown here from this
      // tab's picks and in the old list, and the next save of this tab's list that fits takes them
      // out of every other one (strays). Remembering the move instead lost track of where they were
      // (the seventh review); hiding them here lost the ones no list held (the eighth)
      if (keepDraft()) {
        markLeft(was, ids); saveFiles(was, loadFiles(was).filter(d => !set.has(d.id)))
        if (swapped.length) markGone(swapped.map(([, t]) => t.id))  // only once d is in the stored list
      } else {
        strays = true
        // refused, the twin stays this list's copy: marked gone before the save, it left the other
        // tabs' tray while the stored list never held the one kept (the eighteenth review)
        for (const [d, t] of swapped) { draft[draft.indexOf(d)] = t; own([t.id]); waits.push(handOver(d.id, t)) }
        if (swapped.length) {
          const out = swapped.map(([d]) => d.id)
          markGone(out); picked.drop(out); saveFiles(was, loadFiles(was).filter(d => !out.includes(d.id)))
        }
      }
    }
    drawTray(); armSend(); if (draft.length) Promise.all(waits).then(() => pump())
  }
  const sendable = () => draft.filter(d => d.state !== 'refused')
  function armSend() { sendBtn.disabled = !(input.value.trim() || sendable().length) }

  class Refused extends Error {}
  // A server failure is tried again, but not for good: a full disk or a name it can't save
  // answered 500 or 507 to every try, and each re-sent the whole file (#742). One the server
  // calls `final`, or the SERVER_TRIES-th in a row, is a refusal, its reason on the chip.
  const SERVER_TRIES = 3
  const inflight = new Map<string, Promise<void>>(), progress = new Map<string, number>(), serverFails = new Map<string, number>()
  const ELSEWHERE_MS = 30000  // a file another tab picked this long ago has its bytes stored by now
  function upload(f: WbFile): Promise<void> {  // resolves once the computer has file f ({id, name, size, type})
    if (inflight.has(f.id)) return inflight.get(f.id)!
    const p = (async () => {
      // the check under post()'s deadline: one that never answered (a phone changing networks)
      // held this promise, so pump and flush with it, and every later message sat at Sending…
      // until a reload (#1390, 2026-11-25, as #935 for /api/send). Only its status is read
      const ctrl = new AbortController(), dog = setTimeout(() => ctrl.abort(), POST_MS)
      const r = await keyedFetch('/api/upload/' + encodeURIComponent(f.id), { cache: 'no-store', signal: ctrl.signal })
        .finally(() => clearTimeout(dog))
      if (r.ok) return                                   // already there: not a byte again
      if (r.status === 401) { refused(); throw new Error('key') }
      if (r.status !== 404) throw new Error('HTTP ' + r.status)
      await handing.get(f.id)  // its bytes on their way from a twin: a pump before them refused it (the eighteenth review)
      const blob = bytes.get(f.id) || await db.get(f.id)
      // a file another tab picked under ELSEWHERE_MS ago, its bytes not stored here yet: that tab
      // uploads it, so this one tries again later. It refused at once, while the picking tab was
      // still writing them, and the refusal reached every tab (the #1793 browser check's flake,
      // 2026-12-04). By time, not tries: counted, a reloaded tab's own file whose bytes were gone
      // waited for a connection three times before it said so (the review; `picked` now outlives
      // a reload, so that one is refused at once)
      const at = (f as DraftFile).at, by = (f as DraftFile).by
      if (!blob && !picked.has(f.id) && by !== picked.tab() && at && Date.now() - at < ELSEWHERE_MS) throw new Error('picked in another tab')
      if (!blob) throw new Refused(t('no longer on this device: pick it again'))
      await put(f, blob)
    })().finally(() => inflight.delete(f.id))
    inflight.set(f.id, p)
    return p
  }
  async function put(f: WbFile, blob: Blob) {  // XHR, for its upload progress; fetch has none
    while (token && keying) await keying
    const sent = token, sentProof = proof
    return new Promise((resolve, reject) => {
      const x = new XMLHttpRequest()
      let dog = 0
      const pet = () => { clearTimeout(dog); dog = setTimeout(() => x.abort(), STALL_MS) }
      x.open('PUT', '/api/upload/' + encodeURIComponent(f.id))
      if (sent) x.setRequestHeader('Authorization', 'Bearer ' + sent)
      if (sentProof || sent) x.setRequestHeader(PROOF, sentProof || ASK)
      x.setRequestHeader('Content-Type', f.type || 'application/octet-stream')
      x.setRequestHeader('X-File-Name', encodeURIComponent(f.name))
      x.upload.onprogress = e => { pet(); if (e.lengthComputable) showProgress(f.id, e.loaded / e.total) }
      x.onload = () => {
        clearTimeout(dog)
        tookKey(x.getResponseHeader(PROOF), x.status === 200, sent, sentProof)
        let j: any = {}
        try { j = JSON.parse(x.responseText) } catch {}
        if (x.status === 200) { serverFails.delete(f.id); resolve(j.upload) }
        else if (x.status === 401) { refused(); reject(new Error('key')) }
        else if (j.final || (x.status >= 400 && x.status < 500 && !transient(x.status))) reject(new Refused(j.error ? t(j.error) : t('refused')))
        else if (x.status >= 500) {
          const n = (serverFails.get(f.id) || 0) + 1
          serverFails.set(f.id, n)
          reject(n >= SERVER_TRIES ? new Refused(j.error ? t(j.error) : t('not saved: HTTP {status}', { status: x.status })) : new Error('HTTP ' + x.status))
        } else reject(new Error('HTTP ' + x.status))
      }
      x.onerror = x.onabort = () => { clearTimeout(dog); reject(new Error('network')) }
      pet(); x.send(blob)
    })
  }
  function showProgress(id: string, frac: number) {
    progress.set(id, frac)
    const bar = tray.querySelector<HTMLElement>(`[data-id="${id}"] .bar i`)
    if (bar) bar.style.width = Math.round(frac * 100) + '%'
  }

  // the draft's uploads, one at a time; a network failure waits and tries again, a refusal stays
  let pumpTimer = 0, pumpTries = 0, pumping = false
  async function pump() {
    if (pumping || !keyed()) return
    pumping = true; clearTimeout(pumpTimer)
    let again = false
    for (const d of draft.filter(d => d.state === 'up' || d.state === 'retry')) {
      try { await upload(d); setChip(d.id, { state: 'done' }) }
      catch (e) {
        if (e instanceof Refused) setChip(d.id, { state: 'refused', why: e.message })
        else if ((e as Error).message === 'key') break
        else { again = true; setChip(d.id, { state: 'retry' }) }
      }
    }
    pumping = false
    if (again) pumpTimer = setTimeout(pump, BACKOFF[Math.min(pumpTries++, BACKOFF.length - 1)])
    else pumpTries = 0
  }
  function setChip(id: string, change: Partial<DraftFile>) {
    syncDraft()
    const d = draft.find(x => x.id === id)
    if (!d) { drawTray(); armSend(); return }  // removed or sent meanwhile, here or in another tab
    if (d.state === 'done' && change.state !== 'done') return  // another tab finished its upload meanwhile
    Object.assign(d, change)
    if (d.state !== 'refused') delete d.why
    keepDraft(); drawTray(); armSend()
  }
  function addFiles(list: File[]) {
    syncDraft()
    const lim = limits()
    for (const file of list) {
      const live = claim(file.name, file.size, file.lastModified)  // the same file again
      if (live) { handOver('', live, file); continue }
      const d: DraftFile = { id: newId(), name: file.name || 'pasted', size: file.size, type: file.type || '', mod: file.lastModified || 0, state: 'up', at: Date.now() }
      const ok = sendable(), room = lim.message - ok.reduce((n, x) => n + x.size, 0)
      const why = ok.length >= lim.files ? t('one message takes {n} files: send these first', { n: lim.files })
        : file.size > lim.file ? t('too big: {size}, the limit is {limit}', { size: fmtSize(file.size), limit: fmtSize(lim.file) })
        : file.size > room ? t("over the message's {limit}: send it in the next one", { limit: fmtSize(lim.message) }) : ''
      if (why) Object.assign(d, { state: 'refused', why })
      else { bytes.set(d.id, file); db.put(d.id, file) }
      draft.push(d); picked.add(d.id)
    }
    keepDraft(); drawTray(); armSend(); pump()
  }
  // The same file again (name, size, mod; the outbox keeps mod, so one Edit put back matches too):
  // a live copy is this tab's from now on, adopted with an owner mark, so it is never added twice
  // and another tab's move to another conversation no longer takes it from this tray (the
  // fourteenth and fifteenth reviews: skipped for another tab's copy, the file left with that tab;
  // counted only among this tab's picks, a copy from a closed tab went twice). A refused copy this
  // tab picked is replaced when no live one is there: kept, its 'pick it again' did nothing (the twelfth)
  function own(ids: string[]) {  // a tab's claim on files: older claims on them go
    const set = new Set(ids)
    dropMarks(g => set.has(g.id) && !!g.owner)
    addMarks(ids.map(id => ({ id, at: Date.now(), owner: picked.tab() })))
    for (const id of ids) picked.add(id)
  }
  // of two copies of one file, the moved one is kept over the one in the list only when it is uploaded
  // (or has its bytes here) and the other isn't: kept the other way, an uploaded file was discarded
  // for one this tab couldn't upload (the seventeenth review). A refused one never: its bytes stay,
  // and it was kept over a twin still uploading (the eighteenth)
  const ready = (d: DraftFile) => d.state === 'done' || (d.state !== 'refused' && bytes.has(d.id))
  const better = (d: DraftFile, t: DraftFile) => ready(d) && !ready(t)
  const twin = (list: DraftFile[], f: { id: string, name: string, size: number, mod?: number }) =>
    f.mod ? list.find(d => d.id !== f.id && d.state !== 'refused' && d.name === f.name && d.size === f.size && d.mod === f.mod) : undefined
  // the bytes of one id given to its twin, unless that one is uploaded or has its own here: an
  // adopted copy whose picking tab never stored them was refused at once (the sixteenth review)
  function handOver(from: string, to: DraftFile, have?: Blob): Promise<void> {
    const drop = () => { if (from !== to.id) { db.del(from); bytes.delete(from) } }
    if (to.state === 'done' || bytes.has(to.id)) { drop(); return Promise.resolve() }
    const put = (b: Blob | undefined) => { if (b && !bytes.has(to.id)) { bytes.set(to.id, b); db.put(to.id, b) } drop() }
    const b = have || bytes.get(from)
    if (b) { put(b); return Promise.resolve() }
    const p = db.get(from).then(put)
    handing.set(to.id, p)
    p.finally(() => { if (handing.get(to.id) === p) handing.delete(to.id) })
    return p
  }
  const handing = new Map<string, Promise<void>>()  // hand-overs reading IndexedDB, by the id they give to
  function claim(name: string, size: number, mod: number): DraftFile | null {
    const same = draft.filter(d => d.name === name && d.size === size && d.mod === mod), live = same.find(d => d.state !== 'refused')
    if (live) { if (!picked.has(live.id)) own([live.id]); return live }
    for (const d of same) if (picked.has(d.id)) unpick(d.id)
    return null
  }
  // A mark a full storage refused is tried again once the list is written without the file, in
  // the room that shrink made: skipped, a tab that still held the file (its pick, in memory) wrote
  // it back, and it went twice (the tenth review)
  function unpick(id: string) {
    const marked = markGone([id]); picked.drop([id]); syncDraft()
    draft = draft.filter(d => d.id !== id)
    keepDraft([id]); if (!marked) markGone([id])
    db.del(id); bytes.delete(id); drawTray(); armSend(); sweepSoon()
  }
  const forgetFiles = (o?: { files?: WbFile[] } | null) => { for (const f of (o && o.files) || []) { db.del(f.id); bytes.delete(f.id) } }

  // the tray: one chip a file above the box, a thumbnail or the file's kind, its name, its size or
  // why it can't go, and ✕
  const tray = $('tray')
  function drawTray() {
    tray.hidden = !draft.length
    tray.replaceChildren(...draft.map(d => {
      const el = document.createElement('div'); el.className = 'att ' + d.state; el.dataset.id = d.id
      el.append(fileFace(d), fileText(d, d.state === 'refused' ? d.why
        : d.state === 'retry' ? fmtSize(d.size) + ' · ' + t('waiting for the connection')
        : d.state === 'up' ? fmtSize(d.size) + ' · ' + t('uploading') : fmtSize(d.size)))
      if (d.state === 'up' || d.state === 'retry') {
        const bar = document.createElement('span'), i = document.createElement('i')
        bar.className = 'bar'; i.style.width = Math.round((progress.get(d.id) || 0) * 100) + '%'; bar.append(i); el.append(bar)
      }
      const x = document.createElement('button'); x.type = 'button'; x.className = 'x'; x.textContent = '✕'
      x.setAttribute('aria-label', t('Remove {name}', { name: d.name })); x.onclick = () => unpick(d.id)
      el.append(x)
      return el
    }))
  }
  function fileFace(f: Partial<WbFile>) {
    if (isPic(f.type)) {
      const img = document.createElement('img'); img.className = 'face'; img.alt = ''
      fileURL(f.id!).then(u => { img.src = u }).catch(() => {})
      return img
    }
    return span('face kind', extOf(f.name))
  }
  function fileText(f: { name: string }, line?: string) {
    const nm = document.createElement('span'); nm.className = 'nm'
    nm.append(span('', f.name), span('', line))
    return nm
  }
  // a file's bytes as a blob URL: this page's own, else IndexedDB's, else the computer's (behind the key)
  const urls = new Map<string, Promise<string>>()
  // An object URL keeps its blob alive until revoked: four photos picked and removed held four
  // full-size blobs until the page closed (#746). Each render and removal lets go of every URL no
  // chip, thread row or open viewer names, in a microtask: render runs before `urls` exists.
  function sweepSoon() {
    if (sweeping) return
    sweeping = true
    queueMicrotask(() => {
      sweeping = false
      const used = new Set(draft.map(d => d.id))
      for (const m of items()) for (const f of m.files || []) used.add(f.id)
      if (viewing) used.add(viewing)
      for (const [id, p] of urls) {
        if (used.has(id)) continue
        urls.delete(id)
        p.then(u => URL.revokeObjectURL(u), () => {})
      }
    })
  }
  // `mine`: only bytes this browser holds; the computer's are left for later (LATER)
  const LATER = new Error('later')
  function fileURL(id: string, mine?: boolean): Promise<string> {
    if (!urls.has(id)) {
      urls.set(id, (async () => {
        let b = bytes.get(id) || await db.get(id)
        if (!b) {
          if (mine) throw LATER
          // the browser's cache may answer: an upload never changes, so the server lets it keep one
          // (every photo in the thread was fetched whole again on every load, #754)
          const r = await keyedFetch('/api/file/' + encodeURIComponent(id))
          if (!r.ok) throw new Error('HTTP ' + r.status)
          b = await r.blob()
        }
        return URL.createObjectURL(b)
      })().catch(e => { urls.delete(id); throw e }))
    }
    return urls.get(id)!
  }
  // A thumbnail is fetched once it scrolls near the view, not every photo in the thread at once (#754)
  // (made on first use: a thread restored at load renders before this line has run).
  // Until the server's thread is in, a thumbnail near the view loads only from this browser's own
  // bytes: the thread saved at the last visit showed a photo near its end for a frame, and it was
  // fetched whole, though the newer messages then put it far above the view (CI, 2026-11-24). One
  // left for later is looked at again once the server's thread is drawn (`nearAgain`), or at once
  // when that thread came while this browser's own store was still being asked.
  // An entry is measured at a frame and delivered as a later task, so a render can come between:
  // the saved thread's photo, measured near its end, was delivered after the server's thread had
  // put it far above and fetched whole (CI, 2026-11-24, #1223). One measured before the last
  // render is observed afresh, to be judged where that render put it.
  function whenNear(el: HTMLElement, load: () => unknown) {
    if (!('IntersectionObserver' in window)) return load()
    nearView = nearView || new IntersectionObserver(es => {
      for (const e of es) {
        if (!e.isIntersecting) continue
        nearView!.unobserve(e.target)
        if (e.time < drawnAt) nearView!.observe(e.target)
        else (e.target as Near).wbLoad()
      }
    }, { root: document.querySelector('main'), rootMargin: '600px 0px' })
    ;(el as Near).wbLoad = load; nearView.observe(el)
  }
  function nearAgain() {  // observed afresh: each is judged where the server's thread put it
    for (const el of nearLater) { nearLater.delete(el); if (el.isConnected) { nearView!.unobserve(el); nearView!.observe(el) } }
  }
  // in the thread: images as thumbnails (a tap shows one whole), other files as name and size
  function makeFiles(files: WbFile[]) {
    const box = document.createElement('div'); box.className = 'files'
    for (const f of files) {
      const b = document.createElement('button'); b.type = 'button'
      if (isPic(f.type)) {
        b.className = 'pic'; b.setAttribute('aria-label', t('Show {name}', { name: f.name }))
        const img = document.createElement('img'); img.alt = f.name; b.append(img)
        whenNear(b, () => fileURL(f.id, !live).then(u => { img.src = u }).catch(e => { if (e === LATER) { nearLater.add(b); if (live) nearAgain(); return } img.remove(); b.className = 'doc'; b.append(fileFace({ name: f.name }), fileText(f, t('no longer on the computer'))) }))
        b.onclick = () => { if (b.className === 'pic') view(f) }
      } else {
        b.className = 'doc'; b.setAttribute('aria-label', t('Save {name}', { name: f.name }))
        b.append(fileFace(f), fileText(f, fmtSize(f.size)))
        b.onclick = () => fileURL(f.id).then(u => { const a = document.createElement('a'); a.href = u; a.download = f.name; a.click() }).catch(() => {})
      }
      box.append(b)
    }
    return box
  }
  function view(f: WbFile) {
    const v = document.createElement('div'); v.className = 'viewer'; v.setAttribute('role', 'dialog'); v.setAttribute('aria-label', f.name)
    const img = document.createElement('img'); img.alt = f.name; v.append(img)
    viewing = f.id
    fileURL(f.id).then(u => { img.src = u }).catch(() => v.remove())
    const esc = (e: KeyboardEvent) => { if (e.key === 'Escape') close() }
    const close = () => { v.remove(); removeEventListener('keydown', esc); if (viewing === f.id) viewing = null; sweepSoon() }
    v.onclick = close; addEventListener('keydown', esc)
    document.body.append(v)
  }
  // picked with the button, pasted into the box, or dropped on the page
  $('attach').onclick = () => $('pick').click()
  $('pick').onchange = e => { addFiles([...(e.target as HTMLInputElement).files!]); (e.target as HTMLInputElement).value = '' }
  input.addEventListener('paste', e => {
    const fs = [...((e.clipboardData && e.clipboardData.files) || [])]
    if (fs.length) { e.preventDefault(); addFiles(fs) }
  })
  const dragsFiles = (e: DragEvent) => [...((e.dataTransfer && e.dataTransfer.types) || [])].includes('Files')
  document.addEventListener('dragover', e => { if (dragsFiles(e)) { e.preventDefault(); document.body.classList.add('dropping') } })
  document.addEventListener('dragleave', e => { if (!e.relatedTarget) document.body.classList.remove('dropping') })
  document.addEventListener('drop', e => {
    document.body.classList.remove('dropping')
    if (dragsFiles(e)) { e.preventDefault(); if (keyed() && !$('composer').hidden) addFiles([...e.dataTransfer!.files]) }
  })
  const resync = () => { if (syncDraft()) keepDraft(); drawTray(); armSend() }  // a write-back: this tab's own pick the other's older list lacked
  addEventListener('storage', e => { if (draftKey && (e.key === draftKey || e.key === GONE || e.key === null)) resync() })
  addEventListener('pageshow', e => { if (draftKey && e.persisted) resync() })  // back from the bfcache: storage events missed

  // ---- dictation (#1203): a voice clip in, its words in the box ----
  // The mic shows only while the computer has a listener (the state's `dictate`). In a secure
  // context (https, or localhost) it records with MediaRecorder: a tap starts, a tap stops; over
  // plain http there is no microphone API, so it opens the phone's recorder or a voice memo
  // (accept="audio/*" capture). The clip is uploaded as an attachment is (by its id, once), and
  // POST /api/transcribe/<id> answers its words, added to the box for the user to edit and send:
  // Claude only ever gets the text. Clips waiting for their words (wb-chat-dictate, the bytes in
  // IndexedDB beside the draft's) outlive a reload; the computer keeps each one's words, so a
  // retry never transcribes twice. A GPU listener gives way to a running task at once (409), a url
  // listener's server can be down a moment (503 `retry`), and a proxy in front of the chat answers
  // 5xx while it restarts: the clip is kept and asked for again with backoff, the mic saying what
  // it waits for. A 409 dropped the clip, so once the task let the GPU go the user had to say it
  // all again (#1203); only the listener's own 502 (it ran and failed) and a 4xx drop it.
  const DICTATE = 'wb-chat-dictate'
  const RECORD_MS = 5 * 60 * 1000  // a clip stops by itself at five minutes
  const mic = $('mic')
  let clips: WbFile[] = (load(DICTATE, []) || []).filter((d: WbFile) => d && d.id), rec: MediaRecorder | null = null, recTimer = 0
  let hearing = false, hearTimer = 0, hearTries = 0, hearAt = 0
  let waiting = ''  // what the clips wait for: 'gpu' (a task's), 'listener' (not answering), or ''
  const canRecord = () => window.isSecureContext && !!(navigator.mediaDevices && navigator.mediaDevices.getUserMedia) && typeof MediaRecorder !== 'undefined'
  function drawMic() {
    const busy = clips.length > 0
    mic.hidden = !keyed() || !(state.dictate || rec || busy)
    mic.classList.toggle('rec', !!rec)
    mic.classList.toggle('busy', !rec && busy)
    const label = rec ? t('Stop recording') : !busy ? t('Dictate')
      : waiting === 'gpu' ? t('Waiting for the GPU…') : waiting ? t('Waiting for the listener…') : t('Transcribing…')
    mic.setAttribute('aria-label', label); mic.title = label
  }
  function note(text: string) {  // a passing word on the banner, cleared unless something else took it
    banner(text, true)
    setTimeout(() => { if (net.textContent === text) banner('') }, 6000)
  }
  function hearClip(blob: Blob, name: string) {
    const lim = limits()
    if (!blob.size) return note(t('That clip was empty.'))
    if (blob.size > lim.file) return note(t('That clip is too big: {size}, the limit is {limit}.', { size: fmtSize(blob.size), limit: fmtSize(lim.file) }))
    const d = { id: newId(), name, type: (blob.type || '').split(';')[0] || 'application/octet-stream', size: blob.size }
    bytes.set(d.id, blob); db.put(d.id, blob)
    clips.push(d); save(DICTATE, clips); drawMic(); hearAll(true)
  }
  function heard(d: WbFile, text?: string) {
    clips = clips.filter(x => x.id !== d.id); save(DICTATE, clips)
    db.del(d.id); bytes.delete(d.id); drawMic()
    if (text === undefined) return
    if (!text.trim()) return note(t('Nothing was heard in that clip.'))
    const box = input.value
    input.value = box.trim() ? box.replace(/\s*$/, ' ') + text.trim() : text.trim()
    save(K.draft, input.value); grow(); armSend()
  }
  // the listener's own verdict on a clip, or something in the way that will pass: a task on the
  // GPU (409), a listener not answering (503 `retry`), a proxy's 5xx (no JSON error from the chat
  // server), a 408/425/429, or a 200 that isn't the chat server's (#934)
  const passing = (r: Response, j: any) => r.status === 409 || transient(r.status) || r.ok
    || (r.status >= 500 && !(r.status === 502 && typeof j.error === 'string'))
  function waitFor(why: string) {
    if (why === waiting) return
    waiting = why
    if (why === 'gpu') note(t('A task has the GPU: the clip waits, and its words come once it is free.'))
    else if (why) note(t("The listener isn't answering: the clip waits, and is tried again."))
  }
  async function hearAll(now?: boolean) {
    // a state's flush comes every few seconds: it asks again only once the backoff is up
    if (hearing || !keyed() || !clips.length || (!now && Date.now() < hearAt)) return
    hearing = true; clearTimeout(hearTimer)
    let again = false, after = 0
    const tried = new Set()
    try {
      for (const d of [...clips]) {
        tried.add(d.id)
        try {
          await upload(d)
          const r = await keyedFetch('/api/transcribe/' + encodeURIComponent(d.id), { method: 'POST', cache: 'no-store',
            headers: { 'Content-Type': 'application/json' }, body: '{}' })
          const j = await r.json().catch(() => ({}))
          if (r.ok && typeof j.text === 'string') { waitFor(''); heard(d, j.text) }
          else if (r.status === 401) { refused(); break }
          else if (passing(r, j)) {
            again = true; after = Math.max(after, retryAfter(r))
            if (r.status === 409) { waitFor('gpu'); break }  // the next clip needs the same GPU
            if (j.retry) waitFor('listener')
          }
          else { heard(d); note(t('Not transcribed: {why}.', { why: j.error ? t(j.error) : 'HTTP ' + r.status })) }
        } catch (e) {
          if (e instanceof Refused) { heard(d); note(t('Not transcribed: {why}.', { why: e.message })) }
          else if ((e as Error).message === 'key') break
          else again = true
        }
      }
    } finally {
      hearing = false
      if (!clips.length) waiting = ''
      drawMic()
      if (again) {
        const ms = Math.max(after, BACKOFF[Math.min(hearTries++, BACKOFF.length - 1)])
        hearAt = Date.now() + ms; hearTimer = setTimeout(() => hearAll(true), ms)
      } else {
        hearTries = 0; hearAt = 0
        if (clips.some(d => !tried.has(d.id))) setTimeout(() => hearAll(true))  // recorded meanwhile
      }
    }
  }
  async function record() {
    let stream: MediaStream
    try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }) }
    catch (e) { return note(t("The microphone isn't allowed here ({why}): the keyboard's dictation works too.", { why: (e as Error).name || e })) }
    const kind = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/ogg;codecs=opus', 'audio/webm']
      .find(t => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(t))
    let r: MediaRecorder
    try { r = new MediaRecorder(stream, kind ? { mimeType: kind } : undefined) }
    catch (e) { stream.getTracks().forEach(x => x.stop()); return note(t("This browser can't record ({why}).", { why: (e as Error).name || e })) }
    const chunks: Blob[] = []
    r.ondataavailable = e => { if (e.data && e.data.size) chunks.push(e.data) }
    r.onstop = () => {
      clearTimeout(recTimer); stream.getTracks().forEach(t => t.stop())
      rec = null; drawMic()
      const type = r.mimeType || kind || 'audio/webm'
      const ext = /mp4/.test(type) ? 'm4a' : /ogg/.test(type) ? 'ogg' : 'webm'
      hearClip(new Blob(chunks, { type }), `voice-${new Date().toISOString().replace(/[:.]/g, '-')}.${ext}`)
    }
    rec = r; r.start(1000); drawMic()
    recTimer = setTimeout(() => { if (rec === r) r.stop() }, RECORD_MS)
  }
  mic.onclick = () => {
    if (rec) return rec.stop()
    if (canRecord()) record()
    else $('pick-voice').click()
  }
  $('pick-voice').onchange = e => { const f = (e.target as HTMLInputElement).files![0]; (e.target as HTMLInputElement).value = ''; if (f) hearClip(f, f.name || 'voice') }
  addEventListener('storage', e => { if (e.key === DICTATE) { clips = (load(DICTATE, []) || []).filter((d: WbFile) => d && d.id); drawMic() } })

  // ---- sending: the outbox ----
  let flushing = false, flushTimer = 0, flushTries = 0
  async function flush(now?: boolean) {
    if (now) { clearTimeout(flushTimer); flushTries = 0 }
    pump()  // the draft's uploads, on the same occasions
    hearAll(now)  // and the clips waiting for their words (#1203)
    outbox = outItems()  // another tab's too: whichever tab is online sends them all
    if (flushing || !keyed() || !(outbox.length || held)) return
    flushing = true
    let again = false, wait = 0
    // in a finally: a throw from keep, render or apply left `flushing` set, and the page sent
    // nothing more until a reload (#935)
    try { for (const o of [...outbox, ...(held ? [held] : [])]) {
      if (o !== held && (o.error || !load(OUT + o.cid, null))) continue  // refused, or sent by another tab meanwhile
      if (o.wait && !address(o)) { again ||= live; continue }  // where it goes not known yet, or the user picks (#1795)
      let file: WbFile | null = null
      try {  // its files first, each once (#623): a refusal says which file and why
        for (const f of o.files || []) { file = f; await upload(f) }
        file = null
      } catch (e) {
        if ((e as Error).message === 'key') break
        if (!(e instanceof Refused)) { again = true; continue }
        const why = file!.name + ': ' + e.message
        if (o === held) { held = null; banner(t('Not sent: {why}. Your message is still in the box.', { why }), true); continue }
        o.error = why; keep(o); render(); continue
      }
      try {
        const r = await post('/api/send', { text: o.text, cid: o.cid, ...(o.about ? { about: aboutBody(o.about) } : {}),
          ...(o.files ? { files: o.files.map(f => f.id) } : {}), ...(o.thread ? { thread: o.thread } : {}) })
        const j = await r.json().catch(() => ({}))
        // landed: the reply names it. The snapshot alone holds the newest 200, so a retry after
        // a lost reply, 205 messages later, kept its pending bubble for good (#264, the audit of 1.2)
        if (r.ok) {
          // a 200 that doesn't name it isn't the chat server's (a captive portal, a proxy's
          // page, an empty body): for a held message it cleared the box, its only copy, though
          // nothing had reached the server (#934). Tried again; the server ignores a cid it has
          if (!(j.message && j.message.cid === o.cid)) again = true
          else if (o === held) sentHeld()
          else { forgetFiles(o); drop(o.cid) }
          if (j.state) apply(withSandboxed(j.state), { reply: true }); else render()
          continue
        }
        if (r.status === 401) { refused(); break }
        if (transient(r.status)) { again = true; wait = Math.max(wait, retryAfter(r)); continue }
        if (r.status >= 400 && r.status < 500) {
          if (o === held) { held = null; banner(t('Not sent: {why}. Your message is still in the box.', { why: j.error ? t(j.error) : t('refused') }), true); continue }
          o.error = j.error || 'refused'; keep(o); render(); continue
        }
        again = true
      } catch { again = true }
    } } finally {
      flushing = false
      if (again && (held || outbox.some(o => !o.error))) {
        clearTimeout(flushTimer)
        flushTimer = setTimeout(flush, Math.max(wait, BACKOFF[Math.min(flushTries++, BACKOFF.length - 1)]))
      }
    }
  }
  // a message held for the server's first state (WAIT, #1795): addressed once it came, as the box
  // of the view it was typed in (`view`: All's, or a conversation's) would have then, whichever tab
  // sends it; one that can't take a message, or none named, with two or more conversations,
  // the user picks in the tab it was typed in (unless the picker is up already), and Cancel leaves
  // it not sent, a retry asking again. True once it can go. Every tab sends every tab's outbox, and
  // one showing Beta's conversation addressed another's held message by its own view, sending
  // words typed in All to Beta unasked; one on All opened the picker for a message typed elsewhere
  // (the review of #1795, 2026-12-04). Another tab's row offers the choice instead ("choose")
  const picking = () => { const b = document.getElementById('th-pick'); return !!b && !b.hidden }
  const heldTo = (o: Outgoing): string | null => destFor(o.view || '', aboutThread(o.about))
  const settleTo = (o: Outgoing, t: string) => { delete o.wait; delete o.tab; delete o.view; if (t) o.thread = t; if (o !== held) keep(o) }
  const asksHere = (o: Outgoing) => o === held || o.tab === TAB
  function address(o: Outgoing): boolean {
    if (!live) return false
    const to = heldTo(o)
    const settle = (t: string) => settleTo(o, t)
    if (to !== null) { settle(to); return true }
    if (!asksHere(o)) return false
    if (!picking()) askTo(t => { settle(t); render(); flush(true) }, () => {
      if (o === held) { held = null; armSend(); banner('Not sent: no conversation chosen. Your message is still in the box.', true) }
      else { o.error = 'no conversation chosen'; keep(o); render() }
    })
    return false
  }
  const newId = () => (crypto.randomUUID ? crypto.randomUUID() : Date.now().toString(36) + Math.random().toString(36).slice(2))
  function send(to?: string) {
    syncDraft(); drawTray()  // a tab that missed a storage event (back from the bfcache) never sends what another sent or removed
    const text = input.value.trim()
    // mod: Edit's copy matches the same file picked again. at and by (the tab that picked it): a
    // tab's flush waits for the picker's bytes, but never on its own, refused after one check as in
    // the tray (the thirteenth and fourteenth reviews)
    const files = sendable().map(({ id, name, size, type, mod, at }) => ({ id, name, size, type, ...(mod ? { mod } : {}), ...(at ? { at } : {}), ...(picked.has(id) ? { by: picked.tab() } : {}) }))
    if ((!text && !files.length) || !keyed() || held) return
    const dest = to ?? sendTo(aboutThread(about))
    if (dest === null) { askTo(t => send(t)); return }  // from All, with two or more: which one (#1704)
    const o = { cid: newId(), text, ts: now(), ...(about ? { about } : {}), ...(files.length ? { files } : {}), ...toFields(dest) }
    if (!save(OUT + o.cid, o)) {  // not stored, so not cleared: sent from here, kept till it lands
      held = o; sendBtn.disabled = true
      banner(t('Sending…'))
      flush(true)
      return
    }
    outbox = outItems()
    setAbout(null)
    if (!hintGone) { hintGone = true; save(K.hint, true); drawHint() }  // what the chat is for: known now (#1339)
    clearTray(files)
    input.value = ''; save(K.draft, ''); grow(); sendBtn.disabled = true
    render(); toEnd(true); flush(true)
  }
  // a take or image kept from the shortlist: sent as its own message, the box left as it was
  function pick(a: About, to?: string) {
    if (!keyed() || held) return
    const dest = to ?? sendTo(aboutThread(a))  // the shortlist's conversation (#1704)
    if (dest === null) { askTo(t => pick(a, t)); return }
    const o = { cid: newId(), text: a.images ? `Keep ${a.n}: ${a.name}` : `Keep take ${a.n}: ${a.name}`, ts: now(), about: a, ...toFields(dest) }
    if (!save(OUT + o.cid, o)) { held = o; banner(t('Sending…')); flush(true); return }
    outbox = outItems()
    render(); toEnd(true); flush(true)
  }
  // an expired message, sent again as a new one through the outbox (its own cid), with its files:
  // already on the computer, so not a byte again (#623); and what it was about, a pair of
  // screenshots or a kept take: without it Claude got the words with no task or take (#843)
  function resend(m: Msg, cid: string = newId(), to?: string) {
    if (!keyed()) return
    const dest = to ?? sendTo(m.thread || aboutThread(m.about))  // where it went, while that one can take it (#1704)
    if (dest === null) { askTo(t => resend(m, cid, t)); return }
    const files = (m.files || []).map(({ id, name, size, type }) => ({ id, name, size, type }))
    const o = { cid, text: m.text, ts: now(), ...(m.about ? { about: m.about } : {}), ...(files.length ? { files } : {}), ...toFields(dest) }
    if (!save(OUT + o.cid, o)) { banner(t('Not sent: this browser keeps no outbox here. Copy it into the box.'), true); return }
    outbox = outItems()
    render(); toEnd(true); flush(true)
  }
  function sentHeld() {
    if (input.value.trim() === held!.text) { input.value = ''; save(K.draft, ''); grow(); sendBtn.disabled = true }
    if (!isKeep(held!.about)) { setAbout(null); clearTray(held!.files || []) }  // a kept take or image left the box as it was
    held = null; banner('')
  }
  function clearTray(sent: WbFile[]) {  // sent: their bytes stay until the message lands; refused ones go now
    // refused ones this tab picked go too; another tab's stay for it to decide: one refused here
    // for want of bytes the picking tab still held and uploaded was marked gone, its bytes
    // deleted, by a send from another tab (the third review of #1793's flake fix, 2026-12-05)
    const ids = new Set(sent.map(f => f.id)), mine = draft.filter(d => d.state === 'refused' && picked.has(d.id) && !ids.has(d.id))
    for (const d of mine) db.del(d.id)
    const out = [...ids, ...mine.map(d => d.id)], set = new Set(out)
    const marked = markGone(out); picked.drop(out); syncDraft()
    draft = draft.filter(d => !set.has(d.id))
    keepDraft(out); if (!marked) markGone(out)  // as unpick's
    drawTray(); armSend()
  }

  // ---- composer ----
  const touch = matchMedia('(pointer: coarse)').matches
  function grow() { input.style.height = ''; input.style.height = Math.min(input.scrollHeight, innerHeight * 0.38) + 'px' }
  // words a tap puts in the box (a starter or next-step chip, Settings' Ask) go after what it holds,
  // a blank line between, and are saved as the draft: a message typed before the tap was replaced,
  // its saved draft with it (#1563, 2026-11-26, Ask; #958's rule; the chips, #1779, 2026-12-04).
  // A box that already ends with those words is left as it is, so a second tap adds nothing
  function fill(text: string) {
    const typed = input.value.trim()
    if (typed !== text && !typed.endsWith('\n\n' + text)) input.value = typed ? input.value.replace(/\s*$/, '\n\n') + text : text
    save(K.draft, input.value); grow(); armSend(); input.focus()
  }
  input.value = load(K.draft, '')
  // a flow's slash command (#1463 P5): `/` and its first letters list the flows' commands to
  // tap; the message goes as typed, and the driver runs it as that command (SKILL.md)
  const cmds = $('cmds')
  function drawCmds() {
    const m = /^\/([a-z0-9-]*)$/.exec(input.value)
    const hits = m ? (state.commands || []).filter(c => c.command.startsWith(m[1])).slice(0, 6) : []
    cmds.replaceChildren(...hits.map(c => {
      const b = Object.assign(document.createElement('button'), { type: 'button', className: 'cmd' })
      b.append(Object.assign(document.createElement('b'), { textContent: `/${c.command}` }),
        ` ${c.hint} · ${c.description}`)
      b.onclick = () => { input.value = `/${c.command} `; input.focus(); drawCmds(); grow(); armSend(); save(K.draft, input.value) }
      return b
    }))
    cmds.hidden = !hits.length
  }
  input.addEventListener('input', () => { grow(); armSend(); save(K.draft, input.value); drawCmds() })
  input.addEventListener('keydown', e => { if (e.key === 'Enter' && !e.shiftKey && !touch && !e.isComposing) { e.preventDefault(); send() } })
  $('composer').addEventListener('submit', e => { e.preventDefault(); send() })
  armSend(); grow(); drawTray(); drawMic()

  // ---- no key: say how to get one, or take it pasted ----
  function keyless(why: string, forget?: boolean) {
    // kept until a new key is given: a stray refusal must not cost the link (the proof stays stored)
    const kept = forget ? null : { token, proof }
    token = ''; proof = ''
    if (conn) { conn.abort(); conn = null }
    if (kept && (kept.token || kept.proof)) setTimeout(() => { if (!keyed() && document.querySelector('.keyless')) { ({ token, proof } = kept); document.querySelector('.keyless')?.remove(); $('composer').hidden = false; render(); connect() } }, 30000)
    banner('')
    const box = document.createElement('div'); box.className = 'keyless'
    const h = document.createElement('h2'); h.textContent = t('This page needs its key')
    const p = document.createElement('p')
    // one sentence, its command in backticks drawn as code
    const how = t('On the computer, run `wb server url` and open the link it prints here, or paste the link below.')
    p.append(...((why ? why + ' ' : '') + how).split('`').map((part, i) => i % 2 ? Object.assign(document.createElement('code'), { textContent: part }) : part))
    const field = document.createElement('input'); field.placeholder = 'https://…/#token=…'
    field.addEventListener('change', () => {
      const m = field.value.match(/token=([\w-]+)/) || field.value.trim().match(/^([\w-]{20,})$/)
      if (m) { token = m[1]; installing = false; hold(); box.remove(); $('composer').hidden = false; render(); connect(); flush(true); keepKey(); keyManifest() }
    })
    box.append(h, p, field)
    for (const el of nodes.values()) el.remove()
    nodes.clear()
    $('intro').hidden = true
    document.querySelector('.keyless')?.remove()
    thread.append(box)
    $('composer').hidden = true
    drawHint()
    drawPresence()
  }

  // ---- settings: what the gear's sheet held, now cards in the Settings view; Spend in Stats (#1284, #1618) ----
  const sheet = $('settings')
  // `wb spend` for the week, from the state (chat.week_spend): what was spent, stated, never a
  // saving against an estimate (#1618: the score out of 100 and its badge were here). The API
  // dollars are History's This week's, said once (#1339)
  const tokens = (n: number) => n >= 1e6 ? `${(n / 1e6).toFixed(1)}M` : `${Math.round(n / 1e3)}K`
  function drawSpend() {
    const w = state.spend
    if (!w || !w.tasks) {
      $('spend').textContent = t('No tasks have run this week.')  // under "Spend this week": never the title twice
      return
    }
    const claude = w.claude ? t("Claude Code used {tokens} tokens on the week's tasks.", { tokens: tokens(w.claude) }) : ''
    const energy = w.wh ? (w.wh >= 1000 ? `${(w.wh / 1000).toFixed(1)} kWh` : `${Math.round(w.wh)} Wh`) : ''
    // no currency sign: the price is the user's, in theirs (#845, as #609); `cost 0.18` alone read as
    // a number with no unit (the unslop pass, 2026-12-04)
    const gpu = !w.wh ? '' : w.cost != null ? t('The GPU used {energy}, {cost} at your electricity price.', { energy, cost: w.cost.toFixed(2) })
      : t('The GPU used {energy}.', { energy })
    // only Claude Code's tokens are measured: an OpenCode-driven week says its own aren't, never
    // "No Claude tokens" (chat.week_spend's `opencode`, 2026-12-02)
    const oc = w.opencode ? t("{app}'s own tokens aren't measured.", { app: STORY_DRIVERS['opencode']!.app }) : ''
    $('spend').textContent = [claude, gpu, oc].filter(Boolean).join(' ') || t('No orchestrator agent tokens or GPU energy recorded this week.')
  }
  function drawSettings() {
    drawApp(); drawNotify()
  }
  $('forget').onclick = async () => {
    if (pushOn) await setPush(false)  // a device without the key can't read what a push is about
    appKey = ''  // forgotten: the app's start_url key no longer reopens it in this launch
    go('chat'); save(K.proof, ''); save(K.token, ''); save(K.thread, []); keyless('', true); hold(); keepKey(); keyManifest()
  }

  // ---- the app: installing it, and notifications (sw.js; webpush.py on the computer) ----
  const standalone = () => matchMedia('(display-mode: standalone)').matches || navigator.standalone === true
  const ios = /iphone|ipad|ipod/i.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1)
  const iosSafari = ios && !/CriOS|FxiOS|EdgiOS|OPiOS/.test(navigator.userAgent)
  const canPush = window.isSecureContext && 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window
  let installEvt: BeforeInstallPromptEvent | null = null, swReg: ServiceWorkerRegistration | null = null, pushOn = false, pushEndpoint = '', pushBusy = false, pushNote = '', pushSynced = false
  addEventListener('beforeinstallprompt', e => { e.preventDefault(); installEvt = e; drawShown() })
  addEventListener('appinstalled', () => { installEvt = null; drawShown() })
  if (window.isSecureContext && 'serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' }).then(r => { swReg = r; syncPush() }).catch(() => {})
  }
  async function keepKey() {  // the worker reads the session's proof from here when a push comes (#1707)
    try {
      const c = await caches.open('wb-chat')
      await c.delete('/key')  // WebKit drops a put over an entry a reloaded page wrote (2026-11-18)
      if (proof) await c.put('/key', new Response(proof))
      // and the page's language with its catalog, which the worker's notifications are said in (sw.ts)
      await c.delete('/i18n')
      await c.put('/i18n', new Response(JSON.stringify(i18nData())))
    } catch {}
  }
  const b64u = (buf: ArrayBuffer) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
  const unb64u = (s: string) => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0))
  async function syncPush() {
    // Is this device subscribed? Told to the computer again on each load (it may have dropped it),
    // and moved to the computer's key if that changed
    const key = state.push && state.push.key
    if (!canPush || !swReg || !keyed() || !key) return
    try {
      let sub = await swReg.pushManager.getSubscription()
      if (sub && sub.options.applicationServerKey && b64u(sub.options.applicationServerKey) !== key) {
        await sub.unsubscribe()
        sub = Notification.permission === 'granted'
          ? await swReg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: unb64u(key) }) : null
      }
      pushOn = !!sub && Notification.permission === 'granted'
      pushEndpoint = pushOn ? sub!.endpoint : ''
      if (sub) await post('/api/push', { endpoint: sub.endpoint, on: true })
    } catch {}
    drawShown()
  }
  async function setPush(on: boolean) {  // a failure in the page's words is a Refused (uploads' too), shown as it is
    pushBusy = true; pushNote = ''; drawSettings()
    try {
      if (on) {
        if (Notification.permission !== 'granted' && (await Notification.requestPermission()) !== 'granted') throw new Refused(t('Notifications were not allowed.'))
        let sub = await swReg!.pushManager.getSubscription()
        if (!sub) sub = await swReg!.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: unb64u(state.push.key!) })
        const r = await post('/api/push', { endpoint: sub.endpoint, on: true })
        if (!r.ok) { const err = (await r.json().catch(() => ({}))).error; throw new Refused(err ? t(err) : t('The computer refused it.')) }
        pushOn = true; pushEndpoint = sub.endpoint
      } else {
        const sub = await swReg!.pushManager.getSubscription()
        if (sub) { await post('/api/push', { endpoint: sub.endpoint, on: false }).catch(() => {}); await sub.unsubscribe() }
        pushOn = false; pushEndpoint = ''
      }
    // our own words (`Refused`), else one next step: the browser's raw error ("Registration failed -
    // push service error") said nothing a user could act on (the web app's review, 2026-11-26)
    } catch (e) { pushNote = e instanceof Refused ? e.message : t("Notifications couldn't be turned on here: reload the page and try again.") }
    pushBusy = false; drawSettings()
  }
  const para = (box: HTMLElement, text: string, cls?: string) => { const p = document.createElement('p'); if (cls) p.className = cls; p.textContent = text; box.append(p); return p }
  // a line whose `…` is a command to type, drawn as code: the install card showed its backticks as
  // text (the web app review's screenshots, 2026-11-25, #1323). Text nodes alone, as everywhere here
  const paraCode = (box: HTMLElement, text: string, cls?: string) => {
    const p = para(box, '', cls)
    text.split(/`([^`]+)`/).forEach((part, i) => p.append(i % 2 ? Object.assign(document.createElement('code'), { textContent: part }) : part))
    return p
  }
  // the port this chat runs on: both lines show only over plain http, where the page's own port is
  // the server's; the cards said the default port whatever it was, and `--bg <default>` served nothing, or another
  // account's chat (#1562, 2026-11-26)
  const servePort = () => location.port || '8090'
  // the way to https names no product: any tunnel or proxy the user trusts, pointed at localhost,
  // its name in chat.json's hosts, as the server answers no other (#1616, 2026-11-27)
  const TUNNEL = () => t("point an https tunnel or proxy you trust at `localhost:{port}` on the computer and add its name to chat.json's hosts.", { port: servePort() })
  const HTTPS = () => t("This page is open over plain http, so it can't be installed or send notifications. Over https it can: {how}", { how: TUNNEL() })
  function drawApp() {
    const box = $('app'); box.replaceChildren()
    $('app-h').textContent = standalone() ? t('The app') : t('Install the app')
    if (standalone()) return para(box, t("Installed: you're using the chat as an app."))
    if (!window.isSecureContext) return paraCode(box, HTTPS(), 'small')
    if (!https) return paraCode(box, t('The app installs from the https address, so the one app works on every device: {how}', { how: TUNNEL() }), 'small')
    if (installEvt) {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'plain'; b.textContent = t('Install this app')
      b.onclick = async () => { installEvt!.prompt(); try { await installEvt!.userChoice } catch {} installEvt = null; drawSettings() }
      box.append(b); return para(box, t('Adds Workbench to your home screen, with its own window.'), 'small')
    }
    if (iosSafari) return para(box, t("Tap the Share button ⎋ in Safari's toolbar, then Add to Home Screen. Open Workbench from its new icon: on iPhone and iPad, that's what lets it send notifications."))
    if (ios) return para(box, t('On iPhone and iPad the app installs from Safari: open this page in Safari, then Share ⎋ → Add to Home Screen.'))
    para(box, t("Look for Install in your browser's menu or address bar; on a phone, Add to Home Screen."))
  }
  function drawNotify() {
    const box = $('notify'); box.replaceChildren()
    // the https line is Install the app's, below this card: "(see above)" pointed at nothing (2026-11-26)
    if (!window.isSecureContext) return para(box, t('They need the page over https too: Install the app, below, says how.'), 'small')
    if (ios && !standalone()) return para(box, t('On iPhone and iPad, notifications come only to the installed app: install it above in Safari, open it from its icon, and turn them on here.'), 'small')
    if (!canPush) return para(box, t("This browser can't take notifications from a page."), 'small')
    if (Notification.permission === 'denied') return para(box, t("Notifications are blocked for this page: allow them in the browser's site settings, then come back here."), 'small')
    const row = document.createElement('label'); row.className = 'switch'
    const words = document.createElement('span'); words.textContent = t('When {who} answers or needs you', { who: driverName() })
    const sw = document.createElement('input'); sw.type = 'checkbox'; sw.setAttribute('role', 'switch'); sw.id = 'push'
    sw.checked = pushOn; sw.disabled = pushBusy || !swReg || !(state.push && state.push.key)
    sw.onchange = () => setPush(sw.checked)
    row.append(words, sw); box.append(row)
    para(box, pushBusy ? t('Working…') : pushNote || (pushOn ? t('On: this device hears from {who} even with the page closed, unless this page showed it on screen, or you were using the chat on another device then.', { who: driverName() })
      : t('Off. Nothing you and {who} write passes through the push service: the phone fetches it from your computer.', { who: driverName() })), 'small')
    if (pushOn && !pushBusy) {
      const b = document.createElement('button'); b.type = 'button'; b.className = 'plain'; b.textContent = t('Send a test')
      b.onclick = async () => {
        b.disabled = true
        try {
          const j = await (await post('/api/push', { test: true })).json()
          // why it failed, from the computer's side: it all read as the service's refusal (#539)
          const why = (j.reasons || []).length ? ` (${j.reasons[0]})` : ''
          pushNote = j.ok ? t('Sent. It arrives within a few seconds.')
            : j.hint === 'cert' ? t("The computer can't check the push service's certificate{why}: its Python has no CA certificates. On a Mac, run Install Certificates.command from your Python's folder in Applications; elsewhere install ca-certificates, or set SSL_CERT_FILE. Then restart the chat server.", { why })
            : j.hint === 'clock' ? t("The push service refused it{why}: check the computer's clock is right, then turn notifications off and on again.", { why })
            : j.hint === 'unreached' ? t("The computer couldn't reach the push service{why}: check its network, or a proxy in the way.", { why })
            : t("The push service didn't take it{why}: turn notifications off and on again.", { why })
        } catch { pushNote = t('Not sent: try again.') }
        drawSettings()
      }
      box.append(b)
    }
  }
  // What the page showed while on screen, so the computer pushes only what nobody saw. Merely
  // visible counted for every device: a desktop tab left open behind the terminal silenced the
  // phone's pushes for good (#537). Now a page in use (focused, touched or typed in within
  // USING_MS) speaks for every device; one only on screen, for its own subscription alone.
  const USING_MS = 120_000
  let lastInput = 0
  const reported = new Set()  // `<all|own>:<id>`
  function reportSeen() {
    if (document.hidden || !keyed()) return
    const using = document.hasFocus() && Date.now() - lastInput < USING_MS
    if (!using && !pushEndpoint) return
    const how = using ? 'all' : 'own'
    // with conversations, only the shown one's: opening one tells the computer nothing of another's (#1703)
    const ids = inView(state.messages.filter(m => m.from === 'claude' || m.from === 'notice')).slice(-20).map(m => m.id)
      .filter(i => !reported.has('all:' + i) && !reported.has(how + ':' + i))
    if (!ids.length) return
    ids.forEach(i => reported.add(how + ':' + i))
    post('/api/seen', { ids, ...(using ? {} : { endpoint: pushEndpoint }) }).catch(() => ids.forEach(i => reported.delete(how + ':' + i)))
  }
  document.addEventListener('visibilitychange', reportSeen)
  addEventListener('focus', reportSeen)
  for (const ev of ['pointerdown', 'keydown', 'wheel', 'touchstart'])
    addEventListener(ev, () => { lastInput = Date.now(); reportSeen() }, { capture: true, passive: true })

  // Using this page counts as using this device (#959): "away" was only a message sent here, so
  // the owner, who typed in the terminal and then picked up the phone with this page open, had a
  // permission prompt stay in the terminal, neither shown here nor allowed by their setting. The
  // page coming on screen (shown, focused, back from the cache) or a tap or key in it tells the
  // computer, at most once per ACTIVE_MS while it stays in use, again at once when it comes
  // back. Only a page on screen and focused: one merely open in a background tab, or visible
  // beside the terminal, says nothing. A post that failed is not tried again on a timer: a page
  // left in front on a phone put down retried until the line came back, after the user had typed
  // in the terminal, and made them away with no use at all (the #959 review). The next real use
  // reports at once instead.
  const ACTIVE_MS = 30_000
  let activeAt = 0
  // Only on the Chat view, and not a tap on the nav leaving it: Stats and Settings are the desk's
  // admin too, and a click there made the user at the terminal away, their next plan or question
  // refused into the chat (#1374, 2026-11-25). The server also leaves a localhost page out
  function reportActive(e?: Event) {
    if (curView !== 'chat' || (e && e.target && (e.target as Element).closest && (e.target as Element).closest('#tabbar'))) return
    if (document.hidden || !document.hasFocus() || !keyed()) return
    if (Date.now() - activeAt < ACTIVE_MS) return
    activeAt = Date.now()
    post('/api/active', {}).catch(() => { activeAt = 0 })
  }
  document.addEventListener('visibilitychange', () => { if (document.hidden) activeAt = 0; else reportActive() })
  addEventListener('focus', reportActive)
  addEventListener('pageshow', reportActive)
  for (const ev of ['pointerdown', 'keydown'])
    addEventListener(ev, reportActive, { capture: true, passive: true })

  // ---- the shell (#1284): Chat, Stats, Studio, Connect and Settings, one shown, picked by the address's hash ----
  // The owner (2026-11-24): the bottom bar of merecatholicity.com on a phone; a left rail from
  // 601px. The hash is the route, so Back walks the views; anything but #stats, #studio, #connect or #settings is
  // the chat, and the key's own fragment was taken and dropped above, before any of this.
  // Studio: pictures, sound and video (studio.ts); Connect: the ways in and the tokens (connect.ts, #1724)
  const VIEWS = ['chat', 'stats', 'studio', 'connect', 'settings']
  const ROOTS: Record<string, string> = { stats: 'stats-body', studio: 'studio-body', connect: 'connect-body', settings: 'settings-rows' }
  const tabs = [...document.querySelectorAll<HTMLElement>('#tabbar .tab')]
  const chatTab = tabs.find(b => b.dataset.view === 'chat')!, tabBadge = chatTab.querySelector<HTMLElement>('.tab-badge')!
  const mods = new Map<string | null, { mod: WbView; shown: boolean }>()                         // name → {mod, shown}: stats.js, settings.js (WB.view)
  const handlers: Record<string, Set<(arg: any) => void>> = { state: new Set(), view: new Set() }
  const emit = (ev: string, arg: unknown) => { for (const fn of handlers[ev] || []) try { fn(arg) } catch (e) { console.error(e) } }
  const call = (v: { mod: WbView }, fn: 'mount' | 'show' | 'hide', ...a: unknown[]) => { try { (v.mod as Record<string, any>)[fn] && (v.mod as Record<string, any>)[fn](...a) } catch (e) { console.error(e) } }
  const modShow = (name: string | null) => { const v = mods.get(name); if (v && !v.shown && !document.hidden) { v.shown = true; call(v, 'show') } }
  const modHide = (name: string | null) => { const v = mods.get(name); if (v && v.shown) { v.shown = false; call(v, 'hide') } }
  // The view shown read again once the line is back (the network; the stream after a failure: liveView):
  // Settings or Stats opened before it was, as a phone waking does, said it couldn't load until a
  // tab switch (#1412, 2026-11-25)
  function reshowView() { const v = mods.get(curView); if (v && v.shown) call(v, 'show') }
  // ---- live views: the owner, 2026-12-04: "whenever claude/orchestrator does do something in the
  // dashboard for a user, in any section, on any of the tab pages, it is automatic reactive, nobody
  // should ever have to manually hit refresh, for any reason, whatsoever." The stream's `changed`
  // {topics} names the views whose files moved (chat.py's Hub, live.py); the one on screen reads
  // its data again through its show(), as a tab switch does, and a view not shown reads at its
  // next show anyway. Never under the user's hands: while a box, list or text area in the view
  // has the focus and they typed or clicked in the last LIVE_IDLE_MS, the read waits for the focus
  // to leave or that quiet (a redraw closed an open list and moved the caret). A burst of changes
  // is one read: LIVE_SETTLE_MS after the first, LIVE_GAP_MS at least between two. Settings and
  // Studio already read at the state's `settings` mark (settings.ts, studio.ts): a change that
  // came with it is not read twice
  const LIVE_SETTLE_MS = 250, LIVE_GAP_MS = 1500, LIVE_IDLE_MS = 8000
  let liveDue = false, liveTimer = 0, liveAt = 0, liveSince = 0, handledAt = 0, markAt = 0
  let markTs: number | null | undefined
  for (const ev of ['keydown', 'pointerdown', 'input'])
    addEventListener(ev, () => { handledAt = Date.now() }, { capture: true, passive: true })
  document.addEventListener('focusout', () => { if (liveDue) setTimeout(liveRun, 0) })
  handlers.state.add((s: ChatState) => {  // the `settings` mark's moves, when they came
    const ts = s.settings ? s.settings.ts : null
    if (markTs !== undefined && ts !== markTs) markAt = Date.now()
    markTs = ts
  })
  function liveView(topics: unknown) {
    if (!Array.isArray(topics) || !curView || !topics.includes(curView)) return
    if (!liveDue) { liveDue = true; liveSince = Date.now() }
    clearTimeout(liveTimer)
    liveTimer = setTimeout(liveRun, LIVE_SETTLE_MS)
  }
  function liveRun() {
    clearTimeout(liveTimer); liveTimer = 0
    const v = mods.get(curView)
    if (!liveDue || !v || !v.shown) { liveDue = false; return }
    const a = document.activeElement, root = curView ? document.getElementById(ROOTS[curView]) : null
    const busy = !!(a && root && root.contains(a) && a.matches('input, select, textarea')) && Date.now() - handledAt < LIVE_IDLE_MS
    const wait = busy ? LIVE_IDLE_MS - (Date.now() - handledAt) : LIVE_GAP_MS - (Date.now() - liveAt)
    if (wait > 0) { liveTimer = setTimeout(liveRun, wait); return }
    liveDue = false
    if ((curView === 'settings' || curView === 'studio') && markAt >= liveSince - 50) return  // read at the mark
    liveAt = Date.now()
    call(v, 'show')
  }
  function drawShown() {  // what the old sheet drew while open, for the view that shows it
    if (curView === 'settings') drawSettings()
    else if (curView === 'stats') drawSpend()
  }
  // The Chat tab's badge: Claude's messages (and waiting lines) newer than the moment the
  // thread was left, in the server's clock; held until a live state gives that clock when the
  // page opened on another view
  let leftAt: number | null = null
  function drawBadge() {
    if (curView !== 'chat' && leftAt === null && live) leftAt = stamp
    let n = 0
    if (curView !== 'chat' && leftAt !== null) {
      for (const m of state.messages) if ((m.from === 'claude' || m.from === 'notice') && m.role !== 'agent' && news(m) && m.ts > leftAt) n++
    }
    tabBadge.hidden = !n
    tabBadge.textContent = n > 99 ? '99+' : String(n)
    chatTab.setAttribute('aria-label', n ? t('Chat, {n} new', { n: n > 99 ? '99+' : n }) : t('Chat'))
  }
  // The tab's title names the view, after the unread count (#1339, 2026-11-26): a screen reader
  // user couldn't tell which view they were in; each view has its hidden <h1> too, and the nav's
  // current tab is aria-current="page"
  const VIEW_TITLES: Record<string, string> = { chat: t('Chat'), stats: t('Stats'), studio: t('Studio'), connect: t('Connect'), settings: t('Settings') }

  // with conversations (#1703), the unmuted ones' rows not seen here count too
  function drawTitle() { const n = unread + threadsUnread(); document.title = `${n ? `(${n}) ` : ''}${VIEW_TITLES[curView || 'chat']} · Workbench` }
  let chatTop = 0
  function setView(name: string) {
    // #t/<id>: the Chat view on that conversation (#1703); #chat: All
    const th = /^t\/(.+)$/.exec(name), had = thView
    if (th) { try { thView = decodeURIComponent(th[1]!) } catch { thView = th[1]! } name = 'chat' }
    else if (name === 'chat') thView = ''
    if (!VIEWS.includes(name)) name = 'chat'
    trayTo()  // the draft's files are this conversation's (#1793)
    if (thView !== had && curView === 'chat' && name === 'chat') { follow = true; render(); toEnd(true) }
    if (name === curView) return
    const was = curView
    if (was === 'chat') { chatTop = scroller.scrollTop; leftAt = live ? now() : null }
    if (was) modHide(was)
    liveDue = false  // the view shown next reads at its show
    if (name !== 'chat') showTaskSheet(false)  // the task sheet is the chat's (#1201)
    curView = name
    document.body.dataset.view = name
    for (const b of tabs) b.dataset.view === name ? b.setAttribute('aria-current', 'page') : b.removeAttribute('aria-current')
    drawTitle()
    if (name === 'chat') {
      leftAt = null
      if (thView !== had) { follow = true; render() }  // a push's #t/<id> from another view (#1703)
      // shown again: at the newest line if it was following, else where the reader left it
      if (follow) toEnd(true)
      else { scroller.scrollTop = chatTop; lastTop = scroller.scrollTop; lastHeight = scroller.scrollHeight; jump.hidden = nearEnd() }
      reportActive()                             // the chat in use, as a tap in it is (#1374)
    }
    drawBadge()
    drawShown()
    modShow(name)
    emit('view', name)
  }
  const go = (name: string) => {  // through the hash, so Back comes here again
    name = VIEWS.includes(name) || /^t\/./.test(name) ? name : 'chat'
    if (location.hash !== '#' + name) location.hash = name
    else setView(name)
  }
  // the Chat tab back to the conversation it showed (#1703)
  for (const b of tabs) b.addEventListener('click', () => go(b.dataset.view === 'chat' && openThread() ? 't/' + openThread() : b.dataset.view as string))
  addEventListener('hashchange', () => setView(location.hash.slice(1)))
  document.addEventListener('visibilitychange', () => { if (document.hidden) modHide(curView); else modShow(curView) })
  // A group's arrow keys (a radio group, a tab list): the focus moves to the next or previous one,
  // round at the ends, Home and End to the first and last; nothing is picked (Enter or Space does)
  function roving(e: KeyboardEvent, items: HTMLElement[]) {
    const at = items.indexOf(document.activeElement as HTMLElement)
    if (at < 0) return
    const to = e.key === 'ArrowRight' || e.key === 'ArrowDown' ? (at + 1) % items.length
      : e.key === 'ArrowLeft' || e.key === 'ArrowUp' ? (at - 1 + items.length) % items.length
      : e.key === 'Home' ? 0 : e.key === 'End' ? items.length - 1 : -1
    if (to < 0) return
    e.preventDefault()
    items[to].focus()
  }
  // A short word from a view (WB.toast). Hidden by its look (`.toast` without `.on`: faded, moved
  // down), never display:none: some screen readers miss a live region that starts out of the tree.
  // Up for as long as its words need, 60 ms a character and 3.5 s at least (a 236-character refusal
  // went in 3.5 s, #1563), and held while hovered or focused (the web app's review, 2026-11-26)
  // A refusal (`error`) stays 12 s at least, 90 ms a character, and a tap closes it: the cap's
  // 100-character refusal went before it could be read (#1624, the owner, 2026-11-27)
  const TOAST_MS = 3500, TOAST_CHAR_MS = 60, TOAST_ERROR_MS = 12000, TOAST_ERROR_CHAR_MS = 90
  let toastTimer = 0, toastHeld = false, toastFor = 0
  const toastEl = $('toast')
  const toastGo = () => { clearTimeout(toastTimer); if (!toastHeld) toastTimer = setTimeout(() => toastEl.classList.remove('on'), toastFor) }
  function toast(text: unknown, opts: { error?: boolean } = {}) {
    toastEl.textContent = String(text); toastEl.classList.add('on')
    toastEl.classList.toggle('error', !!opts.error)
    toastFor = opts.error ? Math.max(TOAST_ERROR_MS, TOAST_ERROR_CHAR_MS * toastEl.textContent.length)
      : Math.max(TOAST_MS, TOAST_CHAR_MS * toastEl.textContent.length)
    toastGo()
  }
  toastEl.addEventListener('click', () => { clearTimeout(toastTimer); toastEl.classList.remove('on') })
  for (const [on, held] of [['mouseenter', true], ['mouseleave', false], ['focusin', true], ['focusout', false]] as const)
    toastEl.addEventListener(on, () => { toastHeld = held; if (held) clearTimeout(toastTimer); else if (toastEl.classList.contains('on')) toastGo() })
  // The view-module API: stats.js and settings.js build against exactly this (#1284)
  window.WB = Object.freeze({
    api: (path: string, init: WbInit = {}) => {
      const headers = new Headers(init.headers || {})
      let body: any = init.body  // a plain object goes as JSON, anything else as fetch takes it
      const plain = body != null && typeof body === 'object' && !(body instanceof Blob) && !(body instanceof FormData) &&
        !(body instanceof URLSearchParams) && !(body instanceof ArrayBuffer) && !ArrayBuffer.isView(body) && !(body instanceof ReadableStream)
      if (plain) body = JSON.stringify(body)
      if ((plain || typeof body === 'string') && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
      return keyedFetch(path, { ...init, headers, body, cache: 'no-store' })
    },
    // a JSON POST under post()'s deadline: Settings' through WB.api never gave up, so one that
    // hung showed as applied and held every later change (#1391, 2026-11-25)
    post: (path: string, body: unknown) => post(path, body),
    view: (name: string, mod: WbView) => {  // mounted once, at once; shown and hidden with its view and the page
      if (!ROOTS[name] || mods.has(name) || !mod) return
      const v = { mod, shown: false }
      mods.set(name, v)
      call(v, 'mount', $(ROOTS[name]))
      if (curView === name) modShow(name)
    },
    toast,
    roving,
    // a request for the driver, from a Settings row with a problem (its Ask link): the chat's box
    // filled and focused, sent by the user; it waits like any message, so no listener is needed.
    // The words carry what it is about ("Help me with Settings › API: …"): an `about` names a
    // task or a take, which the server checks, and Settings is neither
    ask: (text: string) => {
      // the chat shown now, not at hashchange: a focus given while it was still hidden went nowhere
      // (2026-11-26); hashchange's setView is then a no-op
      go('chat'); setView('chat')
      fill(String(text))  // after what the box holds (#1563)
    },
    on: (event: string, fn: (arg: any) => void) => { if (handlers[event] && typeof fn === 'function') handlers[event].add(fn) },
    current: () => curView || 'chat',
    // the story's driver for the page now (`claude-code`, `opencode`, `any`), null before the
    // server's first state: the tour, loaded after that state may have come, names it at once and
    // waits for one (a key taken) when none came (tour.ts, 2026-12-02)
    driver: () => live ? driverKind() : null,
    // Settings' Theme row: its choice shown at once, before the server's answer, and the answer's
    // row (`taken`); `holdTheme`, its queue, which a state's theme waits on (#1719)
    theme: (name: unknown, taken?: boolean) => setTheme(name, !!taken),
    holdTheme: (held: () => boolean) => { if (typeof held === 'function') themeHeld = held },
  })
  setView(location.hash.slice(1))

  async function firstState() {  // at once, without waiting for a stream slot to free up
    try {
      const r = await keyedFetch('/api/state?' + PROFILES, { cache: 'no-store' })
      if (r.ok && !live) apply(await r.json(), { reply: true })  // the stream's, if it came first, is newer
    } catch {}
  }

  if (lang() !== 'en') drawStory()  // the story's paragraphs in the page's language before any state (i18n)
  if (!keyed()) keyless('')
  else { render(); firstState(); connect(); flush(true); keepKey(); reportActive() }
})()
