"""Claude Code headless as a sandbox engine (#1895, 2026-12-07): a sandboxed agent on the user's
Claude Code subscription, not only on OpenCode with an API key.

The gap (#1895): every sandboxed turn ran through OpenCode, so a Claude model there meant
OpenCode's `anthropic` provider and a pay-as-you-go key, and the mail role on Sonnet failed with
"out of credit" for an owner who has a subscription. Probed on Claude Code 2.1.332 the same day:
`claude -p` confines itself with its own flags (`--tools ""`, `--strict-mcp-config` with one
server, `--allowedTools`, `--setting-sources ""`), sends every request to ANTHROPIC_BASE_URL as
`POST /v1/messages?beta=true` with `Authorization: Bearer <token>` and the OAuth beta, and starts
with an empty CLAUDE_CONFIG_DIR and a dummy CLAUDE_CODE_OAUTH_TOKEN. So the keyhole holds the real
token and swaps the bearer in, as it does an API key: the lane never holds it.

- **The route.** A role's API model `claude-code/<a full Claude model id>` (PROVIDER: reserved, not
  OpenCode's catalog; models.lookup answers it here, `model`). A full id, never an alias: Claude
  Code maps `sonnet` to whatever its version likes, and every request must name the one model the
  keyhole allows, so MODEL_VARS all name it. It runs only a sandbox profile's turns (the door and
  a sandboxed conversation), never a coding task (cli.pick_model refuses one).
- **The credential.** `wb setup --claude-code` (setup) runs `claude setup-token` under a pty, the
  user signing in in the browser; the token it prints is masked on the way to the terminal and
  stored 0600 at ~/.config/workbench/claude-code.token (token_path), never shown. The keyhole reads
  it there, or from the runner's own CLAUDE_CODE_OAUTH_TOKEN (key). Workbench never reads or
  refreshes Claude Code's own credential store (~/.claude/.credentials.json, the macOS keychain).
- **The turn** (sandbox._claude): one `claude -p` (argv) in the profile's lane, network namespace
  and bridges, the keyhole's port its one way out, its environment made from nothing
  (environment), the profile's one server through mcp_shim in a --mcp-config file (write_mcp).
- **Money.** A subscription isn't dollars: meter.PLAN_PROVIDERS names PROVIDER, so its requests
  book tokens with no dollars (spend-api.jsonl `plan`) and never meet the day cap; Claude Code's
  own `total_cost_usd` is kept as `estimate_usd`, an estimate at API prices.

Nothing of it in the console log but names, ids, counts and paths: never the token, a prompt or
an answer.
"""
from __future__ import annotations

import json
import os
import re
import select
import shutil
import sys
import uuid
from pathlib import Path

# console only in setup(): models imports this module, and a tab completion through models must
# never load the log (tests.test_console_corea's Completion; CI, 2026-12-07)
from . import store

SRC = "claude-code"
PROVIDER = "claude-code"
PREFIX = PROVIDER + "/"
# A full model id (`claude-<family>-<version>…`), never an alias (`sonnet`, `opus`, `default`):
# the family and a digit at least, the characters Anthropic's ids use
NAME_RE = re.compile(r"claude-[a-z0-9][a-z0-9.-]*")
UPSTREAM = "https://api.anthropic.com/v1"
PATHS = ("/messages", "/messages/count_tokens")  # under UPSTREAM's /v1: what Claude Code posts
QUERIES = ("", "beta=true")                       # and its one query (2.1.332: `?beta=true`)
LABEL = "Anthropic, through your Claude Code subscription (API)"  # models.provider_name drops " (API)"
# What the turn's planning reads (models' status needs a window): Claude Code sizes its own
# context, so these only keep wb's checks from refusing it
LIMIT = {"context": 200_000, "output": 32_000}
TOKEN_FILE = "claude-code.token"
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
TOKEN_RE = re.compile(r"sk-ant-oat[A-Za-z0-9_-]{20,}")
SETUP = "wb setup --claude-code"
NOT_INSTALLED = "Claude Code isn't installed here (no `claude` on PATH)"
NO_TOKEN = "no Claude Code subscription token is stored"
# Both ways out, whichever orchestrator asked (the owner's parity rule, 2026-12-07): the engine
# never depends on who started the turn, only on `claude` and the token being here
FIX = (f"install Claude Code and run `{SETUP}` in a terminal, or put the role on an API or GPU model "
       "(wb route <role>)")
