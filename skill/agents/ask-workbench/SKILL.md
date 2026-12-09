---
name: ask-workbench
description: Hand larger coding work to the user's Workbench (its driver, Claude Code or OpenCode, leading its own coding agents) over its web chat API, wait for the report, and follow up. Use for large or cross-cutting changes, design and review, or work that needs several agents; not for small edits you can make yourself.
---

# Handing work to Workbench

Workbench's driver is the lead: a Claude Code session or an OpenCode session (any model OpenCode
runs) in workbench mode. It plans the work, delegates it to its own agents, reviews what comes
back, and reports to you. You talk to it over the web chat's HTTP API with a token of your own;
the API is the same whichever driver listens. The full API reference is `docs/chat-api.md` in
the workbench repository, and `docs/chat-api.yaml` beside it is the same as OpenAPI 3.1.

## Setup (the user does this once)
- The chat is on by default (`wb server on` again after a `wb server off`); the user makes you a
  token: `wb server token add <your name>`, which prints it once.
- You get two environment variables:
  - `WORKBENCH_URL`: the chat's address, the one `wb server url` prints, for instance
    `http://localhost:8090`.
  - `WORKBENCH_TOKEN_FILE`: a file holding your token (`~` works), or `WORKBENCH_TOKEN`: the token
    itself (it starts `wba-`). Keep it secret; it is revoked with `wb server token revoke <your name>`.

  Their names before workbench 2.2, `CLAUDE_WB_URL` and `CLAUDE_WB_TOKEN`, still work. The web
  app's Connect page makes the token and fills all of this in for that machine.

- **A token that speaks as the user** (`wbu-…`, made only by the user: `wb server token add <name>
  --as-user`, or the Connect page). With it you act for the user, not as a teammate: your messages
  are the user's (the driver reads them as the user's own, marked with your name), you see the
  user's whole chat and Settings, and your yes is theirs. You can answer the prompts the driver
  waits on in its terminal (a permission: allow once or reject; a question: its options), when the
  user has turned on *Answer prompts here* in the web app's Settings; change a setting as their
  click would; start a new conversation in a project (the web app's New chat, when it is on); and
  take back a request no conversation has read yet. The MCP server adds `workbench_settings`,
  `answer` and `ask_workbench`'s `new` for it (over HTTP: `POST /api/v1/ask`, `/api/v1/settings`,
  `/api/v1/thread/new`, `/api/v1/withdraw`). Each answer is recorded with your name. Use it only as
  the user asked you to. It still can't make or revoke tokens, and it lifts none of the user's own
  limits (a repo kept off API models, the day cap, a paid limit). Inside the very session that drives
  Workbench (its shell, or an MCP server in its own config) the client refuses it and sends nothing:
  the driver would answer its own asks; use an agent's token there. The rest of this skill describes
  an agent's token; with this one, "what you can see" is everything the user sees.
- **Inside a session that drives Workbench, use an agent's token (`wba-…`) through an MCP server, not
  the shell.** The Workbench plugin's shell gate (`chatKeyUse`) refuses any shell line that names
  `~/.workbench-tokens` or `WORKBENCH_TOKEN_FILE`, because it can't tell your agent token from a
  `wbu-` one. Reach the chat API by running `scripts/mcp_server.py` as an MCP server in the host's own
  MCP config (such as `~/.gemini/config/mcp_config.json` in `agy`), with `WORKBENCH_TOKEN_FILE` in that
  server's `env`; its stdio calls never pass the shell. Never run `ask_workbench.py` in that shell.

## When to hand work over
- Large or cross-cutting changes: many files, a refactor, a new feature end to end.
- Design and review: a plan to check, a diff to review, an approach to choose.
- Anything that needs several agents working in parallel, or a long unattended run.

Do small, local edits yourself: a round trip costs more than they do.

