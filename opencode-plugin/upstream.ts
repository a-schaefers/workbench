// The upstream gate on OpenCode's path (#1296's parity row 14, 2026-11-26): what the Claude Code
// mod's consent dialog holds (register.tsx's sendRefusal: a gh write, a `git push`, a GitHub MCP
// tool's write, aimed at workbench upstream), asked here in the session's form (consent.ts's Asker),
// one form a call. Before it, only `wb patch send` asked on OpenCode (workbench_patch_send), and the
// rendered procedure had the driver ask in words: a rule the model may misread, never the user's
// own click.
// - Where: `tool.hook("execute.before")`, once a call, before the call's own permission ask, with
//   the whole input (a shell call's `command` and `workdir`, an MCP tool's arguments); a throw
//   refuses the call, its words what the model reads. Not the permission hook: OpenCode's scan
//   hands it a line it can't read (a `gh issue create --body "$(cat <<'EOF' …)"`, the common form)
//   as one opaque text, wb has no refusal of its own behind a gh write or a git push (as it has
//   behind wb route and wb patch send), and the hook runs again on a pending ask's re-evaluation
//   (core/src/permission.ts), which would ask twice.
// - What: the line read as the mod reads it (mod/hooks/shell.ts's upstreamAim, one copy for both
//   hosts: bash -c, eval, a fed shell, an interpreter's code that runs commands; the kernel's gateOf
//   per simple command), aimed as the mod aims it (a gated directory, by real path too; a plugins
//   directory whose checkout's origin is upstream; the upstream's name in the line, unless that
//   runs in a developer's own clone of upstream). The gated directories are the mod's (gatedWhere),
//   OpenCode's package caches added as a plugins directory. A `wb patch send` there is refused with
//   the tool that shows its title and body (gates.ts's SEND_VIA_TOOL), as the permission hook's
//   gate refuses one it can read.
// - The form: `Send it` lets that one call through, nothing remembered (a yes to one push is no yes
//   to the next); `Don't send`, a dismissal, or no TUI attached in time (`opencode run`, the
//   service alone) refuses it: the gates fail closed, and OpenCode's autoaccept never answers a
//   form (tui/src/routes/session/index.tsx). Away on the web chat, chat.ts's page line says a form
//   waits (`form.created`), and the form waits for the user, as patch_send's does.
// - The tracked clones (the patch-any-tool design, 2026-12-02): after Workbench's pass, a second one
//   over $WB_HOME/upstream-repos.json (`wb upstream track`: a skill's or an MCP server's clone),
//   each target on its own (shell.ts's trackedWhere and trackedAims, the mod's trackedRefusal):
//   its repo's maintainer never asked, the most specific clone deciding, the mode the rest.
// Nothing runs at import.
import {
  absolutePath, gatedWhere, githubAimsUpstream, inside, NOW_AWAY, NOW_NAME_POSTS, NOW_NOT_SENT, nowBeside, nowQuestion, originIs,
  outwardPlaces, sendsNow, shownCommand, shownInput, TRACKED, trackedAims, trackedWhere, upstreamAim, type Aim, type Target, type Where,
} from '../mod/hooks/shell.ts'
import type { Asker, Before } from './consent.ts'
import { NOT_SENT, SEND_ALWAYS, SEND_ASK, SEND_VIA_TOOL, UPSTREAM_AWAY, UPSTREAM_NEVER, UPSTREAM_QUEUE, places, postingMode, upstreamFile, upstreamMode,
  type Env } from './gates.ts'

export type Row = Record<string, unknown>

// OpenCode's tool info on execute.before (core/src/tool.ts `beforeExecute`): an MCP tool's
// namespace is its server's name, `name` its own (core/src/tool/mcp.ts)
export interface ToolInfo { readonly name?: string; readonly options?: { readonly namespace?: string } }
export type UpstreamBefore = Before & { readonly info?: ToolInfo }

