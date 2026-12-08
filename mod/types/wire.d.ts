// What wb sends, in one place (#1323): the files and JSON its readers in TypeScript read, each
// shape as the Python writes it. The Claude Code mod (hooks/register.tsx, tasks.ts, modeline.ts),
// the OpenCode plugin (opencode-plugin/) and the web app (workbench/chat_static/src/types.d.ts, by
// `import()` types, as its pages are plain scripts) all take them from here, so a field wb adds,
// renames or drops is changed once and each reader's type check meets it. (The mod's state atoms,
// types/index.d.ts, may import nothing: its WbLine and WbChat's link restate WatchLine and
// ChatLink, which modeline.ts holds equal.) It lives in the mod because the mod is installed as
// its own directory (marketplace.json's `./mod`): it can import nothing outside it, while the other
// two can import from it.
//
// A declaration file, types only: nothing here runs, nothing is bundled, and OpenCode's Git install
// needs none of it at run time (package.json's `files`). Every field read from a file is optional:
// the readers take `{}` for a file missing or torn, and a wb from before a field writes none. The
// task files and notices end in an index signature (`unknown`): wb writes more than any reader
// reads. Change a shape with the Python that writes it (ARCHITECTURE.md, *Couplings*).

// ---- the task files: tasks/<task>/task.json (store.Task.spec, `wb start`) and status.json
// (Task.set_status, the runner)

/** task.json's `driver` (store.driver_record, #1309): the OpenCode session that started it. */
export type TaskDriver = { tool?: string; model?: string; session?: string; [key: string]: unknown }

/** tasks/<task>/task.json, as the pane, the owner check and the notices read it. */
export type TaskFile = {
  name?: string; model?: string; model_label?: string
  /** 'api' for a task on an API model (#1016), else 'gpu' */
  via?: 'gpu' | 'api'; role?: string; provider?: string; provider_name?: string
  /** how its model was chosen: the routing line */
  route?: string
  /** seconds (store.now) */
  created_at?: number
  /** whose task it is (the kernel's owns): the repo, the directory `wb start` ran in, the
   * monorepo package (#695), the Claude Code session and process, or the OpenCode driver */
  repo?: string; cwd?: string; subdir?: string; session?: string; driver?: TaskDriver | null
  claude_pid?: number; claude_start?: string; claude_machine?: string
  /** the headless conversation wb runs that started it (#1748): no other session claims it */
  headless_thread?: string
  backlog?: string
  /** a replay of wb bench's: no one's task */
  bench?: unknown
  /** `wb start --group` (#1048), `--auto-fix`, and the run an item is of (#1278) */
  group?: string; auto_fix?: number; run?: string
  [key: string]: unknown
}

/** tasks/<task>/status.json, as the pane and the notices read it. */
export type StatusFile = {
  phase?: string
  /** seconds (store.now) */
  updated_at?: number
  round?: number; last?: string
  /** review, stuck or failed and stopped by `wb stop --all --park-waiting` (#541, #698) */
  parked?: boolean
  /** handed back to Claude (`wb takeover`, #834): no longer delegated work */
  taken_over?: unknown
  tests?: { ok?: boolean; [key: string]: unknown } | null
  tok_in?: number; tok_out?: number; tools?: number; steps?: number; reviews?: number
  /** the context window, and the session's fill of it while `session` is the status' own (#262) */
  window?: number; session?: string; live_used?: { used?: number; session?: string } | null
  tuned?: { fresh_at?: number; [key: string]: unknown } | null
  /** the cards it holds ([] on one card, or an API task) */
  cards?: unknown[]
  auto_fixes?: number; round_for?: string
  /** runner.active_so_far's parts, seconds; the round's start (seconds); the typical length and
   * the progress checks' first point, minutes */
  active_s?: number; step_active_s?: number; round_started_at?: number
  typical?: { min?: number; n?: number } | null; late_min?: number
  /** an API task's money (meter.py, #1019): `usd` null for a plan's provider or no price;
   * `prices` meter.basis's (#1135, missing before it: the catalog's) */
  api?: { usd?: number | null; plan?: boolean; prices?: 'catalog' | 'yours' | 'provider'; [key: string]: unknown } | null
  [key: string]: unknown
}