# Every variable Claude Code 2.1.332 reads a model from (its binary's strings; the four DEFAULT_*
# checked through a logging proxy, 2026-12-07): each names the pinned id, so no request of the
# turn names another model, which the keyhole would refuse
MODEL_VARS = ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
              "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
              "CLAUDE_CODE_SUBAGENT_MODEL")
# No updater, telemetry, error reports or other traffic: the lane reaches none of it anyway, and
# each would be a request waiting on a host it can't reach
QUIET = {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_AUTOUPDATER": "1",
         "DISABLE_TELEMETRY": "1", "DISABLE_ERROR_REPORTING": "1"}
THINKING_OFF = {"CLAUDE_CODE_DISABLE_THINKING": "1"}  # the request then carries no `thinking` (probed)
MCP_FILE = "claude-mcp.json"   # the --mcp-config, in the backing task's rules directory (read, never written)
CONFIG = "claude"              # CLAUDE_CONFIG_DIR: under the home's state/, kept across turns (--resume)
LOG = "claude.log"             # the run's stderr, under the backing task (lane.py's refusal is read there)
# The door's repair round (runner.SCHEMA_FIX's, in the words of the tool Claude Code offers for
# --json-schema: there is no submit_result here)
SCHEMA_FIX = ("rejected: {errors}. Resend the whole object with the StructuredOutput tool, nothing after it.")
SESSIONS = uuid.UUID("6f1b5e0a-3c55-4a4e-9a51-1895c1a5de00")  # session ids: uuid5 of wb's own
MASK = b"[the token: wb stores it and never shows it]"
PTY_COLUMNS = 400              # wide, so a token is never wrapped across lines on its way out


def is_id(model_id) -> bool:
    """Whether ``model_id`` is a `claude-code/<full id>` route: a name of NAME_RE's with a digit."""
    if not isinstance(model_id, str) or not model_id.startswith(PREFIX):
        return False
    name = model_id[len(PREFIX):]
    return bool(NAME_RE.fullmatch(name)) and any(ch.isdigit() for ch in name)


def is_model(m) -> bool:
    """Whether model ``m`` (a models.Model) runs on the subscription through Claude Code."""
    return getattr(m, "provider", None) == PROVIDER


def model(model_id: str):
    """The models.Model of route ``model_id`` (is_id's), or None: an API model of PROVIDER whose
    name at its server is the id itself, its key the subscription's token (key)."""
    if not is_id(model_id):
        return None
    from . import models
    name = model_id[len(PREFIX):]
    return models.Model(id=model_id, provider=PROVIDER, name=name, base_url=UPSTREAM, engine="api",
                        label=LABEL, kind="api", key="subscription",
                        config={"limit": dict(LIMIT), "tool_call": True})


def program() -> str | None:
    """The `claude` a turn runs: the first on this process's PATH (a symlink to its versioned
    binary in a native install; the lane reads the real file, context._run_roots)."""
    return shutil.which("claude")


def token_path() -> Path:
    return Path.home() / ".config" / "workbench" / TOKEN_FILE


def _env_token() -> str:
    raw = (os.environ.get(TOKEN_ENV) or "").strip()
    return raw if TOKEN_RE.fullmatch(raw) else ""


def has_token() -> bool:
    """Whether a token is there to hold: the file (a regular file, not empty), or the variable.
    Never read for this: a listing asks it."""
    try:
        p = token_path()
        return (p.is_file() and not p.is_symlink() and p.stat().st_size > 0) or bool(_env_token())
    except OSError:
        return bool(_env_token())


def missing() -> str:
    """Why a claude-code route can't run here, or "": `claude` not installed, no token, or both,
    each said, with both ways out (FIX). Nothing of the orchestrator: an OpenCode one, the web
    app or wb sandbox-run gets the engine exactly as Claude Code does (no CLAUDECODE check)."""
    gaps = [why for why, gone in ((NOT_INSTALLED, not program()), (NO_TOKEN, not has_token())) if gone]
    return f"{' and '.join(gaps)}: {FIX}" if gaps else ""


