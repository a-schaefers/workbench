// The Connect view (#1724, 2026-12-03; the owner: "the web app makes interop obvious"): one page
// where a builder sees which way into Workbench fits their job (the HTTP API, the MCP server, A2A,
// the skill, the wb CLI, the Claude Code mod, the OpenCode plugin), what each can do at each authority,
// and how to set it up on this machine, and where the tokens are made, listed and revoked. Two
// audiences: a person reads it; an AI tool is handed one block of it ("Copy for an AI tool", plain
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
    found: { wb: boolean; sandbox?: string | null; listening: { tool?: string; model?: string; effort?: string } | null }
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

  // ---- the info bubbles: a small `?` beside the word it explains (a card's title, the Tokens
  // line), opening one plain paragraph under it. The unslop pass (owner, 2026-12-04): a row of nine
  // of them under the intro was a glossary read before any of its terms was used.
  const INFO: Record<string, string> = {
    token: t('A secret a program sends in the `Authorization: Bearer …` header. It is shown once, when made, and Workbench keeps only its hash. A program token works only from this machine; your own link and a token that speaks as you also work through a tunnel you set up. A revoked token stops working at once.'),
    user: t('Its messages count as yours, a model\'s included: they reach the orchestrator agent marked `[web chat] (via <name>)`. It can change Settings, answer the prompts the orchestrator agent waits on (each answer recorded with the token\'s name) and read every conversation. It can\'t make or revoke tokens. The orchestrator agent never gets one, so it can\'t approve its own requests. Give one only to a program you trust as you trust your own terminal.'),
    mcp: t('The Model Context Protocol: an MCP client starts a small server and calls its tools. Workbench\'s is one Python script that calls the HTTP API.'),
    a2a: t('Agent2Agent, an open protocol: AI tools find each other through an Agent Card, a JSON file at a well-known path, and hand each other tasks over JSON-RPC.'),
    skill: t('A folder with a SKILL.md that an AI tool reads when a job fits it. Claude Code, OpenCode and other tools that read skills pick it up on their own.'),
    // the builders' pathways (2026-12-07): the two words the Sandboxes cards lean on
    lane: t('The kernel\'s sandbox (Landlock, on Linux): what a process may read, write and connect to, which nothing it runs can lift. A sandboxed agent\'s lane is empty: none of your files, no shell, one tool server.'),
    profile: t('A file of yours naming one MCP server, reached over a unix socket, that a sandboxed agent may use, and where its model may run. Any server that speaks MCP on a socket can be one.'),
  }
  let bubbleN = 0
  // the `?` and its paragraph: the caller puts the button beside the word and the paragraph under it
  function info(key: string, label: string): [HTMLButtonElement, HTMLElement] {
    const id = `cn-info-${++bubbleN}`
    const pop = para('cn-pop', INFO[key] || '')
    pop.id = id
    pop.hidden = true
    const b = button('cn-q', '?', () => {
      const open = b.getAttribute('aria-expanded') === 'true'
      b.setAttribute('aria-expanded', String(!open))
      pop.hidden = open
    })
    b.setAttribute('aria-expanded', 'false')
    b.setAttribute('aria-controls', id)
    b.setAttribute('aria-label', t('What is {term}?', { term: label }))
    return [b, pop]
  }
  // a card's title, with its `?` beside it when it has one: [the title row, the paragraph or null]
  function title(text: string, id: string, key?: string): [HTMLElement, HTMLElement | null] {
    const row = el('div', 'cn-head')
    const h = el('h3', '', text)
    h.id = id
    row.append(h)
    if (!key) return [row, null]
    const [b, pop] = info(key, text)
    row.append(b)
    return [row, pop]
  }

  // ---- state ----
  let root: HTMLElement | null = null
  let data: Data | null = null
  let fresh: Fresh | null = null
  let loading = false
  let failed = ''
  let checkTok = ''  // the live check's token: typed, or the one just made; never stored

  const fill = (text: string) => text.split('{name}').join(fresh?.name || 'my-agent')
  // the README's words (*Connecting other apps*): program tokens, and user tokens, "speaks as you" here
  const tierWord = (tier: string) => tier === 'user' ? t('speaks as you') : t('program')

  // ---- the live check: works / refused / not reachable, in Check a token alone (each way's card
  // said it again, and with no token each said "No token checked", five times: the unslop pass) ----
  async function check(out: HTMLElement) {
    out.className = 'cn-check'
    if (!checkTok) { out.textContent = t('Paste a token first.'); out.classList.add('cn-none'); return }
    out.textContent = t('Checking…')
    const ctl = new AbortController()
    const timer = setTimeout(() => ctl.abort(), CHECK_MS)
    try {
      // credentials omitted: the page's own session must not stand in for the token checked
      const r = await fetch('/api/v1/health', { headers: { Authorization: 'Bearer ' + checkTok }, credentials: 'omit', cache: 'no-store', signal: ctl.signal })
      const j = await r.json().catch(() => ({}))
      if (r.ok) {
        // a sentence per kind: "speaks as you" slotted into "{kind} token" read wrong (the reader judge, 2026-12-04)
        const who = !j.caller?.name ? t('Works: your own key.')
          : j.caller.tier === 'user' ? t('Works: {name}, a token that speaks as you.', { name: j.caller.name })
          : t('Works: {name}, a program token.', { name: j.caller.name })
        out.textContent = who + ' ' + (j.listening ? t('The orchestrator agent is listening.') : t('The orchestrator agent isn\'t listening: requests wait until it is.'))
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
    for (const h of [t('Route'), t('What it does'), t('Program'), t('Speaks as you')]) head.append(el('th', '', h))
    table.append(cap, el('thead'), el('tbody'))
    table.tHead!.append(head)
    for (const r of routes) {
      const row = el('tr')
      // the path may break after a slash on a phone, so the table fits without scrolling sideways
      const code = el('code', '', `${r.method} `)
      r.path.split('/').forEach((part, i) => { if (i) code.append('/', document.createElement('wbr')); code.append(part) })
      const c = el('td'); c.append(code)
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
      : `Send \`Authorization: Bearer <token>\`, read from the file named by WORKBENCH_TOKEN_FILE (e.g. ${fill(d.token_file)}). Ask the user for a token if you have none: they make one in Workbench's Connect page or with \`wb server token add ${name}${tier === 'user' ? ' --as-user' : ''}\` in their own terminal.`
    const lines = [
      `# Workbench: ${way}`,
      '',
      'Workbench\'s orchestrator agent, a Claude Code or OpenCode session on this machine, takes requests and hands coding work to its subagents. You reach it through Workbench\'s local web API.',
      '',
      `- **URL:** ${d.url} (this machine only; every path also under /api/v1/)`,
      `- **Auth:** ${auth}`,
      `- **Authority:** ${tier === 'user' ? 'this token speaks as the user: your messages count as theirs. Act only as they asked.' : 'a program token: your requests are a teammate\'s and never approve anything for the user. The orchestrator agent asks the user itself before anything that needs approval (spending, pushing, deleting).'}`,
      `- **Calls:** ${may.map(r => `${r.method} ${r.path}`).join(', ')}`,
    ]
    const ex: Record<string, string> = {
      'the HTTP API': d.blocks.curl, 'the MCP server': d.blocks.generic_json, 'A2A': d.blocks.a2a_send, 'the skill': d.blocks.skill_client,
      'the wb CLI': d.blocks.wb, 'the Claude Code mod': d.blocks.mod, 'the OpenCode plugin': d.blocks.opencode_plugin,
      ...(d.blocks.driver_curl ? { 'the model and effort': d.blocks.driver_curl } : {}),
      ...(d.blocks.controls_curl ? { 'the controls': d.blocks.controls_curl } : {}),
      ...(d.blocks.sandbox_curl ? { 'a sandboxed conversation': d.blocks.sandbox_curl, 'a sandbox profile': `${d.blocks.profile_server}\n${d.blocks.profile_add}`, 'wb sandbox-run': d.blocks.sandbox_run } : {}),
    }
    if (way === 'A2A') lines.push(`- **Agent Card:** ${d.a2a.card} (no token); its endpoint ${d.a2a.endpoint}: SendMessage, SendStreamingMessage, GetTask, CancelTask`)
    // the model and effort (2026-12-05): the shapes in full, so a tool handed this alone can build on
    // them, every refusal it can meet named by `code` (the driver's twenty-fourth review, 2026-12-06:
    // 404 no_thread read as an older Workbench, and 403 agent_forbidden meant two things). This
    // Workbench lets every token reach /api/driver (AGENT_MAY), so agent_forbidden there is an older one's
    if (way === 'the model and effort') lines.push('- **Model and effort:** `GET /api/v1/driver?repo=<the project\'s absolute path>` (or `thread=<id>`, or neither: a token scoped to one project, that one\'s; else the conversation listening) answers `{thread, driver: {tool: "claude"|"opencode", model, effort}, models: [{id, source}], efforts, free_text}`; `POST /api/v1/driver` with `{repo|thread, model?, effort?}` sets either from that conversation\'s next turn (a turn running goes on as it began). Any model id the orchestrator agent takes is accepted, listed or not; a new model drops an effort set before it unless the same request names one: under Claude Code it then runs at the session\'s own level (`/effort`) where there is one, else at the model\'s default; on OpenCode, at the model\'s default variant. 400 `bad_effort` or `no_effort`: a level that model hasn\'t; 409 `not_registered`: that conversation isn\'t on the roster yet (it registers in workbench mode with the web chat on), set it again then; 400 `bad_model`: an empty, over-long or placeholder model, or on OpenCode one that isn\'t `provider/id`; 404 `no_thread`: no conversation there (none runs in that project, or nothing listens); 403 `not_yours` or `out_of_scope`: that conversation is outside this token\'s reach (the token still works). Tell them apart by `code`, not status: a Workbench older than this answers 404 `not_found` to a user\'s or delegate\'s token and 403 `agent_forbidden` to an agent\'s token: read either as "this Workbench can\'t do that yet" (the user updates it with `wb update`).')
    // a conversation's controls (2026-12-05): the shapes in full, as the model and effort's
    // neither named: a scoped token's own project, as interrupt_target picks (the batch's third review, 2026-12-05)
    if (way === 'the controls') lines.push('- **Controls:** each takes `repo=<the project\'s absolute path>` (or `thread=<id>`, or neither: a token scoped to one project, that one\'s; one scoped to several names one, else 400; else the conversation listening). `GET /api/v1/usage` answers `{thread, context: {used, limit, percent}|null, limits: [{kind, percent, resets_at}]|null}` (`kind` the host\'s own name for a rate-limit window: show it as given); `GET /api/v1/activity` `{thread, state: "idle"|"working"|"waiting", line, tool, what, since}`; `GET /api/v1/mode` `{thread, mode, modes, settable}`; `POST /api/v1/mode` `{repo|thread, mode}` switches it from the next prompt where `settable` (OpenCode\'s agent; a program token only to build, plan or workbench, the Workbench agent: 403 `user_only`; Claude Code 409 `not_settable`), and on OpenCode the conversation stays reachable on the agent it switched to (only a switch made in its terminal takes it out: then its messages wait and these routes answer 404 `no_thread` until the user types there on the Workbench agent); `POST /api/v1/compact` `{repo|thread, instructions?}` answers `{thread, compacted, applies: "now"|"next_turn"}`. The stream sends `event: usage` and `event: activity` as they change. 409 `not_here`: wb runs that conversation itself; 409 `no_answer`: its host didn\'t answer (it may predate this). A Workbench older than this answers 404 `not_found` (403 `agent_forbidden` to a program token).')
    // the builders' pathways (2026-12-07): the shapes in full, as the model and effort's
    if (way === 'a sandboxed conversation') lines.push('- **Sandboxed conversations:** `GET /api/v1/thread/new` lists `profiles: [{profile, ok, why?, code?, description?}]`. `POST /api/v1/thread/new` with `{repo, driver: "opencode", text, cid?, profile}` opens a conversation whose agent runs in that profile\'s empty lane with its one MCP server, answered `{message, thread, routed: "headless", resume: null}`: only with the user\'s own key or a token that speaks as the user (the one that opened it is then the only token that reaches it; a program token gets 403 `agent_forbidden`). Later messages: `POST /api/v1/send` `{thread, text}`, text only. Read it only with `profiles=1` on `GET /api/v1/state`, `/stream`, `/wait` and `/thread/state`: without the flag it is left out. A profile that can\'t run is 409 with its `code` (`profile_not_started`, `profile_no_answer`, `profile_model`, `profile_model_unreachable`, `profile_local_net`, `profile_old_landlock`, …) and `why`, the fix in its words; the same code ends a refused turn\'s error row. Its replies are ordinary rows (`from: "claude"`); a push of one says only `a reply from sandbox: <profile>`. The MCP server and the skill\'s script can\'t open or read one: use this API.')
    if (way === 'a sandbox profile') lines.push('- **A profile:** `wb profiles add <name> --server <server> --model any|local [--socket PATH] [--role ROLE] [--description "<one sentence>"]` writes `~/.config/workbench/profiles/<name>.json` (the user\'s to run, in their terminal); `wb profiles` (or `--json`) says whether each can run. The server speaks MCP on a unix socket, one connection a message: `POST /mcp` with a Content-Length and the JSON-RPC message, answered 200 with one JSON-RPC message and its Content-Length (202 for a notification), no token, no Origin. The socket is in a directory of its own (the user\'s, mode 700, no other socket in it; never /tmp, /run, the home or the runtime directory itself). The agent sees its tools as `<server>_<tool>` and nothing else. It runs only on Linux with Landlock ABI 9 or newer and the lane on; `local` only where the agent gets a network namespace of its own (`profile_local_net` elsewhere).')
    if (way === 'wb sandbox-run') lines.push('- **The calling program in a lane:** `wb sandbox-run [--token NAME] [--token-file FILE] [--dir DIR] [--read PATH]... -- PROGRAM [ARGS...]`, run by the user in their own terminal (refused from a model\'s or an agent\'s shell), runs PROGRAM where it reads the system and its own files, writes only an empty home of its own and `--dir`, and connects only to the web app\'s port. Its environment: PATH, LANG, HOME, TMPDIR, `WORKBENCH_URL`, and with `--token` `WORKBENCH_TOKEN` (read from ~/.workbench-tokens/NAME, checked against the one Workbench keeps). Exit 3 where the lane can\'t hold (no Landlock ABI 9, macOS, the lane off), else the program\'s own status.')
    if (way === 'the MCP server') lines.push(`- **Tools:** ${d.tools.filter(t => t.tier === 'agent' || tier === 'user').map(t => `${t.name} (${t.says})`).join('; ')}`)
    lines.push('- **Example:**', '', '```', fill(ex[way] || d.blocks.curl), '```', '',
      // a turn that failed on its host (2026-12-05): clients waited for good on one
      '- **A failed turn:** a reply with `kind: "error"` means the turn holding your message failed on its host (`code`, the host\'s word such as `usage_limit`; `text`; `resets_at`, epoch seconds): show it as an error and stop waiting; send it again (after `resets_at`) unless its `retry` is `"auto"`, when the real answer follows.',
      `- **When refused:** 401 \`bad_token\`: ask the user for a token; 401 \`token_revoked\`: ask for a new one; ${way === 'the model and effort' ? '' : '403 `agent_forbidden`: that call is the user\'s alone; '}403 \`not_local\`: program tokens work only from this machine; 429: wait \`retry_after\` seconds.`,
      `- **More:** ${d.links.api} (the API), ${d.links.openapi} (OpenAPI), ${d.links.skill} (the skill)`)
    return lines.join('\n')
  }

  // ---- the ways in ----
  // `shown`: whether the card is drawn at all (the model and effort's, only when the server sends its block)
  interface Way { key: string; title: string; info?: string; label: string; for: string; can: (d: Data) => HTMLElement[]; setup: (d: Data) => HTMLElement[]; live: (d: Data, out: HTMLElement) => void; shown?: (d: Data) => boolean }
  const listening = (d: Data, tool: string, out: HTMLElement) => {
    const on = d.found.listening?.tool === tool
    const drv = STORY_DRIVERS[tool === 'claude' ? 'claude-code' : 'opencode'] || STORY_DRIVERS['any']!
    out.className = `cn-check ${on ? 'cn-ok' : 'cn-none'}`
    out.textContent = on ? (d.found.listening?.model ? t('Listening ({model}).', { model: d.found.listening.model }) : t('Listening.'))
      : t('Not listening. Start {app} {listen}.', { app: drv.app!, listen: drv.listen! })
  }
  const nothing = () => {}  // a way the token check covers: Check a token says it, once
  // whether this computer holds a sandbox's lane (the server's `found.sandbox`: null when it does)
  const sandboxLive = (d: Data, out: HTMLElement) => {
    const why = d.found.sandbox
    out.className = `cn-check ${why ? 'cn-none' : 'cn-ok'}`
    out.textContent = why ? t('This computer can\'t hold a sandbox: {why}', { why }) : t('This computer can hold a sandbox.')
  }
  // `label` names the way in the handoff, which an AI tool reads: English, as the handoff is
  const WAYS: Way[] = [
    { key: 'http', title: t('HTTP API'), label: 'the HTTP API', for: t('For scripts and services that make HTTP calls, such as a bot or a CI job.'),
      can: d => [para('', t('A JSON API with the token in a bearer header: the API this page uses. A request from another web page is refused, even on localhost. What each token can call:')), routeTable(d.routes)],
      setup: d => [block(t('Environment'), fill(d.blocks.env), t('the environment')), block('curl', fill(d.blocks.curl)), block('Python', fill(d.blocks.python))],
      live: nothing },
    { key: 'mcp', title: t('MCP server'), info: 'mcp', label: 'the MCP server', for: t('For MCP clients, such as Cursor or Gemini CLI.'),
      can: d => [para('', t('Which tools a client sees depends on its token:')), toolList(d.tools)],
      setup: d => [block('Claude Code', fill(d.blocks.claude_mcp), t('the claude mcp add line')), block(t('OpenCode (opencode.json)'), fill(d.blocks.opencode_json), t('the OpenCode block')),
        block(t('Any client with an mcpServers map'), fill(d.blocks.generic_json), t('the JSON'))],
      live: nothing },
    { key: 'a2a', title: 'A2A', info: 'a2a', label: 'A2A', for: t('For AI tools and frameworks that speak A2A.'),
      can: d => [para('', t('Workbench\'s Agent Card, `{card}`, needs no token. Its endpoint, `{endpoint}`, takes SendMessage, SendStreamingMessage, GetTask and CancelTask (A2A {versions}), each with the same access as the HTTP API route it maps to. Only a token that speaks as you can cancel a request.',
        { card: d.a2a.card, endpoint: d.a2a.endpoint, versions: d.a2a.versions.join(' ' + t('and') + ' ') }))],
      setup: d => [block(t('The Agent Card'), fill(d.blocks.a2a_card), t('the card line')), block(t('Send a message'), fill(d.blocks.a2a_send), t('the request'))],
      live: nothing },
    { key: 'skill', title: t('The ask-workbench skill'), info: 'skill', label: 'the skill', for: t('For AI tools that read skills, such as Hermes Agent.'),
      can: () => [para('', t('It teaches the tool when to hand work over and gives it a script that sends one request, with the repository and the goal, and waits for the orchestrator agent\'s reply. It can do what its token can.'))],
      setup: d => [para('small', t('Its folder: `{path}`', { path: d.paths.skill || 'skill/agents/ask-workbench' })), block('Claude Code', fill(d.blocks.skill_claude), t('the install line')),
        block(t('Its script, from any shell'), fill(d.blocks.skill_client), t('the script line'))],
      live: nothing },
    { key: 'cli', title: t('The wb CLI'), label: 'the wb CLI', for: t('For your own shell and scripts. It needs no token.'),
      can: () => [para('', t('Every `wb` command, with your terminal\'s access. Run from a model\'s shell, a command that needs your approval still asks you.'))],
      setup: d => [block(t('Try it'), fill(d.blocks.wb), t('the commands'))],
      live: (d, out) => { out.className = `cn-check ${d.found.wb ? 'cn-ok' : 'cn-none'}`; out.textContent = d.found.wb ? t('wb is on this machine\'s PATH.') : t('wb isn\'t on this machine\'s PATH: run {path}, or add its folder to the PATH.', { path: d.paths.wb || 'bin/wb' }) } },
    { key: 'mod', title: t('Claude Code plugin'), label: 'the Claude Code plugin', for: t('Runs the orchestrator agent in Claude Code.'),
      can: () => [para('', t('Claude Code hands work to subagents, reviews it and accepts it. Messages from this web app reach it marked `[web chat]`.'))],
      setup: d => [block(t('Install'), fill(d.blocks.mod), t('the install lines'))],
      live: (d, out) => listening(d, 'claude', out) },
    { key: 'opencode', title: t('OpenCode plugin'), label: 'the OpenCode plugin', for: t('Runs the orchestrator agent in OpenCode, with any model OpenCode runs.'),
      can: () => [para('', t('The same work as in Claude Code, as OpenCode\'s Workbench agent. Messages from this web app reach it marked `[web chat]`.'))],
      setup: d => [block(t('Install'), fill(d.blocks.opencode_plugin), t('the install line'))],
      live: (d, out) => listening(d, 'opencode', out) },
    // The model and effort (2026-12-05; the owner: integrations other than his own must find how to
    // set them): what the orchestrator agent's next turn runs on, read and set by any token
    { key: 'driver', title: t('Set the model and effort'), label: 'the model and effort', shown: d => !!d.blocks.driver_curl,
      for: t('For a program that picks the model the orchestrator agent runs on, and how hard it thinks.'),
      can: () => [
        para('', t('`{get}` answers with what the next turn runs on, `{shape}`, and the models and effort levels to choose from. `{post}` with a model, an effort or both sets them from the next turn: a turn already running finishes as it began.',
          { get: 'GET /api/v1/driver', shape: '{thread, driver: {tool, model, effort}, models, efforts}', post: 'POST /api/v1/driver' })),
        para('', t('Name the conversation with `{repo}` (its project\'s path) or `{thread}`; with neither, it is your token\'s one project if it is scoped to one (name one if it has several), else the one listening. Any model name the orchestrator agent takes is accepted, listed or not, and a new model drops an effort set before it: it runs at the session\'s own level under Claude Code where there is one, else at its own default. Claude Code\'s efforts are low, medium, high, xhigh and max; an OpenCode model\'s are its variants.',
          { repo: 'repo', thread: 'thread' })),
        // `wb driver` alone sets the conversation whose shell runs it; elsewhere it needs the thread (the review, 2026-12-05)
        para('', t('The same through the MCP server\'s `{tool}` tool, the skill\'s script (`{flags}`), or `{wb}`: in a conversation\'s own shell it sets that conversation; from any other shell, add `{thread}`.',
          { tool: 'set_driver', flags: '--driver, --model, --effort', wb: 'wb driver --model … --effort …', thread: '--thread <id>' })),
        // an older Workbench's two answers (the review, 2026-12-05): its allow-list refuses an agent's token before its 404
        para('', t('A Workbench older than this answers `{nf}` to your own key or a token that speaks as you, and `{af}` to a program token. Read either as "this Workbench can\'t do that yet": the user updates it with `{wb}`.',
          { nf: '404 not_found', af: '403 agent_forbidden', wb: 'wb update' })),
      ],
      setup: d => [block(t('Show the choices, then set a model or an effort: yours in place of {m} and {e}', { m: '<model>', e: '<effort>' }), fill(d.blocks.driver_curl || ''), t('the requests'))],
      live: (d, out) => {
        const l = d.found.listening
        out.className = `cn-check ${l ? 'cn-ok' : 'cn-none'}`
        out.textContent = !l ? t('Nothing is listening now. By project, a setting reaches only a conversation Workbench runs there or one still live; otherwise it is 404 no_thread until one listens.')
          : l.model && l.effort ? t('Now on {model}, effort {effort}.', { model: l.model, effort: l.effort })
          : l.model ? t('Now on {model}.', { model: l.model }) : t('Listening.')
      } },
    // A conversation's controls (2026-12-05): what a client shows of the orchestrator agent beside its
    // terminal (how full its context and limits are, what it is doing, its mode) and its /compact
    { key: 'controls', title: t('See its usage, compact it'), label: 'the controls', shown: d => !!d.blocks.controls_curl,
      for: t('For a program that shows how full the orchestrator agent\'s context is, what it is doing, or compacts it.'),
      can: () => [
        para('', t('`{usage}` answers with its context, `{ctx}`, and its rate limits, each under the host\'s own name (`{kinds}`): show the name as given. `{activity}` says whether it is idle, working or waiting for you, in this web app\'s words. The stream sends `{ev}` as they change.',
          { usage: 'GET /api/v1/usage', ctx: '{used, limit, percent}', kinds: 'five_hour, seven_day', activity: 'GET /api/v1/activity', ev: 'event: usage, event: activity' })),
        para('', t('`{compact}` asks its host to compact the conversation now, or at the end of a turn already running; `{instr}` says what the summary must keep. `{mode}` reads its mode; on OpenCode, the agent it runs as, which a POST switches from the next prompt (a program token only to build, plan or the Workbench agent). The conversation stays reachable here on the agent it switched to; a switch made in its terminal takes it out of the web chat until the user types there on the Workbench agent again. Claude Code\'s mode is changed only in its terminal (Shift+Tab).',
          { compact: 'POST /api/v1/compact', instr: 'instructions', mode: 'GET /api/v1/mode' })),
        para('', t('Name the conversation with `{repo}` or `{thread}`, as for the model and effort. A Workbench older than this answers `{nf}` (or `{af}` to a program token).',
          { repo: 'repo', thread: 'thread', nf: '404 not_found', af: '403 agent_forbidden' })),
      ],
      setup: d => [block(t('Usage, activity and mode, then a compaction'), fill(d.blocks.controls_curl || ''), t('the requests'))],
      live: (d, out) => {
        const l = d.found.listening
        out.className = `cn-check ${l ? 'cn-ok' : 'cn-none'}`
        // a token scoped to several projects gets a 400 with nothing named, never "its own" (the batch's fourth review, 2026-12-05)
        out.textContent = l ? t('Listening: these answer for it when nothing is named, unless your token is scoped: to one project, that one\'s; to several, name one.') : t('Nothing is listening now: name a conversation by its project or thread.')
      } },
    // The builders' pathways (2026-12-07; the owner: "you just provide the architecture and pathways for
    // builders"): a sandboxed agent from any client, any MCP server as its one tool server, and the
    // calling program held too. Generic on purpose: the Emacs commander is one client among those built
    { key: 'sandboxed', title: t('Talk to a sandboxed agent'), info: 'lane', label: 'a sandboxed conversation', shown: d => !!d.blocks.sandbox_curl,
      for: t('For a client that lets you talk to an agent with one tool server and nothing else of yours.'),
      can: () => [
        para('', t('`{post}` with `{profile}` opens a conversation whose agent runs in that profile\'s empty lane: it reads none of your files, has no shell, file or web tool, and reaches only its model and the profile\'s one MCP server. `{get}` lists the profiles, each `ok` or why not, with a `code` such as `{code}`. Later messages go to `{send}` with its `thread`, text only.',
          { post: 'POST /api/v1/thread/new', profile: 'profile', get: 'GET /api/v1/thread/new', code: 'profile_not_started', send: 'POST /api/v1/send' })),
        para('', t('Read it with `{flag}` on `{routes}`: without the flag a sandboxed conversation is left out as if it weren\'t there, so a client from before them never shows its words without care. A push of one says only `{push}`.',
          { flag: 'profiles=1', routes: 'GET /api/v1/state, /stream, /wait, /thread/state', push: 'a reply from sandbox: <profile>' })),
        para('', t('Who reaches it: your own key, and the one token that speaks as you that opened it. Never a program token, never another token: a program speaking as you, or any agent with a shell, that read its words would be an unsandboxed model reading what the sandbox keeps in. A route that refuses it answers as for a conversation that isn\'t there.')),
        para('', t('The MCP server and the skill\'s script can\'t open one or read it: they send neither `{profile}` nor `{flag}`. Use the HTTP API, or this web app\'s own chat. Where this computer gives the agent a network of its own (a namespace with nothing but its loopback), every profile runs there, and one whose model is `{local}` runs at all; elsewhere `{any}` runs on the lane alone and `{local}` is refused with `{code}`.',
          { profile: 'profile', flag: 'profiles=1', any: 'any', local: 'local', code: 'profile_local_net' })),
      ],
      setup: d => [block(t('The profiles, one opened in this project, its replies: yours in place of {p} and {m}', { p: '<profile>', m: '<message id>' }), fill(d.blocks.sandbox_curl || ''), t('the requests'))],
      live: (d, out) => sandboxLive(d, out) },
    { key: 'profile', title: t('Serve any MCP server as a profile'), info: 'profile', label: 'a sandbox profile', shown: d => !!d.blocks.profile_add,
      for: t('For your own MCP server, or anyone\'s, that a sandboxed agent should use: a mail reader, a browser, a database.'),
      can: () => [
        para('', t('A profile is a file of yours, `{file}`: a sandboxed agent with exactly one MCP server, reached over a unix socket. `{add}` writes one. `{any}` runs its agent on the role\'s model as set, which the lane must reach: Workbench\'s key proxy, or a model server on this computer\'s loopback. `{local}` keeps it to a model on this computer, and runs only where the agent can have a network of its own.',
          { file: '~/.config/workbench/profiles/<name>.json', add: 'wb profiles add <name> --server <server> --model any|local', any: '--model any', local: '--model local' })),
        para('', t('The server speaks MCP on the socket, one connection a message: `{post}` with a Content-Length, answered with one JSON-RPC message and its own Content-Length (202 for a notification). No token: the socket\'s mode and the lane are the check. The example below is a whole one, standard library only.',
          { post: 'POST /mcp' })),
        para('', t('The socket sits in a directory of its own: yours, mode 700, holding no other socket; never `{dirs}`, your home or your runtime directory itself, since the lane grants the directory. The agent sees its tools as `{tools}` and nothing else.',
          { dirs: '/tmp, /run', tools: '<server>_<tool>' })),
        para('', t('`{wb}` says whether each can run: its file, this computer (Linux with Landlock ABI 9 or newer and the lane on; never macOS), its socket answering a ping, and its model. A refusal says what is missing and how to fix it: nothing runs on less.',
          { wb: 'wb profiles' })),
      ],
      setup: d => [block(t('A server: save it as my_server.py'), d.blocks.profile_server || '', t('the server')),
        block(t('Start it, add the profile, check it'), d.blocks.profile_add || '', t('the commands'))],
      live: (d, out) => sandboxLive(d, out) },
    { key: 'sandboxrun', title: t('Sandbox the program that calls in'), label: 'wb sandbox-run', shown: d => !!d.blocks.sandbox_run,
      for: t('For a bot, a script or another agent you give a token: run it where it reaches Workbench and nothing else.'),
      can: d => [
        para('', t('`{cmd}` runs the program in an empty lane: it reads the system and its own files, writes only an empty home of its own (and `{dir}`), and connects to one TCP port, this web app\'s: where this computer makes one, from a network of its own that has nothing but its loopback, where that port is carried to this web app alone. Its environment is built from nothing: PATH, LANG, HOME, TMPDIR, `{url}`, and with `{token}` the token as `{tvar}`, the names the skill\'s script and the MCP server read.',
          { cmd: 'wb sandbox-run -- PROGRAM', dir: '--dir', url: 'WORKBENCH_URL', token: '--token NAME', tvar: 'WORKBENCH_TOKEN' })),
        para('', t('The token is one you made here or with `{add}`, read from `{file}` and checked against the one Workbench keeps. The program gets the token, never the file, and it is never printed. Its exit status is the program\'s.',
          { add: 'wb server token add', file: fill(d.token_file) })),
        para('', t('It runs only from your own terminal: from an agent\'s or a model\'s shell it is refused, so no agent hands a token to a program of its own choosing. Where the lane can\'t hold, it refuses and runs nothing. Where no network of its own can be made, it says so in one line and runs on the lane\'s port rule alone, which sees the port and not the address: then this web app\'s port on any host stays open.')),
      ],
      setup: d => [block(t('The skill\'s script, then your own bot, in the lane'), fill(d.blocks.sandbox_run || ''), t('the commands'))],
      live: (d, out) => sandboxLive(d, out) },
  ]

  // ---- drawing ----
  // The sections (sections.ts; the owner, 2026-12-04: "The connect tab also needs a top bar menu and
  // natural headings with divisions to figure out what the hell is going on there"): the programs let in
  // (the tokens and their check), the ways a program connects, and where the orchestrator agent itself
  // runs; each a heading and a line saying what it is for
  const S = wbSections('connect', t('Connect sections'))
  const SECTIONS: { id: string; title: string; blurb: string; ways: string[] }[] = [
    { id: 'tokens', title: t('Programs connected'), ways: [],
      blurb: t('Each program that talks to the orchestrator agent gets a token of its own. Make one here, see when each was last used, check that one works, or revoke one to shut that program out.') },
    { id: 'ways', title: t('Connect a program'), ways: ['http', 'mcp', 'a2a', 'skill'],
      blurb: t('Pick the way that fits the program: each card says what it can do and how to set it up on this computer.') },
    { id: 'agent', title: t('The orchestrator agent'), ways: ['cli', 'mod', 'opencode', 'driver', 'controls'],
      blurb: t('It runs in Claude Code or OpenCode on this computer, through their plugins. The wb command works from your own shell, with no token. Any program with a token can set the model it runs on and its effort.') },
    { id: 'sandbox', title: t('Sandboxes'), ways: ['sandboxed', 'profile', 'sandboxrun'],
      blurb: t('An agent that holds one tool server and nothing else of yours, any MCP server as that tool server, and the program that calls in held too. The ways above stay as they are, unsandboxed: the orchestrator agent and your programs run as before.') },
  ]
  function drawHead(at: HTMLElement, d: Data) {
    at.append(el('h1', 'cn-title', t('Connect')))
    const intro = para('cn-intro', t('Let scripts and AI tools talk to the orchestrator agent. The setup below is filled in for this machine, at `{url}`.', { url: d.url }))
    at.append(intro)
    const links = el('p', 'cn-links small')
    links.append(t('Docs:') + ' ', link(t('the HTTP API'), d.links.api), ' · ', link(t('its OpenAPI file'), d.links.openapi), ' · ',
      link(t('the skill'), d.links.skill), ' · ', link('A2A', d.links.a2a), ' · ', link(t('how the web app works'), d.links.architecture),
      ...(d.links.builders ? [' · ', link(t('building on the sandbox'), d.links.builders)] : []))
    at.append(links)
  }

  function drawCheck(at: HTMLElement) {
    const card = el('section', 'card cn-card')
    card.setAttribute('aria-labelledby', 'cn-check-h')
    const [head] = title(t('Check a token'), 'cn-check-h')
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
    card.append(head, para('small', t('See whether a program using this token gets through. The page doesn\'t keep it.')), row, out)
    at.append(card)
    if (checkTok) void check(out)  // a token just made: checked at once
  }

  function drawWay(w: Way, d: Data): HTMLElement {
    const card = el('section', 'card cn-card cn-way')
    card.id = `cn-${w.key}`
    const [head, pop] = title(w.title, `cn-${w.key}-h`, w.info)
    card.setAttribute('aria-labelledby', `cn-${w.key}-h`)
    const live = el('p', 'cn-check')
    live.setAttribute('role', 'status')
    w.live(d, live)
    card.append(head, ...(pop ? [pop] : []), para('cn-for', w.for), live)
    const can = el('details', 'cn-more')
    can.append(el('summary', '', t('What it can do')), ...w.can(d))
    const setup = el('details', 'cn-more')
    setup.open = true
    setup.append(el('summary', '', t('Set it up')), ...w.setup(d))
    // Copy for an AI tool: the handoff, the token only on a tick, only one just made; no tick
    // without one (a disabled "make one under Tokens first" in every card: the unslop pass)
    const give = el('div', 'cn-give')
    const cb = el('input')
    cb.type = 'checkbox'
    give.append(button('plain cn-give-b', t('Copy for an AI tool'), () => copy(handoff(w.label, d, cb.checked && !!fresh), t('the instructions'))))
    if (fresh) {
      const tick = el('label', 'cn-tick')
      tick.append(cb, ' ' + t('Include {name}\'s token', { name: fresh.name }))
      give.append(tick)
    }
    card.append(can, setup, give)
    return card
  }

  function drawTokens(at: HTMLElement, d: Data) {
    const card = el('section', 'card cn-card cn-tokens')
    card.id = 'cn-tokens'
    const [head, pop] = title(t('Tokens'), 'cn-tokens-h', 'token')
    card.setAttribute('aria-labelledby', 'cn-tokens-h')
    // the README's two kinds (*Access and approval*): program tokens, and user tokens ("speaks as you")
    const kinds = para('small', t('Make one for each program, so revoking one leaves the others working. A program token sends requests and reads the replies in its own conversations. A token that speaks as you can also approve actions and change Settings.'))
    const [q, more] = info('user', t('a token that speaks as you'))
    kinds.append(' ', q)
    card.append(head, pop!, kinds, more)
    // make one: a name, then an authority
    const form = el('form', 'cn-make')
    const name = el('input', 'set-text cn-name')
    name.placeholder = t('Name, such as ci-bot'); name.autocomplete = 'off'; name.spellcheck = false
    name.setAttribute('aria-label', t('The token\'s name: up to 32 lowercase letters, digits and hyphens'))
    name.maxLength = 32
    const seg = el('div', 'seg cn-seg')
    seg.setAttribute('role', 'radiogroup')
    seg.setAttribute('aria-label', t('Access'))
    let tier = 'agent'
    const opts: HTMLButtonElement[] = []
    for (const [v, label] of [['agent', t('Program')], ['user', t('Speaks as you')]] as const) {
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
      if (!NAME_RE.test(n)) { WB.toast(t('A name is up to 32 lowercase letters, digits and hyphens'), { error: true }); name.focus(); return }
      make.disabled = true
      try {
        const r = await WB.post('/api/tokens', { name: n, authority: tier })
        const j = await r.json().catch(() => ({}))
        if (!r.ok) { WB.toast(j.error ? t(String(j.error)) : t('Couldn\'t make it (HTTP {status})', { status: r.status }), { error: true }); return }
        fresh = { name: j.name, tier: j.authority, token: j.token }
        checkTok = j.token
        if (data) data.tokens = j.tokens
        name.value = ''
        draw()
        document.getElementById('cn-shown')?.focus()
      } catch {
        WB.toast(t('Couldn\'t make it: the computer didn\'t answer'), { error: true })
      } finally { make.disabled = false }
    })
    card.append(form)
    // shown once
    if (fresh) {
      const shown = el('div', 'cn-shown')
      shown.id = 'cn-shown'
      shown.tabIndex = -1
      shown.append(para('', (fresh.tier === 'user' ? t('{name}\'s token speaks as you. It is shown only this once.', { name: fresh.name })
        : t('{name}\'s token is shown only this once.', { name: fresh.name })) + ' ' +
        t('Save it in a file only you can read, such as `{file}` (mode 600), and give the program that path as `WORKBENCH_TOKEN_FILE`.', { file: fill(d.token_file) })),
        block(t('Token'), fresh.token, t('the token')), button('cn-ask', t('Hide'), () => { fresh = null; draw() }))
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
          if (!r.ok) { WB.toast(j.error ? t(String(j.error)) : t('Couldn\'t revoke it (HTTP {status})', { status: r.status }), { error: true }); return }
          if (fresh?.name === tok.name) fresh = null
          if (data) data.tokens = j.tokens
          WB.toast(t('Revoked {name}\'s token', { name: tok.name }))
          draw()
        } catch { WB.toast(t('Couldn\'t revoke it: the computer didn\'t answer'), { error: true }) } finally { rev.disabled = false }
      })
      rev.setAttribute('aria-label', t('Revoke {name}\'s token', { name: tok.name }))
      top.append(rev)
      const meta = el('p', 'small cn-meta')
      const made = el('span', '', t('made {when}', { when: ago(tok.made) })); made.title = when(tok.made)
      const used = el('span', '', tok.used ? t('last used {when}', { when: ago(tok.used) }) : t('never used')); used.title = when(tok.used)
      meta.append(made, ' · ', used, ...(tok.sent ? [' · ', tn('{count} recent message|{count} recent messages', tok.sent)] : []))
      li.append(top, meta)
      if (tok.last) li.append(el('p', 'small cn-last', t('Latest: {text}', { text: tok.last.text })))
      list.append(li)
    }
    if (!d.tokens.length) list.append(el('li', 'small', t('Tokens you make appear here.')))
    card.append(list)
    at.append(card)
  }

  function draw() {
    if (!root) return
    const at = root
    const keep = at.querySelector<HTMLElement>(':focus')?.id
    // what the reader opened, folded or typed, by its card: the stream's `changed` draws the page
    // again while it is read (app.ts's liveView, the owner, 2026-12-04), and a token's name half
    // typed or a section opened went back to how it starts
    const kept = new Map<string, boolean | string>()
    for (const c of at.querySelectorAll<HTMLElement>('.cn-card[id]')) {
      c.querySelectorAll('details').forEach((d, i) => kept.set(`${c.id} ${i}`, d.open))
      c.querySelectorAll<HTMLInputElement>('input.cn-name').forEach((n, i) => kept.set(`${c.id} name ${i}`, n.value))
    }
    at.textContent = ''
    if (!data) {
      S.list([])
      at.append(el('h1', 'cn-title', t('Connect')), el('p', 'small', failed || t('Loading…')))
      if (failed) at.append(button('plain', t('Try again'), () => void load()))
      return
    }
    drawHead(at, data)
    at.append(S.bar)
    for (const sec of SECTIONS) {
      const cols = el('div', 'cn-cols')
      if (sec.id === 'tokens') { drawTokens(cols, data); drawCheck(cols) }
      for (const w of WAYS) if (sec.ways.includes(w.key) && (w.shown?.(data) ?? true)) cols.append(drawWay(w, data))
      at.append(S.section(sec, cols))
    }
    S.list(SECTIONS)
    for (const c of at.querySelectorAll<HTMLElement>('.cn-card[id]')) {
      c.querySelectorAll('details').forEach((d, i) => { const o = kept.get(`${c.id} ${i}`); if (typeof o === 'boolean') d.open = o })
      c.querySelectorAll<HTMLInputElement>('input.cn-name').forEach((n, i) => { const v = kept.get(`${c.id} name ${i}`); if (typeof v === 'string') n.value = v })
    }
    if (keep) document.getElementById(keep)?.focus()
    S.mark()
  }

  // a read asked for while one is out goes after it (`again`): the one out may have left before the
  // change it was asked for; one that brings what is drawn already draws nothing
  let again = false
  async function load() {
    if (loading) { again = true; return }
    loading = true
    const was = data && !failed ? JSON.stringify(data) : ''
    try {
      const r = await WB.api('/api/connect')
      if (!r.ok) { const e = (await r.json().catch(() => ({}))).error; failed = e ? t(String(e)) : t('Couldn\'t load (HTTP {status})', { status: r.status }); data = null }
      else { data = await r.json() as Data; failed = '' }
    } catch {
      failed = t('Can\'t reach the computer.')
    } finally {
      loading = false
      if (!was || failed || JSON.stringify(data) !== was) draw()
      if (again) { again = false; void load() }
    }
  }

  WB.view('connect', {
    mount(at: HTMLElement) { root = at; draw() },
    show() { void load() },
  })
})()