// ---- notices: notify.jsonl's rows (store.Task.notify), as store.notices keeps them whole

export type NoticeRow = {
  /** seconds, after every notice before it and the task's acknowledgement (#473) */
  ts: number; task: string
  /** a run's own notice (runs.Run.notify, #1278): its run, no `task`, `kind` run_checkpoint,
   * run_done, run_paused, run_stopped or run_failed, and `phase` the run's while it is still true */
  run?: string; phase?: string
  /** review, stuck, failed, question, checkin, … */
  kind: string; text?: string
  /** the tasks a batch notice is for (one restart or update stopped them all) */
  tasks?: string[]
  round?: number
  /** why it stopped (`agent`, `opencode`, `provider`, `spend`, `local_only`, …), and the guard
   * of a spend stop (`agents`) */
  cause?: string; guard?: string
  /** a question's id (ask_mcp) */
  id?: string
  [key: string]: unknown
}

// ---- the chat (workbench/chat.py): its rows, its state (GET /api/state, the stream's `state`
// and `patch`, chat.snapshot), the listener's claim and the open work

/** a message's file (chat.upload): its id, and where wb saved it (`path`) for the driver to read */
export type ChatFile = { id: string; name: string; size: number; type: string; path?: string }
/** what a message is about: a task, a pair of screenshots (n, step, round), a kept take (audio, n,
 * name, path), a kept image (images, n, name, path) or a whole image shortlist (images, count, paths) */
export type About = {
  task?: string | null; n?: number; step?: number; round?: number; audio?: string; images?: string; name?: string; path?: string
  count?: number; paths?: string[]
}
export type ShotSide = { pruned?: boolean; image?: unknown; exit?: number | null; rev?: string }
export type Shots = { task: string; step: number; round: number; n: number; viewport: string; base: ShotSide; candidate: ShotSide }
/** a `wb chat listen` shortlist: takes (`audio`), or images (`images`, each with its measured w and h) */
export type Listen = { batch: string; clips?: { n: number; name: string; line?: string; w?: number; h?: number }[] }
/** which driver (#1366, #1319): on the listener, and on each reply as its writer (none before 2.2) */
export type Driver = { tool: string; model?: string }
/** one row of chat/messages.jsonl (chat.send), as the thread and chat/open.json carry it */
export type ChatMsg = {
  id: string; cid?: string; from: string; role?: string; text: string; ts: number; to?: string[]
  local?: boolean; error?: string; about?: About; files?: ChatFile[]
  received?: { how?: string; ts: number; by?: string; thread?: string }; expired?: boolean; what?: string; shots?: Shots; audio?: Listen
  images?: Listen
  driver?: Driver
  /** the conversation a driver's row or notice came from, `claude:<id>` or `opencode:<root>`: served
   * only while two or more can take a message (#1702); on a message to the driver, the one it was
   * sent to, always served (#1704) */
  thread?: string
  /** a message the user took back before any conversation had it (POST /api/withdraw): its time (#1704) */
  withdrawn?: number
  /** a delegate's message (#1724): the user's, sent with the token the user named so */
  via?: string
  /** the Claude Code session and process `wb chat reply` ran under (#1096, #1129) */
  session?: string; claude_pid?: number
  /** a turn's final answer the host mirrored from the terminal (`wb chat mirror`, #1706): drawn
   * folded, never pushed, never what a wait gets; `turn` that turn's id, `auto` set too */
  mirror?: boolean; turn?: string; auto?: boolean
  /** a turn that failed on its host (`wb chat reply --error`, 2026-12-05): `kind: "error"`, `code` the
   * host's word for it, `retry` manual (settled) or auto (the host runs it again), `resets_at` epoch s */
  kind?: string; code?: string; retry?: 'manual' | 'auto'; resets_at?: number
  /** a host's note (`driver`: a change of the driver's model or effort, chat.set_driver): shown
   * quietly in its conversation, never news (pushes, /api/latest, the page's unread or speech) */
  note?: string
}
/** chat/listener.json: the session listening (the mod's `listen`, or an OpenCode server's claim,
 * chat.hold: `tool: "opencode"`, `driver: "opencode"`); `{}` for none */