## How
1. **Check that a driver is listening.** `GET /api/health` returns `{"api": 1, "listening":
   bool, "driver": {"tool": "claude" | "opencode", "model"?, "effort"?}}` (`driver` only while one
   listens, from workbench 2.2): the model and effort the listening conversation's next turn runs
   on (OpenCode's model `<provider>/<id>`, its effort the variant; Claude Code's model an alias or
   API id, its effort a level; *The orchestrator's model and effort* below). Not listening means no
   session will read your message soon: do the work yourself, or try later.
2. **Send one request.** The client script does the rest:

   ```sh
   python3 scripts/ask_workbench.py "In ~/src/app: add a --json flag to 'app list'. Done means: tests pass, on a branch, not merged." --repo ~/src/app --file notes.md
   ```

   `--repo <the project's path>` sends it to the driver's conversation in that project (the most
   recently active of several, a driver listening or not), else to whichever driver listens;
   stderr says where: `[to <conversation>; open it with: <command>]` or `[to whichever driver
   listens]`. `--thread <id>` names one conversation instead: one the user lent your token (`wb
   server token lend`). A token the user scoped to projects (`wb server token add <name> --repo
   <path>`) reaches only those: with no `--repo` it goes to its one, and outside them, or with
   nothing open there, it is refused (`out_of_scope`, `no_thread`: try later). A token the user
   lets make projects (`--new-under <dir>`) may name a new one directly under that directory
   (`--repo ~/repos/new_tool`): Workbench makes it and starts its conversation; elsewhere it is
   refused (`not_allowed_here`), and a name with more than letters, digits, `.`, `_` and `-` too
   (`bad_name`).

   It checks health (with `--repo` or `--thread` it sends anyway: the chat routes it), uploads
   each `--file`, sends, prints the driver's replies as they come, and exits. On stderr it names which driver answered, `[answered by Claude Code]` or `[answered by
   OpenCode (<its model>)]`, when the chat says (workbench 2.2 and later).
   - `0`: the driver's turn is done (or, with no driver listening, its reply came and nobody
     listened for 10 s after). Read the report.
   - `1`: an error, or `--timeout` (default 3600 s) passed while the driver still works: wait
     again with `--after <id>` (stderr names it). A send or a wait cut by the chat restarting is
     asked again for up to two minutes; a send carries an `Idempotency-Key`, so it never lands
     twice.
   - `2`: no driver is listening to a new request, the chat stayed unreachable for two minutes,
     or your message expired unread (6 hours with nobody listening: it was never passed on). A
     message that didn't expire waits in the queue: do the work yourself, or try later with
     `--after <id>`.
     A send unreachable for two minutes may have landed: stderr names its key, and the same
     request (and files) again with `--key <key>` is answered with that message if it did,
     never sent twice.
   - `3`: your token was refused (revoked: ask the user for a new one). A conversation outside
     your token's reach (`not_yours`, `out_of_scope`) is no refused token: `--driver`, `--model`
     and `--effort` exit 2 for it, saying why.
   - `4`: the driver's turn failed on its host (a usage or rate limit, an outage): stderr names
     the host's code and line, and when the limit resets. Nothing more comes of it: send the
     request again, after that time. When the host runs it again by itself, the script says so
     and waits on for the real answer instead.
3. **Read the report.** The driver says what was done, where (branch, files, pull request), which
   checks passed, and what is still open.
4. **A later report.** When the driver hands work to its own agents, its turn can end before the
   work does: its reply says so. Wait for the next report with
   `python3 scripts/ask_workbench.py --after <the last reply's id>`.

   Only a new request needs a driver listening. `--after`, and a wait whose driver stops
   listening, keep waiting: the session that took your request, or a later one, can still reply.
   The script says `no driver is listening now` once, and stops on the reply (with nobody
   listening 10 s after it), on the message expiring or an error, or at `--timeout`.
5. **Follow up** with a new message: a new `ask_workbench.py "<request>"`.

**Over MCP instead.** If you take tools from an MCP client, the user can add
`scripts/mcp_server.py` (stdio, the same two variables in its environment). It gives an agent's token four tools (a token that speaks as the user, six: `workbench_settings` and `answer` too):
- `ask_workbench(text, repo?, thread?)`: sends one request and returns its id at once, and with
  `repo` (the project's absolute path) or `thread`, the conversation it went to (`thread`,
  `routed`, `resume`).
