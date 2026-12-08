#!/usr/bin/env python3
"""Stands in for Claude Code's `claude` in tests (#1895): `claude -p` as a claude-code sandboxed
turn runs it (sandbox._claude), and `claude setup-token` as `wb setup --claude-code` runs it.

`claude -p …` (the prompt on stdin): one JSON line to FAKE_RUNS for the run, {argv, env, stdin,
cwd} (the whole environment: the tests look for a credential in it), then stream-json on stdout,
the shape of Claude Code 2.1.332's (`--output-format stream-json --verbose`, probed 2026-12-07):
a system init event, FAKE_TOOLS tool calls (an assistant tool_use and a user tool_result each,
FAKE_FAILED of them is_error), then the result. FAKE_SCENARIO:

  ok      the result's text is "hello from claude"
  door    the result carries `structured_output`: FAKE_RESULT (JSON); a resumed run (--resume)
          whose prompt opens "rejected:" (the door's repair) sends FAKE_RESULT_FIX instead
  text    no structured_output: the result's text is a line of prose and FAKE_RESULT after it
  error   an API error's result (is_error, exit 1)

Like Claude Code, --session-id refuses an id whose transcript exists, and --resume one whose
transcript doesn't (exit 1, on stderr); a run writes its transcript under CLAUDE_CONFIG_DIR's
projects/<cwd slug>/<session>.jsonl. Its usage: 100 input, 20 output tokens a run, and
total_cost_usd 0.0123.

`claude setup-token`: a few lines as Claude Code prints them around a sign-in, the token
FAKE_TOKEN in two writes (a pty may hand it to wb in pieces), exit FAKE_SETUP_EXIT (0)."""
import json
import os
import sys
import time


def emit(ev: dict) -> None:
    sys.stdout.write(json.dumps(ev) + "\n")
    sys.stdout.flush()


def flag(argv: list[str], name: str):
    return argv[argv.index(name) + 1] if name in argv and argv.index(name) + 1 < len(argv) else None


def setup_token() -> int:
    token = os.environ.get("FAKE_TOKEN") or "sk-ant-oat01-" + "x" * 80
    out = sys.stdout
    out.write("Opening your browser to sign in…\r\n")
    out.write("\x1b[32m✓\x1b[0m Long-lived authentication token created successfully!\r\n\r\n")
    out.write("Your OAuth token (valid for 1 year):\r\n\r\n")
    out.flush()
    half = len(token) // 2
    out.write(token[:half])
    out.flush()
    time.sleep(0.05)  # a second write: wb's mask holds across reads, whatever the pty does
    out.write(token[half:] + "\r\n\r\nStore this token securely.\r\n")
    out.flush()
    return int(os.environ.get("FAKE_SETUP_EXIT") or 0)


def turn(argv: list[str]) -> int:
    prompt = sys.stdin.read()
    if runs := os.environ.get("FAKE_RUNS"):
        with open(runs, "a") as f:
            f.write(json.dumps({"argv": argv, "env": dict(os.environ), "stdin": prompt, "cwd": os.getcwd()}) + "\n")
    resumed, started = flag(argv, "--resume"), flag(argv, "--session-id")
    session = resumed or started
    cfg = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
    slug = os.getcwd().replace("/", "-").replace(".", "-")
    transcript = os.path.join(cfg, "projects", slug, f"{session}.jsonl")
    if started and os.path.exists(transcript):
        print(f"Error: Session ID {session} is already in use.", file=sys.stderr)
        return 1
    if resumed and not os.path.exists(transcript):
        print(f"No conversation found with session ID: {session}", file=sys.stderr)
        return 1
    os.makedirs(os.path.dirname(transcript), exist_ok=True)
    with open(transcript, "a") as f:
        f.write(json.dumps({"type": "user", "chars": len(prompt)}) + "\n")
    scenario = os.environ.get("FAKE_SCENARIO") or "ok"
    model = flag(argv, "--model")
    allowed = (flag(argv, "--allowedTools") or "").split(",")
    emit({"type": "system", "subtype": "init", "session_id": session, "model": model,
          "tools": [t for t in allowed if t], "mcp_servers": [], "permissionMode": flag(argv, "--permission-mode"),
          "apiKeySource": "none"})
    n, failed = int(os.environ.get("FAKE_TOOLS") or 0), int(os.environ.get("FAKE_FAILED") or 0)
    for i in range(n):
        emit({"type": "assistant", "message": {"id": f"msg_{i}", "role": "assistant", "model": model,
                                               "content": [{"type": "tool_use", "id": f"toolu_{i}", "name": allowed[0],
                                                            "input": {}}],
                                               "usage": {"input_tokens": 10, "output_tokens": 2}},
              "session_id": session})
        emit({"type": "user", "message": {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": f"toolu_{i}", "content": "canary-TOOL-OUTPUT-7z",
             "is_error": i < failed}]}, "session_id": session})
    result = {"type": "result", "subtype": "success", "is_error": False, "num_turns": n + 1, "session_id": session,
              "total_cost_usd": 0.0123, "duration_ms": 10,
              "usage": {"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 0,
                        "cache_creation_input_tokens": 0},
              "permission_denials": [], "result": "hello from claude"}
    if scenario == "door":
        fix = resumed and prompt.startswith("rejected:") and os.environ.get("FAKE_RESULT_FIX")
        result["structured_output"] = json.loads(fix or os.environ.get("FAKE_RESULT") or "{}")
        result["result"] = "canary-REPLY-9q I read the mail."
    elif scenario == "text":
        result["result"] = "canary-REPLY-9q I read the mail.\n" + (os.environ.get("FAKE_RESULT") or "")
    elif scenario == "error":
        result.update(subtype="success", is_error=True, result="API Error: 401 the token was refused")
    emit(result)
    return 1 if result["is_error"] else 0


def main() -> int:
    argv = sys.argv[1:]
    if argv[:1] == ["setup-token"]:
        return setup_token()
    if "-p" in argv:
        return turn(argv)
    print(f"fake claude: no such use: {argv[:2]}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