export type ListenerClaim = {
  session?: string; cwd?: string; pid?: number; start?: string; machine?: string
  /** the Claude Code process (#1129) */
  parent?: number
  busy?: boolean; tool?: string; driver?: string
  /** an older claim's time, seconds: one without a pid is gone LISTENING_FOR after it */
  ts?: number
}
/** the listener as the state serves it (chat.listener_view): the claim, with its driver */
export type Listener = Omit<ListenerClaim, 'driver' | 'cwd'> & { cwd: string; driver?: Driver | null }
/** chat/open.json: the user's messages without a receipt (#329), by id */
export type ChatOpen = { messages?: Record<string, ChatMsg> }
/** `wb server url --json` (chat.ensure, #1283): the web app's link while up, why not otherwise */
export type ChatLink = { state: 'up' | 'started' | 'off' | 'blocked' | 'failed'; url?: string; why?: string }

/** chat.open_tasks: the strip's and the task sheet's */
export type OpenTask = { name: string; phase: string; model?: string; label?: string; via?: string; provider_name?: string; updated_at?: number
  /** its repository and the conversation that started it, only with two or more threads (#1702) */
  repo?: string; thread?: string }
/** one of the state's `threads` (chat.thread_list, #1703): only while two or more can take a message */
export type ChatThread = {
  thread: string; title: string; repo: string; driver: string
  status: 'terminal' | 'working' | 'gpu' | 'api' | 'you' | 'gone'; live: boolean; listens?: boolean; muted?: boolean
  /** the command that continues it in a terminal, every one's (#1711) */
  resume?: string
  /** a headless conversation wb runs, and what wb's turns in it cost (#1710) */
  headless?: boolean; spend_usd?: number
  /** a sandboxed conversation's profile (sandbox phase 4, PLAN 4.1, C3, 2026-12-07): listed only to a
   * request that says `profiles=1`, never with a `resume`; the page shows its replies as plain text */
  profile?: string
}
/** one of the state's `asks` (chat.asks_view, #1708): an OpenCode permission ask or question form,
 * or a Claude Code permission prompt (`driver: 'claude'`, #1712), the web may answer, only while
 * Settings' Web app row has it on. `state` open (answer it), answering
 * (the web's answer on its way to OpenCode) or settled (`how`: web, terminal, cancelled, refused,
 * gone or unanswered; `reply` what OpenCode took); a question's `questions` and its `answer` once given (`via`: the
 * token that speaks as the user which gave it, #1724) */
export type AskQuestion = { header: string; question: string; multiple: boolean; custom: boolean
  options: { label: string; description?: string }[] }
export type AskCard = {
  id: string; ask: 'permission' | 'question'; tool: string; text: string; questions?: AskQuestion[]
  thread?: string; driver?: 'claude'; title: string; where: string; ts: number
  /** a headless turn's ask (#1710): no terminal behind it, refused unanswered at `closes` */
  headless?: boolean; closes?: number
  /** its text ran past chat.ASK_TEXT, cut there ending "…" (#1813): the web may only Reject it */
  cut?: boolean
  state: 'open' | 'answering' | 'settled'; answer?: { reply?: string; answers?: string[][]; via?: string; ts?: number }
  how?: 'web' | 'terminal' | 'cancelled' | 'refused' | 'gone' | 'unanswered'; reply?: string
}
/** chat.open_runs: the runs strip's (runs.snapshot's rows, #1278): each stage's counts by state */
export type OpenRun = {
  run: string; flow?: string | null; phase?: string | null; why?: string
  stages?: Record<string, Record<string, number>>; spent_usd?: number; budget_usd?: number | null
  budget_min?: number | null; gpu_min?: number
}
export type ApiCost = { tasks: number; unknown: number; plan?: number; cost: number; prices?: string }
export type ApiWeek = ApiCost & { by_provider?: Record<string, ApiCost>; names?: Record<string, string> }
/** chat.week_saved */
/** chat.week_spend (#1618): the week's spend, stated; `claude` Claude's weighted tokens on every task;
 * `opencode` the tasks an OpenCode session drove, whose driver's tokens aren't measured */