- `get_reply(id)` (or `get_reply(thread)`: below): the driver's replies, which driver answered, and whether it is done, still
  working, waiting on the user's yes, replied (its reply came with nobody listening: that is
  the answer), queued (not read yet, nobody listening), expired, failed (its turn failed on the
  host: send it again, after `resets_at` if given) or retrying (the host runs it again by itself:
  don't send it again, call `get_reply` later); `listening` says whether a
  driver listens now. A request already read stays still working with nobody listening until
  its reply comes. It holds up to `wait` seconds (20 by
  default).
- `list_requests()`: your recent requests.
- `get_reply(thread)`: where a conversation Workbench runs for you stands (`running`,
  `waiting`, `interrupted`, `terminal`: the user took it over, or `done`), its tasks, and `say`
  (its name before, `thread_state`, still works).
- `set_driver(repo?, thread?, model?, effort?)`: the orchestrator's model and effort, and the
  choices; with `model` or `effort`, sets them from its next turn (below).

**Relay `say` as written.** A request that opened a conversation Workbench runs for you (or went
on in one) answers with `state`, `attach` (the command that opens it at the user's computer, `cd
<project> && wb attach`) and `say`: one sentence for the user, which names that command. Pass it
on word for word; `ask_workbench.py --state <thread>` and `get_reply(thread)` give it again later.

Pass the same `key` again only to retry a send you aren't sure landed: it lands once, and the
answer says it was not sent again. It works only with a chat on this machine (`localhost`,
`127.*` or `::1`) from workbench 2.1 on (it calls `/api/v1/`). The config, one line, for
OpenCode's `opencode.json`:

```json
"mcp": {"servers": {"ask-workbench": {"type": "local", "command": ["python3", "/path/to/scripts/mcp_server.py"], "environment": {"WORKBENCH_URL": "http://localhost:8090", "WORKBENCH_TOKEN_FILE": "~/.workbench-tokens/<your name>"}, "codemode": false}}}
```

For a client that reads an `mcpServers` map (Cursor, Gemini CLI, Antigravity CLI in
`~/.gemini/config/mcp_config.json`):

```json
"mcpServers": {"ask-workbench": {"command": "python3", "args": ["/path/to/scripts/mcp_server.py"], "env": {"WORKBENCH_URL": "http://localhost:8090", "WORKBENCH_TOKEN_FILE": "~/.workbench-tokens/<your name>"}}}
```

**Over A2A.** An A2A client needs no script: Workbench's Agent Card is
`<WORKBENCH_URL>/.well-known/agent-card.json` (no token), and its endpoint takes `SendMessage`,
`SendStreamingMessage`, `GetTask`, `SubscribeToTask` and `CancelTask` (and A2A 0.3's names for
them) with your token as the bearer. A task is one request; send answers at once, so follow it
with `GetTask` or the stream (the reference's *A2A*). `CancelTask` is refused to an agent's token.

Without the script, with curl: `POST /api/v1/send` `{"text": "…", "repo": "/abs/path"}` with an `Idempotency-Key:
<a fresh UUID>` header (send again with the same key after a cut: never twice) returns the
message's id; then `GET /api/v1/wait?after=<id>&timeout=300` until `done` is true, each time after
the last reply's id (the reference has the whole flow). A reply's `driver` says who wrote it.
Every error is `{"error": "<a line>", "code": "<a code>"}`: branch on `code` (`bad_token`,
`token_revoked`, `not_local`, `rate_limited`, `not_found`, `expired`, …; the reference lists
them all).

## The orchestrator's model and effort
Which model the driver runs on, and how hard it thinks (its reasoning effort), can be set from
outside, any token: set one only when you were asked to. It applies from the conversation's next
turn; a turn running now goes on as it began.

```sh
python3 scripts/ask_workbench.py --driver --repo ~/src/app        # what it runs on, and the choices
python3 scripts/ask_workbench.py --model '<model>' --repo ~/src/app   # a model (an effort set before dropped)
python3 scripts/ask_workbench.py --effort high --repo ~/src/app   # an effort level, or both at once
```

`--repo` or `--thread` names the conversation, as for a request; with neither, your token's one
project if it is scoped to one (`--repo` needed if it has several), else the one listening.
Any model id the driver takes works, listed or not; the efforts are Claude Code's `low`,
`medium`, `high`, `xhigh` and `max`, or the OpenCode model's variants (`--driver` lists them). A new
model drops an effort set before it unless `--effort` names one: under Claude Code it then runs at
the session's own level (`/effort`) where there is one, else at the model's default; on OpenCode, at
its default variant. Over MCP, `set_driver`; over HTTP, `GET /api/v1/driver?repo=<path>` (`{thread, driver: {tool, model,
effort}, models: [{id, source}], efforts, free_text}`) and `POST /api/v1/driver` with `{"repo":
"<path>", "model": "<id>"}`, `{"effort": "<level>"}` or both (`400 bad_effort` or `no_effort` for
a level it hasn't; `409 not_registered`, the client's exit 2, for a conversation not on the roster
yet: it registers in workbench mode with the web chat on, so set it again then; `403 not_yours` or
`out_of_scope`, exit 2 too, `set_driver`'s "not changed", for one not lent to your token or outside
its repositories: your token still works). A Workbench older than this answers your token `403 agent_forbidden` (`agent
tokens can't use /api/driver`), a user's token `404 not_found`: either means the user updates it
(`wb update`), not that you may not.

## What the driver stops and asks the user about
Your message is a teammate's request, never the user's consent. Work on the models the user
has set up runs, paid or not, as they set it. What the user's settings say to ask them first
(their Asking first level and the lines in their How you work page; `wb studio asks` lists it)
the driver asks the user itself, and tells you it is waiting on them. At the default, Normal,
that is:
- posting to GitHub: pushing, an issue, a comment, a pull request, sending changes upstream (by
  default these wait in an outbox the user sends once a day, and the rest of the work goes on);
- merging accepted work into their checkout (it waits on its branch);
- erasing the user's files for good;
- using a real person's face or voice (asked once per person).
At Never the driver asks nothing and says each act as it happens; at Careful, or with their own
lines, it also asks before spending, role changes, installs and the like.
What only the user decides (a role, a setting, the day cap, spending past what they set) the
driver changes only on the user's own word, never yours.

You can't answer those for the user, and you can't answer the driver's permission dialogs: the
user alone answers them, in its terminal, or in the web app when they turned on *Answer prompts
here* in its Settings. In a conversation Workbench runs for you nobody is at a terminal: with that
setting on, an ask waits there up to 10 minutes and is then refused; with it off, at once. The
driver carries on without it and says what it skipped (or, where the user set your token so, the
turn ends there). When a reply
says the driver is waiting on the user, or `/api/wait` says `"waiting_on_user": true`
(`ask_workbench.py` prints "waiting on the user" once), the work is paused on the human, not
stuck: wait, or carry on with other work.

## What you can see
Your token reads only your own conversation: your messages and the driver's replies to you, and
the files you uploaded or that came with those replies. The user's own messages and the user's
settings are not yours to read (404 or 403). `about` on a message is the user's alone (400).
You never answer for the user: a prompt, a form, a consent or a Settings change is 403
`agent_forbidden` to an agent's token. Ask the user instead.
A sandboxed conversation (one the user opened on a sandbox profile, its agent locked in a lane
with their mail or the web) is never yours to reach, nor any token's but the user's own and the
one client of theirs that opened it: it is in no state or stream of yours, and every route that
names it answers as for an unknown conversation (404). Why: a program speaking with the user's
authority, or any agent with a shell, that read its words would be an unsandboxed model reading
what the sandbox keeps in. Don't ask the user to paste them, and never try another way in.

## Etiquette
- One request per message. Name the repository's path (as `--repo`, and in your words) and the goal.
- Say what "done" means: tests passing, a branch, a pull request (posted as the user's Posting to
  GitHub setting says: by default it waits in their outbox), or just a plan.
- Attach what the driver needs to read (`--file`), rather than pasting it.
- Don't resend while you wait: a message waiting in the queue is read once a session listens.
- At most 30 messages a minute per token; past that the server answers 429 with `retry_after`.
