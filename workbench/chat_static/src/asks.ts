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
// then is refused (`unanswered`), and an answer after that is refused as too late.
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
    web: c => c.ask === 'question' ? (c.reply === 'reject' ? 'Dismissed from here.' : 'Answered from here.')
      : c.reply === 'reject' ? 'Rejected from here.' : 'Allowed once from here.',
    terminal: () => 'Answered at the terminal.',
    cancelled: c => `Cancelled by ${who(c)} (dismissed, or its turn ended).`,
    refused: c => `${who(c)} didn't take the answer from here: answer it in the terminal.`,
    gone: c => `Gone: ${who(c)} stopped or restarted, so it no longer waits.`,
    unanswered: c => `Nobody answered by ${at(c.closes)}: refused.`,
  }
  const at = (ts?: number) => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : 'its deadline'


  let cards: AskCard[] = []
  let threads: ChatThread[] = []
  const drawn = new Map<string, { node: HTMLElement; sig: string }>()

  // the conversation the Chat view shows (#t/<id>, while the list of them is up), else every card
  function shownThread(): string {
    const m = /^#t\/(.+)$/.exec(location.hash)
    if (!m) return ''
    let id = m[1]!
    try { id = decodeURIComponent(id) } catch {}
    return threads.some(t => t.thread === id) ? id : ''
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
    node.setAttribute('aria-label', c.ask === 'question' ? `A question from ${who(c)}` : `A permission ${who(c)} asks`)
    const head = el('p', 'ask-head')
    head.append(el('b', '', c.ask === 'question' ? `${who(c)} asks you` : `${who(c)} asks permission: `))
    if (c.ask !== 'question') head.append(el('code', '', c.tool))
    node.append(head)
    if (c.ask !== 'question' && c.text) node.append(el('pre', 'ask-what', c.text))
    node.append(el('p', 'ask-where', `${c.title}${c.where ? ` · ${c.where}` : ''} · ` + (c.headless
      ? `nobody is at a terminal: unanswered by ${at(c.closes)}, it is refused.`
      : 'its terminal shows this too: the first answer wins.')))
    // a token that speaks as the user answered it (#1724): said, so the user sees who gave the yes
    const by = c.answer?.via ? ` Answered by ${c.answer.via} (as you).` : ''
    if (c.state === 'settled') {
      node.append(el('p', 'ask-ended', (ENDED[c.how || 'gone'] || ENDED.gone!)(c) + (c.how === 'web' ? by : '')))
      return node
    }
    const busy = c.state === 'answering'
    if (c.ask === 'question') question(node, c, busy)
    else {
      const row = el('div', 'ask-buttons')
      const allow = button('ask-allow', 'Allow once'), reject = button('ask-reject', 'Reject')
      allow.onclick = () => send(c, { reply: 'once' }, node)
      reject.onclick = () => send(c, { reply: 'reject' }, node)
      allow.disabled = reject.disabled = busy
      row.append(allow, reject)
      node.append(row, el('p', 'ask-note', (c.driver === 'claude' ? '' : "Reject also rejects this session's other waiting asks. ") +
        'Always is only in the terminal: it saves a rule for the project.'))
    }
    if (busy) node.append(el('p', 'ask-ended', `Sending ${c.answer?.via ? `${c.answer.via}'s` : 'your'} answer to ${who(c)}…`))
    return node
  }

  // A question form: each question's options (one, or several where it takes several) and a typed
  // answer where it allows one; Send, or Dismiss (OpenCode's own dismissal)
  function question(node: HTMLElement, c: AskCard, busy: boolean) {
    const picks: (() => string[])[] = []
    ;(c.questions || []).forEach((q, i) => {
      const set = el('fieldset', 'ask-q')
      set.append(el('legend', '', q.header || `Question ${i + 1}`))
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
        own.placeholder = 'Or type your own answer'
        own.setAttribute('aria-label', `Your own answer to ${q.header || `question ${i + 1}`}`)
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
    const ok = button('ask-allow', 'Send'), no = button('ask-reject', 'Dismiss')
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
    let why = "The answer didn't reach the computer: try again."
    try { if (r) why = String((await r.json()).error || why) } catch {}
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