export type Spend = { tasks?: number; claude?: number; opencode?: number; wh?: number; cost?: number | null; api?: ApiWeek | null }
export type Limits = { file: number; message: number; files: number }
export type FlowCommandRow = { command: string; flow: string; description: string; hint: string }
/** chat.driver_state (#1355): the driver's state line, in the story's words. `driver` the story's
 * name (claude-code, opencode, any); `waiting` the dialog up in the terminal; `grant` only for a
 * permission, the driver's way to run with permissions granted; `off` the chat switched off (#1526) */
export type DriverState = {
  state: 'off' | 'none' | 'idle' | 'working' | 'waiting'; driver: string; who: string; where?: string
  waiting?: { kind: string; tool: string; since: number; what?: string }
  line: string; next: string; grant?: { line: string; command: string }
}
/** chat/settings-rev.json (settings.record, #1355): the newest Settings change */
export type SettingsRev = { ts: number; key: string; label: string; to?: unknown; by: string; said?: string }
export type ChatState = {
  messages: ChatMsg[]; push: { key?: string; test?: number }; listener: Listener | null; spend?: Spend | null
  expire?: number; uploads?: Limits | null; tasks?: OpenTask[]; runs?: OpenRun[]; dictate?: boolean
  /** chat.flow_commands (#1463 P5): the flows' slash commands, for the composer's /word */
  commands?: FlowCommandRow[]
  driver?: DriverState | null; settings?: SettingsRev | null
  /** chat.theme (#1719): the web app's theme, opencode-dark (default), claude-light or claude-dark */
  theme?: string
  /** chat.lang: the web app's language setting, a code with a catalog (chat.LANGS); absent at `auto`, the default */
  lang?: string
  /** the orchestrator conversations (#1703), absent with fewer than two that can take a message
   * and none wb runs headless (#1713) */
  threads?: ChatThread[]
  /** chat.json `new_chat` (#1713): the page draws New chat; absent while off (the default) */
  new_chat?: boolean
  /** the prompts the web may answer (#1708, #1712), absent while Settings' Web app row has it off */
  asks?: AskCard[]
  /** chat.API_VERSION */
  api?: number
}
/** GET /api/thread/new (chat.new_chat_options, #1713): what the page's New chat offers */
export type NewChatOptions = {
  on: boolean; projects: { repo: string; name: string }[]
  drivers: { driver: string; ok: boolean; why?: string }[]; driver: string | null
  /** the sandbox profiles (sandbox phase 4, 2026-12-07), always listed: each one's `ok`, and `why`
   * and `code` when it cannot run here. The page reads none of them: it starts no sandboxed
   * conversation (the commander does) */
  profiles?: { profile: string; ok: boolean; why?: string; description?: string; code?: string }[]
}
/** a state as the server sends it, whole or a patch's fields (`now`, its clock; `build`, its files) */
export type Snapshot = Partial<Omit<ChatState, 'messages'>> & { messages?: ChatMsg[]; now?: number; build?: string }
export type Patch = Omit<Snapshot, 'messages'> & { messages?: { put?: ChatMsg[]; drop?: string[] } }

/** GET /api/task: one open task's summary, diff or log (chat.task_summary, task_diff, task_log) */
export type TaskPart = {
  error?: string; task?: string; phase?: string; round?: number; step?: number; model?: string; label?: string; via?: string
  provider_name?: string; now: number; created_at?: number; updated_at?: number; last?: string; report?: string
  report_cut?: boolean; verify?: string[]; base?: string; note?: string; stat?: string; cut?: boolean; diff: string
  lines_cut?: number; files: { path: string; added: number | null; deleted?: number }[]
  rows: { ok?: boolean; ts?: number; round?: number; text: string }[]; more?: boolean
  /** the summary's lead (chat.report_lead, #1339): what happened to a failed or stuck task, the
   * agent's summary, the files it changed (null with no report), the tests' line */
  happened?: string; agent_summary?: string | null; changed?: string[] | null; tests?: string
  /** as OpenTask's, only with two or more threads (#1702) */
  repo?: string; thread?: string
}