def key():
    """The subscription's token as a keyhole.Key (registered with the console's scrubber the
    moment it is made): token_path's first line, else the runner's own CLAUDE_CODE_OAUTH_TOKEN.
    KeyholeError naming SETUP when there is none, or what is there isn't a token."""
    from . import keyhole
    p, source = token_path(), ""
    try:
        value = "" if p.is_symlink() else p.read_text(encoding="utf-8").strip().split("\n")[0].strip()
    except (OSError, UnicodeDecodeError):
        value = ""
    if not value and (value := _env_token()):
        source = f"${TOKEN_ENV}"
    if not value:
        raise keyhole.KeyholeError(f"{NO_TOKEN}: {FIX}")
    if not keyhole.KEY_CHARS.fullmatch(value):
        raise keyhole.KeyholeError(f"the Claude Code token in {p} isn't one (run `{SETUP}` in a terminal again)")
    return keyhole.Key(PROVIDER, value, source=source)


def store_token(value: str) -> Path:
    """``value`` written to token_path, 0600 from its first byte (a temporary file made so, then
    renamed), its directory 0700 when made here."""
    p = token_path()
    p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = p.with_name(f".{TOKEN_FILE}.{os.getpid()}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(value + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return p


# ---- wb setup --claude-code ------------------------------------------------------------------------
def _terminal() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _write(data: bytes) -> None:
    out = sys.stdout
    if hasattr(out, "buffer"):
        out.buffer.write(data)
    else:  # a test's StringIO
        out.write(data.decode(errors="replace"))
    out.flush()


def _masked(buf: bytes, final: bool = False) -> tuple[bytes, bytes]:
    """(what may be shown now, what is held for the next read): every token masked, and a token,
    or the start of its prefix, that runs to the end of ``buf`` held back until it ends, so no
    part of one is ever shown however the pty cuts the output."""
    keep = b""
    if not final:
        if m := re.search(rb"sk-ant-oat[A-Za-z0-9_-]*\Z", buf):
            buf, keep = buf[:m.start()], buf[m.start():]
        else:
            head = b"sk-ant-oat"
            for k in range(min(len(head) - 1, len(buf)), 0, -1):
                if head.startswith(buf[-k:]):
                    buf, keep = buf[:-k], buf[-k:]
                    break
    return re.sub(rb"sk-ant-oat[A-Za-z0-9_-]*", MASK, buf), keep


ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")


def _pty_run(argv: list[str], stdin_fd: int = 0) -> tuple[str | None, int]:
    """``argv`` under a pty, the user's keys passed to it and its output shown, every token
    masked (_masked); (the last token it printed, or None; its exit status)."""
    import fcntl
    import pty
    import struct
    import termios
    import tty
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", TOKEN_ENV)}
    pid, fd = pty.fork()
    if pid == 0:  # the child: claude setup-token on the pty
        try:
            os.execvpe(argv[0], argv, env)
        finally:
            os._exit(127)
    try:
        fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", 50, PTY_COLUMNS, 0, 0))
    except OSError:
        pass
    raw = os.isatty(stdin_fd)
    old = termios.tcgetattr(stdin_fd) if raw else None
    seen, held, watch = b"", b"", [fd, stdin_fd]
    try:
        if raw:
            tty.setraw(stdin_fd)
        while True:
            ready = select.select(watch, [], [])[0]
            if fd in ready:
                try:
                    data = os.read(fd, 4096)
                except OSError:  # EIO: the child closed the pty
                    data = b""
                if not data:
                    break
                seen = (seen + data)[-(1 << 20):]
                shown, held = _masked(held + data)
                _write(shown)
            if stdin_fd in ready:
                data = os.read(stdin_fd, 1024)
                if data:
                    os.write(fd, data)
                else:
                    watch = [fd]  # stdin ended: the pty's output still read to its end
        _write(_masked(held, final=True)[0])
    finally:
        if old is not None:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old)
        os.close(fd)
    _, status = os.waitpid(pid, 0)
    found = TOKEN_RE.findall(ANSI.sub("", seen.decode(errors="replace")))
    return (found[-1] if found else None), os.waitstatus_to_exitcode(status)


