# The web chat's HTTP API

`wb server serve` (or `wb server on`, which starts it) is a JSON API behind a bearer token. The page
it serves (`workbench/chat_static/`) is one client of it; another agent with a token of its own is
another. No browser is needed: the server runs headless, and everything below works with curl.

What reads and answers the messages is **the driver**: the Claude Code, OpenCode or Antigravity
session in workbench mode that listens on the chat (Claude's Workbench, OpenCode Workbench with any
model OpenCode runs, or Antigravity's CLI). The API is the same for all of them, and says which one
listens and which one wrote each reply (`driver`, *The driver*).

This page is the reference for both. The same API, machine-readable, is `docs/chat-api.yaml`
beside it (OpenAPI 3.1: the `/api/v1/` paths, bearer auth, the one error schema, the
`Idempotency-Key`), for a tool that builds a client from one; a test keeps its paths exactly the
routes the server serves. The internals are in ARCHITECTURE.md, *The web chat*.

**Handing it to another agent:** make it a token (`wb server token add my-agent`) and point it at
`skill/agents/ask-workbench/` in this repository. That directory is a portable skill (the
agentskills.io format, `SKILL.md` with `name` and `description`), and its
`scripts/ask_workbench.py` does the whole flow below with the standard library alone. An agent
that speaks MCP uses its `scripts/mcp_server.py` instead ([An MCP server](#an-mcp-server)). Before
workbench 2.2 the skill was `skill/agents/claude-workbench/` (`ask_claude.py`): that path still
runs the new scripts.

## Contents
- [The driver](#the-driver)
- [Base URL and auth](#base-url-and-auth)
- [Errors](#errors)
- [Retry safety](#retry-safety)
- [The agent flow, end to end](#the-agent-flow-end-to-end)
- [An agent's view](#an-agents-view)
- [An MCP server](#an-mcp-server)
- [A2A](#a2a)
- [Sandboxed conversations](#sandboxed-conversations)
- [Endpoints](#endpoints)
- [Rows: messages](#rows-messages)
- [The stream's events](#the-streams-events)
- [Versions](#versions)

## The driver

- **Which driver listens:** `GET /api/health` says `driver` while one does, and the `listener`
  (in `/api/state`, `/api/wait` and `/api/send`) carries the same `driver`: `{"tool": "claude"}`
  for Claude Code (with the `model` and `effort` that answered once a turn has run a step),
  `{"tool": "opencode", "model": "<provider>/<id>"}` for OpenCode (the model of that session, when
  its server says), or `{"tool": "agy", "model"?}` for Antigravity (its CLI, #1971); `model` and
  `effort` are what its next turn runs on, a setting (`POST /api/driver`) over what its host
  reports, `effort` OpenCode's variant.
- **Which driver answered:** each reply carries `driver`, its writer, in the same shape. Show it
  as the answer's author; the client script prints `[answered by …]`, and the web page names the
  driver the same way: a reply by its `driver`, a receipt by its `by` (OpenCode's session ids
  start `ses_`), the header and "Waiting for a(n) … session" by the listener's (with none
  listening, the last reply's, else both drivers named), a push's title by the
  reply's, else the listener's, else "Workbench". A reply with no `driver` is Claude Code's when
  it has `claude_pid` or `session` (before 2.2), else unnamed ("The driver": a terminal's or
  another driver's `wb chat reply`).
- **One at a time:** with both drivers open on one machine, one listens (it holds the chat's
  claim, `listener`), and only its replies thread onto an agent's message; the other's plain
  reports go to the user.
- **The names kept:** a driver's reply is `from: "claude"` whichever driver wrote it, and
  `claude_pid` is Claude Code's alone. Branch on `driver`, never on `from`, to tell them apart. A
  chat before 2.2 has no `driver` anywhere.

## Base URL and auth

- **Base URL:** `http://localhost:8090` by default (another is `wb server on <port>`'s; `wb server
  url` prints the page's link, whose host and port are the base). The server listens on
  `127.0.0.1` only. To reach it from another device, point a tunnel or proxy of your own at
  `localhost:8090` and add the name it passes as the Host to `~/.config/workbench/chat.json`'s
  `hosts` (`*` for any; read again when the file changes, no restart); the token still applies.
- **Paths:** every `/api/<x>` below is also served at `/api/v1/<x>`, by the same handler with the
  same rules (an agent's denials too). New clients use `/api/v1/` (workbench 2.1 and later);
  `/api/` stays for the page and older clients, and `ask_workbench.py` keeps it, so it works with
  any server.
- **Host check:** a request whose `Host` header is a name the server doesn't answer to gets
  `403 {"error": "unknown host <host>: add it to chat.json's hosts", "code": "unknown_host"}`.
  `localhost`, `127.0.0.1` and `::1` always pass.
- **Origin check:** every `/api/` request, whatever its method, and every `PUT` and `POST`, is
  refused as a web page's when it comes from a page that isn't the chat's own, before the token
  is looked at: `403 {"error": "refused: a request from a web page that isn't this chat's own
  (<origin>)", "code": "foreign_origin"}`. That is more than one `Origin`, `Sec-Fetch-Site:
  cross-site`, an `Origin` header that isn't the page's own, or `Sec-Fetch-Site: same-site`
  without the page's own `Origin` (a page on another port of the same name is same-site).
  `Sec-Fetch-Site: same-origin` always passes: the browser says the page is the chat's own,
  whatever a proxy did to the `Host`. Otherwise the page's own origin, by name and port, is the
  request's `Host` (a port forward or a tunnel's name keeps working, and with `hosts: ["*"]` any
  Host's own); the Host a proxy says it received (`X-Forwarded-Host`, or `Forwarded: host=`, at
  `X-Forwarded-Proto`'s scheme when it names one); `localhost` or a loopback address at the
  server's port; or a name in `chat.json`'s `hosts` at its scheme's default port (a proxy that
  rewrites the Host and names none). Another port of any of these never is. A browser too old to
  send `Sec-Fetch-Site`, behind a proxy that rewrites the Host on another port without
  `X-Forwarded-Host`, is refused: pass the Host on, or set that header. A script, curl, the MCP server and
  `ask_workbench.py` send neither header and are not affected. `OPTIONS`, `HEAD` and every
  method but `GET`, `PUT` and `POST` are `501 not_implemented`, with no CORS headers.
- **Auth:** every `/api/` path wants `Authorization: Bearer <token>`. A missing or wrong token
  is `401 {"error": "bad or missing token: open the link from `wb server url`", "code":
  "bad_token"}`; a revoked agent token is `401` with `"code": "token_revoked"`.
- **The page's session:** the web app's own page, on its first request with the user's token
  (the link's) from a browser, is answered with a cookie, `wb_session_<id>` (`HttpOnly`,
  `SameSite=Strict`, `Path=/`, 400 days, set again while in use), and its proof in the `X-WB-Session`
  header of the same answer; it sends the two together in place of the bearer from then on, keeping
  no token, never the cookie alone (a browser
  sends a cookie to every port of `localhost`, so another server there may hold it). It holds a
  session secret, never the token. A request with an `Authorization` header is judged by that
  header alone. A new user token (`chat-token` deleted and the server started again) ends every
  session. A client never needs it: it is not sent to a request without a browser's
  `Sec-Fetch-Site` or `Origin` header, or the page's `X-WB-Session` (`new` beside the token while it
  has none). The installed app (an iPhone app has cookies of its own)
  opens with an install key (`wbi-…`, from `GET /api/install`) in its `start_url`, which its first
  request sends as the bearer: from a browser it opens the app's own session as the token does, and
  is nothing else (401 to a script).
- **Two kinds of token:**
  - **The user's** (`~/.config/workbench/chat-token`, or `$WB_CHAT_TOKEN`): everything here.
  - **An agent's** (`wb server token add <name>`, printed once and kept only as its sha256 in
    `chat-agents.json` beside the user's token, mode 0600; `<name>` is 1 to 32 of `a-z`, `0-9`
    and `-`). It can check health, send, upload, wait for replies, and read its own conversation
    (*An agent's view*): never the user's messages or the user's settings.
    - It works on an allow-list: `GET /api/health`, `/api/wait`, `/api/state`, `/api/stream`,
      `/api/thread/state`, `/api/upload/<id>` and `/api/file/<id>`; `PUT /api/upload/<id>`; `POST /api/send`,
      `POST /api/interrupt`, `GET` and `POST /api/driver`, `POST /api/compact`, `GET /api/usage`,
      `GET /api/activity`, `GET` and `POST /api/mode` (*A conversation's controls*) and `POST /api/a2a` (*A2A*: its methods as these routes; each at `/api/v1/` too). Every other path and method is `403 {"error": "agent tokens can't …",
      "code": "agent_forbidden"}`: `use <path>` for most, the older wording where there was one
      (`change notifications` for `/api/push`, `mark the user away` for `/api/active`, `mark
      what the user has seen` for `/api/seen`, `read the user's notifications` for
      `/api/latest`, `read screenshots` for `/api/shot`, `read audio takes` for `/api/audio`,
      `read shortlist images` for `/api/image`,
      `read tasks` for `/api/task`, `transcribe the user's voice clips` for
      `/api/transcribe/<id>`, `mute a conversation` for `/api/thread`, `use /api/withdraw` for
      `/api/withdraw`, `start a conversation` for `GET
      /api/thread/new`). An endpoint added later is the user's alone unless this list
      names it.
    - Because the allow-list is checked before any route, a Workbench older than a route answers
      an agent's token `403 agent_forbidden` (`agent tokens can't use <path>`) for it, where it
      answers any other token `404 not_found`. A client reads either as "this Workbench is older
      than the route" (`wb update`), never as a bad token: `POST /api/interrupt` (and `GET`,
      `POST /api/driver`, and *A conversation's controls*) came in 2026-12, so an older server refuses them so.
    - It never answers for the user: a prompt, a form, a consent or a Settings change is
      `403 {"error": "agent tokens can't answer for the user: …", "code": "agent_forbidden"}`,
      checked apart from the allow-list. Today that is `POST /api/settings`, `POST /api/thread/new`
      (`a new conversation is the user's own click`), and any route whose
      first segment after `/api/` (or `/api/v1/`) is `answer`, `ask`, `form`, `consent`,
      `permission`, `question` or `approval` (singular or plural) or `replies`: `POST /api/ask`
      (workbench 2.6.3), and any one added later. A delegate's token (`wbu-`) speaks as the user
      there too: it sees the state's `asks` and answers them, its answer recorded by its name.
    - It works only from this machine: a loopback peer with no proxy's forwarding header. A
      request with an agent token that comes through a tunnel or proxy (it carries
      `X-Forwarded-For`, `X-Forwarded-Host`, `X-Forwarded-Proto`, `Forwarded`, `X-Real-IP`, `Via`,
      `True-Client-IP`, `Cf-Connecting-Ip` or `Tailscale-User-Login`), or from any other peer, is
      ``403 {"error": "agent tokens work only from this machine, at the address `wb server url`
      prints", "code": "not_local"}``. The user's token is unaffected.
    - Its sends are limited to `AGENT_SENDS_PER_MIN` (30) a minute, then `429 {"error", "code":
      "rate_limited", "retry_after": <seconds>}`.
    - `wb server token list` names the agents; `wb server token revoke <name>` ends one at once
      (the next request is 401 `token_revoked`; a held wait answers it too and an open stream
      closes).
    - It never reaches a sandboxed conversation (*Sandboxed conversations*): every route answers
      as for an id that is no conversation, and none is in its state or stream.
  - **A delegate's** (`wb server token add <name> --as-user`, or the web app's Connect page;
    `wbu-…`, kept as an agent's is): speaks as the user, for a client of the user's own (a script,
    Hermes, another Claude Code or OpenCode used as a client). It reaches every route the user's
    token does, but `GET /api/connect`, `GET /api/install` and `POST /api/tokens` (the user's own token or the page's
    session alone: a token never makes another), and works wherever the user's token works. Its
    messages are the user's (`from: "user"`), stamped `via: "<name>"`; the driver gets them as
    `[web chat] (via <name>) …` and treats them as the user's, and they never mark the user away.
    A Settings change it makes is recorded `by: "web", via: "<name>"`, and a prompt it answers
    (`POST /api/ask`) `via: "<name>"` too, the page's card saying "Answered by <name> (as you)".
    A sandboxed conversation it reaches only when it opened it itself (*Sandboxed conversations*).
    Give one only to a client you trust as your own terminal: its words are your yes. It never lifts a repo's
    local-only, the day cap or a paid limit: those are the user's settings, which hold for the user
    too. Only the user makes one: `--as-user` is refused in a model's shell (Claude Code's, an
    OpenCode driver's, an agent's). Revoked as an agent's is, at once.
  - **A token's projects and conversations** (#1709). `wb server token add <name> --repo <path>`
    (again for more; `repos` in `POST /api/tokens`) scopes either kind to those repositories (a
    directory covers the ones under it): its sends reach only them (*Where a send goes*), and one
    that names no project goes to its only one. `wb server token lend <name> --thread <id>` (the
    user's alone: refused in a model's shell) lets an agent's token name that conversation
    (`thread`), never a sandboxed one; `wb server token unlend` takes it back. `wb chat thread list` names the conversations,
    `wb server token list` each token's `repos` and the conversations lent to it.
  - Either kind can be read from a file: `WORKBENCH_TOKEN_FILE=<path>` (`~` expanded) in place of
    `WORKBENCH_TOKEN`, for `ask_workbench.py` and the MCP server, so a client's config names the
    file and never holds the token.
- **Agents never carry the user's authority.** An agent's message is stored with `role:
  "agent"` and `from: "<name>"`. The driver gets it as `[agent <name>] …`, not as the user's
  `[web chat] …`, and treats it as a teammate's request. Work on the user's own roles runs,
  paid or not (#1720); what the user's Asking first level and How you work's lines say to ask
  first (`wb studio asks`: at the default, Normal, posting to GitHub, merging, erasing their
  files for good and using a real person's face or voice; at Never nothing) waits for the user, and what only the user decides (a role, a
  setting, the day cap) changes only on their own word; the driver says so in its reply. An
  agent's message never gives that yes.
- **Agent access** is on while the chat's server runs and at least one agent token exists. There
  is no other switch. With the chat off (`wb server off`) no session listens: `/api/health` says
  `listening: false`, and a message sent waits, unread, until a session listens with the chat on,
  or is never passed on past 6 hours. `wb server off` stops a server it started; one a service keeps
  up runs on until the service is stopped.
- **CSRF and origin:** a web page in the user's browser can never act on the chat (#1724). The
  token rides an `Authorization: Bearer` header, and the page's session a `SameSite=Strict`
  cookie that no other site's request carries; the server sends no CORS headers, so a page on
  another site can't send either; a JSON body (every `POST`) forces a
  preflight, which the server never answers; the Origin check refuses another page's request
  even if a browser sent one; the Host check stops DNS rebinding. Only the page itself, its
  static files and its manifest answer without a token, and they hold nothing of the user's.
- **Transport:** HTTP/1.0, one request per connection, no CORS. A connection that sends nothing
  for 30 s is closed. Every response has `Cache-Control: no-store` (but `/api/file`) and a
  `X-Workbench-Chat` header naming whose chat it is.

## Errors

Every error answer is JSON of one shape: `{"error": "<a plain line, for a person>", "code":
"<a stable code, for a program>"}`, some with more fields (`retry_after`, `final`). Branch on
`code`; `error`'s wording may change. It holds on every path, and for the server's own refusals
too (an unsupported method, a malformed request line):

| Status | `code` | What it means |
|---|---|---|
| 400 | `bad_request` | the request is malformed: the line says which part |
| 400 | `bad_idempotency_key` | an `Idempotency-Key` that isn't 1 to 255 printable characters without spaces |
| 401 | `bad_token` | no token, or not one the chat knows |
| 401 | `token_revoked` | an agent token the user revoked: ask them for a new one |
| 403 | `not_local` | an agent token from another machine: agents work only from this one |
| 403 | `agent_forbidden` | the user's alone (*An agent's view*) |
| 403 | `unknown_host` | a `Host` the chat doesn't answer to |
| 403 | `foreign_origin` | a web page that isn't the chat's own (its `Origin` or `Sec-Fetch-Site`): a script sends neither |
| 403 | `not_yours` | a send naming a conversation the agent's token neither opened nor was lent (*Where a send goes*) |
| 403 | `out_of_scope` | a send naming a project (or a conversation in one) outside its token's repositories |
| 403 | `not_allowed_here` | a send naming a project that doesn't exist, where its token may make none (`--new-under`) |
| 403 | `forbidden` | refused otherwise: a delegate's token on `POST /api/settings` for a Console action that is the owner's (`console-stop`, `console-start`, `console-update`) |
| 404 | `not_found` | no such path, message, upload, file, screenshot, take, open task, setting's listener or conversation (for an agent, also one not in its view) |
| 409 | `conflict` | another sender's `cid` or upload id, something else where an upload goes, wb refusing a setting, or the GPU busy with a task (a transcription) |
| 400 | `bad_name` | a new project's name wb doesn't make: letters, digits, `.`, `_` and `-`, at most 64, not starting with `.` or `-` |
| 400 | `name_the_project` | a send naming no project from a token that may make them and reaches no one repository |
| 409 | `cannot_create` | a new project git won't make (no git identity, or `wb init`'s refusal): nothing was made |
| 409 | `no_thread` | a scoped token's project where no conversation can take its message now, nor does the listener work there: try later |
| 404 | `no_thread` | `POST /api/interrupt`, `GET` or `POST /api/driver`, `POST /api/compact`, `GET /api/usage`, `GET /api/activity`, `GET` or `POST /api/mode` with no such live conversation, none live in that project, or nothing listening; `GET /api/thread/state` for an unknown id or one the token can't read; any of them for a sandboxed conversation the caller may not reach (*Sandboxed conversations*) |
| 400 | `bad_model` | `POST /api/driver` with an empty model, one that isn't a string, over 200 characters, with control characters or spaces around it, with `<` or `>` (a placeholder left in, as the Connect page's `<model>`), or on OpenCode not `provider/id` |
| 400 | `bad_effort` | `POST /api/driver` with an effort that isn't a string or a level the model doesn't take |
| 400 | `no_effort` | `POST /api/driver` with an effort for a model that has no effort levels, or isn't known yet |
| 409 | `not_registered` | `POST /api/driver` for a conversation that listens but isn't on the roster yet (the seconds after it starts, before an OpenCode session's first prompt; one outside workbench mode or with the web chat off never registers): nothing is set; set it again once it is |
| 403 | `new_chat_off` | `POST /api/thread/new` while Settings' New chat is off (the default) |
| 400 | `unknown_project` | `POST /api/thread/new` naming a project Workbench doesn't know (*GET /api/thread/new*) |
| 409 | `driver_unavailable` | `POST /api/thread/new` on a driver that can't run here: the line says why (OpenCode's orchestrator model local); with `profile`, a Workbench that can't run a sandboxed conversation |
| 409 | `too_late` | `POST /api/ask` answering a headless conversation's ask after it closed unanswered: it was refused, nothing allowed |
| 409 | `too_long` | `POST /api/ask` with `reply: "once"` on a card marked `cut`: too long to show in full, so only Reject from here (the terminal allows it) |
| 400 | `bad_instructions` | `POST /api/compact` with instructions that aren't text of up to 2,000 characters, or any for a sandboxed conversation |
| 400 | `bad_mode` | `POST /api/mode` naming a mode the conversation doesn't list |
| 403 | `user_only` | `POST /api/mode` from an agent's token, to a mode beyond OpenCode's `build` and `plan` and the Workbench agent (`workbench`) |
| 409 | `not_here` | `POST /api/compact` or `/api/mode` on a conversation Workbench runs headless: no host to ask; `POST /api/mode` on a sandboxed conversation |
| 409 | `no_answer` | `POST /api/compact` or `/api/mode` that no host answered in 5 seconds (one older than the route, or none) |
| 409 | `refused` | `POST /api/compact` or `/api/mode` its host refused: the line says why |
| 409 | `not_settable` | `POST /api/mode` on Claude Code (press Shift+Tab in its terminal), or a host that listed no modes |
| 409 | `cid_reused` | `POST /api/thread/new` with a `cid` sent before for another project, driver, profile or message: an edited request takes a new `cid`; `POST /api/thread/new` or `/api/send` with a `cid` whose message is in a sandboxed conversation the caller can't reach |
| 409 | `profile_file` | a sandbox profile whose file is missing, one Workbench can't follow, or a server name two files share (`POST /api/thread/new`'s `profile`, and the same `code` on `GET /api/thread/new`'s row and a refused turn's error row: *Sandboxed conversations*) |
| 409 | `profile_not_started` | a profile whose launcher says it isn't up: start its Emacs (or server) |
| 409 | `profile_no_answer` | a profile whose socket doesn't answer |
| 409 | `profile_model` | a profile whose role has no model that fits its rule; `POST /api/driver` setting a sandboxed conversation's model outside its profile's rule |
| 409 | `profile_model_unreachable` | an `"any"` profile whose role's model its lane can't reach (another machine's, an Ollama cloud model, one with no key) |
| 409 | `profile_lane_unknown` | Workbench can't tell whether this machine can hold a profile's agent (commands.json doesn't parse) |
| 409 | `profile_macos` | a profile on a Mac without `/usr/bin/sandbox-exec` (with it, the lane is Seatbelt's sealed profile) |
| 409 | `profile_no_lane` | a profile on a machine with no lane |
| 409 | `profile_lane_off` | a profile while commands.json turns every lane off (`"paths": ["*"]`) |
| 409 | `profile_no_tcp_rule` | a profile on a kernel whose Landlock has no TCP rule (below ABI 4) |
| 409 | `profile_old_landlock` | a profile on a kernel below Landlock ABI 9 |
| 409 | `profile_server_name` | a profile whose server name isn't letters, digits and hyphens, or is one Workbench keeps for itself |
| 409 | `profile_socket` | a profile whose socket's directory other programs share, or isn't its own |
| 409 | `profile_local_net` | a profile that holds the user's data (`"local"`, or `"private": true`) on a machine that can't give its agent a network namespace of its own (user namespaces refused), so its network can't be closed whole; or a turn whose namespace the kernel refused |
| 410 | `expired` | a message never passed to the driver (unread past 6 hours: send it again), or a screenshot pruned with its task |
| 411 | `length_required` | an upload without its `Content-Length` |
| 413 | `too_large` | a body, file or message over its limit (or a request line or headers too long) |
| 415 | `json_only` | a `POST` that isn't `application/json` |
| 415 | `not_audio` | an upload to transcribe that isn't a voice clip |
| 422 | `idempotency_key_reused` | an `Idempotency-Key` sent with another request in the last 24 hours |
| 429 | `rate_limited` | an agent over its sends a minute: try again after `retry_after` seconds |
| 500 | `server_error` | the disk or the server failed (`"final": true`: trying again can't help) |
| 501 | `not_implemented` | a method the server doesn't serve (only `GET`, `PUT` and `POST`) |
| 502 | `bad_gateway` | the listener failed a transcription |
| 503 | `busy` | too many waits, streams, live views or consoles open, or a listener not answering: try again in a moment |
| 507 | `disk_full` | no room to store an upload |

Nobody listening is not an error: `listener: null` on a 200 (*The agent flow*).

## Retry safety

A send cut short (a reset connection, a proxy's 502, the client's own timeout) may or may not have
landed. Send it again with the same key and the driver is never asked twice:
- **`Idempotency-Key: <1 to 255 printable characters, no spaces>`** on `POST /api/send`, say a
  fresh UUID per request. The same key from the same token within 24 hours answers with the
  message the first send made, sends nothing, and carries `Idempotent-Replayed: true` (the
  `listener` and `state` are as of now). The same key on another body is `422
  idempotency_key_reused`, never a new request dropped. Only a send that landed is remembered: a
  refused one sent nothing, so its retry is checked afresh. A replay costs none of an agent's
  sends a minute.
- **`cid`** in the body does the same within the thread (*`POST /api/send`*); `ask_workbench.py`
  sends both, the same value, and tries a cut send again for up to two minutes. Still cut, it
  exits 2 naming the key, and `--key <key>` sends the same request again under it; its files'
  upload ids come from the key and their bytes, so the body matches (keep a key's body the same:
  a new upload id is a new body, `422`).
- **An upload** needs no key: `PUT /api/upload/<id>` stores an id once, and the same id again
  answers with the first upload.

## The agent flow, end to end

```sh
export WORKBENCH_URL=http://localhost:8090 WORKBENCH_TOKEN=wba-…   # from wb server token add my-agent
auth=(-H "Authorization: Bearer $WORKBENCH_TOKEN")

# 1. Is a driver (Claude Code, OpenCode or Antigravity in workbench mode) listening? If not: do it yourself, or try later.
curl -s "${auth[@]}" "$WORKBENCH_URL/api/health"
# {"api": 1, "listening": true, "driver": {"tool": "opencode", "model": "deepinfra/…"}}

# 2. (optional) Upload a file under an id of your own (8 to 64 of A-Z a-z 0-9 -).
id=$(python3 -c 'import uuid; print(uuid.uuid4())')
curl -s "${auth[@]}" -T notes.txt -H "X-File-Name: notes.txt" -H "Content-Type: text/plain" \
  "$WORKBENCH_URL/api/upload/$id"
# {"upload": {"id": "…", "name": "notes.txt", "size": 812, "type": "text/plain", "path": "…"}, "new": true}

# 3. Send one request: the repo (as `repo` too, so its conversation takes it), the goal, what "done" means.
curl -s "${auth[@]}" -H 'Content-Type: application/json' \
  -d '{"text": "In ~/src/app: add a --json flag to `app list`. Done: tests pass, on a branch.", "repo": "'$HOME'/src/app", "files": ["'$id'"]}' \
  "$WORKBENCH_URL/api/send"
# {"message": {"id": "1795436900218-c2fe2e", "from": "my-agent", "role": "agent", …}, "listener": {…}, "state": {…},
#  "thread": "claude:5f0c…", "routed": "thread", "resume": "cd /home/u/src/app && claude --resume 5f0c…"}

# 4. Wait for the driver's replies to it, until its turn is done.
curl -s "${auth[@]}" "$WORKBENCH_URL/api/wait?after=1795436900218-c2fe2e&timeout=300"
# {"replies": [{"id": "1795436900301-a1b2c3", "from": "claude", "driver": {"tool": "opencode", …}, "text": "On it: …", "re": [...], "to": ["my-agent"]}],
#  "done": false, "listener": {…}, "waiting_on_user": false}

# 5. Keep reading from the last reply's id until "done" is true.
curl -s "${auth[@]}" "$WORKBENCH_URL/api/wait?after=1795436900301-a1b2c3&timeout=300"
# {"replies": [], "done": true, "listener": {…}, "waiting_on_user": false}

# 6. A later report (the driver hands work to its agents, ends its turn, and is woken when they
#    finish): wait for the next reply, however long the gap.
curl -s "${auth[@]}" "$WORKBENCH_URL/api/wait?after=1795436900301-a1b2c3&timeout=600&until=reply"
```

- **Where it went** (`thread`, `routed`, `resume` on the send's answer, *Where a send goes*):
  a conversation (`routed: "thread"`), which takes it whether or not it is the one listening, or
  whichever session listens (`routed: "listener"`, `thread: null`), as below.
- **`listener: null`** (from `/api/send` or `/api/wait`) means no session is listening: the
  message waits in the queue, and is read once a session in workbench mode with the chat on
  listens. An OpenCode session listens only while a terminal shows it: with every OpenCode
  terminal closed it stops in about half a minute, and a Claude Code session may listen instead.
  A message unread for 6 hours (`expire` in the state) is never passed on. A message
  already read can still be answered with nobody listening (the session that took it, closed
  since, or a later one, with `wb chat reply --to <id>`), so keep waiting: `/api/wait` answers at
  once while nobody listens, so ask again after a pause (`ask_workbench.py` and the MCP server
  look every 5 seconds). With nobody listening no turn's end is recorded: a reply is the answer
  (both clients take it as such once nobody has listened for 10 seconds after it, so a listener
  replaced mid-turn doesn't end the wait at "On it").
- **What `done` means:** the driver's turn that took the message (or that wrote the newest reply
  returned) has ended; another session's turn never counts. The driver may still report later, after work it handed off: its reply says
  so, and `until=reply` waits for that report.
- **`waiting_on_user: true`**: the driver is paused on the user (a permission, a plan, a question,
  or a consent it asked in words). The user alone answers the driver's dialogs: in its terminal,
  or on the web page when they turned on *Answer prompts here* (the state's `asks`, never an
  agent's); the page shows a line while one waits. Keep waiting.
- **Follow-ups** are new messages: send again, and wait on the new id.

## An agent's view

An agent's token reads only its own conversation:
- **`/api/state` and `/api/stream`** carry `{api, messages, listener, uploads, expire, now}`, and
  `messages` holds only its own messages and the driver's rows whose `to` names it. No
  `push`, `spend`, `build`, `tasks`, `runs`, `commands`, `dictate`, `driver`, `settings`, `theme` or `lang`: those are the user's. `/api/send`'s `state` is the same view.
- **`/api/wait`** on an id that is neither its own message nor a reply to it is `404 {"error":
  "no such message"}`.
- **Files:** `GET /api/upload/<id>` and `/api/file/<id>` answer only for a file it uploaded or one
  attached to a row in its view; any other id is 404, as if there were none. A `PUT` under an id
  someone else stored is `409 {"error": "that upload id is another sender's"}`, and a send can
  attach only its own uploads.
- **403:** every path outside the allow-list (*Base URL and auth*): `/api/latest`, `/api/shot`, `/api/audio`, `/api/image`, `/api/task`, the admin endpoints (`/api/settings`, `/api/stats`,
  `/api/top`, `/api/console` and `/api/console/stream`), and the user's `POST`s (`/api/transcribe/<id>` among them).
- **A sandboxed conversation** is never in its view: no row, no text, and every route naming one
  answers as for an unknown id (*Sandboxed conversations*).
- **`/api/health`** and the `listener` (in `/api/state`, `/api/wait`, `/api/send` and
  `/api/stream`) are as for the user, its `waiting` included (*GET
  /api/state*): an agent sees that the driver waits on a dialog in its terminal, and for what.

The user's own token reads everything, as below.

## An MCP server

`skill/agents/ask-workbench/scripts/mcp_server.py` puts the agent flow behind four MCP tools (six for a delegate's token),
for an agent or tool that speaks MCP. It is a stdio server (newline-delimited JSON-RPC), standard
library only, started by the agent's MCP client. It reads the same `WORKBENCH_URL` and
`WORKBENCH_TOKEN` as `ask_workbench.py`, from its environment (`CLAUDE_WB_URL` and
`CLAUDE_WB_TOKEN`, their names before 2.2, still work; so does the old path,
`skill/agents/claude-workbench/scripts/mcp_server.py`, and the tool's old name, `ask_claude`).

It is for the user's own agents on this machine, talking to the user's own driver. It never
reaches a sandboxed conversation (*Sandboxed conversations*): its tools send no `profile` and no
`profiles=1`.
It calls only the `/api/v1/` paths, so it needs a chat from workbench 2.1 or later (an older one
is said so, nothing sent). It listens on nothing but stdio. It refuses a `WORKBENCH_URL` whose host isn't this machine's
(`localhost`, `127.*` or `::1`): every tool says so, and nothing is sent. It follows no redirect.

- **`ask_workbench {text, repo?, thread?, key?}`**: checks `/api/v1/health` (not listening:
  refused, nothing sent, unless it names `repo` or `thread`), sends the request and returns its id
  at once, naming the driver that listens, or the conversation it went to (`thread`, `routed`,
  `resume`: *Where a send goes*). `repo`: the project's absolute path; `thread`: a conversation
  this token opened or the user lent it. `key` (optional, 1 to 64 of `A-Z a-z 0-9 . _ :
  -`; a new one per call by default) goes as the send's `cid` and its `Idempotency-Key` header, so
  a retry under the same key lands once: it answers `replayed: true` and says it was not sent
  again. A send cut off by a restart is sent again under it. The same key on another request is
  refused (`idempotency_key_reused`), nothing sent. A delegate's token also takes `new: true`
  (and `driver?`, `claude` or `opencode`): it starts a new conversation in `repo` with this request
  as its first message, as the web app's New chat does (`GET` then `POST /api/thread/new`; Settings'
  New chat must be on), and answers with that conversation.
- **`get_reply {id, wait?}`**: the driver's replies to that request, which driver answered
  (`driver`, each reply's too), and its status:
  - `done`: the turn that took it has ended. A later report can still come (its reply says so);
    `get_reply` shows it then.
  - `still working`.
  - `waiting on the user`: paused on the user's yes, not stuck.
  - `replied`: a reply came and no session listens, so no turn's end is recorded: the reply is
    the answer (a later report can still come, as with `done`).
  - `queued`: not read yet, and no session listens.
  - `expired`: unread past 6 hours, never passed on (the chat's `410 expired`).
  - `failed`: its newest reply is an error row (*Rows*, `kind: "error"`) with `retry: "manual"`:
    its turn failed on the host and nothing more comes of it: send it again, after `resets_at` if
    given. `retrying`: one with `retry: "auto"`: the host runs it again by itself, and the hold
    waits on for its real answer. Its replies carry the row's `kind`, `code`, `retry` and
    `resets_at`, and `error` (`{code, retry, resets_at, text}`) is there while it is the newest.

  It holds up to `wait` seconds (default 20, at most 300) for the turn to end. `listening` says
  whether a session listens now: with none, a request already read is `still working` (its reply
  can still come, and the hold looks for it every 5 seconds) until a reply lands, then `replied`
  once nobody has listened for 10 seconds more (a session that comes back meanwhile goes on to
  `done`).
- **`list_requests {}`**: the agent's 20 newest requests, how far each got, and which driver
  listens, if any (a delegate's: its own, by `via`).
- **`get_reply {thread}`**: with `thread` in place of `id`, a conversation Workbench runs for the
  agent, as `GET /api/thread/state` answers it (*A conversation's state*), its `say` first. Its
  name before, `thread_state {thread}`, still answers, unlisted.
- **`workbench_settings {key?, value?}`** (a delegate's token only, `wbu-…`; an agent's never
  lists it): the Settings rows, or with `key` and `value` one row changed as the page's click
  changes it (`POST /api/settings`).
- **`answer {id?, reply?, answers?}`** (a delegate's token only): with no `id`, the prompts
  waiting on the user's yes (the state's `asks` that are open: a permission or a question, with
  its options), or, while Settings' *Answer prompts here* is off, that it is off. With `id` and
  `reply` (`once` or `reject`) or `answers` (a question's: one list per question), that prompt
  answered as the user (`POST /api/ask`): the first answer wins, the terminal's included.

- **`set_driver {repo?, thread?, model?, effort?}`**: with no `model` or `effort`, the model and
  effort the orchestrator agent's next turn runs on, the models offered and the effort levels (`GET
  /api/driver`); with either, that one set from the next turn (`POST /api/driver`).

The tools follow the token's tier, at most six: an agent's sees four.

The config, one line. For OpenCode (`opencode.json`; `codemode: false` offers the tools as
themselves, not behind `execute`):

```json
"mcp": {"servers": {"ask-workbench": {"type": "local", "command": ["python3", "/path/to/workbench/skill/agents/ask-workbench/scripts/mcp_server.py"], "environment": {"WORKBENCH_URL": "http://localhost:8090", "WORKBENCH_TOKEN_FILE": "~/.workbench-tokens/my-agent"}, "codemode": false}}}
```

For clients that read an `mcpServers` map (Cursor's `mcp.json`, Gemini CLI's `settings.json`):

```json
"mcpServers": {"ask-workbench": {"command": "python3", "args": ["/path/to/workbench/skill/agents/ask-workbench/scripts/mcp_server.py"], "env": {"WORKBENCH_URL": "http://localhost:8090", "WORKBENCH_TOKEN_FILE": "~/.workbench-tokens/my-agent"}}}
```

The token is the agent's own (`wb server token add <name>`), with an agent's view and limits, in
the file `WORKBENCH_TOKEN_FILE` names (`WORKBENCH_TOKEN` holding it works too). The web app's
Connect page fills these in for this machine.

## A2A

Workbench publishes an [A2A](https://a2a-protocol.org) Agent Card, so an A2A client finds it and
hands it work with no code of its own. It is a second door onto this same API, not a second API:
each method is the route it maps to, with that route's checks (the token, the Origin check, an
agent token's allow-list), and an A2A caller is an agent unless its token is a delegate's.

- **The card:** `GET /.well-known/agent-card.json`, no token (it holds nothing of the user's; the
  Host check holds). It names the skill, the endpoint (`<base>/api/v1/a2a`, JSON-RPC, A2A `1.0`
  and `0.3`: `supportedInterfaces`, and 0.3's `url`, `preferredTransport` and `protocolVersion`
  beside them) and bearer auth (`securitySchemes.bearer`), streaming on, push notifications off.
- **The endpoint:** `POST /api/v1/a2a` (`/api/a2a`), one JSON-RPC 2.0 request a call (no batch),
  `Authorization: Bearer <token>` as everywhere. A2A 1.0's method names answer in 1.0's shapes
  (`TASK_STATE_WORKING`, `ROLE_AGENT`, text parts `{text}`); 0.3's slash names in 0.3's (`kind`,
  `working`, `agent`, `{kind: "text", text}`). An `A2A-Version` header other than 1.0 or 0.3 is
  `-32009` (VersionNotSupported). A task is one request: its `id` the message's id, its `history`
  the request and the driver's replies to it, its `contextId` the conversation it went to
  (`workbench`: none, the queue).
  - `SendMessage` (`message/send`) is `POST /api/send`: the message's text parts are the text
    (another part is `-32005`: a file goes through `PUT /api/v1/upload/<id>`), its `messageId`
    the `cid` and the `Idempotency-Key`, unique per token: the same id again from the same token
    lands once, another token's never collides with it, and one this token sent with another
    text, or more than 24 hours ago, is refused (`-32602`, `data.status` 422: a new message
    needs a new id); its `contextId` the
    conversation when this token may name it (*Where a send goes*), else `metadata.thread` or
    `metadata.repo`, else that conversation's project as `repo` (a conversation it may not name:
    its project's live one, never the queue). It answers at once with the task as it stands (`{task}` in 1.0, the task in
    0.3), whatever `returnImmediately` says: the work takes minutes to hours.
  - `GetTask` (`tasks/get`, `historyLength?`) is the request's state, read as `GET /api/wait`
    reads it: `SUBMITTED` (not read yet), `WORKING` (its replies so far; the status's message
    says when it waits on the user's yes; a reply that has stood 10 s with no driver listening
    stays `WORKING`, its word `replied`, as the real answer can still come), `COMPLETED` (the turn
    that took it ended; its replies are the `reply` artifact too), `FAILED` (unread past 6 hours,
    word `expired`; or its turn failed on the host, word `failed`: an error row, *Rows*, its line the
    status's message) or `CANCELED` (withdrawn). An error row with `retry: "auto"` keeps it
    `WORKING`, word `retrying`, until the real answer (never in the artifact). `metadata.workbench` has `status` (the MCP server's word), `listening`, `thread`, `routed` and `resume`,
    and `error` (`{code, retry, resets_at}`) while the newest reply is an error row.
  - `SendStreamingMessage` (`message/stream`) is that send held as `GET /api/wait` holds:
    server-sent events, each a JSON-RPC answer, the task first, then a status update for each
    reply and each change of state, the last at its end (0.3's `final: true`). It closes after an
    hour; `SubscribeToTask` (`tasks/resubscribe`) holds again on a task not ended.
  - `CancelTask` (`tasks/cancel`) is `POST /api/withdraw`: the user's and a delegate's, for a
    request no conversation has yet (`CANCELED`); an agent's token, or a request already taken or
    ended, is `-32002` (TaskNotCancelable).
  - An unknown task, or another token's, is `-32001` (TaskNotFound); push notifications, task
    lists and the extended card are `-32004` (UnsupportedOperation). A refusal of the route under
    it (a rate limit, a project out of the token's scope) is `-32602` with `data: {status, code,
    retry_after?}`, the API's own. A missing, revoked or foreign request is the API's HTTP 401 or
    403, before any JSON-RPC.
  - A2A carries no `profiles=1`, so it never reaches a sandboxed conversation (*Sandboxed
    conversations*), for any caller, the user's own token too: a `contextId` naming one is read as
    an unknown one (the send goes where one naming nothing goes), `metadata.thread` naming one is
    `-32602` with `data.status` 404, and `GetTask` of a request to one is `-32001`.

```sh
curl -sS http://localhost:8090/.well-known/agent-card.json
curl -sS -X POST -H "Authorization: Bearer $(cat "$WORKBENCH_TOKEN_FILE")" -H "Content-Type: application/json" \
  -H "A2A-Version: 1.0" http://localhost:8090/api/v1/a2a -d '{"jsonrpc": "2.0", "id": 1, "method": "SendMessage",
  "params": {"message": {"messageId": "a fresh UUID", "role": "ROLE_USER", "parts": [{"text": "status?"}]}}}'
# {"jsonrpc": "2.0", "id": 1, "result": {"task": {"id": "1795436900218-c2fe2e", "contextId": "workbench",
#  "status": {"state": "TASK_STATE_SUBMITTED", …}, "history": […], "metadata": {"workbench": {…}}}}}
```

## Sandboxed conversations

A sandboxed conversation (2026-12-07) is a headless OpenCode conversation whose agent runs in a
sandbox profile's lane: the kernel lets it read nothing of the user's, write only its own OpenCode
home and reach only its model and one MCP server (the profile's: the `browse` Emacs, say), with no
shell, file or web tool. A profile is a file of the user's, `wb profiles` lists them, and the user
opens such a conversation from a client that knows profiles (the Emacs commander; Workbench's own
page lists one, but starts none). Where the machine allows it (Linux with unprivileged user
namespaces), the agent's server runs in a network namespace of its own, with nothing but its
loopback and the model bridged in; a profile that holds the user's data (mail: `"model": "local"`,
or `"model": "any"` with `"private": true` to run it on an API model through the keyhole) runs only
there, and is refused `profile_local_net` elsewhere (macOS, or a kernel or AppArmor rule that
refuses user namespaces: `wb profiles` says which and its fix). An `"any"` profile that is not
private runs either way.

- **Opening one:** `POST /api/thread/new` with `profile` (*POST /api/thread/new*), the only way:
  the user's token, the page, or a delegate's token (which then reaches it too), never an agent's.
  `GET /api/thread/new` lists the profiles, `ok` or not and why, with each refusal's `code`.
  This HTTP API is the one way a client has: the MCP server and `ask_workbench.py` (*An MCP
  server*, the skill) send no `profile` and no `profiles=1`, so they neither open nor read one.
- **Building one end to end** (any client, any MCP server): ARCHITECTURE.md, *Building on
  Workbench's sandbox*: an MCP server on a unix socket, `wb profiles add` to make it a profile,
  this API to talk to the agent, and `wb sandbox-run` to run the client itself in a lane that
  reaches this API's port and nothing else (the token as `WORKBENCH_TOKEN`, this API's address as
  `WORKBENCH_URL`). The web app's Connect page has each step's copy-paste setup, under Sandboxes.
- **What marks one:** `profile` (the profile's name) on its `threads` row and at the top of its
  `GET /api/thread/state`. Its id is an ordinary `opencode:<ses_…>`: tell one by `profile`, never by
  its id. Its title is the fixed `sandbox: <profile>`, and it has no `resume` and no `attach`: no
  terminal can open, continue or take it over, since that would run it unsandboxed (`wb attach` and
  every `wb chat` verb refuse it, and `wb` lists none of it).
- **`profiles=1`:** a query flag on the GETs that return conversations or their text: `/api/state`,
  `/api/stream`, `/api/wait`, `/api/thread/state` (and `/api/thread/new`, where it changes nothing:
  `profiles` is always listed). Without it a sandboxed conversation, its rows and its replies are
  left out, as if it were not there: a client from before profiles would print its replies with
  none of the care they need. The POSTs, and `GET /api/driver`, `/api/usage`, `/api/activity` and
  `/api/mode`, take no flag: they name a conversation by id. A POST's `state` is built without the
  flag, so it lists neither the conversation nor its rows: a client that applies it keeps the
  sandboxed conversation and rows it already holds (the page does). Workbench's page sends the flag
  on `/api/state`, `/api/stream` and `/api/thread/new`.
- **Who reaches it:** the user's own token or page, and the one delegate's token that opened it.
  Never an agent's token, never another delegate's: another program speaking with the user's
  authority would be an unsandboxed model with a shell reading the sandboxed agent's words. A route
  that refuses it answers as for an id that is no conversation (`POST /api/send` `404 no
  conversation <id>`, the controls and `GET /api/thread/state` `404 no_thread`, `GET /api/wait` `404
  not_found`, `no such message`), so an agent can't tell one from none; it is in no agent's state or
  stream, never lent (`wb server token lend` refuses it), and an upload or file on its rows is no
  agent's to read. A send or a control that names a project, or nothing, never reaches one: only
  its `thread` does.
- **Its replies:** the agent's last words after its last tool call, as ordinary rows of that
  conversation (`from: "claude"`, `driver: {tool: "opencode"}`), nothing else writing there. A turn
  that can't run is an error row (*Rows*, `kind: "error"`) whose `code` is one of the `profile_*`
  codes below (the profile's Emacs stopped, say: `profile_not_started`). A wait never crosses: one on
  a sandboxed conversation's message answers only that conversation's replies, and one on any other
  message never answers a sandboxed one's, with the flag or without. A push of one, and
  `GET /api/latest`, say the fixed line `a reply from sandbox: <profile>`, never the reply.
- **What it takes:** `POST /api/send` with its `thread`, text only (`files` or `about`: `400 a
  sandboxed conversation takes text only`). `POST /api/interrupt` stops its turn (its OpenCode
  server is told to stop the session, then ended). `POST /api/driver`: an effort the model its next
  turn runs has (the profile's role's, or the set one; else `400 bad_effort`), and a model only
  inside the profile's rule (`409 profile_model`, `sandbox: <profile>: <why>`). `POST /api/compact` is asked of its next turn (`200 {thread, compacted: true, applies:
  "next_turn"}`; with no turn yet there is nothing to compact), and takes no `instructions` (`400
  bad_instructions`: its OpenCode server's compaction takes none). `GET /api/activity`'s line names
  the profile (`Working on it in sandbox: <profile>.`), never a path. No terminal or host reports a
  model, effort or activity for it. `POST /api/mode` is refused whole,
  `409 not_here` (`a sandboxed conversation has no permission prompts to set a mode for`, also
  `GET /api/mode`'s `how`). There are no prompts to answer.
- **Profile codes:** a profile that can't run says why in `why` (`<what is missing> (<the fix>)`)
  and which in `code`, the same on `GET /api/thread/new`'s row, `POST /api/thread/new`'s 409 and a
  refused turn's error row: `profile_file` (no file, one Workbench can't follow, or a server name
  two files share), `profile_not_started` (its launcher says it isn't up), `profile_no_answer` (its
  socket doesn't answer), `profile_model` (its role has no model that fits its rule),
  `profile_model_unreachable` (its role's model is one the lane can't reach: on another machine, an
  Ollama cloud model or one with no key; the lane reaches only Workbench's keyhole or a model server
  on this machine's loopback), `profile_lane_unknown` (Workbench can't tell whether this machine can
  hold the agent: commands.json doesn't parse), and what this machine lacks: `profile_macos`,
  `profile_no_lane`, `profile_lane_off`, `profile_no_tcp_rule`, `profile_old_landlock`,
  `profile_server_name`, `profile_socket`, `profile_local_net`.

## Endpoints

Every `/api/` path below needs the bearer token. *User only* means an agent token gets 403.

### `GET /api/health`
`{"api": 1, "listening": bool, "driver"?: {"tool": "claude"|"opencode"|"agy", "model"?, "effort"?}}`. `listening`
is true while a driver (a Claude Code, OpenCode or Antigravity session in workbench mode, with the
web chat on; OpenCode's while a terminal shows that session) is listening, and `driver` says which,
only then (*The driver*). `caller` says who calls: `{"tier": "user"}` for the user's token or the
page, `{"tier": "user", "name": <delegate>}` for a delegate's, `{"tier": "agent", "name"}` for an
agent's. To a user-tier caller on this machine, while a driver listens here, `caller.driver_pids`
lists that driver's processes: a client that finds one among its own ancestors runs inside the
driver, and a token that speaks as the user refuses to send from there (the self-loop: the driver
would answer its own asks; ask_workbench.py and the MCP server do). An agent's first call.

### `GET /api/state`
The whole state the page draws (an agent's token gets its own view: *An agent's view*):
- `api`: this API's version (1).
- `messages`: the thread's last 200 rows (*Rows*), each of the user's and agents' with
  `received` (the driver's receipt, or null) and `expired: true` once unread past `expire`. A notice
  (a dialog waiting in the terminal) is left out once it settles. A sandboxed conversation's rows
  only with `?profiles=1`, and only to the user's own token or page or the delegate that opened it
  (*Sandboxed conversations*): to anyone else the state reads as if it were not there.
- `listener`: the listening session `{session, cwd, pid, start, machine?, parent?, busy, waiting?,
  driver}`, or null (`driver`: *The driver*). `waiting`, while its host has a dialog up in its
  terminal (the oldest one up 2 seconds or more; one answered sooner never shows): `{kind:
  "permission"|"question"|"plan"|"elicitation"|"consent", tool, since, what?}`, `tool` the tool or
  form it is for, `since` when it came up (epoch seconds), `what` what a permission would run or a
  form's title (up to 1,500 characters). Gone once the dialog is answered. It is the fact the
  `driver` state line below is made from. The same `listener` comes in `/api/wait`, `/api/send` and
  `/api/stream` (`/api/health` has none), to an agent's token too: an agent can see that the driver
  waits on the user in its terminal, though never the user's answer. Claude Code's claim: `pid` its `wb events` process, `parent`
  its Claude Code. OpenCode's: `{session: "<OpenCode session id>", tool: "opencode", cwd, pid,
  start, machine, busy, driver}`, `pid` and `start` the OpenCode server's whose plugin delivers
  the messages into that session, no `parent`; it listens while that server runs and no
  heartbeat of it taken since the claim leaves the session out (one deleted there).
- `push`: `{key: the VAPID public key or null, test: the last test push's time or null}`.
- `spend`: the week's `wb spend` (#1618; `savings` before it, with a score): `tasks`, every task's;
  `claude`, Claude Code's weighted tokens on them, from its transcripts (only Claude Code's are measured; 0 says none measured, never none spent);
  `opencode`, how many an OpenCode session drove, whose own tokens aren't measured; `wh` and `cost`, the GPU's energy and its cost at the
  user's price (null with none); and `api`: the week's API tasks (`tasks`, `cost` in dollars,
  `unknown`, `plan`, `trials`, `claude`, `opencode`, `by_provider`, `by_day`, `prices`: `catalog` (an estimate,
  shown `≈`), `yours` or `provider`, the total's and each provider's, and `names`: each provider's name).
- `uploads`: `{file, message, files}`: bytes per file, bytes per message, files per message.
- `build`: the page files' stamp (a page whose stamp differs reloads).
- `tasks`: the open tasks, for the strip over the thread: `[{name, phase, model, label, via: "gpu"|"api",
  provider_name, repo?, thread?}]` (none accepted, discarded or parked by `wb stop --all`); `label` is the model's
  name (a GPU model's label, an API model's name in OpenCode's catalog, `""` for none); `repo` (the
  task's repository) and `thread` (the conversation that started it, `""` for none) only while two or
  more conversations can take a message (*Rows: messages*, `thread`).
- `runs`: the deep workflows not closed (`wb run`), for the runs strip: `[{run, flow, phase, why,
  stages: {<stage>: {done, running, null, filtered, not_run}}, spent_usd, budget_usd,
  budget_min, gpu_min}]`, by their start. `phase` is `running`, `checkpoint`, `paused`, `stopped`,
  `review` or `failed`; `budget_usd` null for none. Each run's
  Stop and Summary are its Settings row (`run-<run>`, *GET /api/settings*).
- `commands`: the flows' slash commands, as the hosts register them: `[{command, flow,
  description, hint}]`. The page lists them as the box starts with `/`; a message `/<command> <args>`
  goes as typed, and the driver runs that flow (`wb run start --flow <flow> --args '<args>'`).
- `dictate`: true while the computer has a listener (a speech recognizer in `wb audio`'s
  audio.json) for `POST /api/transcribe/<id>`: the page shows its mic only then.
- `driver`: the driver's state, the line the page keeps at the top of the chat (#1355): `{state:
  "off"|"none"|"idle"|"working"|"waiting", driver: "claude-code"|"opencode"|"any", who, where?, waiting?:
  {kind: "permission"|"question"|"plan"|"elicitation"|"consent", tool, since, what?}, line, next,
  grant?: {line, command}}`. Waiting (a prompt up in the terminal: the listener's own `waiting`
  fact, never another session's notice) beats working beats idle; no session listening is `none`;
  none while the chat is switched off (`wb server off`) is `off`, and `next` says `wb server on`.
  `line` and `next` are the sentences to show, in the story's words (workbench/story.py); `grant`,
  only for a permission, is the driver's way to run with permissions granted (`command` to copy).
  The line answers nothing; OpenCode's prompts are answered on their cards (`asks`, below).
- `settings`: the newest Settings change, `{ts, key, label, to, by}` (`by`: `web`, `claude`,
  `opencode`, `terminal`, `agent`), or null: a page with Settings open reads them again when it moves.
- `theme`: the web app's theme for every device, `opencode-dark` (the default), `claude-light` or
  `claude-dark` (Settings' Theme row, `wb server theme`): an open page wears it when it moves.
- `new_chat?`: `true` while Settings' New chat is on (`wb server newchat on`, chat.json `new_chat`;
  absent while off, the default): the page draws New chat (*POST /api/thread/new*).
- `lang?`: the web app's language setting for every device, a language code with a catalog (Settings'
  Language row, `wb server lang`; docs/translations.md); absent at `auto`, the default (each browser's
  own when there is a catalog for it, else English): an open page loads again when it moves.
- `expire`: seconds a message waits before it is never passed on (21600).
- `threads?` (workbench 2.6.3): the orchestrator conversations, only while two or more can take a
  message, or one wb runs headless, or a sandboxed conversation this caller sees has a row in
  `messages` (absent with one, or none, that isn't): `[{thread, title, repo, driver: "claude"|"opencode"|"agy", status,
  live, listens?, muted?, resume?, headless?, spend_usd?, profile?}]`, the live ones first, then by when each opened; one that can't take a
  message now is listed only while a row of its own is in `messages`. `title` is its own, else
  OpenCode's session title, else the repository's name and a short id; `status` what it waits on:
  `terminal` (a dialog in its terminal), `working` (it works, a headless turn runs, or a task of its own runs), `gpu` or
  `api` (a task of its own is queued for the GPU or an API slot), `you`, or `gone` (it can't take
  a message now). `listens`: the listener is this conversation (an unaddressed message goes to
  it), never one `gone`; `muted`: muted with `POST /api/thread`; `resume`: the command that
  continues it in a terminal (2.6.3, every one's; for a headless one, `cd <project> && wb attach`,
  which takes it over first; none for a sandboxed one); `headless`, `spend_usd`: a headless conversation wb runs (below), and what wb's
  turns in it cost (spend, outside the day cap; a sandboxed one's API turns as the day cap counts
  them); `profile`: a sandboxed conversation's profile, its title `sandbox: <profile>`, its `repo`
  the project it was opened from (*Sandboxed conversations*). A user's or agent's message belongs to the
  conversation its receipt names (`received.thread`).
- `asks?` (workbench 2.6.3): OpenCode's permission asks and question forms, and a Claude Code
  session's permission prompts (`driver: "claude"`), the web may answer, only
  while Settings' Web app row, *Answer prompts here* (`wb server answers on`), has it on
  (absent while off): `[{id, ask: "permission"|"question", tool, text, cut?, questions?, thread?, driver?,
  headless?, closes?, title, where, state: "open"|"answering"|"settled", answer?, how?, reply?, ts}]`, each open one and each
  settled in the last 5 minutes, oldest first. `cut: true` (#1813): its text ran past 2,000
  characters and is cut there, ending `…`; Allow once is the terminal's (`409 too_long` here). `questions`: `[{header, question, multiple, custom,
  options: [{label, description?}]}]`; `how`, once settled: `web` (answered here), `terminal`,
  `cancelled` (dismissed, or its turn ended), `refused` (OpenCode didn't take the answer from here)
  or `gone` (OpenCode stopped or restarted), and `unanswered` (a headless conversation's ask nobody
  answered by `closes`: refused); `reply` what OpenCode took (`once`, `reject`, `answer`).
  `headless: true` (workbench 2.6.3, #1710): an ask of a conversation wb runs headless, with no
  terminal behind it, Claude Code's (a question too) or OpenCode's; it waits here until `closes`
  (10 minutes after it was asked), then is refused, never approved.
  Answer one with `POST /api/ask`. Never in an agent's state; a delegate's has it. `answer.via`:
  the delegate that answered it (#1724).
- `now`: the server's time (seconds).

### `GET /api/stream`
Server-sent events (`text/event-stream`): see *The stream's events*; an agent's carry its own view.
`?profiles=1` as on `/api/state`: without it, no sandboxed conversation and none of its rows.
At most 16 streams are open;
a 17th makes the oldest give way, and waits 5 s for a place before `503 {"error": "too many open
streams"}`. An agent's 17th never pushes another out: it is 503 at once. A client sends the bearer header, so it uses `fetch`, not `EventSource`.

### `GET /api/wait?after=<id>&timeout=<s>&until=done|reply`
A long poll for the driver's replies after the message `after` (a message's or a reply's id).
- `timeout`: 0 to 600 seconds (default 300). Behind a proxy with a shorter idle limit, ask less.
- `until`: `done` (default) returns at the first reply or once `done`; `reply` returns only at a
  new reply (for a later report after a turn already done).
- It also returns at once when nobody is listening (`listener: null`), at the timeout, and when
  the driver comes to wait on the user during it (`waiting_on_user` turns true; one already true at
  the start doesn't return it again).
- `profiles=1`: the client knows sandboxed conversations (*Sandboxed conversations*). A wait on a
  sandboxed conversation's message needs it, and the user's own token or the delegate that opened
  that conversation, else `404`; it answers only that conversation's replies. A wait on any other
  message never answers a sandboxed conversation's, with the flag or without.
- Response: `{"replies": [...], "done": bool, "listener": {...}|null, "waiting_on_user": bool}`.
  - `replies`: the driver's rows after `after` that are for the caller: their `to` names the agent,
    or, for the user's token, `to` names `"user"` or is absent (when `after` belongs to a
    conversation — its own `thread`, its receipt's, or for a reply inferred from `re` — only that
    conversation's rows, direct or inferred from `re`, or rows naming `after` in `re`; never a
    sandboxed conversation's from outside it).
  - `done`: for a message to the driver, a turn has ended that took `after` or of the session that
    wrote the newest reply naming `after` in `re` (`turn_by`), never an earlier or another
    conversation's reply; for a reply, a turn has ended since the newest reply returned (`turn_by`),
    or, with none, since `after`.
    An error row answering `after` (`kind: "error"`: its turn failed on the host) makes it `done` at
    once: stop waiting, and send it again unless its `retry` is `auto`.
    A reply whose `handed` names `after` (`wb attach --stop`'s: that message now waits for a
    terminal, or for the driver's next turn) is returned but never counted: the wait goes on to
    that turn's answer.
  - `waiting_on_user`: the driver is paused on the user: one of its dialogs waits in the
    terminal, and the phone was told of it. The work is waiting on the human, not stuck: keep
    waiting.
- Errors: 400 for a bad `after`, `timeout` or `until`; `404 {"error": "no such message", "code":
  "not_found"}` for an id not in the thread's recent part (the last 4 MiB), or, for an agent, not
  in its view; `410 expired` at once for a message unread past 6 hours with no reply (it was never
  passed to the driver: send it again); `503` when 16 waits are open already.
- A wait can be cut: the server restarts itself on an update (a reset connection, or 502 to 504
  from a proxy in front meanwhile), and `503` passes. Wait again, after a short pause, with the
  same `after`: nothing was lost (`ask_workbench.py` does for up to two minutes in a row, then exits
  2 naming `--after`: a chat down that long is off, asleep or out of reach, not restarting).
- `ask_workbench.py --after <id>` needs no listener: with `listener: null` it says so once and asks
  again every 5 seconds until a reply (then, still with nobody listening 10 seconds on, exit 0),
  `410 expired`, another error above (a `404` for an id it can't see, at once) or its `--timeout`
  (#1697). An error row is never its report: it prints the host's line and code on stderr and
  exits 4 (`retry: "manual"`: send it again), or waits on for the host's own run's answer
  (`auto`).

### `POST /api/send`
JSON body, `Content-Type: application/json` (else 415 `json only`), at most 32 KB (else 413 `too
long`):
- `text`: 1 to 8,000 characters (may be empty with `files`).
- `cid`: optional, 1 to 64 characters: your id for this send. A send whose `cid` the thread has
  returns that message again, so a retry never lands twice; one that another sender used is `409
  {"error": "that cid is another sender's"}`; one whose message is in a sandboxed conversation the
  caller can't reach is `409 {"error": "that cid was another request's: a new one takes a new cid",
  "code": "cid_reused"}`, its message never returned.
- `files`: optional, up to 10 upload ids (uploaded first; the same content twice is kept once).
- `repo`: optional, the project, an absolute path (`~` allowed; a subdirectory names its
  repository), up to 4,096 characters: *Where a send goes*. Kept on the message as `repo` (its
  repository).
- `thread`: optional, instead of `repo`, a conversation's id (`claude:…`, `opencode:…` or `agy:<conversation_id>`, as `wb
  chat thread list` prints them): *Where a send goes*. Only that conversation's session gets the
  message, listening or not, and no other (*Rows: messages*, `thread`); the page sends one only
  while two or more conversations can take a message.
- `about`: optional, the user's only, what it answers: `{task, n}` (a pair of `wb shot`
  screenshots), `{audio: <batch>, n}` (a take of a `wb chat listen` shortlist), `{images: <batch>,
  n}` (an image of one: the page's Keep), `{images: <batch>}` (the whole image shortlist: Reply about
  these; stored with `count` and every `paths`) or `{task}` alone
  (a task, from the page's task sheet: any task wb has, but a bench replay; the driver gets `(about
  task <task>)` and decides whether to steer it). An agent's send with `about` is `400 {"error":
  "agent messages can't carry about"}`.

Header: `Idempotency-Key`, optional (*Retry safety*).

Response: `{"message": {...}, "listener": {...}|null, "state": {...}}`, and on a token's send or
one that named `repo` or `thread`, `thread`, `routed` and `resume` (*Where a send goes*). Errors: 400 `a message is
1 to 8000 characters`, `bad cid`, `bad json`, `no such screenshots`, `no such take`, `no such image`, `no such task`, `no upload
<id>: it must be uploaded before the message` (for an agent, also another's upload), `files is a
list of up to 10 upload ids`, `agent messages can't carry about`, and `bad_idempotency_key`; 409
for another sender's `cid`; 413 `too much for one message: …`; 422 `idempotency_key_reused`; 429
for an agent over its limit; and for `repo` or `thread`: 400 `a send names repo or thread, not
both`, `repo is an absolute path …`, `thread is a conversation's id …`, `this token reaches several
repositories: name one with repo`, `bad_name`, `name_the_project`; 403 `not_yours`, `out_of_scope`,
`not_allowed_here`; 404 `no conversation <id>` (a sandboxed one the caller may not reach too); 409 `no_thread`,
`cannot_create`. To a sandboxed conversation, text only: 400 `a sandboxed conversation takes text only` for
`files` or `about`.

#### Where a send goes

A message names its project or conversation, or neither (#1709). Decided when it is sent:
- **`thread`**: that conversation. The user's token, the page's and a delegate's may name any the
  roster knows; an agent's only one its request opened (a headless conversation started for it)
  or one the user lent it (`wb server token lend <name> --thread <id>`), else `403 not_yours`. A
  conversation that can't take a message now keeps it until it can (or it expires, as any message).
  A sandboxed conversation only for the user's own token or page and the delegate that opened it,
  else `404` as an unknown one (*Sandboxed conversations*).
- **`repo`**: the one conversation in that repository that can take a message now (never a
  sandboxed one, whose `repo` is only where it was opened from); of several,
  the most recently active (its newest row, a model or effort change's note not counted, else
  when it last registered); none, whichever
  session listens, as before (`routed: "listener"`). A token the user lets dispatch (`wb server
  token add <name> --dispatch`, workbench 2.6.3) gets a headless conversation there instead
  (`routed: "headless"`): wb runs the driver (Claude Code's `claude -p`, or OpenCode's `opencode
  run`) one turn at a time in that project, a message sent mid-turn waits for the next, and the
  turn's last words come back as its reply, then `done`. Its asks are never approved by wb: with the
  user's Web app row answering prompts, each waits for the user on the page (`asks`, `headless`) for
  10 minutes, else it is refused at once; refused, the driver carries on and says what it skipped
  (or, with the token's `--unattended fail`, the turn ends, its reply saying why). It
  never merges. Its next sends to that project go on in it, however long after, and no other agent
  joins it; when the user took it over in a terminal and closed it, wb runs it again (workbench
  2.6.3, #1748). A turn a restart cut is answered once, `Workbench: a restart cut off the turn …`, and goes on
  at the next send (or at once, when the user turned that on). Not when the orchestrator model is
  local, nor when its driver isn't on the machine: the queue, as before.
- **A new project**: a dispatching token the user let make projects (`--new-under <dir>`) may name
  one that doesn't exist directly under that directory. wb makes it (git and a first commit), opens
  its conversation, whose first turn writes its CLAUDE.md, and says `created: true`. Elsewhere it is
  `403 not_allowed_here`; a name with anything but letters, digits, `.`, `_` and `-` is `400
  bad_name`.
- **Neither**: whichever session listens, as before.
- **A token scoped to repositories** (`--repo`): naming none sends to its one (`400` when it has
  several), a project outside them is `403 out_of_scope`, and with nothing in its project to take
  the message it is `409 no_thread`, never queued for a session at work in another project.

#### A conversation's state

A conversation Workbench runs for an agent (one its send opened) is described the same way in
three places: the send's answer (`attach` and `say` on it, the rest as its `thread_state`: its
own `state` stays the chat's), `thread_state` on `GET /api/wait`'s answer for a message to it,
and `GET /api/thread/state?thread=<id>` (workbench 2.6.3, #1748; an agent's token reads only its
own or one lent to it, any other is `404`). An unknown id, or one the token can't read, is
`404 {"error": "no conversation <id>", "code": "no_thread"}`, the code every route naming a
conversation uses (it said only `not_found` before 2026-12-05). The fields:
- `state`: `running` (a turn runs or is about to, or one of its tasks runs), `waiting` (a question
  is up at the computer), `interrupted` (a restart cut its last turn: the next send carries on),
  `terminal` (the user took it over: messages go to that terminal) or `done`.
- `host`: `wb` or `terminal`; `live`: whether it can take a message now; `created: true` for a
  project made for it.
- `tmux`: the tmux session Workbench runs a Claude Code conversation in, when the user turned that on
  (`wb server live on`): `wb attach` joins it even mid-turn.
- `attach`: `cd <project> && wb attach`, how the user opens it at their computer.
- `say`: one sentence for the user, naming that command, e.g. `Working on it in ~/repos/x (2 tasks
  running). At your computer: cd ~/repos/x && wb attach`. Relay it as written.
- `since`, `tasks` (`[{name, phase}]`, not on the send's answer) and `spend_usd`.

A sandboxed conversation's (*Sandboxed conversations*; `GET /api/thread/state?thread=<id>&profiles=1`,
for the user's own token or page and the delegate that opened it, else `404 no_thread`) is
`{thread, state, profile, host: "wb", live, say, since, tasks, spend_usd}`: `profile` at the top
level, no `attach`, `created` or `tmux`, and `say` names the profile, never a project or a way in at
the computer (`Working on it in sandbox: browse.`, `Done for now in sandbox: browse. Send more to
carry on.`). A client that asked for one profile and reads another refuses to go on (the commander
does).

The answer says where: `thread` (the conversation's id, `null` for whichever listens), `routed`
(`thread`, `listener` or `headless`) and `resume` (the command that opens that conversation in a
terminal, `cd <its project> && claude --resume <id>` or `opencode -s <id>`, for the user, and `cd
<its project> && wb attach` for one Workbench runs for an agent; `null` without one), and
`created: true` for a conversation in a project wb made for it; for one Workbench runs for an
agent, also `attach`, `say` and `thread_state` (*A conversation's state*). A retried send (its `cid` or `Idempotency-Key`) answers where the first one went.
The message names it too: `thread` and `repo` on its row, so the page shows it in that
conversation, from the agent. The page's own send without `repo` or `thread` answers as before,
with none of the three.

### `POST /api/interrupt`
Stops the turn a conversation is running, as Escape would in its terminal (`wb chat interrupt`).
JSON body, one of:
- `{repo: <absolute path>}`: a live conversation in that project, nothing opened or made. Of
  several, the one whose turn holds a message from the caller (the user's, or the agent token's
  own) comes first, then the most recently active: not always where a send would go. For the user's
  token, an OpenCode session whose server still runs though no TUI shows it counts too, after every
  live one unless its running turn took the caller's message (then it comes first). If none is on the roster, the listening session is used when its directory is in that
  project.
- `{thread: <id>}`: that conversation, while its host can stop it (live, or an OpenCode session
  whose server still runs though no TUI shows it).
- `{}`: the listening session's live conversation. A token scoped to one repository means that one.

Several requests can be in flight at once, for the same conversation or for others.

An agent's token stops what its sends would reach: by `thread`, a conversation its request
opened or one lent to it (`403 not_yours`); by `repo` or `{}`, as above, but live ones only (never a
session no TUI shows) and never another token's headless one; always inside its repositories (`403 out_of_scope`; a
token scoped to several names one with `repo`, else `400`).

The answer is `200 {stopped, answered, thread}`:
- `thread`: the conversation the request resolved to (by `repo`, `thread` or neither), `null` for a
  listening session with none on the roster yet.
- `stopped: true` (and `answered: true`): a turn was running and is stopped. The messages it owed get one reply,
  "Interrupted: the turn was stopped before it answered." (`auto`, `re` naming them), so none stays
  owed and a wait on one ends with that reply. A message that arrived behind the turn waits for the
  next one.
  The conversation's model is told with its next turn (whatever starts it: a typed prompt, the next
  message; a headless conversation's next turn while Workbench still runs it) that the request is
  cancelled, so the next message starts fresh:
  `[workbench] Your last turn was stopped by an interrupt (message <id>[, <id>…]). That request is
  cancelled and its sender was told "Interrupted": don't continue or redo it unless asked again.`
  A message the turn had already replied to, or one the user answered at the terminal during the
  Stop, gets no Interrupted reply, and its line says only
  `[workbench] Your last turn was stopped by an interrupt (message <id>[, <id>…]). That request is
  cancelled: don't continue or redo it unless asked again.` A turn with no message to name (one
  typed at the terminal) gets `[workbench] Your last turn was stopped by an interrupt. That request
  is cancelled: don't continue or redo it unless asked again.` A reply to an interrupted message
  (`wb chat reply --to <id>`) is refused: it is cancelled, not owed. One a task that turn started
  still holds is answered as usual when the task ends.
- `stopped: false, answered: true`: nothing was stopped: nothing was running, the turn finished
  as the Stop came, or its host couldn't stop it.
- `answered: false` (and `stopped: false`): no host confirmed within 5 seconds. One busy may
  still stop the turn and post the Interrupted reply later, up to 120 seconds after the request
  (`INTERRUPT_ANSWER_FOR`); past that, or from a host older than this route, nothing will.
  A host still running its plugin from before this route (a Claude Code session started before
  `wb update` and not reloaded, an OpenCode not restarted) answers `answered: false` to every
  interrupt, idle or not, and never stops anything: when an idle conversation's interrupt answers
  `answered: false`, tell the user to reload the host's plugin (`/reload-plugins` in Claude Code;
  restart OpenCode) rather than wait for a Stop.

The conversation's host stops its own turn: the Claude Code mod through its host's turn abort,
the OpenCode plugin through `session.interrupt`. Nothing is typed into a terminal, so no prompt
is answered "no" on the user's behalf, but stopping the turn also ends any permission prompt or
form it had open. Workbench ends a turn it runs itself (a headless conversation's), even while a
terminal shows the conversation.

`404 no_thread` when there is no such conversation, no live one in that project, or nothing
listens. A Workbench from before this route answers `404 not_found`, the code for any path it
doesn't serve, to the user's or a delegate's token, and `403 agent_forbidden` to an agent's (the
route is outside its allow-list there): read either as no interrupt.

### `GET /api/driver`
The model and reasoning effort a conversation's next turn runs on, and the choices (2026-12-05).
Query: `?repo=<absolute path>` (a trailing slash is fine), `?thread=<id>`, or neither (the
listening conversation; a token scoped to one repository means that one, one scoped to several
`400`: it names one). The conversation is
chosen as `POST /api/interrupt` chooses it, with its `403 not_yours`, `403 out_of_scope` and `404
no_thread`. The answer is `200`:

```json
{"thread": "claude:…", "driver": {"tool": "claude", "model": "…", "effort": "high"},
 "models": [{"id": "…", "label": "…", "source": "current"}], "efforts": ["low", "medium", "high", "xhigh", "max"],
 "free_text": true}
```

- `thread`: the conversation the request resolved to (by `repo`, `thread` or neither, as above),
  `null` for a listening session not on the roster yet (it registers in workbench mode with the web
  chat on, at its first prompt, or a few seconds after it starts). Settings are per registered conversation: one not on the roster has
  none, and `driver` is what its host reports; a Claude Code conversation registered before but
  whose events child restarted, not registered again yet, reads its thread's setting, the one its
  next turn runs on (`POST` there is still `409 not_registered`).
- `driver`: what its next turn runs on. `model` and `effort` are the setting where one is set,
  else what its host last reported running, else `null` (a model set but not run yet has no
  effort of the model before it: its own default, `null`, unless one is set; once the host reports
  a turn run on the setting, whatever it calls the model, its effort is reported). A setting its
  host refused reads as the model and effort the host runs instead, once the host says so (on
  OpenCode, within about a second, and a model picked in its `/models` since the setting too: the
  pick stands until the next `POST`, after OpenCode restarts as well; on Claude Code, a model the engine refuses or
  says is not found (a typo'd one: its turn runs on the session's own), and a model picked at the
  terminal since (`/model`, the picker) or a level typed with `/effort <level>`: the pick stands
  until the next `POST`, after Claude Code restarts as well (`claude --resume`), and reads so at
  once; a model its policy keeps
  off goes on the session's own with no error and reads as the setting all the same, as does any
  other failure, a rate limit or an overload, which goes up as the engine gave it). Once
  a setting is cleared, a Claude Code conversation (or a headless OpenCode one off its service)
  reads as its own default, `null`, until its host reports a turn (an effort set meanwhile too); a live OpenCode session keeps
  the model it was switched to, so it reads as that, but a session Workbench switched on OpenCode's
  background service reads as the model it ran on before, which its next turn switches back to.
- `models`: each once, in this order: the current one (`source: "current"`), those set before in
  this project on this conversation's driver, newest first, at most 20 (`history`), the user's own list
  (`driver-models.json` beside the chat config: `$WB_CHAT_CONFIG`'s directory, else
  `~/.config/workbench/`; `{"claude": [...], "opencode": ["provider/id", ...]}`: `list`), and for OpenCode the models its config and catalog list (`catalog`, with `label`).
  Workbench names no model itself: `free_text: true` says any other name or id is taken.
- `efforts`: Claude Code's levels (`low`, `medium`, `high`, `xhigh`, `max`: the engine lowers one
  silently where a model takes less), or the OpenCode model's variants, or `null` when it has none.
  On OpenCode they are the levels of the model an effort set now goes with: the set model where a
  setting names one (even while its host runs another in its place: the next setting tries it
  again), and after a clear the model the next turn goes back to.

### `POST /api/driver`
Sets a conversation's model or effort from its next turn. JSON body: `{repo}`, `{thread}` or
neither (as `GET /api/driver`), with `model`, `effort` or both (a client may send one per request,
as the Emacs commander does). Accepted while a turn runs: the running turn keeps its model, the
next runs on the setting. The answer is `200 {thread, driver: {tool, model, effort}, applies:
"next_turn"}` (`thread` the conversation the request resolved to, as `GET /api/driver`'s; `driver`
what its next turn runs on now), and the conversation gets a row saying so: `Model: <m> · effort: <e>, from the next
turn (by <the token's name, or "you">)` (`auto` and `note: "driver"`: a note, never an answer to
anyone's message, never a reply a wait gets, pushed to no phone).

- A model change resets the effort to that model's own default unless the same request names one.
  Under Claude Code "its own" is the session's level where it has one (`/effort`,
  `CLAUDE_CODE_EFFORT_LEVEL`): the engine works a request's effort out from it, the model's default
  only where there is none; once a turn ran, `effort` names the level it ran at where the host can
  tell (`CLAUDE_CODE_EFFORT_LEVEL` names one), else stays `null`, its own. An effort equal to the
  session's own can't be forced onto another model set with it (the engine takes a hook's effort
  only when it names another level): with no level of the session's the new model runs at its own
  default, and once a turn ran on it `effort` reads `null` likewise. On OpenCode a model is `provider/id`; `provider/id#variant` sets the variant as the effort.
- A refusal lasts until the next setting: any later `POST` (a model, an effort, or the same values
  again) or a clear by `wb driver --thread T --model ""` / `--effort ""` (a `POST` has no clear: an
  empty field is a `400`) tries the set model again, and reads as refused again only if the host
  refuses it again.
- `400 bad_effort`: `<level> is no effort level here: low, medium, high, xhigh or max` (on OpenCode,
  the variants of the model the next turn runs once the setting is written, as `GET`'s `efforts`). `400 no_effort`: `<model> has no effort levels`. Each `error` reads well
  alone.
- `409 profile_model`: a sandboxed conversation's model outside its profile's rule, `sandbox:
  <profile>: <why>` (one its lane can't reach, one Workbench doesn't know; *Sandboxed
  conversations*); nothing is set.
- `409 not_registered`: "that conversation isn't on Workbench's roster: one registers when it runs
  in workbench mode with the web chat on (at its first prompt, or a few seconds after it starts):
  set it then", for one that listens with
  no thread on the roster (by `repo` or neither); nothing is set or said.
- `400 bad_model` for an empty model, one that isn't a string, one over 200 characters, or one with
  control characters or spaces around it, or `<` or `>` (a placeholder left in, as the Connect page's
  `<model>`: nothing is set) (on OpenCode, one that isn't `provider/id`); `400` for a
  body with neither field or another key, and `400` "name the conversation by repo or by thread, not
  both" for both (on `GET` too).
- The conversation's host applies it natively: the Claude Code mod on its main loop's steps, the
  OpenCode plugin as the session's model selection (the effort its variant; a model or variant
  OpenCode doesn't offer in that session's location is refused, never switched to). A conversation
  Workbench runs headless takes it in its next turn: `claude --model`, `--effort`; `opencode run -m
  provider/id#variant`, or on OpenCode's background service the session's model switched before
  the prompt. A set model the engine can't find (a typo'd one) runs that turn once more on the
  session's own (on OpenCode never a local one: the turn ends saying why) and reads as refused, as a host's refusal does, not tried again until the setting
  changes; on the service a model or variant OpenCode doesn't offer is never switched to, and a
  clear switches the session back to the model it ran on before.
- `wb driver --thread T --model M --effort E` sets the same from a terminal (`""` clears one;
  `wb chat thread list` names the ids). An effort sent with a model clear is checked on the model the
  next turn runs once the clear applies (on the service the model the session goes back to; a
  headless OpenCode turn off it, its own), not the cleared one. Inside an orchestrator's own shell `--thread` defaults to
  its own conversation; stood by or closed there (out of workbench mode, the chat off), it exits 1
  with `not_registered`'s line and writes nothing.

A Workbench from before these routes answers `404 not_found` to a user's token, and `403
agent_forbidden` (`agent tokens can't use /api/driver`) to an agent's, whose allow-list it checks
before any route. Read both as a Workbench older than this route (`wb update`), never as a bad token.

### A conversation's controls
Four routes (2026-12-05) for a client that drives a conversation from elsewhere: make room in its
context, read how full it is and the account's rate limits, follow what it is doing, and read or
switch its permission mode, each as its terminal would (`/compact`, the status line, the page's
state line, Shift+Tab or Tab). Each chooses the conversation as `POST /api/interrupt` does: `repo`
(an absolute path, a trailing slash is fine), `thread`, or neither (the listening conversation; a
token scoped to one repository means that one, one scoped to several a `400` naming none), with its `403 not_yours`, `403 out_of_scope` and
`404 no_thread`; a `GET` takes them as `?repo=` or `?thread=`. Each answer's `thread` is the
conversation the request resolved to, `null` for a listening session with none on the roster yet.
An agent's token may use all of them for what its sends reach; switching to a mode beyond
OpenCode's `build` and `plan` and the Workbench agent (`workbench`) is the user's (`403 user_only`).

What the hosts report comes from them after each turn (the Claude Code mod: `session.measure`'s
figures and the permission mode its hooks see at each prompt, turn end and permission dialog; the
OpenCode plugin: the last step's tokens, the model's window and the session's agent), so a `GET`
never waits on a host and says nothing new until its host reports again (after a turn, a compaction
or a `/clear`). A compaction or a mode switch is
asked of the conversation's host, which carries it out natively and answers within 5 seconds:
`409 no_answer` when none does (a host older than these routes, or none; the request is
withdrawn, never carried out after; a host whose plugin predates the routes answers every request so, until it is reloaded), `409 refused` with the host's reason, `409 not_here` for a conversation Workbench runs
headless (no terminal hosts it: it compacts by itself when its context fills). A sandboxed
conversation (*Sandboxed conversations*) compacts at its next turn (`200 {thread, compacted: true,
applies: "next_turn"}`; `instructions` are kept with the ask, not passed to its OpenCode) and
refuses a mode whole (`409 not_here`). A Workbench from
before these routes answers `404 not_found` to the user's or a delegate's token and `403
agent_forbidden` to an agent's: read either as not supported.

#### `POST /api/compact`
`{repo|thread, instructions?}` → `200 {thread, compacted, applies}`. `instructions`: what the
summary must keep, a string of up to 2,000 characters, as typed after `/compact`; longer, or not a
string: `400 {"error": "instructions are what the summary must keep: text of up to 2,000
characters", "code": "bad_instructions"}`. `applies: "now"`: the host is compacting it (Claude Code, finding then a turn it hadn't seen running, compacts once that turn ends, or the next one if that began first; one it then fails, its summary request refused, is seen only in its terminal, never tried again); `"next_turn"`: a turn runs, and it compacts
once that turn ends (Claude Code compacts only between turns; OpenCode queues it behind the turn).
`compacted: false` (`applies: "now"`): nothing to compact yet, said only by Claude Code. OpenCode
answers `true` as it takes the request and starts the compaction only once Workbench has that
answer, so nothing to compact, or a compaction OpenCode then refuses, is seen only in its
terminal. The Claude Code mod compacts with
its host's own call, the one `/compact` makes (Workbench's delegation summary rule still applies);
the OpenCode plugin through `session.compact`, the instructions added to the prompt of each
compaction until that one ends (a summary OpenCode made ahead of time and swaps in ignores them).
OpenCode answers `409 refused` while an undo is staged in its terminal: compacting would make the
undo permanent.

#### `GET /api/usage`
`200 {thread, context: {used, limit, percent}|null, limits: [{kind, percent, resets_at|null}]|null}`.
`context`: the last request's input tokens (`used`) over the model's window (`limit`), `percent`
0 to 100; `null` before its host's first report; after a compaction (OpenCode: `null` at once, until
the next turn's first request comes back, its size then; Claude Code: at once, the size after the
compaction when the engine says it, else `null` until the next turn ends); and after a `/clear` until
that conversation's first turn ends. On Claude Code a report between turns carrying no context size (a rate-limit window
moving) updates `limits` only. `limits`: the rate-limit windows the last
response reported, `kind` as the host names it (Claude Code says `five_hour`, `seven_day`, or a
gateway's `spend_limit`: show it as given), `percent` used (past 100 on an exceeded spend limit),
`resets_at` ISO 8601 or `null`; `null` off a subscription, on OpenCode, and with no report. The
stream says each change as `event: usage`.

#### `GET /api/activity`
`200 {thread, state: "idle"|"working"|"waiting", line, tool, what, since}`, in the page's words:
`line` is the state line the page keeps at the top of the chat (*GET /api/state*'s `driver`), `""`
while idle. `waiting`: a dialog is up in its terminal, `tool` the tool asking and `what` what it
asks (both `null` otherwise). `since`: when that state began, seconds since the epoch (as
`waiting.since` in the state), `null` unknown. The listening conversation's comes from its host's claim; another's says `waiting` while
a dialog's notice of its own is open and `working` while Workbench runs a turn in it or its own
terminal says a turn runs there, else `idle`.
The stream says each change as `event: activity`.

#### `GET /api/mode`
`200 {thread, mode, modes: [...], settable}`. On Claude Code, `mode` is the permission mode as its
hooks name it (`default`, `acceptEdits`, `plan`, `bypassPermissions`; one beyond those, as `auto`,
joins `modes`), `null` before its host reported one, and `settable` is always `false`: a mod can't
change it. On OpenCode the mode is the session's primary agent (`build`, `plan`, the Workbench
agent `workbench`, the user's own), `modes` the primary agents OpenCode lists (never Workbench's
own task agents), `settable` once its plugin has reported them. A conversation Workbench runs
headless: `{mode: null, modes: [], settable: false}`. While `settable` is `false` the answer
carries `how`: the line a `POST` would refuse with (Claude Code's `Claude Code's permission mode
can't be changed from here: press Shift+Tab in its terminal`), to show without asking.

#### `POST /api/mode`
`{repo|thread, mode}` → `200 {thread, mode, applies: "next_turn"}`: the host switches it for the
next prompt (OpenCode's `session.switchAgent`; a running turn keeps its mode until it ends), and the conversation gets a row saying so: `Mode:
<mode>, from the next prompt (by <the token's name, or "you">)` (`auto`, `note: "mode"`: never an
answer, pushed to no phone).
- `409 not_settable` on Claude Code: `Claude Code's permission mode can't be changed from here:
  press Shift+Tab in its terminal`; also on an OpenCode whose plugin listed no modes.
- `400 bad_mode`: `<mode> is no mode here: build, plan or …`.
- `403 user_only`: an agent's token names one beyond `build`, `plan` and `workbench` (the
  Workbench agent, no wider than `build`; a user's own agent may allow everything).
- On OpenCode the conversation stays in the web chat on the agent this switched it to: its
  messages go in, its turns' answers come back, and the `GET` routes keep answering. Only a switch
  made in its terminal to another agent stands it by for the chat (its messages wait, `GET` routes
  answer `404 no_thread`) until someone types in it on the Workbench agent again; a prompt typed
  there on another agent is such a switch, after OpenCode restarts too.

### `PUT /api/upload/<id>`
Store a file under an id of yours (`[A-Za-z0-9-]{8,64}`), once: the same id again stores nothing
and answers with the first upload. The body is the raw bytes; headers: `Content-Length`
(required, else 411), `X-File-Name` (the name, URI-encoded), `Content-Type` (the file's type).
- Response: `{"upload": {id, name, size, type, path}, "new": bool}`.
- Errors: 400 `bad upload id`, `that file name can't be saved` (a path, `.` or `..`), `the upload
  was cut short: it is tried again`; 409 when something else is where the file goes, or `that
  upload id is another sender's` (an agent's PUT under an id someone else stored); 413 `too big:
  <size>, the limit is <limit>` (25 MB by default, `upload_mb` in chat.json), answered before the
  body is read; 507 or 500 `not saved: …` with `"final": true` when trying again can't help.

### `GET /api/upload/<id>`
`{"upload": {id, name, size, type, path}}` when stored, else `404 {"error": "no such upload"}`
(for an agent, also when it isn't its own: *An agent's view*).

### `GET /api/file/<id>`
The upload's bytes: a PNG, JPEG, GIF, WebP or AVIF image as itself, anything else as an
`application/octet-stream` attachment. Cached for a year (an id's bytes never change). 404 `no
such file` (for an agent, also when it isn't its own).

### `GET /api/latest` (user only)
What a push notification shows: `{now, messages: [the driver's last message for the user, or an
open notice], listener, push: {test}}` (`listener` as in `/api/state`: its `driver` names a push
whose row says none). A reply only to agents is never pushed, nor, while the state lists
conversations, a muted one's; then the message is the newest no page has shown, else the
newest, and its row's `thread` (then only) is the conversation a push opens. A sandboxed
conversation's row is there only for a caller that reaches it (the user's own token or page, or the
delegate that opened it), its text replaced by the fixed line `a reply from sandbox: <profile>`,
keeping only `id`, `ts`, `from`, `to`, `thread`, `driver` and `auto`: a push never shows the reply.

### `GET /api/shot?task=<task>&n=<n>&side=base|candidate` (user only)
One side of a `wb shot` pair as a PNG (at most 16 MB). 410 `expired` once pruned with its task,
else 404 `no such screenshot`.

### `GET /api/audio?batch=<batch>&n=<n>` (user only)
One take of a `wb chat listen` shortlist, as its audio type (at most 64 MiB). 404 `no such take`.

### `GET /api/image?batch=<batch>&n=<n>` (user only)
One image of a `wb chat listen` shortlist of images, as the type its bytes are (`image/png`,
`image/jpeg`, `image/gif` or `image/webp`; at most 8 MiB). 404 `no such image` (a take's batch
too).

### `GET /api/task?name=<task>&part=summary|diff|log` (user only)
One open task, as `wb status`, `wb report`, `wb diff` and `wb log` show it: the page's task sheet.
Read only, from the task's files and its worktree; it never starts OpenCode. Only a task the
`tasks` strip lists (open, not parked, not a bench replay); any other is `404 {"error": "no such
open task"}`. Every answer is `{task, part, …, now}`:
- `summary` (the default): `phase`, `round`, `step` (above 1 after `wb next`), `last`,
  `created_at` and `updated_at` (seconds; age and idle are `now` minus them), `model`, `label`
  (the model's name: a GPU model's label, an API model's name in OpenCode's catalog, `""` for
  none), `via`, `provider_name`, `repo?` and `thread?` (as `tasks` has them), `report` (the round's summary.md, or what stands instead, cut at 64 KB with
  `report_cut: true`) and `verify` (the regression check's lines, `[]` for none). Read from the
  report: `agent_summary` (the agent's final words, null with no report), `changed` (the paths of
  the files it changed, `[]` for none, null with no report), `tests` (`tests: PASS (…)` or
  `tests: FAIL (…)`, `""` for none) and, for a failed or stuck task, `happened`: one plain line of
  what happened (`The agent stopped before writing anything (OpenCode exited).`; with no report,
  `The task stopped partway (…): what the agent changed so far is in the worktree.` when the
  worktree has changes, `The task stopped before the agent ran (…).` for a stop before the agent,
  else `The task stopped (…).`; `""` otherwise).
- `diff`: against `base` (the task's base commit, or `HEAD` after `wb next`: the current step,
  as `wb diff`, the gitignored files the agent wrote included): `stat` (`wb diff --stat`) and `files` (`[{path, added, deleted}]`, null counts
  for a binary file). With `full=1`, `diff` instead of the stat: the whole diff, or with
  `path=<one of files>` that file's (else 404 `no such file in the diff`), each line cut at
  2,000 characters (`lines_cut`: how many), or `diff: null` with `cut: true` past 256 KB. A task
  with no worktree yet, or a git failure, answers `note` and no files.
- `log`: `rows`, the last `n` (1 to 200, default 50) of `wb log -v`'s rows, each `{ts, round,
  kind, text}` (`wb log`'s words after the time, cut at 2,000 characters; `ok` for a tool call),
  and `more: true` when older ones were left out.

A path inside the task's worktree, in the summary's `report`, `last` and `verify` and in each log
row, is written relative to it (`read src/f0.py`; the worktree itself is `.`).

400 for another `part` or a bad `n`. All of it is text the agent wrote: show it as text.

### `POST /api/transcribe/<id>` (user only)
`{}`: the words of an upload that is a voice clip (`audio/*`, `video/*` or
`application/octet-stream`), heard by the computer's listener → `{"text": "..."}`, for the user to
edit and send as a message (the clip itself is never sent to the driver). The words are kept with the
upload, so asking again never transcribes twice. Errors: 404 `no such upload`, `dictation is off:
…` (no listener); 415 `not a voice clip (<type>)`; 409 `{error, busy: true, why}` while a task
holds the GPU a GPU listener needs (it never waits for it: ask again later, as the page does);
503 `{error, retry: true}` while a url listener's server doesn't answer (ask again too); 502 `the
listener failed: …` (it ran and failed). It answers once the listener is done: give it minutes,
not seconds.

### `POST /api/active` (user only)
`{}`: a page is in use on this device, so the user is away from the terminal while the chat is
on → `{}`. A request whose Host is `localhost`, `127.*` or `::1` (a page on the computer itself)
records only that a page is in use, never away (#1374).
`{away: true}` (2026-12-05): the user says they are away from the terminal now, from any Host, as a
web message delivered says it; `{away: false}`: back at it, as typing there says it → `{away}`,
what is now in effect (with the chat switched off nobody is away: `{away: true}` records nothing and
answers `{away: false}`). A Workbench before this answers `{away}` with `400 bad_request` (`active is
{}`): read it as not supported (a `200` without `away`, as a fallback, means not recorded either).
Away, the driver is told to answer in the chat rather than the terminal (for six hours, or while a
task of its is open; typing in the terminal, or answering a dialog there, ends it too). The user's
token or a delegate's; an agent's is `403 agent_forbidden` (`mark the user away`).

### `POST /api/thread` (user only)
`{thread: <id>, muted: true|false}` (workbench 2.6.3): mutes one of the state's `threads` →
`{thread, muted}`; `404` for a conversation the computer doesn't know. A muted conversation's
news is pushed to no device while the state lists conversations (with one, every push goes as
before).

### `POST /api/withdraw` (user only)
`{id: <a message of yours>}` (workbench 2.6.3): takes back a message no session has yet, so none
ever gets it → `{id, withdrawn: true, state}`; its row then says `withdrawn: <time>`. `409 {"error":
"<id> is on its way: it can't be withdrawn now"}` while a session's claim on it is under two minutes
old (its delivery comes; an OpenCode session renews its claim while the message waits in its
inbox), and `… is not waiting …` once it was read, expired or withdrawn.

### `POST /api/ask` (user only; a delegate's too)
`{id, reply: "once"|"reject"}` for a permission card, `{id, answers: [[label or typed text], …]}`
(one list a question, in order; at most one where the question takes one) or `{id, reply:
"reject"}` (dismiss) for a question card (workbench 2.6.3) → `{id, state: "answering"}`; the
OpenCode plugin hands it to OpenCode (a Claude Code card's, the workbench mod's hook to Claude
Code; a headless turn's, the wait wb runs beside that turn), and the card's `how` says how it ended. The first answer
wins, the terminal's too: `409 {error, how}` for a card answered, settled or gone (a headless
conversation's ask past its `closes`, settled or not yet: `409 too_late`, `Too late: nobody answered this by HH:MM, so it
was declined.`), `409 too_long` for `reply: "once"` on a card marked `cut` (its
text ran past 2,000 characters, cut there ending `…`: a yes from here covers only what the card
showed, #1813; Reject still goes through), and `409` while
the Web app row has answering off; `400` for `reply: "always"` (it saves a rule for the project:
only the terminal offers it) or another shape; `404` for no such card. A Reject also rejects that
session's other waiting asks (OpenCode's own; a Claude Code card's Reject is that prompt's alone). An agent's token: `403
agent_forbidden`. A delegate's answers as the user, its answer recorded `via: "<name>"`.

### `GET /api/thread/new` (user only)
What the page's New chat offers (workbench 2.6.3, #1713) → `{on, projects: [{repo, name}], drivers:
[{driver: "claude"|"opencode"|"agy", ok, why?}], driver, profiles: [{profile, ok, why?, code?,
description?}]}`. `on`: Settings' New chat. `projects`: the ones
Workbench knows, the most recently used first (the live conversations', the tasks' of the last 30
days, then commands.json's `repos`; each an existing directory, its repository; at most 50).
`drivers`: each installed here, `ok` when a headless conversation can run on it, else `why` (OpenCode's
orchestrator model local: no second orchestrator on the GPU). `driver`: the one picked first, Claude
Code when both can, null for none. `profiles` (2026-12-07): every sandbox profile of the user's
(*Sandboxed conversations*), always, an empty list for none, with or without `profiles=1` (taken
here, it changes nothing: the list holds no conversation and no text; a Workbench without the key
knows no profiles): `ok` when it can run now, else `why` (`<what is missing> (<the fix>)`) and
`code` (one of the `profile_*` codes); `description`, the profile file's own plain sentence, shown
as plain text. Every profile's socket is asked at once in this request, 3 seconds in all: one with
no answer by then is `profile_no_answer`; the list is used again for 5 seconds while no profile
changed, so asking again is instant.

### `POST /api/thread/new` (user only)
`{repo, driver, text, cid?}` (workbench 2.6.3, #1713): the user's New chat. Opens a headless
conversation wb runs (*Where a send goes*, `headless`) in `repo`, one `GET /api/thread/new` lists
(a subdirectory names its repository; never another path), on `driver`, with `text` as the user's
first message, and starts its first turn → `{message, thread, routed: "headless", resume, state}`:
the conversation is in the state's `threads` at once, with its `resume` and spend. A `cid` sent
before with the same `repo`, `driver` and `text` answers with the conversation it opened, opening
none; with another of those it is `409 cid_reused`, opening none (#1796: an edited request takes a
new `cid`; the web app takes one and sends again once). `403 new_chat_off` while Settings'
New chat is off, `400 unknown_project`, `409 driver_unavailable` (with why); an agent token's is
`403 agent_forbidden`, a delegate's goes as the user's (`via`). Later messages to it: `POST /api/send`
with its `thread`.

`{repo, driver: "opencode", text, cid?, profile}` (2026-12-07) opens a sandboxed conversation
(*Sandboxed conversations*) on that profile, answered as above (`resume: null`; the answer's `state`,
built without `profiles=1`, doesn't list it: read `GET /api/state?profiles=1`), opened only when the
profile can run now: `400 bad_request` for another driver or a name that is no profile's, `409` with
the profile's own `code` (as `GET`'s row says it; a `"local"` or private profile where the agent's network
namespace can't be made `profile_local_net`) and
nothing opened, `409 driver_unavailable` for a Workbench that can't run one. `repo` is where it
belongs, for listing; its agent never sees it. A delegate's token that opens one is the one
delegate that reaches it besides the user: that token itself, so a delegate revoked and added again
under the same name reaches none of what its old token opened. A `cid` sent again with another
`profile`, or by a caller that can't reach the conversation it opened, is `409 cid_reused`.

### `POST /api/seen` (user only)
`{ids: [up to 200 ids], endpoint?: this device's push URL}`: what a page showed, so no push is
sent for it (to every device, or with `endpoint` to that one) → `{}`.

### `POST /api/push` (user only)
`{endpoint: a push service's https URL, on: true|false}` subscribes this device or stops it →
`{"on": bool}`; `{test: true}` pushes every device → `{sent, ok, hint, reasons}` (`hint`:
`cert`, `clock`, `unreached`, `refused`, or "" when one went through).

### `GET /api/settings` (user only)
The web app's Settings: `{"rows": [...], "changes": [...], "ts": <seconds>}`. Each row is `{key, group, label, kind,
…}`: `group` one of `significant`, `trivial`, `writing` (a card per role, #1553), a role of the user's own by its
name (its card after those, titled by its role row's `card`, #1625), `shared`, `gpu`, `api`, `setup`, `studio`
(the Studio view's, below), `workflows`, `web` (the web app's own: its Theme, #1719), `terminal`, `experimental` (in that order), and `console` (the
Console's: stop, start, restart, start at boot, update and the log's level; the page draws it first, with *GET /api/console* beside it); `more: true`, a row shown under its card's More (a role's model
for the side it isn't on, and thinking); `hidden: true`, a row the page doesn't show while it can do nothing; `fixed: true`, a
choice shown as its `says` alone; `ask`, a row with a problem or a request the page offers to hand to the driver
(true, or a string: the request); `brief`, what a folded card's summary says of it; `kind` one
of `choice` (`value`, `choices: [{value, label, says, needs?, group?}]` (`needs`: the row whose value that choice needs
first, a role's API its `api-<role>`; `group`: an API model's provider, or `In use` for the role's own and the
others' in use, the page's `<optgroup>`s: an API row lists every catalog model, #1617), `says`, `other`: any id is taken),
`number` (`value`: a number or null for off, `unit`: `usd` a day, or `usd-request`, the paid limit's dollars a
request, `says`), `info` (`text`; `view`, a view it points to: `studio-pointer`'s `studio`), `action` (`text`, `choices` as buttons), `form` (`add-role`, #1625: `text`, `fields: [{name, label,
kind: text|select, pattern?, max?, hint?, optional?, choices?}]`, `choices` its one button; its value is the fields
as one JSON string, `{name, label, like, about?}`) or `note` (`text`, standing where its group's
rows would be). A row may carry `help` (*POST /api/settings*), and `changed: {ts, by}`, its newest
recorded change within 7 days (#1355). `changes`: the newest 10 recorded changes, newest first,
`{ts, key, label, from, to, by}`. Read afresh on each request, so a change made at the terminal
shows (#1392). The `workflows` group holds deepmode (`workflows`), which side the runs' items take
(`deep-side`: `roles`, `gpu` or `api`, #1627), each deep workflow's role's model (`follow-<name>`: `follow`
or `own`, #1652; once `own`, the role has a card of its own, `role-<name>`), a `run-<run>` action per run not
closed (its `text` the run's flow, phase, stage counts and spend; its choices `stop`, while it runs, and
`summary`) and the flows there are (`flows`, info).

`GET /api/settings?group=studio` is the Studio view's rows alone, read in-process (any other `group` is 400):
`studio.page` (`kind: page`: `value` How you work's text, `version` (sha256 of its bytes, 12 hex; `""` for no page),
`lines`, `max` (8,000 bytes), `ts` (the file's mtime), `edited: {ts, by}|null` (its newest recorded change), and
the view's `intro`, `precedence`, `pointer` (where Asking first is set) and `who`: the driver they name, the
state's `driver` when one is known); `studio.found` (`kind:
found`: `found`, the driver's look as `wb studio` wrote it, or null; `age` in seconds; `defaults: [{kind, label,
name, key}]`, each media kind's default engine as Settings' row `key` (`media-<kind>`) has it, read-only, a kind
only while that row is drawn, #1751); `studio.learned` (`kind: learned`: `notes: [{id, ts, text}]`, the driver's
notes, newest first; `user_notes: [{id, text}]`, the user's standing notes (`wb notes`, declined offers among
them) in their order, handed to workbench-mode sessions, #1751) and, with any driver's note, `studio.drop` (an
action, a `Drop` choice per note, its value the note's id: `wb studio learn --drop <id>`) and, with any standing
note, `studio.user-drop` (an action, a `Drop` choice per note, its value the note's id, the first 6 hex of its
text's sha256: `wb notes drop <id>`); `studio.choose` (`kind: choose`: `choose`, How the driver will choose, its lines;
`ts`; `stale`: the page changed after them).

Asking first's rows are in the full table, group `asking` (Settings' card after the role cards, since the
owner-approved Studio vs Settings review of 2026-12-04; with `coding`, `upstream`, `outbox` and `tool-updates`,
the rows its card draws in place of a topic's switch or under it): `studio.level` (`choice`: Asking first, `never`,
`normal` (the default), `careful` or `custom` (every topic set by the user, starting from the level it was on;
choosing a level again drops the user's lines and the Settings choices off that level, #1747); a stored old `low`
or `medium` reads as `normal`, `high` as `careful`); `studio.asks` (`kind: asking`, Asking first's card: `text`,
`level` (under Custom its base), `custom`, `drops` (`{never, normal, careful}`: what choosing each would drop now,
as `wb studio level` says it, for the card's inline confirm), `levels` its four
choices, `topics: [{topic, ask, why, how, before, line, about}]` (`how`: `every`, `once`, `branch`, `mention` (an offer said in one line, never waited on) or `no`; `before`:
named in "asks before"; `line`: `never`, `always` or `default`, the user's line in How you work), `unknown` (the
Asking section's lines naming no topic, as written), `version` (the page's), `who`, `mirror` (`{github:
"upstream", coding: "coding", updates: "tool-updates"}`: the row drawn as that topic's control) and `under`
(`{github: ["outbox"], spend: ["studio.limit"]}`: the rows drawn under that topic)); `studio.limit` (`number`,
`unit: usd-request`, null for Off: no limit).
`found`, `learned` and `choose` take no value. `studio.limit` takes dollars (`2`, `0.50`, `0,50`) or null; a
thousands comma (`1,000`) is a 400. `studio.asks` takes `{topic, mode, base}` as one JSON string (`mode`:
`default`, `never` or `always`; `base` the page version read): the topic's line in How you work, a 409 when the
page changed since `base`; a `never` or `always` under a level makes it Custom from that level in the same write.

### `POST /api/settings` (user only)
`{key, value}` (`value`: a string, a number, or null for a number row's off), JSON only (else 415
`json only`). It runs that row's `wb` command as the user, not as the driver:
- 200 `{"ok": true, "said": <wb's line>, "rows": [...], "changes": [...], "help"?: <note>, "detail"?: <text>, "page"?: <a note in
  the page's words, such as "Set Subagents to Both for this to apply.">}`. `help` comes when the
  value just chosen needs the driver's help to work (Subagent code navigation on with probe not set
  up). The server returns it and records it (below), and the driver in the terminal sets it up, saying
  what it did in one line (asking first only where Asking first says to ask before installs: `wb studio asks
  installs`); showing it is the Settings view's job. `detail` comes
  with a run's `summary`: `wb run report <run>` (cut past 16,000 characters), its agents' results among it
  (show it as text, never markup); `said` is its first line.
- 400 `{"error": "no such setting"}` for an unknown `key`; 400 `{"error": <why>}` for a value the row doesn't
  take (`'x' isn't one of coding's choices`, the cap's `a positive number, or off`; `not one of its choices` for
  a value neither string, number nor null; nothing runs for any).
- 409 `{"ok": false, "error": <wb's line>, "page"?: <the refusal in the page's words>, "rows": [...]}` when wb
  refused (`page`: by the row's label, with no `wb:` and no command, where the server has the words).
- 403 `forbidden` to a delegate's token for `console-stop`, `console-start` and `console-update`: stopping
  the web app, starting it and updating Workbench are the owner's alone (the page's own session, or the
  user's token), and nothing runs. A delegate may press the Console's other rows, as any other setting.

How you work's value is one JSON string, `{"text": <the page>, "base": <the version it was edited from>}`
(`wb studio page --set-file … --base …`; an empty text empties the page). A Save from a base that is no longer
the page's version is refused, nothing written: 409 with `"clash": {"text", "version", "edited"}`, the page as it
is now; saving over it is the same POST with that `version` as the base. A studio-group key's `rows` are the studio
rows alone; Asking first's (`studio.level`, `studio.asks`, `studio.limit`, group `asking`) answer with every row. Its recorded change says line counts (`from`/`to` `"6 lines"`, `"not written"` for no page, `said` `How you work saved: +3 −1
lines`), never the text, and the state's `settings` carries that `said`.

A change that went through is recorded (`settings-changes.jsonl` in the state directory: `{ts,
key, label, from, to, said, help?, by: "web"}`), so the driver in the terminal hears of it; a
choice or a number set to the value it had is no change, and isn't; nor is a run's `stop` or `summary`
(a `run-` row changes no setting: a stop from here is said to the run's session as its own notice). The driver changes a row
through the same writer with `wb settings set` when the user asks for the change in the conversation (never on its
own), saying it in one line; its rows
say who ran it (`by`: `claude` under Claude Code, `opencode` from an OpenCode session, `agent`,
or `terminal`), and so does a row's own `wb` command typed anywhere (`wb coding ask` at a
terminal is `by: "terminal"`). Each recorded change moves the state's `settings`, so an open page draws it.

### `GET /api/connect` (the user's own)
The web app's Connect page's data: `url` (this machine's base), `routes` (every route: `method`,
`path`, `says`, `agent` whether an agent's token may call it, `delegate` whether a delegate's
token may), `tools` (the MCP server's: `name`, `tier`, `says`, `routes`, a route only a delegate's
token calls marked `(speaks as you)`), `a2a` (`card`, `endpoint`, `versions`), `tokens` (each one's
`name`, `tier`, `ts`, `used`, `sent`, `last`: never a secret), `blocks` (copy-paste setup for this
machine, each reading the token from `WORKBENCH_TOKEN_FILE`; `sandbox_curl`, `profile_server`,
`profile_add` and `sandbox_run` the Sandboxes section's), `paths`, `links` (`sandbox` this
document's *Sandboxed conversations*, `builders` ARCHITECTURE.md's walk-through) and `found`
(whether `wb` is on PATH, which driver listens, and `sandbox`: null when this machine can hold a
sandbox's lane, else why not). 403 `agent_forbidden` to an agent's or a delegate's
token.

### `GET /api/install` (the user's own)
`{key}`: a key for the installed app (`wbi-…`), of any age, ended only by a new user token. The page names it in its manifest's link, `/manifest.webmanifest?k=<key>`, whose
`start_url` is then `/?install=<key>` (any other `k`, the token too, gives `/`); the app's first
request sends it as its bearer, and from a browser it opens the app's own session. 403
`agent_forbidden` to an agent's or a delegate's token: it opens a session of the user's own.

### `POST /api/tokens` (the user's own)
`{name, authority: "agent"|"user", repos?: [absolute paths]}` makes a token: 200 `{name,
authority, token, tokens}`, the token shown this once (`wba-…` an agent's, `wbu-…` a delegate's);
`repos` scopes it to those projects (*Where a send goes*), and `tokens` lists each one's `repos`
and lent `threads` when it has any. `{revoke: name}` ends one: 200
`{revoked, tokens}`, 404 for no such token. 400 for a bad name, a name taken, another
`authority`, or a `repos` path not absolute. 403 `agent_forbidden` to an agent's or a delegate's token, so a leaked token can't
make a successor.

### `GET /api/stats` (user only)
The Stats view's history: `{"feed": <wb stats --json>, "routes": <wb route --json, or null>,
"models": <wb models --json, or null>}`. `routes` and `models` name the models (and `routes`'
`spend_today` and `day_usd` give Now's `API today` line); both come from
the Settings rows' cache (10 s), null when wb couldn't read them.

### `POST /api/a2a`
A2A's JSON-RPC (*A2A*): `SendMessage`, `SendStreamingMessage`, `GetTask`, `CancelTask` and
`SubscribeToTask` (and 0.3's `message/send`, `message/stream`, `tasks/get`, `tasks/cancel`,
`tasks/resubscribe`), each as the route it maps to for the caller's token.

### `GET /api/top` (user only)
The live view, as server-sent events (`text/event-stream`; send the bearer header, so `fetch`,
not `EventSource`):
- `event: top`, `data: <one wb top --json object, verbatim>`: the newest at once on connect, then
  each tick (every 1, 2 or 5 s: stats.json's `every`, `wb stats set every`). Each event is followed by a blank line, as on
  `/api/stream`.
- `event: down`, `data: {"why": str, "retry": <seconds>}`: the server's `wb top` ended; it is
  tried again after `retry` (30 s, doubling to 10 minutes), and `top` events come again once it
  runs.
- `: ping` after 15 s with nothing to send.

One `wb top` runs per server, whoever watches; it stops 15 s after the last viewer leaves. At most
4 streams are open: a 5th is `503 {"error": "too many live views open"}`.

### `GET /api/console?after=<cursor>&n=<1 to 500>` (user only)
Settings' Console: the web app's status and lines of Workbench's log, the one log every `wb`
process on this machine writes (`wb logs` reads the same file). `{"status": {...}, "lines": [...],
"next": <cursor>, "reset": <bool>, "level": "normal"|"verbose", "now": <seconds>}`.

- With no `after`: the log's last `n` lines (200 when `n` isn't given; 500 at most).
- With `after`, the `next` of an earlier answer: the lines written since, `n` at most. An answer
  that holds `n` lines may not be all of them: ask again from its `next`. A cursor the log no
  longer has (it was rotated twice since, or is no cursor) answers from the oldest line the log
  still has, with `reset: true`: drop the lines shown and start from these.
- Each line is `{"ts": <ISO 8601 local time, with milliseconds and offset>, "level":
  "normal"|"verbose", "src": <the part that wrote it: server, wb, runner, ...>, "pid": <its
  process>, "text": <the line>}`. A line never holds a token, a key, a query string, a message
  or a prompt: it names routes, statuses, ids, counts and exit codes.
- `level` is the log's level now: at `normal` it holds what an operator expects (starts, stops,
  changes, refusals, failures), at `verbose` each request and each child process too. `wb logs
  level normal|verbose` sets it, for every process within 2 seconds.
- `status`:

  | Field | What it says |
  |---|---|
  | `state` | `running` or `stopped`: the switch (`wb server on`, `wb server off`). Stopped, the web app relays nothing to the driver and shows no link in the terminal, but this page still answers, so it can be started again |
  | `version` | the Workbench this server runs |
  | `newer_on_disk` | `true` when Workbench's files have changed since it started (an update): it restarts onto them by itself within about 20 seconds |
  | `pid`, `port` | the server's process and the port it listens on |
  | `since` | when this code started, in epoch seconds: a restart onto new code is a new start |
  | `kept_by` | what keeps it up: `systemd` (the `wb-chat` unit), `launchd` (the `workbench.chat` agent), `wb` (a server `wb server on` started itself) or `hand` (`wb server serve` typed in a terminal) |
  | `boot` | whether it starts with the machine (`wb server boot on`): `true`, `false`, or `null` where no service manager is. Looked up at most every 10 seconds |
  | `behind` | how many commits the last `wb update --check` found waiting, `0` for none, `null` before any check |
  | `tasks` | the tasks running now, which an update waits for |
  | `subagents` | `{"paused": false}` while subagents may start; while they are paused (Agents: Orchestrator only, `wb route all solo`) `{"paused": true, "until": <epoch seconds, or null until turned back on>, "since", "by", "said": "until 15:00"}` |
  | `level` | the log's level, as above |
  | `log` | `{"path": <the log file, the home as ~>, "bytes": <its size>}` |

400 `bad_request` for an `n` outside 1 to 500 or an `after` that isn't a cursor. 403
`agent_forbidden` to an agent's token; a delegate's reads it as the user does.

### `GET /api/console/stream?after=<cursor>` (user only)
The same log as it is written, as server-sent events (`text/event-stream`; send the bearer
header, so `fetch`, not `EventSource`):
- `event: lines`, `data: {"lines": [...], "next": <cursor>, "reset": <bool>}`, as `GET
  /api/console`'s: first what follows `after` (with no `after`, the last 200 lines), always one
  event even with no line in it, so a client has its cursor; then each burst of lines as it is
  written, 200 lines an event at most. Keep the newest `next`, and after a dropped connection
  open the stream again with it as `after`: nothing is lost or repeated. `reset: true` as above.
- `event: status`, `data: <the status object above>`: once at the start, then each time it
  changes (the log's size is in it, so at most once a second while lines come).
- A blank line after each event, as on `/api/stream`, and `: ping` after 15 s with nothing to send.

At most 4 are open: a 5th is `503 {"error": "too many consoles open"}`. 400 `bad_request` for an
`after` that isn't a cursor. 403 `agent_forbidden` to an agent's token.

### The page itself (no token)
`GET /` (or `/index.html`) and the page's files (`/app.js`, `/app.css`, `/sw.js`, icons,
`/manifest.webmanifest`), and the A2A Agent Card, `GET /.well-known/agent-card.json` (*A2A*);
anything else is 404. The page comes in the user's theme (`<html
data-theme>`, the `theme-color` meta its background), and the manifest's `theme_color` and
`background_color` are that background too. It comes in the web app's language (`lang`, or under
`auto` the request's `Accept-Language`): `<html lang>` (and `dir="rtl"` for Arabic) and, for a
language other than English, its catalog as data before `</head>`, `<script type="application/json"
id="wb-i18n">{"lang", "catalog", "server"}</script>` (`server`: the catalog's keys the page matches a
server string against); in English the page is as it always was.

Any other `/api/` path wants the token too (401 without it, 403 `agent_forbidden` for an
agent's) and is then `404 {"error": "not found", "code": "not_found"}`; any other method is `501
not_implemented`. Every `POST` takes JSON as above: a bad `Content-Length` is 400 `bad length`,
an unparsable body 400 `bad json`.

## Rows: messages

A **message** (`messages`, `replies`, `message`):
- `id` (`<ms>-<6 hex>`), `ts` (seconds), `text`.
- `from`: `"user"`, `"claude"` (the driver's, whichever driver wrote it: *The driver*), `"notice"`
  (a dialog waits in the terminal: `text` the waiting line,
  `tool`, `kind`: `permission`, `plan`, `question` or `elicitation`, `what?`; no buttons: an ask
  the web may answer is a card in the state's `asks`), or an agent's name
  with `role: "agent"`.
- On a message to the driver: `cid?`, `files?: [{id, name, size, type, path}]`, `about?`, `thread?`
  (the conversation it was sent to), and in the state `received: {id, ts, by, how:
  "now"|"into"|"queued", thread?} | null`, `expired?`, `withdrawn?: <time>` (the user took it back:
  `POST /api/withdraw`) (`into`: an
  agent's message read into a turn it may not have opened: answer it with `--to`; `queued`: held
  for the running turn, `now` once it ends, an agent's `into`).
- On the driver's reply: `re?: [message ids]` (what it answers: `wb chat reply --to`, else the
  messages that opened that turn or the user's delivered into it, the user's alone when the
  user's are among them; from another session than the listening one, of either driver, none:
  it is the user's; from any session, the messages sent to its own conversation that its turn
  took), `driver?: {tool, model?, effort?}` (which driver wrote it: *The driver*),
  `to?: ["user" | agent names]` (whose those messages are, or `"user"` for a question to the
  user, `wb chat reply --to user`; absent means the user's), `shots?`, `audio?` (a shortlist of
  takes: `{batch, clips: [{n, name, line}]}`), `images?` (a shortlist of images: `{batch, clips:
  [{n, name, line, w, h}]}`, `w` and `h` measured from the bytes), `auto?: true`
  (a row its host posted, not a reply the driver wrote: the turn's own answer, which the mod posted
  when a turn that had the message ended with no reply to it, at most 4,000 characters, the whole
  in the terminal; or a mirror or a note, below), `note?: "driver" | "mode"` (with `auto`: a change of the
  driver's model or effort said in its conversation, `POST /api/driver`, or of its permission
  mode, `POST /api/mode`; either answers nobody: no push, no `GET /api/wait` returns it, it ends
  no turn's debt, keeps no turn's answer from the mirror and makes no conversation the most
  recently active), `mirror?: true` and `turn?`
  (workbench 2.6.3, with the user's mirror on: a turn's final answer in the terminal, posted by
  its host at the turn's end, `auto` too, `to: ["user"]`, anything key-shaped replaced; never a
  reply: it is no push, no `GET /api/wait` returns it, and no agent's view has it), `claude_pid?`
  (the Claude Code process that wrote it, on every row Claude Code writes: a reply, a screenshot, a listen),
  and on a `wb chat reply` from Claude Code `session?`, `claude_start?`, `claude_machine?` beside
  it (the Claude Code session that wrote it, so the user's answer goes back to that session),
  `turn_by?` (on the listening session's reply: whose turn's end makes a wait on it `done`),
  `handed?` (on the reply to a turn stopped for a terminal: what was sent meanwhile, which waits
  for that terminal or the driver's next turn; a wait on one of those is not done by it); on a
  row an OpenCode session wrote, `driver: {tool: "opencode", model?, effort?}` (`effort` its
  variant) and `opencode_session?`
  (that session's id, for the plugin's check that a turn still owes the user an answer), never
  `session` or `claude_*`. A notice from OpenCode says `OpenCode is waiting for you in the
  terminal.` and carries `driver: {tool: "opencode"}`.
- `kind?: "error"` (2026-12-05): the turn that held the message failed on its host (a usage or rate
  limit, an outage, a refused key), and nothing more comes of it; for a sandboxed conversation's turn
  that couldn't run, `code` is one of the `profile_*` codes (*Sandboxed conversations*), or
  `usage_limit` for an API model at the user's day cap. Addressed as the turn's answer
  would be (`re`, `to`, `thread`), `auto: true`, with `code` (the host's own word: Claude Code's
  `rate_limit`, `usage_limit` (a rate-limit window full), `overloaded`, `server_error`,
  `authentication_failed`, `billing_error`, `invalid_request`, `model_not_found`,
  `max_output_tokens`, `unknown`, …; OpenCode's errors are read into the same words), `text` (the
  host's one line, at most 500 characters), `resets_at?` (epoch seconds when the limit resets) and
  `retry`: `manual` (the message is settled: send it again, after `resets_at` if given) or `auto`
  (the host runs it again by itself: its real answer follows as a second reply). Show it as an
  error and stop waiting; `GET /api/usage`'s `limits` warn before one comes. A message that
  reached a Claude Code turn after its last request began was never read by it: the next turn
  answers it, and it gets no error row from the failed one.
- `thread?` (workbench 2.6.3): the orchestrator conversation a driver's row, a notice or a receipt
  (`received.thread`) came from: `claude:<session id>` (a Claude Code process's conversation, its
  first session's id), `opencode:<root session id>`, or `agy:<conversation_id>`. Served only while two or more conversations
  can take a message; with one or none, every answer reads as before (the GPU-only guarantee).
  A row without it is the default conversation's. On a message to the driver it is its address
  (`POST /api/send`'s `thread`), always served: only that conversation's session takes it, and a
  plain reply from that session answers it (`re`), whether or not it listens.

## The stream's events

- `event: state`, `data: <the whole state, as GET /api/state>`: first, on every connection (so a
  reconnect is a resync).
- `event: patch`, `data: {...}`: what changed since: `messages` as `{put: [rows new or
  changed], drop: [ids gone]}` (only when it changed), every other field of the state whole,
  and `now`. Merge rows by `id`. A field the state no longer has comes once as `null` (2026-12-05):
  `asks` when the user turns the web's answers off, `threads` when one conversation is left, and so
  on; a field absent from a patch is unchanged.
- A blank line (an empty event: nothing to read) 50 ms after each event, on its own, so a browser
  that holds a body's last bytes until more come (WebKit, past 8 KB) hands the event over.
- `event: changed`, `data: {"topics": ["settings", "stats", ...]}`: the web app's views whose data
  changed since (`settings`, `studio`, `stats`, `connect`: a `wb route`, a note, a task accepted, a
  token made), after that moment's patch. Read that view's endpoint again (`/api/settings`,
  `/api/settings?group=studio`, `/api/stats`, `/api/connect`). Never on the first event, which a
  client follows by reading what it shows, and never to an agent's token. A client may ignore it.
- `event: driver`, `data: {"thread": <id or null>, "driver": {"tool", "model", "effort"}}`
  (`thread` the conversation it resolved to, as `GET /api/driver`'s with nothing named): the
  model and effort of the conversation this caller reaches with nothing named (its token's one
  repository's, else the listening one's; a token scoped to several gets none, as it reaches no
  conversation without naming one) changed: a setting (`POST /api/driver`), or what its host
  reports running. Also on connect, right after the first `state` (2026-12-05: before, only on a
  change), and to an agent's token too.
- `event: usage`, `data: <GET /api/usage's answer>` and `event: activity`, `data: <GET
  /api/activity's answer>` (2026-12-05), for the same conversation as `event: driver`: each time it
  changes (its host's report after a turn; its state line), and on connect right after the first
  `state`, to an agent's token too. Activity says `state: "idle"`, `line: ""` at a turn's end. When
  the conversation they reported is no longer reached (its terminal quit, workbench mode left), each
  comes once more for that `thread` with nothing in it: activity idle with `since: null`, usage's
  `context` and `limits` `null`, the driver's `tool`, `model` and `effort` `null`. Then none comes
  until the caller reaches a conversation again.
- `: ping` (a comment) after 15 s with nothing to send.

A patch comes when the thread, the listener or the driver's state changes, and when an open task's
status does (its phase, or the step it is on: each `tasks` row's `updated_at`), within a moment;
also when a file the state reads does (the theme, a run's progress, the week's spend).

## Versions

`api` in `/api/state` and `/api/health` is this API's version. A change that breaks a client
bumps it; adding a field or an endpoint doesn't (the admin endpoints, `/api/settings`,
`/api/stats` and `/api/top`, came in 2.0 under version 1).
- **1** (2026-11-23): agent tokens, `/api/health`, `/api/wait`, `role`/`re`/`to` on rows, an
  agent's view of its own conversation. Before 2.0 shipped, the user's dialog cards and their
  endpoints left it (#1350): the driver's dialogs are answered in the terminal. Added since, in
  the same version (workbench 2.1): the `/api/v1/` paths, `code` on every error (`error` kept as
  the text), a revoked token's own code, `410 expired` from `/api/wait`, and `Idempotency-Key`;
  (workbench 2.2) `driver` on `/api/health`, the listener and each reply (*The driver*);
  `/api/phone-qr.svg` came in 2.2 and went with #1616 (the web app listens on localhost only);
  (workbench 2.3) the user's state's `savings`, with its score, became `spend` (#1618: what the tasks
  spent, never a saving); only the user's token ever saw it; (workbench 2.6.3) `thread` on rows and
  receipts, `repo` and `thread` on `tasks` and the task sheet, and the state's `threads`, only with
  two or more live conversations (or one wb runs headless), and `POST /api/thread`; then `POST /api/send`'s `thread` (a
  message sent to one conversation), `POST /api/withdraw` and a row's `withdrawn`; `GET` and `POST
  /api/thread/new` and the state's `new_chat` (#1713); the state's `asks` and `POST /api/ask`
  (#1708, #1712: the driver's prompts, answered here while the user has that on); a token's
  `repos` and lent conversations (#1709); the delegate's token, `GET /api/connect`, `POST
  /api/tokens` and *A2A* (#1724); the page's session in place of a kept token, and `GET
  /api/install` (#1707); `GET /api/thread/state` and a send's `attach`, `say` and `thread_state`
  (#1748); `POST /api/interrupt` and `wb chat interrupt` (2026-12-05: stop a conversation's running
  turn; an older Workbench answers `404 not_found`, or an agent's token `403 agent_forbidden`); `GET`
  and `POST /api/driver`, the stream's `event: driver` and `effort` on a `driver` (2026-12-05);
  `POST /api/compact`, `GET /api/usage`, `GET /api/activity`, `GET` and `POST /api/mode`, the
  stream's `event: usage` and `event: activity` (2026-12-05: an older Workbench answers `404
  not_found`, or an agent's token `403 agent_forbidden`), and `POST /api/active {away}` (an older
  Workbench answers `400 bad_request`, `active is {}`); error rows, `kind:
  "error"` with `code`, `retry` and `resets_at` (2026-12-05: an older Workbench posts nothing for a
  failed turn, and its waits run to their timeout); (workbench 2.6.5) `GET /api/console` and `GET
  /api/console/stream` (2026-12-06: an older Workbench answers `404 not_found`, or an agent's token
  `403 agent_forbidden`), and `403 forbidden` to a delegate's token for the Console's stop, start
  and update on `POST /api/settings`; sandboxed conversations (2026-12-07): `profile` on `POST
  /api/thread/new`, `profiles` on its `GET`, the `profiles=1` flag, `profile` on `threads` rows and
  a conversation's state, and the `profile_*` codes (an older Workbench answers a `profile` with
  `400 bad_request`, and its `GET /api/thread/new` has no `profiles`).