export interface UpstreamDeps {
  readonly env: () => Env                         // wb's environment (wbEnv: the plugin's options over the service's)
  readonly dir: (session: string) => Promise<string>
  readonly read: (path: string) => string | undefined
  readonly real: (path: string) => string
  readonly origin: (dir: string) => Promise<string> // `git -C <dir> remote get-url origin`, '' when it fails
  // `git -C <dir> remote -v`, '' when it fails: the tracked clones' pass, by remote (origin alone without it)
  readonly remotes?: (dir: string) => Promise<string>
  readonly asker: Pick<Asker, 'ask'>
  // whether the signed-in GitHub user can push to the slug (`gh api repos/<slug> --jq
  // .permissions.push`), false when gh can't say: none, no gate is lifted
  readonly canPush?: (slug: string) => Promise<boolean>
  // wb as the session's own call (the daily form's `wb upstream ask --json` and `send`), and the
  // daily form's yes written for that session (upstream-ok.<session>.json: upstream.may_send)
  readonly wb?: (args: string[], session: string) => Promise<{ code: number; out: string }>
  readonly approve?: (session: string, ids: string[]) => Promise<void>
  // a directory's entries' names ([] when it can't be read): ask mode's outbox form reads outbox/
  readonly list?: (dir: string) => string[]
  // whether the user is away (consent.ts's, wb's chat.away): no form then, nothing waits (#1720)
  readonly away?: (session: string) => Promise<boolean>
  // whether Asking first asks about `github` (consent.ts's `wb studio asks` verdicts), null when wb
  // can't say: daily, the default, is `auto` where it doesn't (the level Never, #1720, 2026-12-04)
  readonly github?: (session: string) => Promise<boolean | null>
}

// every remaining ask offers the way to stop it (#1720): "never ask: github", Posting to GitHub's
// Automatic, written through by `wb studio ask`
export const UPSTREAM_ASK = { yes: 'Send all', no: 'Not today', always: "Send all, and don't ask again" }
export const SEND_ASK_ALWAYS = { ...SEND_ASK, always: SEND_ALWAYS }
export { UPSTREAM_AWAY }

// A no, or gh's silence, is asked again only after this (a yes holds for the server's life), so a
// user's gated calls don't each wait on gh (the mod's PUSH_RECHECK_MS)
export const PUSH_RECHECK_MS = 10 * 60_000

export const NO_FORM_SENT = 'workbench: not sent: no OpenCode window is open on this session to ask the user in ' +
  '(the form shows in the terminal UI), so nothing was asked and nothing was sent. Tell them; once one is open, ' +
  'try again, or the user runs it in a terminal of their own.'

// The GitHub tool's own name for an MCP call, else '': by its namespace (the server's name holds
// `github`, as the mod's GITHUB_MCP matches it), else (no info) by the `<server>_<name>` it is called
const GITHUB_TOOL = /^[^_]*github[^_]*_(.+)$/i
export function githubTool(tool: string, info?: ToolInfo): string {
  const ns = info?.options?.namespace
  if (typeof ns === 'string' && typeof info?.name === 'string') return /github/i.test(ns) ? info.name : ''
  return GITHUB_TOOL.exec(tool)?.[1] ?? ''
}

// OpenCode's package caches (ocplugin.package_caches: its Git install of this plugin lives there)
export function packageCaches(env: Env): string[] {
  const home = env.HOME ?? ''
  return [...new Set([...(env.XDG_CACHE_HOME ? [`${env.XDG_CACHE_HOME}/opencode/npm`] : []), `${home}/.cache/opencode/npm`])]
}

export const BODY_LINES = 20 // the body's start an outbox form shows, as the mod's

export class Upstream {
  private readonly pushable = new Map<string, { ok: boolean; at: number }>()
  private readonly asked = new Set<string>() // ask mode's outbox rows asked about (outbox)
  private asking = false
  constructor(private d: UpstreamDeps, private now: () => number = Date.now) {}

  // Upstream's maintainer or a collaborator (they can push to it): their own driver's writes there
  // are their own work, never a send upstream, so never asked. The gate is for a user's driver
  // reaching the maintainer's repository; it held the owner's own issue comments until he answered
  // (2026-11-26: "it never should halt our work"). The mod's canPushAll: every name upstream answers
  // to (gatedWhere's slugs), in order, stopping at the first no. patches.json's upstream alone is a
  // contributor's own fork when their clone tracks it, and they can push to that: their driver's
  // writes to the maintainer's repository went out unasked (#1549, 2026-11-26).
  private async maintainer(slugs: string[]): Promise<boolean> {
    if (!this.d.canPush) return false
    for (const slug of slugs) if (!await this.pushes(slug)) return false
    return slugs.length > 0
  }