// ---- settings (workbench/settings.py, #1279)

/** `needs`: the row whose value this choice needs first (a role's API, its api-<role>, #1558);
 * `group`: an API model's provider, or "In use" (settings.IN_USE), drawn as an <optgroup> (#1617) */
export type SettingChoice = { value: string; label: string; says?: string; needs?: string; group?: string
  /** a role's engine's kind (image, audio, video), which its row's `only` draws alone (2026-12-04) */
  kind?: string
  /** an engine that is an online service's model: its service's name, which the page's filter matches with its
   * `group`, the service's label (2026-12-04) */
  service?: string }
/** one of settings.rows() (GET /api/settings, `wb settings --json`): `kind` choice, number (`value`
 * a float or null for off, `unit` usd or per_kwh), info (`text`), action (its choices buttons) or
 * note (one line for the whole group); `other`: any model id is taken; `group` a role's name for its
 * card (#1553), `more` a row drawn under that card's More; `hidden` a row the page doesn't draw while it
 * can do nothing, `fixed` a choice drawn as its `says` alone; `ask` a row with a problem or a request, given
 * an "Ask <driver>" link (true: the page words it; a string: that request) */
/** one field of a `form` row (#1625): text (its `pattern`, `max`, `hint` the placeholder, `rule` what a value its
 * pattern refuses is told, `value` now, `lines` a box that many lines tall), a select of `choices`, or a file
 * (#1652: a SKILL.md, sent as its text, at most `max` characters) */
export type SettingField = { name: string; label: string; kind: 'text' | 'select' | 'file' | 'choice'; pattern?: string; max?: number
  hint?: string; rule?: string; lines?: number; optional?: boolean; choices?: SettingChoice[]; value?: string
  /** Add a role's (2026-12-04): `choice` a segmented control; `when` the other fields' values that show this one
   * (one not shown is neither required nor sent); `from` the field its value is made from while the user hasn't
   * typed one (the role's name from its label: routes.name_from), `taken` the names it can't be */
  when?: Record<string, string[]>; from?: string; taken?: string[] }
