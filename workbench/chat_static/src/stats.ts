// The Stats view (#1285): Now, live from /api/top, and the history, from /api/stats. The pane's
// Stats tab ported (register.tsx liveLines and statsLines), label for label and in its order,
// then drawn as cards with the charts a terminal couldn't: inline SVG built here, no library, so
// the CSP holds, coloured by the page's tokens (stats.css). Built against window.WB (app.js).
(() => {
  'use strict'
  if (!window.WB) return
  const BUSY_KEEP = 60        // busy % samples kept per GPU for its sparkline: two minutes at 2 s
  const STATS_SHOWN = 3       // model lines shown (stats.STATS_MODEL_LINES), the rest one row
  const RACK_FOLD = new Set(['idle', "can't run", 'remote']), RACK_FOLD_MIN = 2  // top.FOLD
  const REFETCH_MS = 60000    // the history again, and at feed.until (the next local midnight)
  const TOP_RETRY_MS = [5000, 10000, 20000, 40000, 60000]  // a stream that gave nothing, again
  const SVG = 'http://www.w3.org/2000/svg'
  // the words a model or provider goes by (names()), and one row of the history (statsRows)
  interface Names { models: Record<string, string>; providers: Record<string, string>; apis: Record<string, string> }
  interface StatRow { label: string; text: string; trend?: number[] | null; retry?: boolean; stale?: boolean; empty?: boolean }
  const NB = ' '

  // ---- words: the pane's (its Names), so the terminal and the page agree ----
  // a role's name, Settings' and the task sheet's: `wb route --json`'s `label` (routes.LABELS), this
  // copy while it can't be read; the pane's `complex` was a second name for one role (#1339)
  const ROLE_LABELS: Record<string, string> = { significant: t('Complex coding'), trivial: t('Trivial coding'), writing: t('English writing') }
  const GUARD_WORDS: Record<string, string> = {
    repeat: t('the same call repeated'), errors: t('tool errors in a row'), no_edit: t('no file changed'),
    round: t('the round time limit'), silence: t('silence'), think: t('thinking with no tool call'),
    handovers: t('handovers without finishing'),
    spend: t('the API day cap'), // Settings' and the Tasks view's words for it
  }
  // a rack model's state in the page's words (top.py's; another as it comes)
  const RACK_WORDS: Record<string, string> = { resident: t('resident'), cpu: t('cpu'), split: t('split'), idle: t('idle'),
    "can't run": t("can't run"), remote: t('remote') }
  const RACK_MARK: Record<string, string> = { resident: '●', cpu: '●', split: '◑', idle: '○', "can't run": '✗', remote: '⇢' }
  const RACK_TONE: Record<string, string> = { resident: 'ok', cpu: 'ok', split: 'warn', "can't run": 'bad' }
  const gib = (n: number) => (n / 2 ** 30).toFixed(1)
  const secs = (s: number) => (s < 60 ? `${Math.round(s)}s` : s < 3600 ? `${Math.floor(s / 60)}m${String(Math.round(s % 60)).padStart(2, '0')}s`
    : `${Math.floor(s / 3600)}h${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}m`)
  const tasksWord = (n: number) => tn('{count} task|{count} tasks', n)
  // lspci's long name cut to the card's own, as `wb top` draws it (top.short)
  function cardName(name: string) {
    const n = name.replace(/\s*\(rev [0-9a-f]+\)\s*$/i, '').trim()
    if (n.endsWith(']')) { const all = [...n.matchAll(/\[([^\]]+)\]/g)]; return all.length ? all[all.length - 1][1] : n }
    return n.slice(n.lastIndexOf(']') + 1).trim() || n
  }
  // API dollars, meter.usd's rule (#1322): $0.42, `<$0.01` under a cent, a free model's $0
  function usd(x: number) {
    if (x === 0) return '$0'
    return Math.abs(x) < 0.01 ? '<$0.01' : `$${x.toFixed(2)}`
  }
  // the `≈` alone says a figure is at the catalog's prices: a "(catalog prices)" note said it twice (#1322)
  const isEst = (prices?: string) => prices !== 'yours' && prices !== 'provider'
  const estUsd = (x: number, prices?: string) => (x && isEst(prices) ? '≈' : '') + usd(x)
  function apiMoney(a: Json) {
    if (!a || !a.tasks) return ''
    const known = a.tasks - (a.unknown ?? 0) - (a.plan ?? 0)
    return known > 0 ? estUsd(a.cost ?? 0, a.prices) : a.plan ? t('plan usage') : t('no known cost')
  }
  // The words one model or provider goes by (the pane's Names): a GPU model by its label, an API
  // model as the task sheet's note says it (app.ts's taskNote): `API · <catalog name, else the id's
  // last part> · <provider's name>`. Stats said `API deepinfra Fast-Coder-1` where the strip said
  // `API · DeepSeek V4.1 Flash` (#1339, 2026-11-26); the catalog name is `models.api`'s `name`, the
  // one chat.model_label gives the strip. A provider by its name; an id nothing named stays the id.
  // From the roles and models /api/stats carries, and wb top's rack.
  const providerWord = (id: string, n: Names) => n.providers[id] || id
  function modelWord(id: string, api: boolean, n: Names) {
    if (!api) return n.models[id] || id
    const cut = id.indexOf('/')  // the provider ends at the first /
    const name = n.apis[id] || id.split('/').pop()
    return cut > 0 ? `API · ${name} · ${providerWord(id.slice(0, cut), n)}` : `API · ${name}`
  }
  function apiPeriod(a: Json, n: Names) {
    const money = apiMoney(a)
    if (!money) return ''
    const provs = Object.entries<Json>(a.by_provider ?? {}).filter(([, v]) => v.tasks > (v.unknown ?? 0) + (v.plan ?? 0))
      .sort((x, y) => y[1].cost - x[1].cost).map(([p, v]) => `${providerWord(p, n)} ${estUsd(v.cost, v.prices)}`)
    const inside = provs.length > 1 ? provs.join(' · ') : ''  // one provider's split said the total twice (#1339)
    return `API ${money}${inside ? ` (${inside})` : ''}${a.unknown && money !== t('no known cost') ? ' + ' + t('{n} with no known cost', { n: a.unknown }) : ''}`
  }
  // Today's API spend against the day cap, the ledger's (`wb route --json`'s spend_today and
  // day_usd): `API today ≈$0.60 of $5`. It decides whether API tasks stop, and sat 3.4k px down
  // Settings (#1339's UX review, 2026-11-26). '' with no role on API and nothing spent.
  const capMoney = (v: number) => (Number.isInteger(v) ? `$${v}` : `$${v.toFixed(2)}`)  // routes.money
  function apiToday(r: Json) {
    if (!r || typeof r.roles !== 'object' || !r.roles) return ''
    const spent = typeof r.spend_today?.usd === 'number' ? r.spend_today.usd : 0
    const use = r.use === 'gpu' || r.use === 'api' ? r.use : ''  // routes.effective_via
    if (!spent && !Object.values<Json>(r.roles).some(x => (use || x?.via) === 'api')) return ''
    return t('API today {spent}', { spent: estUsd(spent, r.spend_today?.prices) })
      + (typeof r.day_usd === 'number' ? ' ' + t('of {budget}', { budget: capMoney(r.day_usd) }) : ' · ' + t('no day cap'))
  }
  function apiParts(r: Json) {
    if (r.via !== 'api') return []
    // a plan's quota is no dollars: its row once said nothing where wb top said $0 (#1522)
    return [typeof r.spend === 'number' ? estUsd(r.spend, r.prices) : r.plan ? t('plan usage') : '', r.waits ? t('waits for {what}', { what: r.waits }) : '']
  }

  // ---- the history: statsLines, label for label; a row may carry a chart's numbers too ----
  // A model line's write trend (`trend`) is drawn, not spelled in block characters; every other
  // row is its text. The score, the savings estimate (gone since #1618), spec-gap discards, the energy and its cost,
  // the streak, the work absorbed, the questions, Claude's tokens a task, the 30 days, the bests and
  // the milestones were here too, as on the pane: precision nobody acted on, gone from the feed (#1322).
  function statsRows(f: Json, why: string, n: Names, roles: Record<string, string> = ROLE_LABELS): StatRow[] {
    if (!f) return [{ label: '', text: why ? t('History unavailable: {why}', { why }) + ' (wb stats --json)' : t('Reading the history…'), retry: !!why }]
    if (why) return [{ label: '', text: t('Not updated: {why}', { why }) + ' (wb stats --json)', stale: true, retry: true }, ...statsRows(f, '', n, roles)]
    if (!f.tasks && !Object.keys(f).some(k => !['ts', 'until', 'settings', 'tasks'].includes(k)))
      return [{ label: '', text: t('No finished tasks yet: delegate one with /workbench, and how it went shows here.'), empty: true }]
    const out: StatRow[] = []
    const period = (name: string, label: string) => {
      const p = f.periods?.[name]
      if (!p) return
      const parts = [
        tasksWord(p.tasks),
        t('{n} landed', { n: p.landed }) + (p.accepted_pct !== undefined ? ` (${p.accepted_pct}%)` : ''),
        apiPeriod(p.api, n),
      ]
      out.push({ label, text: parts.filter(Boolean).join(' · ') })
    }
    period('week', t('This week'))
    period('all', t('All time'))
    const all: [string, Json][] = f.model_lines
      ? (f.model_lines.lines ?? []).map((m: Json) => [String(m.model), m])
      : Object.entries(f.models ?? {})
    const shown = all.slice(0, STATS_SHOWN), past = all.slice(STATS_SHOWN)
    const apiIds = new Set(all.filter(([, m]) => m.kind === 'api').map(([model]) => model))
    const word = (model: string) => modelWord(model, apiIds.has(model), n)
    for (const [model, m] of shown) {
      const trend: number[] = (m.write_trend ?? []).map((p: Json) => p[1]).filter((v: unknown) => typeof v === 'number')
      const speed = m.kind === 'api' ? (typeof m.paid === 'number' ? ' · ' + t('paid ~{amount}/task', { amount: usd(m.paid) }) : '')
        : m.speed?.write ? ' · ' + t('writes ~{n} tok/s', { n: Math.round(m.speed.write) }).replace(' tok/s', `${NB}tok/s`) : ''
      const change = typeof m.write_change_pct === 'number' && m.write_change_pct
        ? ` (${m.write_change_pct > 0 ? '+' : ''}${m.write_change_pct}%)` : ''
      const windows = (m.windows ?? []).length > 1 ? ` (${m.windows.map((w: number) => `${Math.round(w / 1024)}K`).join(', ')})` : ''
      // rounds is a mean, said `1 round`: `1 rounds` read wrong (#1339's UX review, 2026-11-26)
      out.push({ label: word(model) + windows, trend: trend.length > 1 && Math.max(...trend) > 0 ? trend : null,
        text: `${tasksWord(m.tasks)} · ` + t('{pct}% landed', { pct: m.accepted_pct }) +
          (m.rounds != null ? ' · ' + tn('{count} round|{count} rounds', m.rounds) : '') + (m.minutes != null ? ' · ' + t('{n} min', { n: m.minutes }) : '') +
          speed + change })
    }
    const older = f.model_lines?.older
    const moreModels = (f.model_lines?.more?.models ?? 0) + past.length
    const moreTasks = (f.model_lines?.more?.tasks ?? 0) + past.reduce((s, [, m]) => s + (Number(m.tasks) || 0), 0)
    const others = moreModels + (older?.models ?? 0), otherTasks = moreTasks + (older?.tasks ?? 0)
    if (others) out.push({ label: t('Other models'),
      text: [moreModels ? t('{n} more', { n: moreModels }) : '', older?.models ? t('{n} older', { n: older.models }) : ''].filter(Boolean).join(' · ') +
        ' ' + tn('model: {tasks}|models: {tasks}', others, { tasks: tasksWord(otherTasks) }) + ' (wb stats --all)' })
    const ids = shown.length ? new Set<string>(shown.flatMap(([model, m]) => [model, ...(m.variants ?? [])])) : null
    const pick = (entries: [string, Json][]): [[string, Json][], number] => {
      const kept = entries.filter(([m], i) => (ids ? ids.has(m) : i < STATS_SHOWN))
      return [kept, entries.length - kept.length]
    }
    const counted = (kept: string[], rest: number, report: string) => kept.length
      ? kept.join(' · ') + (rest ? ' · ' + t('{n} more', { n: rest }) + ` (${report})` : '') : tn('{count} model|{count} models', rest) + ` (${report})`
    const sized = Object.entries<Json>(f.sizes ?? {})
    if (sized.length) out.push({ label: t('By size'), text: sized.map(([k, v]) => `${roles[k] ?? k} ${v.tasks} (${v.accepted_pct}%)`).join(' · ') })
    const guards = Object.entries<number>(f.guards ?? {})
    if (guards.length) out.push({ label: t('What stopped agents'), text: guards.sort((a, b) => b[1] - a[1])
      .map(([g, k]) => `${GUARD_WORDS[g] ?? g} ${k}`).join(' · ') })
    const [helps, helpsRest] = pick(Object.entries(f.helps ?? {}))
    const helped: [string, string[]][] = helps.map(([model, h]): [string, string[]] => [model, Object.entries<Json>(h).filter(([, v]) => v[1])
      .map(([k, v]) => k === 'smaller' ? t('a smaller step helped {n} of {of}', { n: v[0], of: v[1] })
        : t('a {what} helped {n} of {of}', { what: k, n: v[0], of: v[1] }))]).filter(([, said]) => said.length)
    helped.forEach(([model, said]) => out.push({ label: t('What helps ({model})', { model: word(model) }), text: said.join(' · ') }))
    if (helpsRest) out.push({ label: t('What helps'), text: (helped.length ? tn('{count} more model|{count} more models', helpsRest)
      : tn('{count} model|{count} models', helpsRest)) + ' (wb stats --json)' })
    const [bench, benchRest] = pick(Object.entries(f.bench ?? {}))
    const sofar = (p: Json) => (p.running ? t('{n} of {of} so far', { n: p.of, of: p.planned }) : t('{n} of {of} before it stopped', { n: p.of, of: p.planned }))
      + (p.of ? ', ' + t('{n} passed', { n: p.passed }) : '')
    if (bench.length || benchRest) out.push({ label: t('Bench'), text: counted(bench.map(([m, b]) => `${word(m)} ` +
      [b.run !== undefined ? `${b.passed}/${b.of} (${b.day})` : '', b.partial ? t('newer run {how}', { how: sofar(b.partial) }) : '']
        .filter(Boolean).join(', ')), benchRest, 'wb bench report') })
    const [opt, optRest] = pick(Object.entries(f.optimized ?? {}))
    if (opt.length || optRest) out.push({ label: t('Optimized'), text: counted(opt.map(([m, o]) => `${word(m)} ${Math.round(o.window / 1024)}K` +
      (o.spill ? ' ' + t('({pct}% on the CPU)', { pct: o.spill }) : ' ' + t('all on the GPU'))), optRest, 'wb optimize report') })
    return out
  }

  // ---- drawing ----
  function el<K extends keyof HTMLElementTagNameMap>(tag: K, cls: string, ...kids: (Node | string | null | false | undefined)[]) {
    const e = document.createElement(tag)
    if (cls) e.className = cls
    for (const k of kids) if (k != null && k !== false && k !== '') e.append(k)
    return e
  }
  function svg(tag: string, attrs: Record<string, unknown> = {}, ...kids: (Node | null | undefined)[]) {
    const e = document.createElementNS(SVG, tag)
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, String(v))
    for (const k of kids) if (k) e.append(k)
    return e
  }
  // A line of values against a fixed top (busy %: 100) or their own highest: the pane's `spark`
  function sparkline(values: number[], top: number, label: string) {
    const W = 120, H = 28, hi = top || Math.max(1e-9, ...values)
    const step = values.length > 1 ? W / (values.length - 1) : W
    const pts = values.map((v, i) => `${(i * step).toFixed(1)},${(H - 2 - (Math.max(0, Math.min(v, hi)) / hi) * (H - 4)).toFixed(1)}`)
    return svg('svg', { class: 'st-spark', viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: 'none', role: 'img', 'aria-label': label },
      svg('polyline', { points: [`0,${H}`, ...pts, `${((values.length - 1) * step).toFixed(1)},${H}`].join(' '), class: 'st-spark-fill' }),
      svg('polyline', { points: pts.join(' '), class: 'st-spark-line' }))
  }
  // A fill bar (memory, busy), its tone by how full: the pane's thresholds
  function meter(label: string, frac: number, said: string, tone: string) {
    const fill = el('i', `st-fill ${tone}`)
    fill.style.width = `${Math.round(Math.max(0, Math.min(1, frac)) * 1000) / 10}%`
    const track = el('span', 'st-track', fill)
    track.setAttribute('role', 'meter'); track.setAttribute('aria-label', label)
    track.setAttribute('aria-valuemin', '0'); track.setAttribute('aria-valuemax', '100'); track.setAttribute('aria-valuenow', String(Math.round(frac * 100)))
    return el('div', 'st-meter', el('span', 'st-meter-l', label), track, el('span', 'st-meter-n', said))
  }
  // A Running row is a button that opens the task sheet on its task: its ▶ read as a disclosure
  // and did nothing, so a task was 3 taps from Stats, not 1 (#1339's UX review, 2026-11-26). It
  // says so to the shell (`wb:open-task`, {task}), which opens the sheet as the strip's tap does.
  // Its look stays the row's: stats.css is as it was, so the button's own face is undone here (its
  // text from the reading side: right to left in Arabic, i18n)
  function openTask(task: string, ...kids: Node[]) {
    const b = el('button', 'st-open', ...kids)
    b.type = 'button'
    Object.assign(b.style, { font: 'inherit', color: 'inherit', background: 'none', border: '0', padding: '0', margin: '0',
      display: 'block', textAlign: dir() === 'rtl' ? 'right' : 'left', textIndent: 'inherit', width: '100%', cursor: 'pointer' })
    b.addEventListener('click', () => dispatchEvent(new CustomEvent('wb:open-task', { detail: { task } })))
    return b
  }
  // a GPU's samples by its index; the RAM row has none, and kept under GPU 0's it drew GPU 0's line
  const busyKey = (g: Json) => (g.ram ? 'ram' : String(g.index ?? 0))
  const card = (cls: string, title: string, ...kids: (Node | string | null | false | undefined)[]) => el('div', `card ${cls}`, title ? el('h3', '', title) : null, ...kids)

  // Now: liveLines, as cards: a card per GPU (and RAM), Running, Models (the rack), Queue
  function nowCards(top: Json, why: string, n: Names) {
    if (!top) return [card('st-now-wait', '', el('p', 'small', why ? t("This machine can't be read: {why}", { why }) + ' (wb top --json)' : t('Reading this machine…')))]
    const out: HTMLElement[] = []
    for (const g of top.gpus ?? []) {
      const title = el('span', '', g.ram ? 'RAM' : `GPU ${g.index ?? ''}`.trim())
      // a RAM row's name is "RAM" or "RAM (no GPU)": its title says the first word already
      const name = g.ram ? String(g.name ?? '').replace(/^RAM\s*/, '') : cardName(String(g.name ?? ''))
      const head = el('h3', 'st-gpu-h', title, name ? el('span', 'st-dim', ' ' + name) : null)
      const body: Element[] = [head]
      if (typeof g.used === 'number' && g.total) {
        const f = g.used / g.total
        body.push(meter(t('Memory'), f, `${gib(g.used)}/${gib(g.total)} GiB`, f > 0.95 ? 'bad' : f > 0.8 ? 'warn' : 'ok'))
      } else if (g.total) body.push(el('p', 'small', g.unified ? t('{n} GiB unified', { n: gib(g.total) }) : `${gib(g.total)} GiB`))
      const facts = [
        typeof g.limit === 'number' && g.limit ? t('GPU may wire {n} GiB', { n: gib(g.limit) }) : '',
        typeof g.watts === 'number' ? `${Math.round(g.watts)} W` : '',
      ].filter(Boolean)
      if (typeof g.busy === 'number') body.push(meter(t('Busy'), g.busy / 100, `${g.busy}%`, g.busy > 80 ? 'warn' : 'ok'))
      const samples = typeof g.busy === 'number' ? top.busy[busyKey(g)] ?? [] : []
      if (samples.length > 1) body.push(sparkline(samples, 100, t('Busy over the last {n} readings', { n: samples.length })))
      if (facts.length) body.push(el('p', 'small st-facts', facts.join(' · ')))
      out.push(el('div', 'card st-gpu', ...body))
    }
    const running = top.running ?? []
    out.push(card('st-running', t('Running'), running.length ? el('ul', 'st-list', ...running.map((r: Json) => {
      const parts = [r.phase ? t(String(r.phase)) : '', r.round ? t('round {n}', { n: r.round }) : '', typeof r.round_s === 'number' ? secs(r.round_s) : '',
        typeof r.tok_s === 'number' ? `${Math.round(r.tok_s)} tok/s${r.tok_s_from === 'live' ? '' : ' ' + t('(last call)')}` : '',
        typeof r.context_pct === 'number' ? t('context {pct}%', { pct: r.context_pct }) : '', ...apiParts(r)].filter(Boolean)
      const model = r.via === 'api' ? modelWord(String(r.model ?? ''), true, n) : r.label || r.model
      return el('li', 'st-run', openTask(String(r.task ?? ''), el('span', 'st-mark claude', '▶'), el('b', '', String(r.task ?? '')),
        el('span', 'st-dim', ` ${model} · ${parts.join(' · ')}`)))
    })) : el('p', 'small', t('Nothing running.'))))
    const rack = top.rack ?? []
    const folds = rack.filter((m: Json) => RACK_FOLD.has(m.state) && !(m.tasks ?? []).length)
    const fold = folds.length > RACK_FOLD_MIN ? folds.length : 0
    const rows: HTMLElement[] = (fold ? rack.filter((m: Json) => !folds.includes(m)) : rack).map((m: Json) => {
      const where = m.state === 'cpu' && typeof m.cpu_bytes === 'number' ? ' ' + t('{n} GiB in RAM', { n: gib(m.cpu_bytes) })
        : typeof m.gpu_bytes === 'number' ? ' ' + t('{n} GiB on the GPU', { n: gib(m.gpu_bytes) }) + (m.cpu_bytes ? ' + ' + t('{n} on the CPU', { n: gib(m.cpu_bytes) }) : '') : ''
      const nb = (s: string) => s.replace(' tok/s', `${NB}tok/s`)  // the number and its unit kept on one line
      const facts = [m.write_tok_s ? nb(t('writes ~{n} tok/s', { n: Math.round(m.write_tok_s) })) : '', m.read_tok_s ? nb(t('reads ~{n} tok/s', { n: Math.round(m.read_tok_s) })) : '',
        m.load_s ? t('loads ~{time}', { time: secs(m.load_s) }) : '', m.why ? t(String(m.why)) : ''].filter(Boolean)
      const tone = RACK_TONE[m.state] || 'dim'
      return el('li', 'st-model', el('span', `st-mark ${tone}`, RACK_MARK[m.state] ?? '•'), el('span', '', `${m.label || m.model} `),
        el('span', tone, `${RACK_WORDS[m.state] ?? m.state}${where}`), facts.length ? el('span', 'st-dim', ` · ${facts.join(' · ')}`) : null,
        (m.tasks ?? []).length ? el('span', 'claude', ` ← ${m.tasks.join(', ')}`) : null)
    })
    if (fold) rows.push(el('li', 'st-model st-fold st-dim', t('+{n} more', { n: fold }) + ' (wb top)'))
    if (rows.length) out.push(card('st-rack', t('Models'), el('ul', 'st-list', ...rows)))
    const queue = top.queue ?? []
    if (queue.length) out.push(card('st-queue', t('Queue'), el('ul', 'st-list', ...queue.map((q: Json) => el('li', 'st-wait',
      el('span', 'st-mark warn', '◌'), el('span', '', `${q.task} `),
      el('span', 'st-dim', t('waits for the GPU') + (typeof q.waited_s === 'number' ? ` (${secs(q.waited_s)})` : '')))))))
    return out
  }

  // the rows as one card; a row with no label (Reading, unavailable, Not updated, the empty state)
  // is a line of its own above the rest
  function historyCards(rows: StatRow[]) {
    const dl = el('dl', 'st-rows')
    const head: HTMLElement[] = []
    for (const r of rows) {
      if (!r.label) {
        head.push(el('p', `small${r.stale ? ' st-note' : ''}${r.empty ? ' st-empty' : ''}`, r.text))
        if (r.retry) {  // the line back, and nothing has said so (#1412)
          const again = el('button', 'plain st-retry', t('Try again'))
          again.type = 'button'
          again.addEventListener('click', loadStats)
          head.push(again)
        }
        continue
      }
      const dd = el('dd', '')
      dd.append(r.text)
      if (r.trend) dd.append(sparkline(r.trend, 0, t('{label}: its writing speed over its last tasks', { label: r.label })))
      dl.append(el('div', 'st-row', el('dt', '', r.label), dd))
    }
    return [card('st-history', '', ...head, dl.childElementCount ? dl : null)]
  }

  // ---- the data ----
  let shown = false
  let feed: Json = null, routes: Json = null, models: Json = null, statsWhy = '', statsCtrl: AbortController | null = null, statsTimer = 0
  let snap: Json = null, busy: Record<string, number[]> = {}, topWhy = '', topCtrl: AbortController | null = null, topTimer = 0, topFails = 0
  function names() {
    const n: Names = { models: {}, providers: {}, apis: {} }
    for (const g of (models && models.gpu) || []) if (g && g.label) n.models[g.id] = g.label
    for (const m of (snap && snap.rack) || []) if (m && m.label && !n.models[m.model]) n.models[m.model] = m.label
    for (const r of (snap && snap.running) || []) if (r && r.via !== 'api' && r.label && !n.models[r.model]) n.models[r.model] = r.label
    for (const [id, p] of Object.entries<Json>((routes && routes.providers) || {})) if (p && p.name) n.providers[id] = p.name
    for (const a of (models && models.api) || []) if (a && a.provider && a.provider_name && !n.providers[a.provider]) n.providers[a.provider] = a.provider_name
    for (const a of (models && models.api) || []) if (a && typeof a.id === 'string' && typeof a.name === 'string' && a.name) n.apis[a.id] = a.name
    return n
  }
  const live = () => !!(feed && feed.settings && feed.settings.live === true)
  const brief = (e: unknown) => String((e && (e as Error).message) || e || '').split('\n')[0].slice(0, 200) || t('it failed')
  async function refusal(r: Response) {
    if (r.status === 401) return t('that key was not accepted')
    try { const j = await r.json(); if (j && j.error) return t(String(j.error)) } catch {}
    return `HTTP ${r.status}`
  }

  // Now and the history in boxes of their own: a tick every 2 s redraws Now alone, so the history
  // isn't rebuilt under a reader selecting its text
  let nowBox: HTMLElement | null = null, histBox: HTMLElement | null = null
  function drawNow() {
    if (!nowBox) return
    nowBox.hidden = !live()
    const today = apiToday(routes)
    nowBox.replaceChildren(...(live() ? [el('h2', 'st-h', t('Now')), ...(today ? [el('p', 'small st-today', today)] : []),
      el('div', 'cards st-now', ...nowCards(snap && { ...snap, busy }, topWhy, names()))] : []))
  }
  function drawHistory() {
    if (!histBox) return
    const roles: Record<string, string> = { ...ROLE_LABELS }
    for (const [k, r] of Object.entries<Json>((routes && routes.roles) || {})) if (r && typeof r.label === 'string' && r.label) roles[k] = r.label
    histBox.replaceChildren(el('h2', 'st-h', t('History')), el('div', 'cards st-hist', ...historyCards(statsRows(feed, statsWhy, names(), roles))))
  }
  function draw() { drawNow(); drawHistory() }

  async function loadStats() {
    clearTimeout(statsTimer); statsTimer = 0
    if (!shown) return
    if (statsCtrl) statsCtrl.abort()
    const ctrl = new AbortController(); statsCtrl = ctrl
    try {
      const r = await WB.api('/api/stats', { signal: ctrl.signal })
      if (!r.ok) throw new Error(await refusal(r))
      const d = await r.json()
      if (!d || !d.feed || typeof d.feed !== 'object') throw new Error(t('not a feed'))
      feed = d.feed; routes = d.routes || null; models = d.models || null; statsWhy = ''
    } catch (e) {
      if (ctrl.signal.aborted) return
      statsWhy = brief(e)
    }
    if (statsCtrl !== ctrl) return
    statsCtrl = null
    if (!shown) return
    draw()
    syncTop()
    // again every REFETCH_MS, and once the feed's day ends (its periods count from today)
    const left = feed && typeof feed.until === 'number' ? feed.until * 1000 - Date.now() + 1000 : REFETCH_MS
    statsTimer = setTimeout(loadStats, Math.max(1000, Math.min(REFETCH_MS, left)))
  }

  // The live stream runs only while the view is shown (and so the page visible: the shell hides
  // the view with the page) and Live view is on; leaving aborts it, so the server stops `wb top`
  function syncTop() {
    if (shown && live()) { if (!topCtrl && !topTimer) openTop() }
    else stopTop()
  }
  function stopTop() {
    if (topCtrl) topCtrl.abort()
    topCtrl = null
    clearTimeout(topTimer); topTimer = 0
    snap = null; busy = {}; topWhy = ''; topFails = 0  // shown again, never the old tick as Now (#552)
  }
  function tick(s: Json) {
    if (!s || typeof s !== 'object') return
    const next: Record<string, number[]> = {}
    for (const g of s.gpus ?? []) {
      const k = busyKey(g)
      if (typeof g.busy === 'number') next[k] = [...(busy[k] ?? []), g.busy].slice(-BUSY_KEEP)
    }
    const first = !snap
    snap = s; busy = next; topWhy = ''; topFails = 0
    first ? draw() : drawNow()  // the rack's labels name the history's models too
  }
  async function openTop() {
    const ctrl = new AbortController(); topCtrl = ctrl
    let ticked = false, why = 'the stream ended'
    try {
      const r = await WB.api('/api/top', { signal: ctrl.signal })
      if (!r.ok || !r.body) throw new Error(await refusal(r))
      const reader = r.body.getReader(), dec = new TextDecoder()
      // aborting the fetch alone can leave WebKit's socket open, and the server's child with it
      ctrl.signal.addEventListener('abort', () => { reader.cancel().catch(() => {}) }, { once: true })
      let buf = ''
      for (;;) {
        const { value, done } = await reader.read()
        if (done) break
        buf += dec.decode(value, { stream: true }).replace(/\r\n/g, '\n')
        let cut
        while ((cut = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, cut); buf = buf.slice(cut + 2)
          let event = 'message', data = ''
          for (const line of block.split('\n')) {
            if (line.startsWith('event:')) event = line.slice(6).trim()
            else if (line.startsWith('data:')) data += (data ? '\n' : '') + line.slice(5).replace(/^ /, '')
          }
          if (topCtrl !== ctrl || !data) continue
          let d: Json
          try { d = JSON.parse(data) } catch { continue }
          if (event === 'top') { ticked = true; tick(d) }
          else if (event === 'down') {
            // the server's child died: it says why and tries again itself after `retry` seconds
            snap = null; busy = {}
            topWhy = (d && d.why ? t(String(d.why)) : t('wb top ended')) + (d && typeof d.retry === 'number' ? '; ' + t('trying again in {n}s', { n: Math.round(d.retry) }) : '')
            drawNow()
          }
        }
      }
    } catch (e) { why = brief(e) }
    if (topCtrl !== ctrl) return  // stopped (left, hidden, Live view off): that call's over
    topCtrl = null
    // a stream that gave nothing says why, and waits longer each time; one that ticked dials soon
    if (!ticked) { snap = null; busy = {}; topWhy = why; topFails++ }
    const wait = TOP_RETRY_MS[Math.min(ticked ? 0 : topFails - 1, TOP_RETRY_MS.length - 1)]
    drawNow()
    topTimer = setTimeout(() => { topTimer = 0; syncTop() }, wait)
  }

  WB.view('stats', {
    mount(at: HTMLElement) {
      nowBox = el('section', 'st-now-box'); nowBox.setAttribute('aria-label', t('Now'))
      histBox = el('section', 'st-hist-box'); histBox.setAttribute('aria-label', t('History'))

      at.replaceChildren(nowBox, histBox)
      draw()
    },
    show() { shown = true; draw(); loadStats() },
    hide() {
      shown = false
      clearTimeout(statsTimer); statsTimer = 0
      if (statsCtrl) { statsCtrl.abort(); statsCtrl = null }
      stopTop()
    },
  })
})()