def setup(stdin_fd: int = 0) -> int:
    """`wb setup --claude-code`: `claude setup-token` in the user's terminal, the token kept 0600
    (store_token) and never shown, nor said in a log. Exit 3 without Claude Code, 2 outside a
    terminal (the browser sign-in needs the user), 1 when no token came back."""
    from . import console
    prog = program()
    if not prog:
        print(f"wb setup --claude-code: {NOT_INSTALLED}: install Claude Code first", file=sys.stderr)
        return 3
    if not _terminal():
        print("wb setup --claude-code signs you in to Claude in your browser: run it in your own terminal",
              file=sys.stderr)
        return 2
    print("wb setup --claude-code: running `claude setup-token`; sign in in your browser. Workbench keeps "
          "the token it prints and never shows it.", flush=True)
    value, code = _pty_run([prog, "setup-token"], stdin_fd)
    if value:
        console.secret(value)  # before any line this process writes: the log knows it by value
    if not value:
        console.say(SRC, "setup: no token came back", exit=code)
        print(f"\nno Claude Code token came back (claude setup-token exited {code}): nothing stored", file=sys.stderr)
        return 1
    try:
        p = store_token(value)
    except OSError as e:
        print(f"\nthe token couldn't be stored at {token_path()}: {e.strerror or e}", file=sys.stderr)
        return 1
    console.say(SRC, "setup: the subscription token stored", path=console.where(p))
    print(f"\nok  Claude Code subscription token stored in {p} (mode 600; not shown). A sandbox profile's "
          "role on claude-code/<model id> now runs on your subscription.")
    return 0


# ---- the turn ----------------------------------------------------------------------------------------
def session_id(session: str) -> str:
    """Claude Code's session id (a UUID, which --session-id takes) for wb's own ``session``: the
    same one every turn of a conversation, so --resume finds it."""
    return str(uuid.uuid5(SESSIONS, str(session)))


def config_dir(drawn: dict) -> Path:
    """CLAUDE_CONFIG_DIR in the backing task's own home (the lane's `env` HOME): under its state/,
    which context.make_profile_home keeps across turns, so a conversation's --resume finds its
    session's transcript; nothing of the user's ~/.claude."""
    return Path(drawn["env"]["HOME"]) / "state" / CONFIG


def session_exists(drawn: dict, session: str) -> bool:
    """Whether the transcript of Claude Code session ``session`` (session_id's) is there: the
    next turn resumes it (--resume), else starts it (--session-id), which refuses an id in use."""
    return any(config_dir(drawn).glob(f"projects/*/{session}.jsonl"))


def write_mcp(task, p, command: list[str]) -> Path:
    """The --mcp-config file, 0600 in the backing task's rules directory: the profile's one server,
    a stdio server run by ``command`` (context.profile_server's: the shim and the profile's socket).
    None of the user's servers: --strict-mcp-config reads this file alone."""
    from . import context
    path = context.rules_dir(task) / MCP_FILE
    store.write_json(path, {"mcpServers": {p.server: {"type": "stdio", "command": command[0],
                                                       "args": list(command[1:]), "env": {}}}})
    os.chmod(path, 0o600)
    return path


def server_tools(sock) -> list[str] | None:
    """The names of the tools the profile's server lists (one tools/list over its socket, from
    wb's own process, as profiles.ping asks it), or None when it can't be read: a card's
    `server_tools` then still holds by the allowlist alone (tool_flags)."""
    from . import cards, mcp_shim
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    try:
        _, raw = mcp_shim.exchange(os.fspath(sock), body)
        got = mcp_shim._answer(raw, 1)
    except (mcp_shim.Fault, OSError, ValueError, TypeError):
        return None
    tools = (got.get("result") or {}).get("tools")
    if not isinstance(tools, list):
        return None
    names = [t.get("name") for t in tools if isinstance(t, dict)]
    return [n for n in names if isinstance(n, str) and cards.TOOL_RE.match(n)]


def tool_flags(server: str, tools: list | None, listed: list | None) -> list[str]:
    """The tool rules: with no card's `server_tools` (``tools`` None) every tool of the server
    (`mcp__<server>`); with them exactly those, and every other tool the server lists
    (``listed``) disallowed, so it is not even offered. --permission-mode dontAsk (argv) refuses
    whatever no rule allows: the allowlist is the guard, the disallowlist a second one."""
    if tools is None:
        return ["--allowedTools", f"mcp__{server}"]
    out = ["--allowedTools", ",".join(f"mcp__{server}__{t}" for t in tools)]
    others = [t for t in listed or () if t not in tools]
    if others:
        out += ["--disallowedTools", ",".join(f"mcp__{server}__{t}" for t in others)]
    return out