  private async pushes(slug: string): Promise<boolean> {
    const now = this.now(), had = this.pushable.get(slug)
    if (had && (had.ok || now - had.at < PUSH_RECHECK_MS)) return had.ok
    const ok = await this.d.canPush!(slug).catch(() => false)
    this.pushable.set(slug, { ok, at: now })
    return ok
  }

  // Posting to GitHub's mode (upstream.json beside routes.json): never a form mid-work but in `ask`;
  // as wb reads it, the `github` verdict over the file's (gates.ts postingMode, #1720, #1763)
  private async mode(env: Env, session: string): Promise<string> {
    const m = upstreamMode(this.d.read(upstreamFile(places(env, process.cwd()))))
    if (m === 'never' || !this.d.github) return m
    return postingMode(m, await this.d.github(session).catch(() => null))
  }

  // The daily form (upstream.ask; the mod's dailyUpstream): at the user's typed prompt, once a day,
  // the posts the outbox holds, Send all or Not today; wb marks the day asked before it answers
  async daily(session: string): Promise<void> {
    if (this.asking || !this.d.wb) return
    const mode = await this.mode(this.d.env(), session)
    if (mode === 'ask') return this.outbox(session)
    if (mode !== 'daily') return  // wb only when it could ask
    if (await this.d.away?.(session)) return  // never a form nobody watches (#1720): wb's day stays unasked
    this.asking = true
    try {
      const r = await this.d.wb(['upstream', 'ask', '--json'], session)
      if (r.code !== 0) return
      const rows: Row[] = JSON.parse(r.out)?.items
      if (!Array.isArray(rows) || !rows.length) return
      const n = rows.length
      const question = `Workbench has ${n} post${n === 1 ? '' : 's'} for GitHub waiting (Settings › Posting to GitHub ` +
        `is once a day):\n${rows.map(x => `• ${String(x.line ?? x.id)}`).join('\n')}\n\nSend ${n === 1 ? 'it' : 'them'} now?`
      const a = await this.d.asker.ask(session, { title: 'Workbench', question, ...UPSTREAM_ASK })
      if (a !== 'yes' && a !== 'always') return
      if (a === 'always') await this.never(session, UPSTREAM_ASK.always, `${n} post${n === 1 ? '' : 's'} for GitHub`)
      const ids = rows.map(x => String(x.id))
      await this.d.approve?.(session, ids)
      await this.d.wb(['upstream', 'send', ...ids], session)
    } catch { /* no wb, or its answer unreadable: asked another day */ } finally {
      this.asking = false
    }
  }

  // Ask mode's per-send yes for a pull request to another repo (the mod's askOutbox): a driver's `wb
  // upstream post pr` queues the row, and at the user's next typed prompt the form comes up for that
  // one row, naming its repo, branch, clone, title and the body's start; its yes writes the daily
  // form's file for exactly that id (upstream-ok.<session>.json: upstream.may_send), then sends it.
  // A row of Workbench's own (no `dir`) is never one; each row answered is asked once in the server's
  // life, a no leaving it in the outbox; a form not shown is asked again at the next prompt.
  async outbox(session: string): Promise<void> {
    if (this.asking || !this.d.wb || !this.d.list) return
    if (await this.d.away?.(session)) return
    this.asking = true
    try {
      const root = places(this.d.env(), process.cwd()).home
      for (const name of this.d.list(`${root}/outbox`).sort()) {
        if (!/^[0-9a-f]{8}\.json$/.test(name)) continue
        let r: Row
        try { r = JSON.parse(this.d.read(`${root}/outbox/${name}`) ?? '') } catch { continue }
        const id = String(r?.id ?? '')
        if (r?.kind !== 'pr' || typeof r.dir !== 'string' || typeof r.repo !== 'string' || `${id}.json` !== name
          || this.asked.has(id)) continue
        const lines = (this.d.read(`${root}/outbox/${id}.md`) ?? '').split('\n')
        const body = lines.slice(0, BODY_LINES).join('\n') + (lines.length > BODY_LINES ? '\n…' : '')
        const line = `${id}  pull request ${String(r.branch)} on ${r.repo}${r.title ? `: ${String(r.title)}` : ''}`
        const question = `The driver wants to open a pull request on GitHub (${r.repo}), publicly (Posting to GitHub ` +
          `asks per send):\n• ${line}\n\nFrom branch ${String(r.branch)} of ${r.dir}\n\nTitle: ${String(r.title ?? '')}\n\n` +
          `Body:\n${body}\n\nSend it?`
        // a form never shown (no TUI in time) is no answer: asked again at the next prompt, which
        // a row marked asked first never was for the server's life (the review of PR 2, 2026-12-02)
        const answer = await this.d.asker.ask(session, { title: 'Workbench', question, ...SEND_ASK_ALWAYS })
        if (answer === 'none') break
        this.asked.add(id)
        if (answer !== 'yes' && answer !== 'always') continue
        if (answer === 'always') await this.never(session, SEND_ALWAYS, line)  // as the mod's askOutbox (#1720)
        await this.d.approve?.(session, [id])
        await this.d.wb(['upstream', 'send', id], session)
      }
    } catch { /* no wb, or a row unreadable: asked at another prompt */ } finally {
      this.asking = false
    }
  }

