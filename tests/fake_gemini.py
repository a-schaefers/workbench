#!/usr/bin/env python3
"""Minimal stdlib HTTP/SSE Gemini API fake for testing real `agy 1.5.21` headless runs (#1982).

Serves `/v1beta/models/<slug>:streamGenerateContent` (SSE `text/event-stream`) and
`:generateContent` (`application/json`). Records every request's path, headers, body, and
`contents` so tests can verify `-r <conversation_id>` history retention, tool execution
(`run_command` / `read_file`), and soft-deny (`denied_actions`) behavior without a live key.
"""
from __future__ import annotations

import argparse
import http.server
import json
import sys
import threading
from typing import Any, Callable


def sse_chunk(parts: list[dict[str, Any]], usage: dict[str, int] | None = None,
              finish_reason: str = "STOP") -> bytes:
    """Format one Gemini `streamGenerateContent?alt=sse` event frame."""
    payload = response_payload(parts, usage=usage, finish_reason=finish_reason)
    return ("data: " + json.dumps(payload) + "\r\n\r\n").encode("utf-8")


def response_payload(parts: list[dict[str, Any]], usage: dict[str, int] | None = None,
                     finish_reason: str = "STOP") -> dict[str, Any]:
    """Build one Gemini candidate + usageMetadata response object."""
    u = usage or {"promptTokenCount": 15, "candidatesTokenCount": 5, "totalTokenCount": 20}
    return {
        "candidates": [
            {
                "content": {"role": "model", "parts": parts},
                "finishReason": finish_reason,
            }
        ],
        "usageMetadata": u,
    }


def text_reply(text: str, usage: dict[str, int] | None = None) -> dict[str, Any]:
    """Helper spec for a plain text reply."""
    return {"parts": [{"text": text}], "usage": usage}


def tool_call_reply(name: str, args: dict[str, Any], usage: dict[str, int] | None = None) -> dict[str, Any]:
    """Helper spec for a functionCall reply (`run_command`, `read_file`, etc.)."""
    return {"parts": [{"functionCall": {"name": name, "args": args}}], "usage": usage}


class FakeGeminiServer:
    """Thread-safe stdlib HTTP server context manager standing in for Gemini's v1beta API."""

    def __init__(self, handler: Callable[[int, dict[str, Any], dict[str, Any]], dict[str, Any]] | list[dict[str, Any]] | None = None):
        self._lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self._script: list[dict[str, Any]] = list(handler) if isinstance(handler, list) else []
        self._fn = handler if callable(handler) else None
        self._srv: http.server.ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def set_script(self, steps: list[dict[str, Any]]) -> None:
        with self._lock:
            self._script = list(steps)
            self._fn = None

    def set_handler(self, fn: Callable[[int, dict[str, Any], dict[str, Any]], dict[str, Any]]) -> None:
        with self._lock:
            self._fn = fn

    def reset_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    @property
    def port(self) -> int:
        assert self._srv is not None
        return self._srv.server_address[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def env(self) -> dict[str, str]:
        return {
            "GOOGLE_GEMINI_BASE_URL": self.url,
            "GEMINI_API_KEY": "fake-test-key",
            "AGY_CLI_DISABLE_AUTO_UPDATE": "true",
        }

    def _next_response(self, req_record: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            idx = len(self.requests)
            self.requests.append(req_record)
            fn = self._fn
            step = self._script.pop(0) if (fn is None and self._script) else None
        if fn is not None:
            return fn(idx, req_record["body"], req_record)
        if step is not None:
            return step
        contents = req_record["body"].get("contents") or []
        last_parts = (contents[-1].get("parts") or []) if contents else []
        if any(isinstance(p, dict) and "functionResponse" in p for p in last_parts):
            return text_reply("tool completed")
        return text_reply("ok from fake gemini")

    def __enter__(self) -> "FakeGeminiServer":
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                pass

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n) if n > 0 else b"{}"
                try:
                    body = json.loads(raw.decode("utf-8"))
                except ValueError:
                    body = {}
                rec = {
                    "path": self.path,
                    "headers": {k.lower(): v for k, v in self.headers.items()},
                    "body": body,
                    "contents": body.get("contents") or [],
                }
                spec = outer._next_response(rec)
                status = int(spec.get("status", 200))
                if status != 200:
                    err_body = json.dumps(spec.get("error") or {"error": {"code": status, "message": "fake error"}}).encode("utf-8")
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err_body)))
                    self.end_headers()
                    self.wfile.write(err_body)
                    return

                parts = spec.get("parts") if isinstance(spec.get("parts"), list) else [{"text": str(spec.get("text", ""))}]
                usage = spec.get("usage")
                finish = str(spec.get("finish_reason") or "STOP")
                is_sse = ":streamGenerateContent" in self.path or "alt=sse" in self.path
                if is_sse:
                    data = sse_chunk(parts, usage=usage, finish_reason=finish)
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                else:
                    data = json.dumps(response_payload(parts, usage=usage, finish_reason=finish)).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)

        self._srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._srv is not None:
            self._srv.shutdown()
            self._srv.server_close()
            self._srv = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None


def main() -> int:
    ap = argparse.ArgumentParser(description="Run FakeGeminiServer standalone")
    ap.add_argument("--reply", default="ok from fake gemini")
    args = ap.parse_args()
    with FakeGeminiServer([text_reply(args.reply)]) as srv:
        print(srv.url, flush=True)
        try:
            threading.Event().wait()
        except KeyboardInterrupt:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