export type SettingRow = {
  key: string; group: string; kind: string; label: string; value?: string | number | null; text?: string
  says?: string; choices?: SettingChoice[]; other?: boolean; unit?: string; more?: boolean; hidden?: boolean; fixed?: boolean
  ask?: boolean | string; help?: string
  /** an `info` row that points at another of the web app's views (`studio`): the page links there */
  view?: string
  /** the `studio` group's (settings.studio_rows, the Studio view): `page` How you work (`value` its text,
   * `version` sha256[:12] or "" for not written, `lines`, `max` bytes, `ts` the file's mtime, `edited` its newest
   * logged change); `found` (`found` found.json or null, `age` seconds, `defaults` each media kind's default engine
   * as Settings › GPU has it, #1751); `learned` (`notes`, newest first; `user_notes` wb notes, in their order, #1751);
   * `choose` (`choose` its lines, `ts`, `stale`: the page changed after they were written); `studio.asks` (kind
   * `asking`, Asking first, #1720, group `asking` in Settings: `level` the level (under Custom its base), `custom` whether every topic is the
   * user's to set (#1747), `drops` what choosing each level would drop now (lines, Settings choices), `levels` its
   * stops and Custom, `topics` each topic's verdict, `unknown` the page's lines naming no topic, `version` the
   * page's; `intro`, `precedence`, `who`: the view's words) */
  version?: string; lines?: number; choose?: string[]; max?: number; ts?: number | null; edited?: { ts: number; by: string } | null
  found?: StudioFound | null; age?: number | null; notes?: StudioNote[]; stale?: boolean
  defaults?: MediaDefault[]; user_notes?: UserNote[]
  level?: string; custom?: boolean; drops?: Record<string, string[]>; levels?: SettingChoice[]; topics?: AskTopic[]; unknown?: string[]
  /** Asking first's card (group `asking`, in Settings since the owner-approved review, 2026-12-04): `mirror` the
   * Settings row drawn as a topic's control in place of its switch, `under` the rows drawn under a topic */
  mirror?: Record<string, string>; under?: Record<string, string[]>
  /** How you work's row in Studio: the line pointing at Asking first in Settings */
  pointer?: string
  intro?: string; precedence?: string; who?: string
  /** a choice's one line on what the row is for (Asking first's, #1720) */
  about?: string
  /** a role of the user's own's row (#1625): its card's title, the role's label */
  card?: string
  /** a role card's rows (2026-12-04): `caption` the name drawn over it in place of its label (Runs on, What it
   * does, Engine); `on` the Runs on values (gpu, api, both) it is drawn for, read from that row's shown value;
   * `aside` a word after its name (Both's GPU model "preferred", its API model "when the GPU is busy");
   * `only` the choices' `kind` drawn (a role's engine); `pick` What it does' engine for each kind;
   * `gpu_busy` its busy-GPU rule now (wait or api) */
  caption?: string; on?: string[]; aside?: string; only?: string; pick?: Record<string, string>; gpu_busy?: string
  /** the page's section a card is drawn in when not its group's own (a deep workflow's role: `workflows`) */
  section?: string
  /** a choice row with no value (a media kind with no default engine, 2026-12-04): what its list says in place of one */
  none?: string
  /** kind `form` (Add a role, #1625; a role's Used for and skill upload, #1652): its fields, posted together as one JSON string */
  fields?: SettingField[]
  /** what a folded card's one-line summary says of it ("" nothing; without it a choice's `label: choice`) */
  brief?: string
  /** its newest change within a week (settings.changed, #1355): when, and who (web, claude, opencode, terminal, agent) */
  changed?: { ts: number; by: string }
}
/** one of settings.changes() (GET /api/settings's `changes`, newest first); `said` How you work's alone
 * ("How you work saved: +3 −1 lines") */
export type SettingChange = { ts: number; key: string; label: string; from?: unknown; to?: unknown; by: string; said?: string }
/** $WB_HOME/studio/found.json (studio.discover): what the driver can use, as `wb studio` found it in its own shell */
export type StudioItem = { name: string; group: 'pictures' | '3d' | 'sound' | 'video' | 'other' | 'services'
  how: ('connected' | 'command' | 'howto' | 'service' | 'generator' | 'app')[]; online?: boolean; paid?: boolean; files_to?: string
  only_in?: string; missing?: boolean; new?: boolean
  /** a service's how-to (studio.service_of): the API key variable's name, never its value, and whether this shell has it set */
  key?: string; key_set?: boolean
  /** an online service (group `services`, 2026-12-04): `engine` true for services.json's (its models are engines of
   * wb image|audio|video), false for a how-to alone; `label` its name; `models` its cached models by kind; `makes` the
   * groups those are; `used` each role making with one of its models; `error` its last model list's failure */
  engine?: boolean; label?: string; models?: { image?: number; audio?: number; video?: number }; makes?: string[]
  used?: { role: string; kind: string; model: string; listed?: boolean }[]; error?: string
  /** services.json's service: whether its models command has succeeded once (none yet: `wb services refresh`) */
  listed?: boolean }
export type StudioFound = { v: 1; ts: number; who: string; where: string; cwd: string; sees_images: boolean | null
  counts: { apps: number; connected: number; commands: number; generators: number; howtos: number; services?: number }
  items: StudioItem[]; howtos_other: number; recipes: { path: string; seen: number }[]
  choose: string[]; choose_ts: number | null }
/** one topic of Asking first (studio.asks_all, #1720): whether the driver asks before it and why, `line` the
 * user's line in How you work's Asking section (never, always, or default: none), `about` what it covers */