  async before(e: UpstreamBefore): Promise<void> {
    const why = await this.refusal(e)
    if (why) throw new Error(why)
  }

  // Why the call is refused, or '' (no send upstream, or the user's yes in the form)
  async refusal(e: UpstreamBefore): Promise<string> {
    const input = (e.input ?? {}) as Row
    if (e.tool === 'shell' || e.tool === 'bash') {
      return typeof input.command === 'string'
        ? this.shell(e.sessionID, input.command, typeof input.workdir === 'string' ? input.workdir : '') : ''
    }
    const name = githubTool(e.tool, e.info)
    return name ? this.mcp(e.sessionID, e.tool, name, input) : ''
  }

  private where(env: Env, cwd: string): Where & { home: string; root: string } {
    const home = env.HOME ?? ''
    const root = places(env, process.cwd()).home // as consent.ts reads $WB_HOME
    let patches: Row = {}
    try {
      const got = JSON.parse(this.d.read(`${root}/patches.json`) ?? '{}')
      if (got && typeof got === 'object' && !Array.isArray(got)) patches = got
    } catch { /* none: the defaults */ }
    return {
      home, root,
      ...gatedWhere({ patches, home, cwd, root, source: env.WB_SOURCE, claudeConfig: env.CLAUDE_CONFIG_DIR,
        pluginCache: env.CLAUDE_CODE_PLUGIN_CACHE_DIR, plugins: packageCaches(env) }),
    }
  }

  // a developer's own clone of upstream (its origin upstream), never a gated directory nor a plugins one
  private async developer(dir: string, g: Where): Promise<boolean> {
    if ([...g.dirs, ...g.plugins].some(d => inside(dir, d))) return false
    return originIs(await this.d.origin(dir), g.slugs)
  }

  private async shell(session: string, command: string, workdir: string): Promise<string> {
    if (!/\b(?:gh|git|wb|workbench)\b/i.test(command)) return '' // most calls: no parse
    const env = this.d.env()
    const base = await this.d.dir(session)
    const home = env.HOME ?? ''
    const cwd = workdir ? absolutePath(workdir, home, base) : base
    const g = this.where(env, cwd)
    return (await this.workbench(session, command, cwd, g)) || (await this.tracked(session, command, cwd, g)) || this.askNow(session, command, g)
  }