def argv(name: str, mcp: Path, server: str, tools: list | None, listed: list | None, session: str,
         resumed: bool, schema: dict | None = None) -> list[str]:
    """`claude -p` for one run of a turn, the prompt on its stdin (never its argv: any process
    reads /proc/<pid>/cmdline): no built-in tool (`--tools ""`), the one server (--mcp-config with
    --strict-mcp-config), the tool rules (tool_flags) with nothing asked (dontAsk), no settings
    file of anyone's (`--setting-sources ""`), stream-json events (which -p takes only with
    --verbose), a door's --json-schema, and the session started or resumed."""
    return [program() or "claude", "-p", "--model", name, "--tools", "", "--strict-mcp-config",
            "--mcp-config", str(mcp), *tool_flags(server, tools, listed), "--permission-mode", "dontAsk",
            "--setting-sources", "", "--output-format", "stream-json", "--verbose",
            *(("--json-schema", json.dumps(schema)) if schema is not None else ()),
            *(("--resume", session) if resumed else ("--session-id", session))]


def environment(drawn: dict, port: int, token: str, name: str, thinking: bool) -> dict:
    """The run's environment, made from nothing: the lane's own directories (HOME, the XDG bases,
    TMPDIR), CLAUDE_CONFIG_DIR in its home (config_dir), the keyhole as ANTHROPIC_BASE_URL with
    its per-turn token as the OAuth token (the real one stays in the keyhole), every model
    variable on the pinned id, the quiet switches, the role's thinking. None of the driver's: no
    CLAUDECODE, no runner.DRIVER_ENV, no key, no PATH of the user's."""
    prog = program()
    dirs = [os.path.dirname(os.path.realpath(prog)), os.path.dirname(prog)] if prog else []
    cfg = config_dir(drawn)
    cfg.mkdir(mode=0o700, parents=True, exist_ok=True)
    return {"PATH": os.pathsep.join(dict.fromkeys([*dirs, *os.defpath.split(os.pathsep)])), "LANG": "C.UTF-8",
            **drawn["env"], "PWD": drawn["cwd"], "CLAUDE_CONFIG_DIR": str(cfg),
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{int(port)}", TOKEN_ENV: token,
            **dict.fromkeys(MODEL_VARS, name), **QUIET, **({} if thinking else THINKING_OFF),
            # the profile's server as OpenCode waits on it (context.PROFILE_TOOL_MS)
            "MCP_TIMEOUT": "15000", "MCP_TOOL_TIMEOUT": "120000"}


def outcome(code: int, out: str, err: str) -> dict:
    """A run's row fields from claude -p's stream-json (headless._claude_outcome's: `outcome`,
    `text`, `why`, `claude` usage, `denied`), its `structured_output` as `structured`, and Claude
    Code's `total_cost_usd` as `estimate_usd`, never `usd`: a subscription's usage is no spend."""
    from . import bench, headless
    row = headless._claude_outcome(code, out, err)
    row.pop("session", None)  # Claude Code's uuid: the turn's row keeps wb's own id
    if "usd" in row:
        row["estimate_usd"] = row.pop("usd")
    try:
        result, _ = bench._self_result(headless._events(out))
    except ValueError:
        result = {}
    if isinstance(result, dict) and isinstance(result.get("structured_output"), dict):
        row["structured"] = result["structured_output"]
    return row


def tally(ev, counts: dict, seen: set) -> None:
    """One stream-json event counted into a door's status (door._Progress): each tool call, each
    refused or failed one, each API message's tokens once (``seen``: their ids). Never a tool's
    name, input or output."""
    if not isinstance(ev, dict):
        return
    msg = ev.get("message") if isinstance(ev.get("message"), dict) else {}
    content = msg.get("content") if isinstance(msg.get("content"), list) else []
    if ev.get("type") == "assistant":
        counts["tools"] += sum(1 for c in content if isinstance(c, dict) and c.get("type") == "tool_use")
        use = msg.get("usage") if isinstance(msg.get("usage"), dict) else {}
        if (mid := msg.get("id")) and mid not in seen:
            seen.add(mid)
            counts["tok_in"] += int(use.get("input_tokens") or 0)
            counts["tok_out"] += int(use.get("output_tokens") or 0)
    elif ev.get("type") == "user":
        counts["failed"] += sum(1 for c in content if isinstance(c, dict) and c.get("type") == "tool_result"
                                and c.get("is_error"))