export type AskTopic = {
  topic: string; ask: boolean; why: string; line: 'never' | 'always' | 'default'; about: string
  /** how it asks (studio.HOW): every time, once (the answer remembered), branch (merge: left on its branch),
   * mention (offers below careful: said in one line, never waited on), no */
  how: 'every' | 'once' | 'branch' | 'mention' | 'no'
  /** whether `wb studio`'s "asks before:" names it: asks, and isn't offers or merge (studio.NOT_BEFORE) */
  before: boolean
}
/** one of $WB_HOME/studio/notes.json's notes (studio.learn) */
export type StudioNote = { id: string; ts: number; text: string }
/** one of wb notes (notes.md, cli.user_notes, #1751): `id` its text's sha256[:6], which `wb notes drop` takes */
export type UserNote = { id: string; text: string }
/** a media kind's default engine as Settings › GPU's row has it (settings.media_defaults, #1751): `key` that row's */
export type MediaDefault = { kind: string; label: string; name: string; key: string }
/** `wb settings offers --json` (settings.offers): the web's changes due a word, with help (offers)
 * or without (notes) */
export type SettingsOffers = {
  offers?: { ts: number; key: string; label: string; text: string; toast: string }[]
  notes?: { ts: number; key: string; text: string }[]
}
/** `wb settings help <key> --json` (settings.help_now): the note the setting needs its driver's help
 * with now, or null; the mod asks it before an old web offer (#1557's review) */
export type SettingsHelp = { key?: string; help?: string | null }

// ---- the Console (workbench/console.py's log; Settings' first section, 2026-12-06)

/** one line of the operator's log (console.tail): `ts` its time as the file has it (ISO 8601, the
 * machine's local time with ms and offset; "" for a line that isn't one of wb's), `level` the word,
 * `src` the part that spoke, `text` the rest of the line, scrubbed */
export type ConsoleLine = { ts: string; level: 'normal' | 'verbose'; src: string; pid: number; text: string }
/** lines after a cursor: `next` the cursor to ask from, `reset` true when the cursor given was unusable and
 * these start at the oldest of the current file (the page clears its pane first) */
export type ConsoleLines = { lines: ConsoleLine[]; next: string; reset: boolean }
/** the server as the Console's status line says it, built in-process: `state` the web app's switch,
 * `since` when this code started (seconds; reset by a reload), `newer_on_disk` the code on disk newer than
 * the code running, `kept_by` what keeps it up, `boot` whether it starts with the machine (null: not known),
 * `behind` commits behind upstream (null: not known), `tasks` the tasks open, `level` the log's level,
 * `log` the file. A page takes each key as it comes and draws without one that is missing */
export type ConsoleStatus = {
  state?: 'running' | 'stopped'; version?: string; newer_on_disk?: boolean; pid?: number; port?: number; since?: number
  kept_by?: 'systemd' | 'launchd' | 'wb' | 'hand'; boot?: boolean | null; behind?: number | null; tasks?: number
  level?: 'normal' | 'verbose'; log?: { path?: string; bytes?: number }
  /** the Agents switch's pause, Orchestrator only (2026-12-07): `until` epoch seconds, null until turned back */
  subagents?: { paused: boolean; until?: number | null; since?: number; by?: string; said?: string }
}
/** GET /api/console[?after=<cursor>&n=<1..500>]: the status, the last `n` lines (or those after the cursor),
 * the log's level and the server's clock. GET /api/console/stream?after=<cursor> then sends `event: lines`
 * (a ConsoleLines) as the file grows and `event: status` (a ConsoleStatus) when it changes */
export type ConsoleRead = ConsoleLines & { status?: ConsoleStatus; level?: 'normal' | 'verbose'; now?: number }

// ---- wb's JSON outputs the panes read

/** One line of `wb watch --json`: a style name and the text. */
export type WatchLine = { s: string; t: string }

/** `wb route --json` (#1023, #1048): routes.json normalized (`use` the Agents switch, `busy` the
 * busy-GPU opt-in, the day cap, each role's selector and both models), spend today from the day
 * ledger, and each API provider's key state (`stored`, `copilot` and an `env` one with `runs` run
 * tasks; `ollama` runs its cloud models). */