  // `wb upstream send <ids> --now` (#1781; the mod's nowRefusal): a post the user asked for this
  // turn, asked about at once in the form, never left for tomorrow's; its yes written for exactly
  // those posts (upstream-ok.<session>.json: upstream.may_send) before the call runs. No form, a no,
  // or the user away refuses the call, saying which; auto and never are wb's (it sends, or keeps the
  // draft). wb said "their host asks them at once", no host did, and it told the driver the user had
  // said no (#1737's scan, 2026-12-04)
  private async askNow(session: string, command: string, g: { root: string }): Promise<string> {
    const ids = sendsNow(command)
    if (!ids || !this.d.approve) return ''
    const mode = await this.mode(this.d.env(), session)
    if (mode !== 'daily' && mode !== 'ask') return ''
    if (!ids.length && nowBeside(command)) return NOW_NAME_POSTS  // the outbox read now isn't what the send finds
    const box = `${g.root}/outbox`
    const names = ids.length ? ids
      : (this.d.list?.(box) ?? []).filter(n => /^[0-9a-f]{8}\.json$/.test(n)).map(n => n.slice(0, -5)).sort()
    const posts: { row: Row; body: string }[] = []
    for (const id of names) {
      if (!/^[0-9a-f]{8}$/.test(id)) return ''
      let row: Row
      try { row = JSON.parse(this.d.read(`${box}/${id}.json`) ?? '') } catch { return '' }
      if (String(row?.id ?? '') !== id) return ''  // not in the outbox: wb says which
      posts.push({ row, body: this.d.read(`${box}/${id}.md`) ?? '' })
    }
    if (!posts.length) return ''
    if (await this.d.away?.(session)) return NOW_AWAY
    const question = nowQuestion('The driver', posts)
    const a = await this.d.asker.ask(session, { title: 'Workbench', question, ...SEND_ASK_ALWAYS, no: 'Not now' })
    if (a === 'none') return NO_FORM_SENT
    // answered, whatever the answer: the outbox form leaves these alone at the next prompt (the
    // review of #1781, 2026-12-04: a Not now here brought the same pull request up again there);
    // a form never shown is no answer, as the outbox's own
    for (const p of posts) this.asked.add(String(p.row.id))
    if (a !== 'yes' && a !== 'always') return NOW_NOT_SENT
    if (a === 'always') await this.never(session, SEND_ALWAYS, question.split('\n')[1] ?? '')
    await this.d.approve(session, posts.map(p => String(p.row.id)))
    return ''
  }

  private async workbench(session: string, command: string, cwd: string, g: Where & { home: string; root: string }): Promise<string> {
    const env = this.d.env()
    const home = g.home
    let aim = upstreamAim(command, cwd, home, g.slugs, g.dirs, g.root, g.plugins)
    // a symlinked spelling of a gated directory: by real path, a send beside it kept (#1780)
    if ((!aim.why || aim.why === 'send') && aim.outAt.length) {
      const dirs = g.dirs.map(this.d.real)
      for (const p of aim.outAt) {
        const real = this.d.real(p)
        if (real !== p && dirs.some(d => inside(real, d))) { aim = { ...aim, why: 'dir', at: p, send: aim.why === 'send' ? aim : undefined }; break }
      }
    }
    if (!aim.why) return ''
    // the line's `wb patch send`, its verdict or beside another outward one: that one's verdict is
    // the line's (#1780, 2026-12-04: `gh issue comment -R <slug> …; wb patch send x` went as a send,
    // let through in daily and never, and the comment went out unasked)
    if (aim.why !== 'send' && !(await this.cleared(aim, g))) {
      const mode = await this.mode(env, session)
      if (mode === 'auto') return ''
      if (mode !== 'ask') return mode === 'never' ? UPSTREAM_NEVER : UPSTREAM_QUEUE
      if (aim.send) return SEND_VIA_TOOL // the send through its tool, the other on its own
      return this.ask(session, `The driver wants to send this to GitHub (${g.slug}), publicly: ${shownCommand(command, aim)}`)
    }
    if (aim.why !== 'send' && !aim.send) return ''
    return await this.mode(env, session) === 'ask' ? SEND_VIA_TOOL : '' // wb patch send decides by the mode itself
  }

  // An outward command aimed upstream that is no user's send: a plugins checkout whose origin isn't
  // upstream (the line not naming it), a developer's own clone, upstream's maintainer
  private async cleared(aim: Aim, g: Where): Promise<boolean> {
    if (aim.why === 'plugin' && !aim.named && !originIs(await this.d.origin(aim.at), g.slugs)) return true
    if (aim.why === 'slug' && await this.developer(aim.at, g)) return true
    return this.maintainer(g.slugs)
  }

