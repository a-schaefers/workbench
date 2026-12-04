// The Connect view (#1724, 2026-12-03; the owner: "the web app makes interop obvious"): one page
// where a builder sees which way into Workbench fits their job (the HTTP API, the MCP server, A2A,
// the skill, the wb CLI, the Claude Code mod, the OpenCode plugin), what each can do at each authority,
// and how to set it up on this machine, and where the tokens are made, listed and revoked. Two
// audiences: a person reads it; an agent is handed one block of it ("Give this to your agent", plain
// Markdown it can act on alone). Everything it lists comes from GET /api/connect (chat.connect_data),
// which the server builds from its own tables (ROUTES, agent_may, owner_only, the MCP server's TOOLS
// and TIER), so the page can't drift from what runs; the copy-paste blocks are the server's too
// (chat.connect_blocks, each one parsed or run by a test). A token is shown once, when made, and only
// a token just made may go into a handoff, and only when the user ticks "include the token".
(() => {
  'use strict'
  if (!window.WB) return
  const NAME_RE = /^[a-z0-9-]{1,32}$/
  const CHECK_MS = 8000  // a live check gives up after this

  interface Route { method: string; path: string; says: string; agent: boolean; delegate: boolean }
  interface Tool { name: string; says: string; tier: string; routes: string[] }
  interface Token { name: string; tier: string; made?: number; used?: number; sent: number; last?: { ts?: number; text: string } }
  interface Data {
    url: string; port: number; api: number; routes: Route[]; tools: Tool[]; tokens: Token[]; token_file: string
    a2a: { card: string; endpoint: string; versions: string[] }
    blocks: Record<string, string>; paths: Record<string, string>; links: Record<string, string>
    found: { wb: boolean; listening: { tool?: string; model?: string } | null }
  }
  // a token made on this page, this visit: the only one a handoff may carry (never stored)
  interface Fresh { name: string; tier: string; token: string }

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
  // a line whose `…` spans are drawn as code: text nodes and <code>, never markup
  const para = (cls: string, text: string) => {
    const p = el('p', cls)
    text.split(/`([^`]+)`/).forEach((part, i) => p.append(i % 2 ? el('code', '', part) : part))
    return p
  }
  const ago = (ts?: number) => {
    if (!ts) return t('never')
    const s = Math.max(0, Date.now() / 1000 - ts)
    return s < 60 ? t('just now') : s < 3600 ? t('{n} min ago', { n: Math.floor(s / 60) }) : s < 86400 ? t('{n} h ago', { n: Math.floor(s / 3600) }) : t('{n} d ago', { n: Math.floor(s / 86400) })
  }
  const when = (ts?: number) => ts ? new Date(ts * 1000).toLocaleString(i18nLocales()) : ''
  async function copy(text: string, what: string) {
    try {
      await navigator.clipboard.writeText(text)
    } catch {  // an http page through a tunnel has no clipboard API: the old way
      const area = el('textarea')
      area.value = text
      area.setAttribute('readonly', '')
      area.style.position = 'fixed'; area.style.opacity = '0'
      document.body.append(area)
      area.select()
      try { document.execCommand('copy') } catch {}
      area.remove()
    }
    WB.toast(t('Copied {what}', { what }))
  }

  // ---- the info bubbles: a small `?` opening one plain paragraph, never in the way ----
  const INFO: Record<string, string> = {
    token: t('A secret a client sends as `Authorization: Bearer …`. Each has a name, is shown once when made, and is revoked at once. Only its hash is kept (chat-agents.json).'),
    authority: t('What a token may do. An agent\'s token is a teammate\'s: it sends requests and reads its own conversation, never the user\'s yes. A token that speaks as you reaches what your own link does.'),
    user: t('Its holder\'s words count as yours, a model\'s included: its messages reach the driver as `[web chat] (via <name>)`, it may change Settings and answer the prompts the driver waits on (each answer recorded with its name), and it reads the whole thread. It never makes or revokes tokens, and never marks you away. Give one only to a client you trust as you trust your own terminal.'),
    orchestrator: t('The driver (the Claude Code or OpenCode session in workbench mode) never gets a token that speaks as you: it could then approve its own asks. The hosts refuse it the key, `wbu-` tokens and chat-agents.json, and `--as-user` is refused in a model\'s shell.'),
    a2a: t('Agent2Agent (A2A): an open protocol by which agents find each other by an Agent Card (a JSON file at a well-known path) and hand each other tasks over JSON-RPC. Workbench\'s is a second door onto this same API: the same tokens and checks.'),
    mcp: t('The Model Context Protocol: a client (Claude Code, OpenCode, Cursor, a desktop chat app, another agent) starts a small server and calls its tools. Workbench\'s is one Python file, standard library only, that calls this API.'),
    skill: t('A folder with a SKILL.md an agent reads when the job fits: how to hand work to Workbench, with a client script. Agents that read skills (Claude Code, OpenCode and others) pick it up by itself.'),
    loopback: t('The web app listens on 127.0.0.1 only, this machine. An agent token works only from this machine; your own token and one that speaks as you work wherever your link does, a tunnel of yours too.'),
    origin: t('Every request from a browser page that isn\'t this app\'s own is refused (its Origin or Sec-Fetch-Site), and the Host must be this machine\'s: another web page can\'t act on Workbench, even on localhost.'),
  }
  let bubbleN = 0
  function info(key: string, label: string): HTMLElement {
    const wrap = el('span', 'cn-info')
    const id = `cn-info-${++bubbleN}`
    const b = button('cn-q', '?', () => {
      const open = b.getAttribute('aria-expanded') === 'true'
      b.setAttribute('aria-expanded', String(!open))
      pop.hidden = open
    })
    b.setAttribute('aria-expanded', 'false')
    b.setAttribute('aria-controls', id)
    b.setAttribute('aria-label', t('What is {term}?', { term: label }))
    const pop = para('cn-pop', INFO[key] || '')
    pop.id = id
    pop.hidden = true
    wrap.append(b)
    return Object.assign(wrap, { pop })
  }
  // a term with its bubble: the term, the `?`, and the paragraph opening under the line
  function term(host: HTMLElement, text: string, key: string) {
    const i = info(key, text) as HTMLElement & { pop: HTMLElement }
    host.append(el('span', 'cn-term', text), i)
    return i.pop
  }

  // ---- state ----
  let root: HTMLElement | null = null
  let data: Data | null = null
  let fresh: Fresh | null = null
  let loading = false
  let failed = ''
  let checkTok = ''  // the live check's token: typed, or the one just made; never stored

  const fill = (text: string) => text.split('{name}').join(fresh?.name || 'my-agent')
  const tierWord = (tier: string) => tier === 'user' ? t('speaks as you') : t('agent')

  // ---- the live check: reachable / no token / refused ----
  async function check(out: HTMLElement) {
    out.className = 'cn-check'
    if (!checkTok) { out.textContent = t('No token checked: make one under Tokens, or paste one under Check a token.'); out.classList.add('cn-none'); return }
    out.textContent = t('Checking…')
    const ctl = new AbortController()
    const timer = setTimeout(() => ctl.abort(), CHECK_MS)
    try {
      // credentials omitted: the page's own session must not stand in for the token checked
      const r = await fetch('/api/v1/health', { headers: { Authorization: 'Bearer ' + checkTok }, credentials: 'omit', cache: 'no-store', signal: ctl.signal })
      const j = await r.json().catch(() => ({}))
      if (r.ok) {
        const who = j.caller?.name ? `${j.caller.name} (${tierWord(j.caller.tier)})` : t('your own key')
        out.textContent = t('Reachable: the token works, as {who}.', { who }) + ' ' + (j.listening ? t('A driver is listening.') : t('No driver is listening now: requests wait in the queue.'))
        out.classList.add('cn-ok')
      } else {
        out.textContent = t('Refused: {why}', { why: j.error ? t(String(j.error)) : `HTTP ${r.status}` })
        out.classList.add('cn-bad')
      }
    } catch {
      out.textContent = t('Not reachable from this browser.')
      out.classList.add('cn-bad')
    } finally { clearTimeout(timer) }
  }

  // ---- a copy-paste block ----
  function block(label: string, text: string, what = label): HTMLElement {
    const box = el('div', 'cn-block')
    const head = el('div', 'cn-block-head')
    head.append(el('span', 'cn-block-label', label), button('cn-copy', t('Copy'), () => copy(text, what)))
    const pre = el('pre', 'cn-pre')
    pre.tabIndex = 0
    pre.setAttribute('aria-label', label)
    pre.textContent = text
    box.append(head, pre)
    return box
  }
  function link(text: string, href?: string) {
    if (!href) return el('span', '', text)
    const a = el('a', 'cn-link', text)
    a.href = href; a.target = '_blank'; a.rel = 'noopener noreferrer'
    return a
  }

  // ---- what each way can do, from the server's tables ----
  function routeTable(routes: Route[]): HTMLElement {
    const table = el('table', 'cn-table')
    const cap = el('caption', 'sr-only', t('Each route, and which tokens may call it'))
    const head = el('tr')
    for (const h of [t('Route'), t('What it does'), t('Agent'), t('As you')]) head.append(el('th', '', h))
    table.append(cap, el('thead'), el('tbody'))
    table.tHead!.append(head)
    for (const r of routes) {
      const row = el('tr')
      const c = el('td'); c.append(el('code', '', `${r.method} ${r.path}`))
      row.append(c, el('td', '', t(r.says)), el('td', r.agent ? 'cn-yes' : 'cn-no', r.agent ? t('yes') : t('no')),
        el('td', r.delegate ? 'cn-yes' : 'cn-no', r.delegate ? t('yes') : t('your own key only')))
      table.tBodies[0].append(row)
    }
    const wrap = el('div', 'cn-scroll')
    wrap.tabIndex = 0
    wrap.setAttribute('role', 'region')
    wrap.setAttribute('aria-label', t('Routes'))
    wrap.append(table)
    return wrap
  }
  function toolList(tools: Tool[]): HTMLElement {
    const ul = el('ul', 'cn-tools')
    for (const tool of tools) {
      const li = el('li')
      li.append(el('code', '', tool.name), ` ${t(tool.says)} `, el('span', `cn-tier cn-tier-${tool.tier}`, tool.tier === 'user' ? t('speaks as you only') : t('any token')))
      ul.append(li)
    }
    if (!tools.length) ul.append(el('li', '', t('The MCP server isn\'t in this install.')))
    return ul
  }

  // ---- the handoff: plain Markdown another agent can act on alone ----
  // (in English, as everything the page hands an agent or the driver: only the page's own words are translated)
  function handoff(way: string, d: Data, withToken: boolean): string {
    const name = fresh?.name || 'my-agent'
    const tier = fresh?.tier || 'agent'
    const may = d.routes.filter(r => tier === 'user' ? r.delegate : r.agent)
    const auth = withToken && fresh
      ? `Send \`Authorization: Bearer ${fresh.token}\` (keep it secret; save it to a file only you read and give clients its path as WORKBENCH_TOKEN_FILE).`
      : `Send \`Authorization: Bearer <token>\`, read from the file named by WORKBENCH_TOKEN_FILE (e.g. ${fill(d.token_file)}). Ask the user for a token if you have none: they make one in Workbench's Connect page or with \`wb chat token add ${name}${tier === 'user' ? ' --as-user' : ''}\` in their own terminal.`
    const lines = [
      `# Workbench: ${way}`,
      '',
      'Workbench runs coding agents on this machine and hands bigger work to its driver, a Claude Code or OpenCode session in workbench mode (the orchestrator). You reach it through its local web chat API.',
      '',
      `- **URL:** ${d.url} (this machine only; every path also under /api/v1/)`,
      `- **Auth:** ${auth}`,
      `- **Authority:** ${tier === 'user' ? 'this token speaks as the user: your words count as theirs. Act only as they asked.' : 'an agent\'s: your requests are a teammate\'s, never the user\'s yes. The driver asks the user itself before anything that needs it (spending, pushing, deleting).'}`,
      `- **Calls:** ${may.map(r => `${r.method} ${r.path}`).join(', ')}`,
    ]
    const ex: Record<string, string> = {
      'the HTTP API': d.blocks.curl, 'the MCP server': d.blocks.generic_json, 'A2A': d.blocks.a2a_send, 'the skill': d.blocks.skill_client,
      'the wb CLI': d.blocks.wb, 'the Claude Code mod': d.blocks.mod, 'the OpenCode plugin': d.blocks.opencode_plugin,
    }
    if (way === 'A2A') lines.push(`- **Agent Card:** ${d.a2a.card} (no token); its endpoint ${d.a2a.endpoint}: SendMessage, SendStreamingMessage, GetTask, CancelTask`)
    if (way === 'the MCP server') lines.push(`- **Tools:** ${d.tools.filter(t => t.tier === 'agent' || tier === 'user').map(t => `${t.name} (${t.says})`).join('; ')}`)
    lines.push('- **Example:**', '', '```', fill(ex[way] || d.blocks.curl), '```', '',
      '- **When refused:** 401 `bad_token`: ask the user for a token; 401 `token_revoked`: ask for a new one; 403 `agent_forbidden`: that call is the user\'s alone; 403 `not_local`: agent tokens work only from this machine; 429: wait `retry_after` seconds.',
      `- **More:** ${d.links.api} (the API), ${d.links.openapi} (OpenAPI), ${d.links.skill} (the skill)`)
    return lines.join('\n')
  }

  // ---- the ways in ----
  interface Way { key: string; title: string; label: string; for: string; can: (d: Data) => HTMLElement[]; setup: (d: Data) => HTMLElement[]; live: (d: Data, out: HTMLElement) => void }
  const listening = (d: Data, tool: string, out: HTMLElement) => {
    const on = d.found.listening?.tool === tool
    out.className = `cn-check ${on ? 'cn-ok' : 'cn-none'}`
    out.textContent = on ? (d.found.listening?.model ? t('Listening now ({model}).', { model: d.found.listening.model }) : t('Listening now.'))
      : t('Not listening now: start it in workbench mode to take the chat.')
  }
  const tokenCheck = (_d: Data, out: HTMLElement) => { void check(out) }
  // `label` names the way in the handoff, which an agent reads: English, as the handoff is
  const WAYS: Way[] = [
    { key: 'http', title: t('HTTP API'), label: 'the HTTP API', for: t('Scripts, services and agents that make HTTP calls (Hermes-style agents, a bot, a CI job).'),
      can: d => [para('', t('One JSON API, bearer auth, the same for the page and every client. What each token may call:')), routeTable(d.routes)],
      setup: d => [block(t('Environment'), fill(d.blocks.env), t('the environment')), block('curl', fill(d.blocks.curl)), block('Python', fill(d.blocks.python))],
      live: tokenCheck },
    { key: 'mcp', title: t('MCP server'), label: 'the MCP server', for: t('Any MCP client: Claude Code or OpenCode used as a client, Cursor, desktop chat apps, other agents.'),
      can: d => [para('', t('At most five tools, so every client keeps its context. The tools a client sees follow its token:')), toolList(d.tools)],
      setup: d => [block('Claude Code', fill(d.blocks.claude_mcp), t('the claude mcp add line')), block(t('OpenCode (opencode.json)'), fill(d.blocks.opencode_json), t('the OpenCode block')),
        block(t('Any client with an mcpServers map'), fill(d.blocks.generic_json), t('the JSON'))],
      live: tokenCheck },
    { key: 'a2a', title: 'A2A', label: 'A2A', for: t('Any A2A client: an agent framework or another agent that finds agents by their Agent Card.'),
      can: d => [para('', t("The Agent Card, `{card}` (no token), names Workbench's skill and its endpoint, `{endpoint}`: SendMessage, SendStreamingMessage, GetTask and CancelTask (A2A {versions}), each the API route it maps to, at its token's authority. An agent's token cancels nothing; one that speaks as you takes a request back as Withdraw does.",
        { card: d.a2a.card, endpoint: d.a2a.endpoint, versions: d.a2a.versions.join(' ' + t('and') + ' ') }))],
      setup: d => [block(t('The Agent Card'), fill(d.blocks.a2a_card), t('the card line')), block(t('A request, with curl'), fill(d.blocks.a2a_send), t('the request'))],
      live: tokenCheck },
    { key: 'skill', title: t('The skill'), label: 'the skill', for: t('An agent that reads skills: it learns when to hand work over and how, with a client script.'),
      can: () => [para('', t('Teaches the agent to send one request with the repository and the goal, wait for the driver\'s reply, and follow up. It can do what its token can.'))],
      setup: d => [para('small', t('It lives in `{path}`.', { path: d.paths.skill || 'skill/agents/ask-workbench' })), block('Claude Code', fill(d.blocks.skill_claude), t('the install line')),
        block(t('Its client, from any shell'), fill(d.blocks.skill_client), t('the client line'))],
      live: tokenCheck },
    { key: 'cli', title: t('The wb CLI'), label: 'the wb CLI', for: t('Your shell and your own scripts: everything at your terminal\'s authority, no token needed.'),
      can: () => [para('', t('Every `wb` command. In a model\'s shell the gates still ask the user (API roles, sends upstream, tokens that speak as you).'))],
      setup: d => [block(t('Try it'), fill(d.blocks.wb), t('the commands'))],
      live: (d, out) => { out.className = `cn-check ${d.found.wb ? 'cn-ok' : 'cn-none'}`; out.textContent = d.found.wb ? t('wb is on the server\'s PATH.') : t('wb isn\'t on the server\'s PATH: run {path}, or add it.', { path: d.paths.wb || 'bin/wb' }) } },
    { key: 'mod', title: t('Claude Code mod'), label: 'the Claude Code mod', for: t('Claude Code as the driver: workbench mode (/workbench), the pane, the web chat.'),
      can: () => [para('', t('Claude Code delegates to agents, reviews and accepts; this chat\'s messages reach it as `[web chat]`.'))],
      setup: d => [block(t('Install'), fill(d.blocks.mod), t('the install lines'))],
      live: (d, out) => listening(d, 'claude', out) },
    { key: 'opencode', title: t('OpenCode plugin'), label: 'the OpenCode plugin', for: t('OpenCode as the driver, with any model it runs: the Workbench agent, its tools and the web chat.'),
      can: () => [para('', t('The same procedure as Claude Code\'s, native to OpenCode; this chat\'s messages reach it as `[web chat]`.'))],
      setup: d => [block(t('Install'), fill(d.blocks.opencode_plugin), t('the install line'))],
      live: (d, out) => listening(d, 'opencode', out) },
  ]

  // ---- drawing ----
  function drawHead(at: HTMLElement, d: Data) {
    at.append(el('h1', 'cn-title', t('Connect')))
    const intro = para('cn-intro', t('Build on Workbench from a script, another agent or an MCP client. Each block below is filled in for this machine: `{url}`.', { url: d.url }))
    at.append(intro)
    const terms = el('p', 'cn-terms small')
    const pops: HTMLElement[] = []
    for (const [word, k] of [[t('tokens'), 'token'], [t('authority'), 'authority'], [t('speaks as you'), 'user'], [t('the orchestrator'), 'orchestrator'], ['MCP', 'mcp'], ['A2A', 'a2a'], [t('skill'), 'skill'], [t('loopback'), 'loopback'], [t('Origin check'), 'origin']] as const) {
      pops.push(term(terms, word, k))
      terms.append(' ')
    }
    at.append(terms, ...pops)
    const links = el('p', 'cn-links small')
    links.append(t('Read more:') + ' ', link(t('the API'), d.links.api), ' · ', link(t('OpenAPI file'), d.links.openapi), ' · ',
      link(t('the skill\'s README'), d.links.skill), ' · ', link('A2A', d.links.a2a), ' · ', link(t('how the web chat works'), d.links.architecture))
    at.append(links)
  }

  function drawCheck(at: HTMLElement) {
    const card = el('section', 'card cn-card')
    card.setAttribute('aria-labelledby', 'cn-check-h')
    const h = el('h3', '', t('Check a token')); h.id = 'cn-check-h'
    const row = el('div', 'cn-row')
    const box = el('input', 'set-text cn-tok')
    box.type = 'password'; box.autocomplete = 'off'; box.spellcheck = false
    box.placeholder = 'wba-… or wbu-…'
    box.setAttribute('aria-label', t('A token to check'))
    box.value = checkTok
    const out = el('p', 'cn-check')
    out.setAttribute('role', 'status')
    box.addEventListener('input', () => { checkTok = box.value.trim() })
    box.addEventListener('keydown', e => { if (e.key === 'Enter') void check(out) })
    row.append(box, button('plain', t('Check'), () => void check(out)))
    card.append(h, para('small', t('Reachable, no token, or refused: what a client with this token gets. Never stored.')), row, out)
    at.append(card)
  }

  function drawWay(w: Way, d: Data): HTMLElement {
    const card = el('section', 'card cn-card cn-way')
    card.id = `cn-${w.key}`
    const h = el('h3', 'cn-way-h', w.title)
    h.id = `cn-${w.key}-h`
    card.setAttribute('aria-labelledby', h.id)
    const live = el('p', 'cn-check')
    live.setAttribute('role', 'status')
    w.live(d, live)
    card.append(h, para('cn-for', w.for), live)
    const can = el('details', 'cn-more')
    can.append(el('summary', '', t('What it can do')), ...w.can(d))
    const setup = el('details', 'cn-more')
    setup.open = true
    setup.append(el('summary', '', t('Set it up')), ...w.setup(d))
    // Give this to your agent: the handoff, the token only on a tick, only one just made
    const give = el('div', 'cn-give')
    const tick = el('label', 'cn-tick')
    const cb = el('input')
    cb.type = 'checkbox'
    cb.disabled = !fresh
    tick.append(cb, ' ' + (fresh ? t('Include the token ({name}, just made)', { name: fresh.name }) : t('Include the token (make one under Tokens first)')))
    give.append(button('plain cn-give-b', t('Give this to your agent'), () => copy(handoff(w.label, d, cb.checked && !!fresh), t('the handoff'))), tick)
    card.append(can, setup, give)
    return card
  }

  function drawTokens(at: HTMLElement, d: Data) {
    const card = el('section', 'card cn-card cn-tokens')
    card.id = 'cn-tokens'
    const h = el('h3', '', t('Tokens')); h.id = 'cn-tokens-h'
    card.setAttribute('aria-labelledby', h.id)
    card.append(h, para('small', t('Each client gets its own: revoke one and the others go on. Only you make them: here, or `wb chat token add <name>` in your terminal.')))
    // make one: a name, then an authority
    const form = el('form', 'cn-make')
    const name = el('input', 'set-text cn-name')
    name.placeholder = t('a name: hermes, ci-bot'); name.autocomplete = 'off'; name.spellcheck = false
    name.setAttribute('aria-label', t('The token\'s name: 1 to 32 of a-z, 0-9 and -'))
    name.maxLength = 32
    const seg = el('div', 'seg cn-seg')
    seg.setAttribute('role', 'radiogroup')
    seg.setAttribute('aria-label', t('Authority'))
    let tier = 'agent'
    const opts: HTMLButtonElement[] = []
    for (const [v, label] of [['agent', t('An agent\'s')], ['user', t('Speaks as you')]] as const) {
      const b = button('', label, () => { tier = v; for (const o of opts) o.setAttribute('aria-checked', String(o === b)); for (const o of opts) o.tabIndex = o === b ? 0 : -1 })
      b.setAttribute('role', 'radio')
      b.setAttribute('aria-checked', String(v === tier))
      b.tabIndex = v === tier ? 0 : -1
      b.addEventListener('keydown', e => WB.roving(e, opts))
      opts.push(b)
      seg.append(b)
    }
    const make = el('button', 'plain cn-make-b', t('Make a token'))
    make.type = 'submit'
    form.append(name, seg, make)
    form.addEventListener('submit', async e => {
      e.preventDefault()
      const n = name.value.trim()
      if (!NAME_RE.test(n)) { WB.toast(t('A name is 1 to 32 of a-z, 0-9 and -'), { error: true }); name.focus(); return }
      make.disabled = true
      try {
        const r = await WB.post('/api/tokens', { name: n, authority: tier })
        const j = await r.json().catch(() => ({}))
        if (!r.ok) { WB.toast(j.error ? t(String(j.error)) : t('Not made (HTTP {status})', { status: r.status }), { error: true }); return }
        fresh = { name: j.name, tier: j.authority, token: j.token }
        checkTok = j.token
        if (data) data.tokens = j.tokens
        name.value = ''
        draw()
        document.getElementById('cn-shown')?.focus()
      } catch {
        WB.toast(t('Not made: the computer didn\'t answer'), { error: true })
      } finally { make.disabled = false }
    })
    card.append(form)
    // shown once
    if (fresh) {
      const shown = el('div', 'cn-shown')
      shown.id = 'cn-shown'
      shown.tabIndex = -1
      shown.append(para('', (fresh.tier === 'user' ? t('{name}\'s token, shown this once: it speaks as you, so its holder\'s words count as yours.', { name: fresh.name })
        : t('{name}\'s token, shown this once.', { name: fresh.name })) + ' ' +
        t('Save it in a file only you read, such as `{file}` (mode 600), and give clients that path as WORKBENCH_TOKEN_FILE.', { file: fill(d.token_file) })),
        block(t('Token'), fresh.token, t('the token')), button('cn-ask', t('Done: hide it'), () => { fresh = null; draw() }))
      card.append(shown)
    }
    // the list
    const list = el('ul', 'cn-list')
    for (const tok of d.tokens) {
      const li = el('li', 'cn-tok-row')
      const top = el('div', 'cn-tok-top')
      top.append(el('b', '', tok.name), el('span', `cn-tier cn-tier-${tok.tier}`, tierWord(tok.tier)))
      const rev = button('plain cn-revoke', t('Revoke'), async () => {
        rev.disabled = true
        try {
          const r = await WB.post('/api/tokens', { revoke: tok.name })
          const j = await r.json().catch(() => ({}))
          if (!r.ok) { WB.toast(j.error ? t(String(j.error)) : t('Not revoked (HTTP {status})', { status: r.status }), { error: true }); return }
          if (fresh?.name === tok.name) fresh = null
          if (data) data.tokens = j.tokens
          WB.toast(t('Revoked {name}\'s token', { name: tok.name }))
          draw()
        } catch { WB.toast(t('Not revoked: the computer didn\'t answer'), { error: true }) } finally { rev.disabled = false }
      })
      rev.setAttribute('aria-label', t('Revoke {name}\'s token', { name: tok.name }))
      top.append(rev)
      const meta = el('p', 'small cn-meta')
      const made = el('span', '', t('made {when}', { when: ago(tok.made) })); made.title = when(tok.made)
      const used = el('span', '', t('last used {when}', { when: ago(tok.used) })); used.title = when(tok.used)
      meta.append(made, ' · ', used, ' · ', tn('{count} message lately|{count} messages lately', tok.sent))
      li.append(top, meta)
      if (tok.last) li.append(el('p', 'small cn-last', t('Latest: {text}', { text: tok.last.text })))
      list.append(li)
    }
    if (!d.tokens.length) list.append(el('li', 'small', t('No tokens yet.')))
    card.append(list)
    at.append(card)
  }

  function draw() {
    if (!root) return
    const at = root
    const keep = at.querySelector<HTMLElement>(':focus')?.id
    at.textContent = ''
    if (!data) {
      at.append(el('h1', 'cn-title', t('Connect')), el('p', 'small', failed || t('Loading…')))
      if (failed) at.append(button('plain', t('Try again'), () => void load()))
      return
    }
    drawHead(at, data)
    const cols = el('div', 'cn-cols')
    drawCheck(cols)
    drawTokens(cols, data)
    for (const w of WAYS) cols.append(drawWay(w, data))
    at.append(cols)
    if (keep) document.getElementById(keep)?.focus()
  }

  async function load() {
    if (loading) return
    loading = true
    try {
      const r = await WB.api('/api/connect')
      if (!r.ok) { const e = (await r.json().catch(() => ({}))).error; failed = e ? t(String(e)) : t('Couldn\'t load (HTTP {status})', { status: r.status }); data = null }
      else { data = await r.json() as Data; failed = '' }
    } catch {
      failed = t('Can\'t reach the computer.')
    } finally {
      loading = false
      draw()
    }
  }

  WB.view('connect', {
    mount(at: HTMLElement) { root = at; draw() },
    show() { void load() },
  })
})()