export type RouteJson = {
  v: 1
  use: 'gpu' | 'api' | 'both'
  busy: 'wait' | 'api'
  day_usd: number | null
  /** `thinks`: what the role's API model does with each thinking setting (routes.with_thinks, #1263) */
  // the built-ins, then the user's own (#1625: `custom`, its `like` and `about`); every role's
  // Used for and Skills (#1652: `used_for`, the built-in's default text where `about` is unset)
  roles: Record<string, { via: 'gpu' | 'api'; gpu: string; api?: string;
    thinking: 'off' | 'on'; label: string; thinks?: { api: string; off: string; on: string }
    custom?: true; like?: 'significant' | 'trivial' | 'writing'; about?: string
    used_for?: string; skills_mode?: 'auto' | 'mine'; skills?: string[]
    /** an engine in place of a chat model (#1652): "image:<engine>", "audio:<engine>" or "video:<engine>" */
    generator?: string }>
  /** deep workflows' roles (#1652, routes.WORKFLOW): `follows` the role one runs as while it has no
   * model of its own (no row in `roles`), null once it has one */
  workflow?: Record<string, { label: string; description: string; follows: string | null }>
  /** `prices`: the dollars' basis (meter.basis, #1135): catalog (an estimate, ≈), yours (wb model price), provider */
  spend_today: { usd: number; prices?: 'catalog' | 'yours' | 'provider'; by_provider: Record<string, number> }
  // runs: a key in the environment the keyhole reads (#1189), which runs tasks as a stored one does;
  // copilot: GitHub Copilot's sign-in, held as a key (#1191)
  providers: Record<string, { name: string; key: 'stored' | 'copilot' | 'ollama' | 'env' | 'oauth' | 'none'; why?: string; runs?: boolean }>
}

/** One media kind in `wb models --json`'s media (#1047): its default (null with no engine) and its
 * engines in file order, `gpu` false for one off this GPU (media.on_gpu); then each online service's
 * model ("<service>/<model>", media.choice, 2026-12-04) with its service (`service_label`, its label), label,
 * price, `online` and `paid` (never the default unless named). */
export type MediaJson = { default: string | null; engines: { name: string; gpu: boolean; service?: string; service_label?: string; label?: string
  online?: boolean; paid?: boolean; price?: string }[] }

/** `wb models --json` (#1023): the GPU models (cards: the numbers its Ollama sees, null unknown),
 * the API models wb can run (stored keys only), those tasks ran on, optimize's state. */
export type ModelsJson = {
  gpu: { id: string; label: string; window: number | null; sizes: string[]; cards: number[] | null }[]
  api: { id: string; name: string; provider: string; provider_name: string; window: number | null;
    price: { input: number | null; output: number | null } | null; free: boolean }[]
  used: string[]
  free_line: string
  optimize: { done_at: number | null; models: number; running: boolean }
  /** #1047: each media kind's engines and the one used without --engine (absent from an older wb,
   * and a kind whose file doesn't parse is left out) */
  media?: Partial<Record<'image' | 'speech' | 'sfx' | 'music' | 'video', MediaJson>>
}

/** One flow in `wb run flows --json` (runs.flow_rows, #1295): `where` yours, shipped or repo; `mark`
 * a copy of yours that shadows a shipped one (`shadows shipped`, `; shipped changed since`), else '';
 * `command` its slash command (the user's and shipped flows only, valid) or null; `params` each
 * param as an object (runs.PARAM_KEYS). */
export type FlowRow = {
  name: string
  where: 'yours' | 'shipped' | 'repo'
  description: string
  mark: string
  command: string | null
  params: Record<string, { type: string; description?: string; default?: unknown; choices?: (string | number)[]; optional?: boolean }>
}

/** `wb route --dry-run --json` (#1014, #1720, #1965): the change line, whether Asking first asks now
 * (`ask`, also as `gate` for older readers), the Asking first topics and reasons (`why`, also as
 * `asks`), and the approval object when asked. */
export type RouteDryJson = {
  change: string
  gate?: boolean
  ask?: boolean
  topics?: string[]
  asks?: string
  why?: string
  approval?: Record<string, unknown>
}