  // The clones the user tracks (upstream-repos.json, wb's), minus Workbench's own names: its pass decided those
  private targets(g: Where & { root: string }): Target[] {
    let record: unknown = {}
    try { record = JSON.parse(this.d.read(`${g.root}/${TRACKED}`) ?? '{}') } catch { /* none: no target */ }
    return trackedWhere(record).filter(t => !g.slugs.includes(t.repo.toLowerCase()))
  }

  // The second pass (the mod's trackedRefusal): per target, its own maintainer exempt (maintainer of
  // its repo alone), the most specific clone deciding, then the mode; `wb patch send` is Workbench's
  private async tracked(session: string, command: string, cwd: string, g: Where & { home: string; root: string }): Promise<string> {
    const targets = this.targets(g)
    if (!targets.length || await this.mode(this.d.env(), session) === 'auto') return '' // auto: before any git or gh call
    // a place in no tracked clone: its remotes, for a worktree or another clone of a tracked repo
    const remotes = new Map<string, string>()
    const read = this.d.remotes ?? this.d.origin
    for (const p of new Set(outwardPlaces(command, cwd, g.home, g.root))) {
      if (!targets.some(t => t.dirs.some(d => [p, this.d.real(p)].some(x => inside(x, d) || inside(x, this.d.real(d))))))
        remotes.set(p, await read(p))
    }
    const hits = trackedAims(command, cwd, g.home, g.root, targets, this.d.real, p => remotes.get(p) ?? '')
    return this.decide(session, hits.map(h => ({ repo: h.target.repo, shown: shownCommand(command, h.aim) })))
  }

  // auto lets them through; else each target the user can't push to: daily's queue, never's local
  // patch, ask's form naming that repo
  private async decide(session: string, hits: { repo: string; shown: string }[]): Promise<string> {
    if (!hits.length) return ''
    const mode = await this.mode(this.d.env(), session)
    if (mode === 'auto') return ''
    for (const { repo, shown } of hits) {
      if (await this.maintainer([repo])) continue
      if (mode !== 'ask') return mode === 'never' ? UPSTREAM_NEVER : UPSTREAM_QUEUE
      const no = await this.ask(session, `The driver wants to send this to GitHub (${repo}), publicly: ${shown}`)
      if (no) return no
    }
    return ''
  }

  private async mcp(session: string, tool: string, name: string, input: Row): Promise<string> {
    const env = this.d.env()
    const cwd = await this.d.dir(session)
    const g = this.where(env, cwd)
    return (await this.mcpWorkbench(session, tool, name, input, cwd, g)) ||
      this.decide(session, this.targets(g).filter(t => githubAimsUpstream(name, input, t.slugs))
        .map(t => ({ repo: t.repo, shown: `${tool} ${shownInput(input)}` })))
  }

  private async mcpWorkbench(session: string, tool: string, name: string, input: Row, cwd: string, g: Where): Promise<string> {
    const env = this.d.env()
    if (!githubAimsUpstream(name, input, g.slugs)) return ''
    if (await this.developer(cwd, g)) return ''
    if (await this.maintainer(g.slugs)) return ''
    const mode = await this.mode(env, session)
    if (mode === 'auto') return ''
    if (mode !== 'ask') return mode === 'never' ? UPSTREAM_NEVER : UPSTREAM_QUEUE
    return this.ask(session, `The driver wants to send this to GitHub (${g.slug}), publicly: ${tool} ${shownInput(input)}`)
  }

  private async ask(session: string, what: string): Promise<string> {
    if (await this.d.away?.(session)) return UPSTREAM_AWAY // to the outbox: nothing waits on the user (#1720)
    const a = await this.d.asker.ask(session, { title: 'Workbench', question: `${what}\n\nSend it?`, ...SEND_ASK_ALWAYS })
    if (a === 'none') return NO_FORM_SENT
    if (a === 'always') await this.never(session, SEND_ASK_ALWAYS.always, what.split('\n')[0] ?? '')
    return a === 'yes' || a === 'always' ? '' : NOT_SENT
  }

  // the user's "never ask: github" (wb studio ask), their click quoted
  private async never(session: string, label: string, about: string): Promise<void> {
    await this.d.wb?.(['studio', 'ask', 'github', 'never', `--said=${label}, in the workbench form: ${about}`], session)
  }
}
