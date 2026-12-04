// OpenCode's prompts answered here (#1708, 2026-12-03; the threads plan's Authority): with
// Settings' Web app row on, the state's `asks` (chat.asks_view) holds each permission ask and
// question form of an OpenCode conversation, and this draws each as a card over the composer: its
// conversation and directory, that its terminal shows it too and the first answer wins, Allow once
// and Reject (Reject rejects the session's other waiting asks too, as OpenCode does) or the
// question's options, and once it settles, how (answered here, at the terminal, cancelled by
// OpenCode, refused, gone). Always is never offered: it saves a rule for the project, the
// terminal's to make. The answer is POST /api/ask; the OpenCode plugin hands it on. A Claude Code
// permission prompt is a card too (`driver: 'claude'`, #1712): the mod's PermissionRequest hook waits
// for the answer while the terminal's dialog stays live (probe E1), and its Reject rejects only it.
// A headless turn's ask (`headless`, #1710) has no terminal behind it: it waits here until `closes`,
// then is declined (`unanswered`), and an answer after that is refused as too late.
// A permission too long to show in full (`cut`, #1813) offers no Allow once: the card says so, and
// Reject or the terminal answers it (cut unmarked at 2000, Allow once approved a tail never shown).
// A thread's view (#t/<id>) shows its own cards; All shows every one. Without `asks` nothing here is made.
(() => {
  'use strict'
  const box = document.getElementById('asks')
  if (!box) return
  const el = <K extends keyof HTMLElementTagNameMap>(tag: K, cls?: string, text?: string) => {
    const e = document.createElement(tag)
    if (cls) e.className = cls
    if (text != null) e.textContent = text
    return e
  }
  const button = (cls: string, text: string) => { const b = el('button', cls, text); b.type = 'button'; return b }

  // How a card ended, in a line (chat.ASK_HOW)
  const who = (c: AskCard) => c.driver === 'claude' ? 'Claude Code' : 'OpenCode'
  const ENDED: Record<string, (c: AskCard) => string> = {
    web: c => c.ask === 'question' ? (c.reply === 'reject' ? t('Dismissed from here.') : t('Answered from here.'))
      : c.reply === 'reject' ? t('Rejected from here.') : t('Allowed once from here.'),
    terminal: () => t('Answered at the terminal.'),
    cancelled: c => t('Cancelled by {who} (dismissed, or its turn ended).', { who: who(c) }),
    refused: c => t("{who} didn't take the answer from here: answer it in the terminal.", { who: who(c) }),
    gone: c => t('{who} stopped or restarted, so this no longer waits.', { who: who(c) }),
    unanswered: c => t('Nobody answered by {at}, so it was declined.', { at: at(c.closes) }),
  }
  const at = (ts?: number) => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : t('its deadline')


  let cards: AskCard[] = []
  let threads: ChatThread[] = []
  const drawn = new Map<string, { node: HTMLElement; sig: string }>()

  // the conversation the Chat view shows (#t/<id>, while the list of them is up), else every card
  function shownThread(): string {
    const m = /^#t\/(.+)$/.exec(location.hash)
    if (!m) return ''
    let id = m[1]!
    try { id = decodeURIComponent(id) } catch {}
    return threads.some(th => th.thread === id) ? id : ''
  }

  function draw() {
    const th = shownThread()
    const show = cards.filter(c => !th || c.thread === th)
    const keep = new Set(show.map(c => c.id))
    for (const [id, d] of drawn) if (!keep.has(id)) { d.node.remove(); drawn.delete(id) }
    for (const c of show) {
      const sig = JSON.stringify([c.state, c.how, c.reply, c.title, c.where, c.answer?.via])
      const had = drawn.get(c.id)
      if (had && had.sig === sig) { box!.appendChild(had.node); continue }
      const node = card(c)
      if (had) had.node.replaceWith(node)
      box!.appendChild(node)
      drawn.set(c.id, { node, sig })
    }
    box!.hidden = !show.length
  }

  function card(c: AskCard): HTMLElement {
    const node = el('section', `ask ${c.state}`)
    node.setAttribute('aria-label', c.ask === 'question' ? t('A question from {who}', { who: who(c) }) : t('A permission {who} asks', { who: who(c) }))
    const head = el('p', 'ask-head')
    head.append(el('b', '', c.ask === 'question' ? t('{who} asks you', { who: who(c) }) : t('{who} asks permission:', { who: who(c) }) + ' '))
    if (c.ask !== 'question') head.append(el('code', '', c.tool))
    node.append(head)
    if (c.ask !== 'question' && c.text) node.append(el('pre', 'ask-what', c.text))
    node.append(el('p', 'ask-where', `${c.title}${c.where ? ` · ${c.where}` : ''} · ` + (c.headless
      ? t('No terminal is open for this: answer by {at}, or it is declined.', { at: at(c.closes) })
      : t('Its terminal shows this too: the first answer wins.'))))
    // a token that speaks as the user answered it (#1724): said, so the user sees who gave the yes
    const by = c.answer?.via ? ' ' + t('Answered by {via} (as you).', { via: c.answer.via }) : ''
    if (c.state === 'settled') {
      node.append(el('p', 'ask-ended', (ENDED[c.how || 'gone'] || ENDED.gone!)(c) + (c.how === 'web' ? by : '')))
      return node
    }
    const busy = c.state === 'answering'
    if (c.ask === 'question') question(node, c, busy)
    else {
      const row = el('div', 'ask-buttons')
      const allow = button('ask-allow', t('Allow once')), reject = button('ask-reject', t('Reject'))
      allow.onclick = () => send(c, { reply: 'once' }, node)
      reject.onclick = () => send(c, { reply: 'reject' }, node)
      allow.disabled = reject.disabled = busy
      // what the card shows is all a yes from here may cover: a cut one is never allowed from here
      if (c.cut) node.append(el('p', 'ask-cut', c.headless
        ? t("Too long to show in full, so it can't be allowed from here: reject it, or it is declined at {at}.", { at: at(c.closes) })
        : t("Too long to show in full, so it can't be allowed from here: answer it in the terminal, or reject it.")))
      else row.append(allow)
      row.append(reject)
      const note = [c.driver === 'claude' ? '' : t("Reject also rejects this session's other waiting asks."),
        c.cut ? '' : t('Always is only in the terminal: it saves a rule for the project.')].filter(Boolean).join(' ')
      node.append(row)
      if (note) node.append(el('p', 'ask-note', note))
    }
    if (busy) node.append(el('p', 'ask-ended', c.answer?.via
      ? t("Sending {via}'s answer to {who}…", { via: c.answer.via, who: who(c) })
      : t('Sending your answer to {who}…', { who: who(c) })))
    return node
  }

  // A question form: each question's options (one, or several where it takes several) and a typed
  // answer where it allows one; Send, or Dismiss (OpenCode's own dismissal)
  function question(node: HTMLElement, c: AskCard, busy: boolean) {
    const picks: (() => string[])[] = []
    ;(c.questions || []).forEach((q, i) => {
      const set = el('fieldset', 'ask-q')
      set.append(el('legend', '', q.header || t('Question {n}', { n: i + 1 })))
      if (q.question) set.append(el('p', 'ask-qtext', q.question))
      const name = `ask-${c.id}-${i}`
      const boxes: HTMLInputElement[] = []
      for (const o of q.options) {
        const label = el('label', 'ask-opt')
        const input = el('input')
        input.type = q.multiple ? 'checkbox' : 'radio'
        input.name = name
        input.value = o.label
        input.disabled = busy
        boxes.push(input)
        label.append(input, el('span', '', o.label))
        if (o.description) label.append(el('small', '', o.description))
        set.append(label)
      }
      let own: HTMLInputElement | null = null
      if (q.custom) {
        own = el('input', 'ask-own')
        own.type = 'text'
        own.placeholder = t('Or type your own answer')
        own.setAttribute('aria-label', t('Your own answer to {question}', { question: q.header || t('question {n}', { n: i + 1 }) }))
        own.maxLength = 2000
        own.disabled = busy
        // a typed answer stands for a single choice: the picked option clears
        own.oninput = () => { if (!q.multiple && own!.value.trim()) for (const b of boxes) b.checked = false }
        set.append(own)
      }
      picks.push(() => {
        const typed = own?.value.trim() || ''
        const chosen = boxes.filter(b => b.checked).map(b => b.value)
        return q.multiple ? [...chosen, ...(typed ? [typed] : [])] : typed ? [typed] : chosen.slice(0, 1)
      })
      node.append(set)
    })
    const row = el('div', 'ask-buttons')
    const ok = button('ask-allow', t('Send')), no = button('ask-reject', t('Dismiss'))
    ok.onclick = () => send(c, { answers: picks.map(p => p()) }, node)
    no.onclick = () => send(c, { reply: 'reject' }, node)
    ok.disabled = no.disabled = busy
    row.append(ok, no)
    node.append(row)
  }

  async function send(c: AskCard, body: object, node: HTMLElement) {
    for (const b of node.querySelectorAll<HTMLButtonElement>('button')) b.disabled = true
    let r: Posted | null = null
    try { r = await WB.post('/api/ask', { id: c.id, ...body }) } catch {}
    if (r && r.ok) return  // the state that follows shows it answering, then how it ended
    let why = t("The answer didn't reach the computer: try again.")
    try { if (r) { const e = (await r.json()).error; if (e) why = t(String(e)) } } catch {}
    WB.toast(why, { error: true })
    if (!r || r.status >= 500 || r.status === 0) for (const b of node.querySelectorAll<HTMLButtonElement>('button')) b.disabled = false
  }

  WB.on('state', (s: ChatState) => {
    cards = Array.isArray(s.asks) ? s.asks : []
    threads = Array.isArray(s.threads) ? s.threads : []
    draw()
  })
  window.addEventListener('hashchange', draw)
})()
