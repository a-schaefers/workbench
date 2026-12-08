"""The keyhole: a per-task loopback proxy that holds an API model's key outside the lane (#1012).

Everything the agent's OpenCode can read, its shell can read too: its environment
(/proc/<pid>/environ), the config layer (rules/<task>/opencode.json, OPENCODE_CONFIG_CONTENT),
and nothing stops TCP. So a provider's key can't be given to OpenCode at all. The runner, which
is outside the lane and dies with it, serves this proxy from a daemon thread instead: OpenCode
gets the keyhole's base URL and a dummy key (the token, new for each runner), and the keyhole
forwards only the task's model's requests to the provider, the real key swapped in.

What a request must pass, in order (each refusal a JSON error body):
1. the path: a POST to the base plus exactly one model path of the protocol's (`chat/completions`,
   `responses`, `messages`, `messages/count_tokens`; Gemini's `models/<id>:streamGenerateContent`;
   Bedrock Converse's `model/<id>/converse-stream`: what OpenCode posts), with a plain query
   (Gemini's only `alt=sse`: a `key=` there is a second way in, refused); `GET …/models` is
   answered here with only the task's model; anything else is 404 (a bad query 400);
2. the token, in `Authorization: Bearer`, `x-api-key`, `api-key` or `x-goog-api-key` (never the
   URL: URLs reach OpenCode's error text and runner.log), compared in constant time; 401 without it;
3. the model, which must be the task's model's name at its provider: the body's `model` (and no
   fallback list, `models`), or for Gemini and Converse, whose path names it, the path's (and a
   Converse body's `modelId`, the body naming no `model`); 403, an error OpenCode doesn't retry;
   bodies over 32 MB are 413. The body is
   UTF-8 JSON with no duplicate key, no NaN, and no top-level key that folds to `model` or
   `models` but isn't `model`: a server reading JSON otherwise (Go's encoding/json matches keys
   case-insensitively; some parsers keep the first duplicate) would route a body that passed;
4. what the meter can see (`unmetered`, #1778): no `background` request (answered `queued`, no
   usage, billed later) and no more than one choice (`n`, Gemini's `candidateCount`, either
   spelling); 400;
5. the day cap's room (`room`), counting the worst case of each request still in flight (`worst`):
   a request that fits only once one of them lands waits for it (#1778).
Then the body goes on as it is (an OpenRouter body with its `provider` routing set to the role's
`order` and `allow_fallbacks: false`, whatever OpenCode sent: #1021), the client's auth headers
dropped and the real one added, and
the response comes back as it arrives (SSE a whole line at a time), its `data:` lines (Bedrock's
event-stream frames) read on the way for the served model (status `served`) and the usage
(`on_usage`); the key itself never
passes, and an SSE line with an `error` goes through `redact`. An upstream error is read whole
(64 KB at most) and passed through `redact` before OpenCode sees it, since OpenCode prints an
upstream body verbatim (a key-like string in a 401 body reached stdout, #1009).

The path mapping (checked against OpenCode 2.3.2's source, packages/ai/src, and real OpenCode
in RealOpenCodeAPI): a provider package builds its request URL from the configured baseURL
alone, as `new URL(trim(baseURL) + path)`, some first rewriting the base by its path (DeepInfra
appends `/openai` unless the base already ends in it) or host (Azure appends `/v1` and
`?api-version=v1` to an `*.openai.azure.com` base, and to any other host nothing). So the
keyhole's base mirrors the upstream's path on 127.0.0.1 (`layer_options`; what the package
appends already appended, by `mirror_path`, and Azure's query added on the way, `upstream_query`):
OpenCode then posts to the very path it would have posted to upstream, and the keyhole forwards
that path, and its query (`?beta=true` for Anthropic), to the upstream's host. Only packages
known to post there with a static key run (`PACKAGES`, #1192): a bearer or `x-api-key` key,
Google's Gemini (`x-goog-api-key`), Azure OpenAI's `api-key`, and Bedrock's API key (bearer, over
SigV4, for Converse and Mantle). Cohere's native `/chat`, Google's Interactions route, Vertex and
SigV4 signing can't be served, and `start` says so.

GitHub Copilot (#1191): its sign-in's token (`expires: 0`, never rotating) is held as a key, the
upstream is the account's own endpoint (copilot_endpoint) with the catalog base's path (`/v1` for
its Messages route), and every route gets `Authorization: Bearer`. No credential is planted in the
agent's OpenCode: its Copilot plugin adds Copilot's headers (X-Initiator, Openai-Intent,
X-Interaction-Type, X-GitHub-Api-Version) by provider, whatever the credential (checked on 2.3.2,
RealOpenCodeAPI), and without one it never asks GitHub, nor `/models` or Copilot's Auto router.

OpenCode Zen's free models with no key stored (models.keyless_free, #1193) go through it too, with
Zen's own `public` as the key (PUBLIC): no secret, so none is loaded and nothing is redacted for
it, but the hold, the health record, the meter and the pin to the task's model are the same.

A sandboxed conversation's LOCAL model (start_local, the review of 2026-12-07) goes through it as
well, keyless: a model server on this machine's loopback answers far more than inference (Ollama's
/api/pull and /api/push fetch and send to a host the request names, /api/create and /api/delete
rewrite the user's models; llama-server's /slots, vLLM's LoRA loading), and a bridge that carried
bytes gave the agent all of it. Here steps 1 to 3 hold as for an API model (only the base plus a
model path, the token, the role's model by name), with no meter and no health record, and the key
is the server's own (its options.apiKey, or OpenCode's stored one) or none at all.

The Claude Code subscription (#1895, claude_code.py) goes through it too, for a sandboxed turn whose
role names `claude-code/<model id>`: Claude Code is the client (`claude -p` in the profile's lane,
ANTHROPIC_BASE_URL the keyhole, the per-turn token its CLAUDE_CODE_OAUTH_TOKEN), protocol
`claude-code`: only `POST /v1/messages` and `/v1/messages/count_tokens`, each with `?beta=true` or
no query, every GET refused; the client's Authorization dropped and `Bearer <the subscription's
token>` put in, its `anthropic-beta` (with the OAuth beta) kept; the model check, the body checks
and redaction as for any model. Its meter is a plan's: no request meets the day cap.

Standard library only: it runs in the runner.
"""
from __future__ import annotations

import base64
import contextlib
import hmac
import http.client
import json
import os
import re
import secrets
import select
import socket
import socketserver
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import console, privacy, store

NEEDS = "needs a key wb can hold outside the lane"
# OpenCode's own command for a key, one terminal line instead of /connect in its TUI (#1189). It asks
# for the key on a terminal (2.3.2's auth form: `secret` requires an interactive one), so it can't
# run from Claude's Bash or `!`: wb names it, the user runs it.
LOGIN = "opencode auth login {provider}"
REMEDY = "store an API key with `opencode auth login <provider>` in a terminal (or /connect in OpenCode)"


def remedy(provider: str = "") -> str:
    """REMEDY with the provider's id filled in (#1189)."""
    return REMEDY.replace("<provider>", provider) if provider else REMEDY


def login(provider: str) -> str:
    """`opencode auth login <provider>`, quoted for a shell when the id needs it."""
    import shlex
    return LOGIN.format(provider=shlex.quote(provider))
# The paths OpenCode 2.3.2 posts a model request to, at the end of the path under the base (the
# spike, #1009): OpenAI chat and responses, Anthropic's messages and its token count.
MODEL_PATHS = ("/chat/completions", "/responses", "/messages", "/messages/count_tokens")
COUNT_TOKENS_PATH = "/messages/count_tokens"  # free, and answered with no usage: no estimate
# The path-model protocols' (#1192): Gemini's (protocols/gemini.ts: the model in the path, SSE
# pinned by `?alt=sse`; OpenCode 2.3.2 posts no `:countTokens` nor `:generateContent`, so neither
# is let through) and Bedrock Converse's (bedrock-converse.ts: `encodeURIComponent(modelId)`).
# `tunedModels/` matches too, to be refused as another model (403), not a 404.
GEMINI_PATH = re.compile(r"/(models|tunedModels)/(.+):streamGenerateContent")
CONVERSE_PATH = re.compile(r"/model/([^/]+)/converse-stream")
# The provider packages whose model requests the keyhole can carry, by how the key goes
# (OpenCode 2.3.2's packages/ai/src/providers): "bearer" (`Authorization: Bearer`, each LLM route
# posting the base plus one of MODEL_PATHS), "anthropic" (`x-api-key`), "google" (Gemini:
# `x-goog-api-key`, GEMINI_PATH), "api-key" (Azure OpenAI: `api-key`, MODEL_PATHS), "converse"
# (Bedrock Converse: a Bedrock API key as `Authorization: Bearer`, which amazon-bedrock.ts sends
# ahead of SigV4; CONVERSE_PATH). Any other package (Cohere's native /chat, Vertex, gateways with
# their own paths or headers, media-only packages) can't run: the issue wants that said at start,
# not a 401 or 404 on every request (the protocol review, 2026-11-23).
PACKAGES = {"anthropic": "anthropic", "anthropic-compatible": "anthropic", "google": "google",
            "azure": "api-key", "amazon-bedrock": "converse",
            **dict.fromkeys(("alibaba", "cerebras", "cloudflare-workers-ai", "deepinfra",
                             "deepseek", "digitalocean", "fireworks", "groq", "meta", "minimax",
                             "mistral", "moonshot", "openai", "openai-compatible",
                             "openai-compatible-responses", "openrouter", "togetherai", "venice",
                             "xai", "zai", "zai-coding-plan"), "bearer")}
# A sub-package posting other than its package does, by its path under PACKAGE_PREFIX: Google's
# Interactions route (`/interactions`, its own events: not served), Bedrock Mantle's (OpenAI
# Responses or Chat, or Anthropic Messages, each with the Bedrock API key as a bearer:
# amazon-bedrock-mantle.ts; `amazon-bedrock-mantle` is its old name)
SUBPACKAGES = {"google/interactions": None, "amazon-bedrock-mantle": "bearer",
               **dict.fromkeys(("amazon-bedrock/mantle", "amazon-bedrock/mantle/responses",
                                "amazon-bedrock/mantle/chat", "amazon-bedrock/mantle/messages"),
                               "bearer")}
# and "claude-code" (#1895): the Claude Code subscription, Claude Code itself the client, the
# subscription's OAuth token as `Authorization: Bearer` (claude_code.py; _start_claude_code)
PROTOCOLS = ("bearer", "anthropic", "google", "api-key", "converse", "claude-code")
CLAUDE_CODE = "claude-code"  # claude_code.PROVIDER, and its protocol
PACKAGE_PREFIX = "@opencode/ai/providers/"
AI_SDK_PREFIX = "@ai-sdk/"  # a config provider's V1 npm (#1137): read as PACKAGE_PREFIX
BODY_CAP = 32 << 20     # a 131K-token prompt is a few MB of JSON
ERROR_CAP = 64 << 10    # an upstream error body, read whole to redact it
SNIFF_CAP = 4 << 20     # a non-streamed JSON answer kept to read its model and usage
RATE_LIMIT_SECS = 60    # a 429 without Retry-After: how long the model is rate limited
# The hold (#1020): a 429, a 529 or an outage (a 5xx, a refused or reset connection, DNS, TLS) is
# held here and sent upstream again, waiting Retry-After or backing off BACKOFF; one OpenCode
# request for at most RATE_HOLD_S, under the 600 s header guard (#1017's), so OpenCode never cuts
# it; past it the last answer goes back, OpenCode prints `retry` and sends again. Status
# `ratelimit_until` (at least HOLD_FLOOR_S ahead) and `ratelimit` tell the runner, whose clocks
# pause meanwhile: OpenCode prints nothing while a request waits.
RATE_HOLD_S = 300
QUEUED_AFTER_S = 30     # a 200 with only SSE keep-alives this long: the provider's queue
# Each request in flight as a file of its own, tasks/<t>/flying/<id>.json (outside the lane), until
# it is booked or lands: what book_cut would book from it (its input as the room counts it, what
# streamed, the usage so far) and the model's prices. close() books what is in flight from the
# runner's finally, which SIGKILL, the OOM killer or a power loss skip: the provider billed the
# request and the ledger, the day cap's room, a run's budget and wb spend said $0 (#1801,
# 2026-12-04). meter.book_left books what a dead runner left, from cli.reap, wb stop's (and every
# _stop_runner's), the next runner and the run driver's resume. Rewritten at most every
# FLYING_EVERY_S while it streams, and at once when it starts or is queued. Whoever books a note
# first creates <id>.claim (O_EXCL, one winner on a shared state directory too), and the other
# books nothing of it: a reap on another machine booked one whose runner then woke and booked it
# again from its close (#1801's review, 2026-12-04). book_left's claims stay, a keyhole's go.
FLYING_DIR = "flying"
CLAIM = ".claim"
FLYING_EVERY_S = 2.0
HOLD_FLOOR_S = 60
BACKOFF = (2, 60)       # without Retry-After: 2, 4, 8 … 60 s
# Cloudflare's 520-524 (the origin's unknown error, down, refused, timed out) in front of a
# provider are as transient as a 502-504: held too (the engineer's call on #1020, 2026-11-23)
HOLD_CODES = {429: "rate_limited", 529: "rate_limited",   # 529: Anthropic's "overloaded"
              **dict.fromkeys((500, 502, 503, 504, 520, 521, 522, 523, 524), "outage")}
# A 429 or 403 that is a spent balance or plan limit, not a rate: no wait helps (OpenAI's
# insufficient_quota, OpenRouter's limit_source, a plan's 5-hour or weekly limit)
QUOTA = re.compile(r"(?i)insufficient[_ ](?:quota|balance|credits?|funds)|exceeded your current "
                   r"quota|out of credits?|credits? (?:are |is )?(?:exhausted|used up)|limit_source"
                   r"|\b(?:5|five)[- ]hour\b|weekly (?:usage )?limit|plan(?:'s)? (?:usage )?limit")
# A spent balance said in a 400 (Anthropic's invalid_request_error "Your credit balance is too low
# to access the Anthropic API. Please go to Plans & Billing to upgrade or purchase credits."): the
# task failed as the agent's, no no_credit, no remedy (#1079, 2026-11-23). Only this wording on a
# 400, never a bare "billing": an ordinary bad request may mention billing.
CREDIT = re.compile(r"(?i)credit balance is too low|purchase credits|plans (?:&|and) billing")
# A 429 for one request over the account's per-minute token limit (OpenAI's "Request too large for
# <model> … on tokens per min (TPM): Limit 30000, Requested 45210", every request on tier 1 under
# the pinned output cap): the same request never passes, so it was held, run again once and failed
# after about 20 minutes as "rate-limited" (#1380, 2026-11-25). "Limit N, Requested M" only with
# M > N: an ordinary TPM 429 says "Limit 30000, Used 29000, Requested 2000".
TOO_LARGE = re.compile(r"(?i)request too large")
LIMIT_ASKED = re.compile(r"(?i)\blimit:? ([\d,]+), requested:? ([\d,]+)")
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "trailers", "transfer-encoding", "upgrade", "proxy-connection"}
CLIENT_AUTH = {"authorization", "x-api-key", "api-key", "x-goog-api-key"}
# A query the keyhole forwards: printable ASCII only. A control character made http.client raise
# InvalidURL (reported as the model unreachable) and a non-ASCII one UnicodeEncodeError (a
# traceback, the connection dropped): the protocol review, 2026-11-23.
QUERY = re.compile(r"[\x21-\x7e]*")
# What a key may hold: printable ASCII, no space. A stored key with a newline made http.client
# raise ValueError quoting the whole header, key and all, into runner.log (the review, 2026-11-23).
KEY_CHARS = re.compile(r"[\x21-\x7e]+")
# A chunked body's size line: hex, at most 8 digits (int("-1", 16) read to EOF past BODY_CAP).
CHUNK_SIZE = re.compile(rb"[0-9A-Fa-f]{1,8}")
LINE_CAP = 64 << 10     # a chunk-size or trailer line
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
SPEND_REFUSED = "the day's API spend cap is reached"  # meter.STOP too: a refusal OpenCode doesn't retry
# The room left fits this request only once a request in flight lands (#1778): it waits for that,
# never refused for it (Handler.admit)
IN_FLIGHT = "the day's API spend cap has room for this request only once one in flight lands"
# GitHub Copilot (#1191): its sign-in's token is held as a key (_copilot_key), the upstream is the
# account's own endpoint (copilot_endpoint), and every Copilot route takes `Authorization: Bearer`
# (the plugin's applyHeaders sets it on its Messages route too); its plugin in the agent's
# OpenCode adds the rest of Copilot's headers itself, and no credential of the agent's is needed
COPILOT = "github-copilot"  # models.COPILOT
COPILOT_USER_API = "2025-04-01"  # the plugin's userApiVersion
COPILOT_LOOKUP_S = 5             # the plugin's own timeout for that lookup
# Copilot's spent premium requests (a 402, or a 403 or 429 saying so): the wording is a guess from
# Copilot's docs, not seen in a real answer (#1191): no wait helps, as QUOTA's
COPILOT_QUOTA = re.compile(r"(?i)quota[_ ]exceeded|premium requests?\b|\ballowance\b")


class KeyholeError(Exception):
    """Why an API task can't start: the text names no key."""


class Key:
    """A provider's static API key, held in the runner's memory only. Its repr and str name the
    provider, never the key. ``source``: "" for a stored key, else the variable it was read from
    (`$DEEPSEEK_API_KEY`, #1189): a name, never the value. ``meta``: what a sign-in's credential
    says besides its token, never a secret (Copilot's `enterpriseUrl` and `apiEndpoint`, #1191).
    ``secret`` False: a value that is no secret (PUBLIC, OpenCode Zen's keyless free tier, #1193),
    which nothing redacts: "public" replaced in every answer turned a model's `public class` into
    `[key redacted] class`."""
    __slots__ = ("provider", "_value", "source", "meta", "secret")

    def __init__(self, provider: str, value: str, source: str = "", meta: dict | None = None,
                 secret: bool = True):
        self.provider = provider
        self._value = value
        self.source = source
        self.meta = dict(meta or {})
        self.secret = secret
        if secret:  # before any line this process writes: the operator's log knows it by value
            console.secret(value)  # (console.py, 2026-12-06); never PUBLIC, an ordinary word

    @property
    def value(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return f"Key({self.provider}, api key)"

    __str__ = __repr__

    def __reduce__(self):  # never pickled, copied into a log or a child's argv
        raise TypeError("a Key isn't copied")


# What redact replaces besides the key itself: the key formats from the robustness review
# (OpenAI, Anthropic, OpenRouter, xAI, Groq, DeepSeek; an echo like "sk-ab…wxyz" included, its
# ellipsis raw or JSON-escaped),
# a bearer credential, and any run long enough to be a key.
KEYLIKE = (r"(?<![A-Za-z0-9])(?:sk-ant|sk-or|sk|xai|gsk|dsk)-(?:[A-Za-z0-9_\-*.…]|\\u2026){4,}",
           r"(?i:bearer)\s+\S+",
           r"[A-Za-z0-9_\-]{32,}")
REDACTED = "[key redacted]"


def redact(text: str, key: str | Key = "") -> str:
    """``text`` with the key, its first 8 and last 4 characters, anything key-shaped (KEYLIKE)
    and any bearer credential replaced with [key redacted]. One pass, so a replacement is never
    matched again."""
    key = (key.value if key.secret else "") if isinstance(key, Key) else (key or "")
    parts = [re.escape(key)] if key else []
    if len(key) >= 12:  # shorter, its fragments would be most of it, and match everywhere
        parts += [re.escape(key[:8]), re.escape(key[-4:])]
    return re.sub("|".join(parts + list(KEYLIKE)), REDACTED, text)


def _package_path(package: str) -> str:
    """``@opencode/ai/providers/meta/messages`` → ``meta/messages``, ``@ai-sdk/openai-compatible``
    → ``openai-compatible``; a bare name stays as it is."""
    name = package or ""
    # a config provider's V1 npm, the form OpenCode's docs give a custom provider: read as its
    # scope, `@ai-sdk`, every such provider was refused as one the keyhole can't speak (#1137,
    # 2026-11-23). OpenCode 2.3.2 runs `@ai-sdk/<name>` as its own `@opencode/ai/providers/<name>`
    # where it has one (model.list prints that); an unknown `@ai-sdk/foo` still reads as
    # None through PACKAGES, and its `aisdk:@ai-sdk/foo` (an npm package OpenCode loads) too.
    for prefix in (PACKAGE_PREFIX, AI_SDK_PREFIX):
        if name.startswith(prefix):
            return name[len(prefix):]
    return name


def _package_name(package: str) -> str:
    """``@opencode/ai/providers/meta/messages`` → ``meta``, ``@ai-sdk/openai-compatible`` →
    ``openai-compatible``; any other scoped package reads as its scope (``@acme``), which
    PACKAGES never holds."""
    return _package_path(package).split("/")[0]


def protocol_of(package: str) -> str | None:
    """How the provider takes its key and where the model is named (PROTOCOLS), from PACKAGES or
    SUBPACKAGES; None for a package the keyhole can't carry."""
    path = _package_path(package)
    if path in SUBPACKAGES:
        return SUBPACKAGES[path]
    return PACKAGES.get(_package_name(package))


def _azure_openai(package: str, base_url: str) -> bool:
    """An Azure OpenAI base OpenCode rewrites (azure.ts `endpoint`): the azure package's, its host
    `*.openai.azure.com`. Any other host OpenCode posts to as it is, and so does the keyhole."""
    host = (urllib.parse.urlsplit(base_url).hostname or "").lower()
    return _package_name(package) == "azure" and host.endswith(".openai.azure.com")


def mirror_path(package: str, base_url: str) -> str:
    """The upstream base the keyhole mirrors: the catalog's, with what the package appends to it
    already appended, so OpenCode posts the keyhole's base plus a model path exactly (DeepInfra
    adds `/openai` unless the base ends in it: providers/deepinfra.ts `configure`; Azure `/v1` to
    an `*.openai.azure.com` base, which on 127.0.0.1 it wouldn't: azure.ts `endpoint`, #1192)."""
    root = base_url.rstrip("/")
    if _package_name(package) == "deepinfra" and not root.endswith("/openai"):
        return f"{root}/openai"
    if _azure_openai(package, base_url):
        return f"{root}/v1"
    return base_url


def upstream_query(package: str, base_url: str) -> dict:
    """What the keyhole adds to each request's query on the way: Azure's `api-version=v1`, which
    OpenCode adds only for an `*.openai.azure.com` base (azure.ts `endpoint`), never the
    keyhole's (#1192)."""
    return {"api-version": "v1"} if _azure_openai(package, base_url) else {}


def _signs(provider: str, package: str = "") -> bool:
    """A provider that signs each request (Vertex), which a header swap can't do. Bedrock isn't
    one by name (#1192): OpenCode 2.3.2 sends a Bedrock API key as a bearer ahead of SigV4
    (amazon-bedrock.ts, amazon-bedrock-mantle.ts), so only Bedrock without a stored key signs
    (load_key, _bedrock)."""
    return "google-vertex" in f"{provider} {package}"


def _bedrock(provider: str, package: str = "") -> bool:
    return any(s in f"{provider} {package}" for s in ("amazon-bedrock", "bedrock"))


def _lone_env(prov) -> tuple[str, str]:
    """(where, VAR) of a provider-level `options.apiKey` that is only `{env:VAR}`, else ("", "").
    The layer's overlay replaces it with the token and it names no secret, and OpenCode 2.3.2
    sends a stored /connect key over it (checked, 2026-11-23): with a key stored too it refused,
    telling the user to /connect again (#1075). Only V1 `options`, as checked: a V2 `settings`
    one still refuses."""
    for where in ("options",):
        opts = prov.get(where) if isinstance(prov, dict) else None
        raw = opts.get("apiKey") if isinstance(opts, dict) else None
        if isinstance(raw, str) and (lone := re.fullmatch(r"\s*\{env:([^}]+)\}\s*", raw)):
            return where, lone.group(1).strip()
    return "", ""


def _configured_key(provider: str) -> tuple[str | None, str]:
    """(where the user's OpenCode config gives ``provider`` an apiKey the agent could read: a
    file, or OPENCODE_CONFIG_CONTENT (the agent's environment), "env:<VAR>" for a `{env:VAR}` one
    elsewhere (a header or V2 `settings`: the agent's OpenCode would expand it and send that over
    the token, so the keyhole can't stand in for it); VAR of a lone provider-level `{env:VAR}`
    apiKey, which the layer replaces with the token and a stored key may stand beside, _lone_env:
    the variable load_key reads when none is stored, #1189)."""
    from . import models
    try:
        layers = [(str(p), layer) for p, layer in models._layers()]
    except RuntimeError as e:  # a config that doesn't parse: OpenCode won't start either
        raise KeyholeError(str(e)) from None
    if raw := os.environ.get("OPENCODE_CONFIG_CONTENT"):
        try:
            layers.append((models.CONTENT, json.loads(models._strip_jsonc(raw))))
        except ValueError:
            pass
    found, env_var = None, ""
    for name, layer in layers:
        layer = layer if isinstance(layer, dict) else {}
        # both forms, V1 `provider` and V2 `providers`, and the whole entry: a model's own
        # options, headers, V2 settings and variants carry a key as well as the provider's, and
        # OpenCode 2.3.2 sends a model's over its provider's (v1/config/migrate.ts migrateModel;
        # the review of #1015, 2026-11-23)
        for form in ("provider", "providers"):
            prov = layer[form].get(provider) if isinstance(layer.get(form), dict) else None
            where, var = _lone_env(prov) if form == "provider" else ("", "")
            if where:
                env_var = var
                prov = {**prov, where: {k: v for k, v in prov[where].items() if k != "apiKey"}}
            for val in _keys_in(prov):
                env = re.search(r"\{env:([^}]+)\}", val)
                found = f"env:{env.group(1)}" if env else name
    return found, env_var


def _keys_in(entry) -> list[str]:
    """Every key a provider's config entry holds, at any depth: an `apiKey`, and a key written
    as a header (the leak review, 2026-11-23: the agent can read it, and OpenCode would send it
    in place of the token)."""
    out = []
    if isinstance(entry, list):
        for v in entry:
            out += _keys_in(v)
    if not isinstance(entry, dict):
        return out
    for k, v in entry.items():
        if k == "apiKey" and isinstance(v, str) and v.strip():
            out.append(v)
        elif k == "headers" and isinstance(v, dict):
            out += [h for hk, h in v.items() if isinstance(h, str) and h.strip() and (
                _AUTH_HEADER.search(str(hk)) or re.search("|".join(KEYLIKE[:2]), h))]
        else:
            out += _keys_in(v)
    return out


# A header the user's config may carry a key in: Authorization, x-api-key, api-key, x-goog-api-key,
# cf-aig-authorization, a token header.
_AUTH_HEADER = re.compile(r"(?i)auth|key|token")


def _opencode(*args: str) -> subprocess.CompletedProcess:
    """An OpenCode command run as models._opencode_json runs one: `--standalone`, in the state
    directory with the project config shut out. Without `--standalone` the first API task started
    OpenCode's background service with the runner's environment (PYTHONPATH, CLAUDECODE=1), left
    running for the user's own OpenCode to attach to, and where another home's service held its
    port the export exited 1 and the task failed at start (#1070, 2026-11-23). Its environment is
    models._opencode_env's, the OpenCode plugin removed: its setup ran here at every API task's
    start (#1311's third review, 2026-11-25)."""
    from . import models, runner
    from .media import run_group  # its group killed whole on a timeout, as _opencode_json's
    where, env = models._opencode_env()
    cmd, began = [*runner.opencode_bin(), *args, "--standalone"], time.monotonic()
    try:
        r = run_group(cmd, 60, src=None, stdout=subprocess.PIPE,  # its lines are this function's, below
                      stderr=subprocess.PIPE, text=True, cwd=where, env=env,
                      stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        # the operator's log (console.py, 2026-12-06): the child that could not run or timed out;
        # the caller's KeyholeError is the runner's line
        console.say("keyhole", f"{console.argv(cmd)}: failed", err=console.err(e), ms=_ms(began))
        raise KeyholeError(f"can't run opencode {args[0]} {args[1]}: {type(e).__name__}") from None
    # its arguments and how it ended, never what it printed: `auth export`'s stdout is the key
    console.detail("keyhole", console.argv(cmd), exit=r.returncode, ms=_ms(began))
    return r


def _ms(began: float) -> int:
    """Milliseconds since ``began`` (time.monotonic), for a line of the operator's log."""
    return int((time.monotonic() - began) * 1000)


def _tokens(used: dict, *names: str):
    """A usage object's count under the first of ``names`` it holds as a number (each protocol
    names its input and output its own way), or None: for a line of the operator's log."""
    for name in names:
        v = used.get(name)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return int(v)
    return None


def _first_line(text: str) -> str:
    return redact(next((ln.strip() for ln in (text or "").splitlines() if ln.strip()), ""))[:200]


def _written(provider: str, where: str) -> str:
    """load_key's refusal of a key the user's config writes where the agent reads it (_configured_key)."""
    if where.startswith("env:"):
        # the agent's OpenCode expands `{env:VAR}` in a header or V2 settings itself and sends it
        # over the token; only a lone provider-level options.apiKey is the layer's to replace
        return (f"{provider}'s key is read from ${where[4:]} in a header or V2 `settings`, which "
                f"the keyhole can't stand in for: give it as provider.{provider}.options.apiKey "
                f"\"{{env:{where[4:]}}}\" instead, or store the key with `{login(provider)}`")
    # /connect alone changed nothing while the written key stayed (#1075, 2026-11-23)
    return (f"its key is written in {where}, which agents can read: remove it there, and store "
            f"the key with `{login(provider)}`")


def env_refusal(provider: str, var: str, value: str | None = None) -> str:
    """Why the keyhole can't take ``provider``'s key from the environment variable ``var`` that
    OpenCode names for it (#1189), or "" when it can. The runner already carries the environment
    of the wb command that started it (context.detached_env), so reading the variable there moves
    the key nowhere new; it must only be one the agent's environment drops (runner.env_kept:
    SECRET_ENV by its name, and not passed through by commands.json `env`), and set where wb start
    ran. ``value``: the variable's, read from os.environ when not given. Never names the value."""
    from . import context, runner
    value = (os.environ.get(var, "") if value is None else value).strip()
    if not value:
        return (f"${var} isn't set where wb start ran: export it, or store the key with "
                f"`{login(provider)}`")
    through = set((store.read_json(context.commands_path(), {}) or {}).get("env") or [])
    if var in through:
        return f"${var} is passed to agents (commands.json env): remove it there"
    if runner.env_kept(var, value, through):
        return (f"agents get ${var} too (wb keeps a variable from them by a key's name, such as "
                f"*_API_KEY): rename it, or store the key with `{login(provider)}`")
    if not KEY_CHARS.fullmatch(value):
        return (f"${var} holds a character an HTTP header can't carry: export it again, or store "
                f"the key with `{login(provider)}`")
    return ""


def env_source(provider: str, var: str) -> str:
    """Why ``provider``'s key can't come from ``var`` (env_refusal), with a key the config writes
    where the agent reads it first (_configured_key: a `{env:VAR}` header or V2 one), or "". What
    models.status asks of a key whose source is the environment."""
    try:
        where, _ = _configured_key(provider)
    except KeyholeError as e:
        return str(e)
    return _written(provider, where) if where else env_refusal(provider, var)


def _from_env(provider: str, var: str) -> Key:
    """``provider``'s key from ``var`` in the runner's own environment (#1189), or KeyholeError."""
    if why := env_refusal(provider, var):
        raise KeyholeError(f"{NEEDS}: {why}")
    return Key(provider, os.environ[var].strip(), source=f"${var}")


# The key OpenCode 2.3.2 itself sends for Zen's free models when none is stored (packages/core/
# src/plugin/provider/opencode.ts: `apiKey: "public"`, the priced models turned off). A keyless
# free task's keyhole sends it upstream in place of a key (#1193): nothing to load, nothing secret.
PUBLIC = "public"


def load_key(provider: str, package: str = "") -> Key:
    """``provider``'s static API key: from the user's own OpenCode store (`opencode auth export`),
    run with the runner's environment, outside the lane; else, with none stored, from the
    variable OpenCode itself names for it (a lone provider-level `{env:VAR}` apiKey, or `auth
    list`'s `env` connection; wb never guesses a name), read from the runner's environment
    (_from_env, #1189): the order OpenCode sends them in (models._key_source). Only stdout is read,
    into memory; a failure's stderr is cut to its first line and redacted, and copied nowhere
    else. Raises KeyholeError ("needs a key wb can hold outside the lane: <why>") for OAuth,
    request signing, a variable the agent gets too or that isn't set, or a key written where the
    agent can read it."""
    if _signs(provider, package):
        raise KeyholeError(f"{NEEDS}: {provider} signs each request (Vertex)")
    where, env_var = _configured_key(provider)
    if where:
        raise KeyholeError(f"{NEEDS}: {_written(provider, where)}")
    r = _opencode("auth", "export", provider)
    if r.returncode != 0 and env_var:  # no stored key beside it (OpenCode's "not found")
        return _from_env(provider, env_var)
    if r.returncode != 0:
        raise KeyholeError(f"can't read {provider}'s key: opencode auth export exited "
                           f"{r.returncode}: {_first_line(r.stderr) or 'no message'}")
    try:
        rows = json.loads(r.stdout or "[]")
    except ValueError:
        raise KeyholeError(f"can't read {provider}'s key: opencode auth export printed no JSON") from None
    rows = [x for x in (rows if isinstance(rows, list) else [rows]) if isinstance(x, dict)
            and x.get("integrationID", provider) == provider and isinstance(x.get("value"), dict)]
    rows.sort(key=lambda x: not x.get("active"))  # the active credential first
    if provider == COPILOT:
        return _copilot_key(rows)
    # An OAuth login the user switched to (`opencode auth switch`) over an older key: the key
    # was billed, the login OpenCode itself would use ignored (#1110, 2026-11-23)
    # (a login alone is refused below, as it always was). Any active credential that isn't a
    # key, not only OAuth or external: a type OpenCode adds later (1.x had `wellknown`) would
    # otherwise bill the inactive key the same way (the review of #1110, 2026-11-23)
    active = rows[0]["value"].get("type") if rows and rows[0].get("active") and any(
        r["value"].get("type") == "key" for r in rows) else None
    if active and active != "key":
        what = ("comes from an external source" if active == "external" else
                "is an OAuth login, whose tokens rotate" if active == "oauth" else
                f"is a {active} credential, not an API key")
        raise KeyholeError(f"{NEEDS}: {provider}'s active credential {what}: `opencode auth "
                           f"switch` to its API key, or store one with `{login(provider)}`")
    for row in rows:
        v = row["value"]
        if v.get("type") == "key" and isinstance(v.get("key"), str) and v["key"].strip():
            value = v["key"].strip()  # a paste's newline: OpenCode trims on /connect, not a hand edit
            if not KEY_CHARS.fullmatch(value):
                raise KeyholeError(f"can't use {provider}'s stored key: it holds a character an "
                                   f"HTTP header can't carry; store it again with `{login(provider)}`")
            return Key(provider, value)
    kinds = {row["value"].get("type") for row in rows}
    if "oauth" in kinds:
        from . import models
        if own := models.signin(provider):  # the provider's own cause (#1191)
            raise KeyholeError(f"{NEEDS}: {provider} is signed in with {own[0]}: {own[1]}; {own[2]}")
        raise KeyholeError(f"{NEEDS}: {provider} is signed in with OAuth, whose tokens rotate")
    if "external" in kinds:
        raise KeyholeError(f"{NEEDS}: {provider}'s credential comes from an external source")
    # none stored: the variable OpenCode names, from this runner's environment (#1189). It
    # refused here before ("only in the environment, which agents don't get") and sent the user
    # to /connect in OpenCode's TUI, though the runner held the variable and the agent never did
    if var := env_var or _env_only(provider):
        return _from_env(provider, var)
    if _bedrock(provider, package):  # an AWS login or profile: SigV4, which a header swap can't do
        raise KeyholeError(f"{NEEDS}: {provider} signs each request (SigV4) without a Bedrock "
                           "API key stored in OpenCode")
    raise KeyholeError(f"{NEEDS}: OpenCode has no key stored for {provider}")


def _copilot_key(rows: list) -> Key:
    """GitHub Copilot's sign-in as a Key (#1191), from ``rows`` (`auth export`'s, the active one
    first): the credential OpenCode itself would use, the first. An OAuth one is held only with
    `expires: 0`, OpenCode 2.3.2's device login (`access` = `refresh` = the GitHub token, which
    `Credential.expiring` never refreshes): a token that rotates would sign the user's own
    OpenCode out once a copy of it was refreshed. Its `enterpriseUrl` and `apiEndpoint` go with it
    (copilot_endpoint)."""
    if not rows:
        raise KeyholeError(f"{NEEDS}: OpenCode has no GitHub Copilot sign-in: /connect in OpenCode "
                           "signs in (GitHub Copilot)")
    v = rows[0]["value"]
    if v.get("type") == "key" and isinstance(v.get("key"), str) and v["key"].strip():
        token = v["key"].strip()
    elif v.get("type") != "oauth":
        raise KeyholeError(f"{NEEDS}: {COPILOT}'s credential comes from an external source")
    elif v.get("expires") != 0:
        raise KeyholeError(f"{NEEDS}: {COPILOT}'s sign-in expires and rotates its token, which "
                           "OpenCode 2.3's Copilot login never did: /connect in OpenCode signs in "
                           "again (GitHub Copilot)")
    else:
        token = v.get("access") if isinstance(v.get("access"), str) else ""
        token = token.strip()
    if not token:
        raise KeyholeError(f"{NEEDS}: {COPILOT}'s sign-in holds no token: /connect in OpenCode signs "
                           "in again (GitHub Copilot)")
    if not KEY_CHARS.fullmatch(token):
        raise KeyholeError(f"can't use {COPILOT}'s sign-in: its token holds a character an HTTP "
                           "header can't carry; /connect in OpenCode signs in again")
    meta = v.get("metadata") if isinstance(v.get("metadata"), dict) else {}
    return Key(COPILOT, token, meta={k: meta[k] for k in ("enterpriseUrl", "apiEndpoint")
                                if isinstance(meta.get(k), str) and meta[k].strip()})


def copilot_user_url(meta: dict) -> str:
    """Where GitHub says a Copilot account's own API endpoint (`endpoints.api`): the plugin's
    userURL, on the enterprise's domain for a GitHub Enterprise sign-in."""
    ent = str(meta.get("enterpriseUrl") or "").strip()
    domain = re.sub(r"^https?://", "", ent).rstrip("/")
    return f"https://{f'api.{domain}' if domain else 'api.github.com'}/copilot_internal/user"


def _https_root(url) -> str | None:
    """``url`` as an API root the keyhole may send the token to: https, a host, no user, query or
    fragment, without its trailing slash; else None."""
    if not isinstance(url, str) or not url.strip():
        return None
    u = urllib.parse.urlsplit(url.strip())
    if u.scheme != "https" or not u.hostname or "@" in u.netloc or u.query or u.fragment \
            or not QUERY.fullmatch(url.strip()):
        return None
    return url.strip().rstrip("/")


def copilot_endpoint(key: Key) -> str | None:
    """The Copilot account's own API root, as GitHub says it now (`endpoints.api` of
    copilot_internal/user, asked with the token, outside the lane, the plugin's lookup on each of
    its refreshes: the endpoint changes with the plan); else the sign-in's stored `apiEndpoint`;
    else None (the catalog's base serves). Never from a request. An account GitHub says has no
    Copilot chat is refused, as OpenCode's own login refuses it."""
    from .webpush import tls
    req = urllib.request.Request(copilot_user_url(key.meta), headers={
        "Accept": "application/json", "Authorization": f"Bearer {key.value}",
        "User-Agent": "workbench-keyhole", "X-GitHub-Api-Version": COPILOT_USER_API})
    opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls()))
    user = None
    began = time.monotonic()
    try:
        with opener.open(req, timeout=COPILOT_LOOKUP_S) as r:
            user = json.loads(r.read(1 << 20))
            console.detail("keyhole", "GET", host=req.host, path=req.selector, status=r.status,
                           ms=_ms(began))
    except Exception as e:  # GitHub's hiccup: the stored endpoint, else the catalog's (never its text)
        # the operator's log (2026-12-06): the failed call, its host and how it failed (an
        # HTTPError's status, never its body); nothing said it before
        console.say("keyhole", "Copilot's endpoint lookup failed: the stored or the catalog's serves",
                    host=req.host, path=req.selector, status=getattr(e, "code", None),
                    err=console.err(e), ms=_ms(began))
    if isinstance(user, dict) and user.get("chat_enabled") is False:
        raise KeyholeError(f"{COPILOT}: GitHub says this account has no Copilot chat (an active "
                           "Copilot plan, or a seat from an organization, gives it)")
    api = (user.get("endpoints") or {}).get("api") if isinstance(user, dict) and isinstance(
        user.get("endpoints"), dict) else None
    return _https_root(api) or _https_root(key.meta.get("apiEndpoint"))


def copilot_upstream(base_url: str, root: str | None) -> str:
    """The keyhole's upstream for a Copilot model: the account's ``root`` with the catalog base's
    path (`/v1` for a model on Copilot's Anthropic Messages route, none for its OpenAI ones:
    github-copilot/models.ts routeFor), or the catalog's base as it is without a root or for a
    path of another shape."""
    path = urllib.parse.urlsplit(base_url).path.rstrip("/")
    if not root or path not in ("", "/v1"):
        return base_url
    return root + path


def _env_only(provider: str) -> str:
    """The variable `opencode auth list` names as ``provider``'s key, if any."""
    r = _opencode("auth", "list", "--format", "json")
    try:
        rows = json.loads(r.stdout) if r.returncode == 0 else []
    except ValueError:
        return ""
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and provider in (row.get("id"), row.get("name")):
            for c in row.get("connections") or []:
                if isinstance(c, dict) and c.get("type") == "env" and c.get("name"):
                    return str(c["name"])
    return ""


def layer_options(kh: "Keyhole") -> dict:
    """provider.<p>.options for the config layer (and rules_env's restatement): the keyhole's
    base and the token as the dummy key, never the key. The base mirrors the upstream's path, so
    each package posts where it would upstream (the module's docstring):
    - bearer, DeepInfra: upstream https://api.deepinfra.com/v1/openai, base
      http://127.0.0.1:<port>/v1/openai, posted to …/v1/openai/chat/completions, the token in
      `Authorization: Bearer`;
    - anthropic: upstream https://api.anthropic.com/v1, base http://127.0.0.1:<port>/v1, posted to
      …/v1/messages?beta=true, the token in `x-api-key`."""
    return {"baseURL": kh.base, "apiKey": kh.token}


# The keyhole's lines for runner.log (Keyhole.log) open with this, and one names what a refused
# request asked for, the agent's own text (a `model` it wrote, 120 characters of it)
SAYS = "keyhole: "
_REFUSED_LINE = re.compile(r"refused (.*) \(this task runs (.*)\)", re.S)
# What a request the keyhole answered with an error was, for the operator's log (Handler.tell):
# REFUSALS are the keyhole's own (the path, the query, the token, the body, the model, what the
# meter can't see, the day cap), any other word the provider's or the network's
REFUSALS = frozenset({"path", "query", "token", "body", "model", "unmetered", "cap"})


def said(line: str) -> str:
    """One of the keyhole's lines (Keyhole.log's: its start, a refused model, a failed handler)
    as the operator's log says it (console.py, 2026-12-06): without its `keyhole: `, which the
    line's src says, and without what a refused request named. That name is the agent's text,
    which no line of the log carries; its length stands for it."""
    text = line[len(SAYS):] if line.startswith(SAYS) else line
    if text.startswith("refused "):  # Keyhole.refused's: the name is everything before its last words
        m = _REFUSED_LINE.fullmatch(text)
        return (f"refused a request naming {console.elide(m[1])} (this task runs {m[2]})" if m
                else "refused a request")
    return text


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    log = staticmethod(lambda line: None)

    def server_bind(self):
        # not HTTPServer's, which looks the host's name up between bind and listen (#950)
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def handle_error(self, request, client_address):
        # socketserver's prints the traceback to stderr (runner.log), and a ValueError from
        # http.client quotes the header it refused, the key in it (the review, 2026-11-23): one
        # line, the exception's type only
        self.log(f"keyhole: a request failed ({sys.exc_info()[0].__name__})")


class Keyhole:
    """The proxy for one task's model: ``model`` (a models.Model: id, provider, name), ``key``
    (a Key), ``upstream`` (the catalog's API base: never anything from a request), ``protocol``
    (one of PROTOCOLS), ``query`` (what each forwarded query gets set: upstream_query). It serves
    at once, from a daemon thread, on 127.0.0.1 (never localhost, which may be ::1 first).
    ``on_usage(usage)`` gets each response's usage, once, before its end marker (`[DONE]`,
    `message_stop`, `response.completed`) or else its last byte
    goes to OpenCode (the meter, #1019, #1114), and a response cut before its end an estimate
    marked `cut` (_cut_usage, #1276), and close() books each still in flight so (#1349), each
    noted under the task's FLYING_DIR meanwhile for a runner killed before it closes (#1801);
    ``on_health(state, why, until)``
    each outcome (ok, no_credit, rate_limited, unreachable); ``room(body, size)`` is asked before
    each request is sent on (the meter's spend room: negative is refused); ``worst(body, size)``
    the request's worst case in dollars, held against the room while it is in flight (#1778);
    ``log`` the start and refusal lines (runner.log: the runner's stdout)."""

    def __init__(self, task, model, key: Key, upstream: str, protocol: str = "bearer", *,
                 timeout: float | None = None, on_usage=None, on_health=None, log=None,
                 hold: float | None = None, room=None, order=None, query=None, worst=None):
        if not isinstance(key, Key):
            raise TypeError("key must be a Key")
        if protocol not in PROTOCOLS:
            raise KeyholeError(f"{NEEDS}: {model.provider} takes its key in a way the keyhole "
                               "doesn't speak")
        up = urllib.parse.urlsplit(upstream)
        if up.scheme not in ("https", "http") or not up.hostname:
            raise KeyholeError(f"{model.id}'s API base isn't an http(s) URL")
        self.task, self.model, self._key, self.protocol = task, model, key, protocol
        self.query = {str(k): str(v) for k, v in (query or {}).items()}
        # OpenRouter's backends, as the role chose them (task.json `order`, #1021): every request
        # is routed to them alone, and a response from another is an event and a report line
        self.order = [str(b) for b in order or () if str(b).strip()]
        self._up = up
        self.upstream_path = up.path.rstrip("/")
        self.timeout = timeout if timeout is not None else _timeout(task)
        self.on_usage = on_usage or (lambda usage: None)
        self.on_health = on_health or (lambda state, why, until: None)
        self.room = room
        self.worst_hook = worst
        self.stopped: str | None = None  # close(reason): every model request refused from now on
        self.log = log or (lambda line: print(line, flush=True))
        self.token = secrets.token_urlsafe(32)
        console.secret(self.token)  # the operator's log knows it by value before its first line
        # the task's name for that log's lines, and what its close line counts: the requests
        # answered, those the keyhole refused, those that failed past it, the answers cut short;
        # `_told` the kinds of refusal and failure said once at normal (Handler.tell)
        self.name = getattr(task, "name", None)
        self.home = store.home()  # the state directory its lines belong to (say)
        self.counts = {"requests": 0, "refused": 0, "failed": 0, "cut": 0}
        self._told: set = set()
        self.room_failed: Exception | None = None  # the meter's room hook raised: not yet said
        self.note_failed: Exception | None = None  # an in-flight note's write failed: not yet said
        self.usage_failed: Exception | None = None  # the meter's usage hook raised: not yet said
        self._hold = hold
        self.closed = False
        self._marked = False  # status ratelimit written and not yet cleared
        self._refused: set[str] = set()
        self._lock = threading.Lock()
        # the requests sent on and not yet answered in full (Handler.lift): close() books each as
        # cut (#1349); bookings one at a time, so a handler's own and close()'s never both land
        self._flying: set = set()
        self._booking = threading.RLock()
        # #1778: the room is asked and a request put in flight as one step (two at once each passed
        # a room that counted neither), and a request waiting for room wakes on each landing
        self._admit = threading.Lock()
        self._moved = threading.Condition(self._lock)
        self._landed = 0
        st = task.status if task is not None else {}
        self.served = st.get("served") if isinstance(st.get("served"), dict) else None
        # where each request in flight is noted, and what every note says of the model (#1801)
        self.flying = task.dir / FLYING_DIR if task is not None else None
        self.priced = {"model": model.id, "provider": model.provider,
                       "cost": (getattr(model, "config", None) or {}).get("cost"),
                       "cloud": bool(getattr(model, "cloud", False)),
                       "free": bool(getattr(model, "free", False)),
                       "yours": "cost" in (getattr(model, "extra", None) or {})}
        self._server = _Server(("127.0.0.1", 0), _handler(self))
        self._server.log = self.log
        self.port = self._server.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}{self.upstream_path}"
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.1,), daemon=True,
                                        name=f"keyhole-{self.port}")
        self._thread.start()

    def __repr__(self) -> str:
        return f"Keyhole({self.model.id} on 127.0.0.1:{self.port})"

    @property
    def hold(self) -> float:
        """How long one request is held through a rate limit or outage: RATE_HOLD_S, read each
        request, unless given."""
        return RATE_HOLD_S if self._hold is None else self._hold

    def close(self, reason: str | None = None) -> None:
        """Shut the keyhole down; with ``reason``, keep serving but refuse every model request
        at once (the spend stop, #1019): a 400 OpenCode doesn't retry, so a round stopped for
        spend never waits out a retry loop. Either way a held request stops holding (#1020)."""
        if reason is not None:
            self.stopped = reason  # said in the operator's log by the runner, whose call it is
            return
        with self._lock:
            was = self.closed
            self.closed = True  # a held request stops holding, and none goes out from now on
            flying = list(self._flying)
            self._moved.notify_all()
        self._server.shutdown()
        self._server.server_close()
        if not was:  # once: what it served, and the answers still in flight, booked as cut below
            self.say("closed", model=self.model.id, port=self.port,
                        in_flight=len(flying), **self.counts)
        # a response still in flight dies with the runner, whose finally this is (wb stop, wb
        # discard, wb stop --all): its handler books its cut only when a write to OpenCode fails,
        # which waits for the provider's next chunk, and the handler threads are daemons. While
        # DeepInfra wrote a tool call it doesn't stream, nothing came, and the request was never
        # booked (#1349, bar loop round 9, 2026-11-24): booked here, before the runner exits
        for h in flying:
            h.book_cut(closing=True)
        self.unsaid()  # a hook that failed booking those

    def unsaid(self) -> None:
        """The hooks' failures not yet in the operator's log, said now: each is caught under one
        of the keyhole's locks (the booking lock, the one that admits requests), where no line
        is written, so a request's end (Handler.tell) and close say them. The first of a kind at
        normal, the rest at verbose."""
        for attr, kind, text in (
                ("usage_failed", "usage", "the meter's usage hook failed: a response's spend is not booked"),
                ("room_failed", "room", "the meter's room check failed: a request went out with the day "
                                         "cap unchecked"),
                ("note_failed", "note", "a request's in-flight note was not written: a kill now books "
                                         "nothing for it")):
            if (e := getattr(self, attr)) is not None:
                setattr(self, attr, None)
                first = self.once(kind)
                (self.say if first and kind != "note" else self.detail)(text, err=console.err(e))

    def reopen(self) -> None:
        """Serve model requests again after close(reason): a runner that waited behind another
        task's told spend stop goes on once the cap is raised (runner._cap_wait, #1344)."""
        self.stopped = None  # said in the operator's log by the runner (runner._keyhole_said)

    def say(self, text: str, /, **fields) -> None:
        """A NORMAL line of this keyhole's in the operator's log, its task named. Only into the
        state directory it was started in: the log's path is read anew for each line, and a
        keyhole closed after its WB_HOME was put back (a test's cleanup runs after its
        environment is restored) wrote its last line into the user's own log (2026-12-06: 28
        `closed task=t-kh` lines of a test run). A runner's home never changes, so there this
        refuses nothing."""
        if store.home() == self.home:
            console.say("keyhole", text, task=self.name, **fields)

    def detail(self, text: str, /, **fields) -> None:
        """A VERBOSE line, as say."""
        if console.verbose() and store.home() == self.home:
            console.detail("keyhole", text, task=self.name, **fields)

    def once(self, *kind) -> bool:
        """Whether ``kind`` is said for the first time by this keyhole: the operator's log gets
        the first refusal or failure of each kind at normal, the rest only at verbose and in the
        close line's counts. Each one at normal is the agent's to repeat: a shell loop at the
        keyhole's port with no token would write a line a request."""
        with self._lock:
            if kind in self._told:
                return False
            self._told.add(kind)
            return True

    def tally(self, status, why, cut: bool) -> None:
        """One answered request, for the close line (counts)."""
        with self._lock:
            self.counts["requests"] += 1
            if cut:
                self.counts["cut"] += 1
            if isinstance(status, int) and status >= 400:
                self.counts["refused" if why in REFUSALS else "failed"] += 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # what the handler asks
    def token_ok(self, headers) -> bool:
        """The token in the header the package sends it in: `Authorization: Bearer`, else
        `x-api-key`, `api-key` (Azure's) or `x-goog-api-key` (Gemini's, #1192). Every one of them
        is dropped on the way (CLIENT_AUTH), so which one carried it changes nothing upstream."""
        auth = headers.get("Authorization") or ""
        given = auth[7:].strip() if auth[:7].lower() == "bearer " else next(
            (v for h in ("x-api-key", "api-key", "x-goog-api-key") if (v := headers.get(h))), "")
        return hmac.compare_digest(given.encode(), self.token.encode())

    def refused(self, name: str) -> None:
        with self._lock:
            if name in self._refused:
                return
            self._refused.add(name)
        self.log(f"keyhole: refused {_printable(name)} (this task runs {self.model.id})")

    def auth_header(self) -> tuple[str, str] | None:
        if not self._key.value:  # a local server with no key (start_local): no header at all
            return None
        header = {"anthropic": "x-api-key", "google": "x-goog-api-key", "api-key": "api-key"}
        if name := header.get(self.protocol):
            return name, self._key.value
        # bearer, Bedrock's API key, and the Claude Code subscription's OAuth token (#1895)
        return "Authorization", f"Bearer {self._key.value}"

    def redact(self, text: str) -> str:
        return redact(text, self._key)

    def secret_bytes(self) -> bytes:
        """The key as the answers are scrubbed of it: b"" for one that is no secret (PUBLIC), which
        is never replaced (bytes.replace(b"", …) would put the mark between every byte)."""
        return self._key.value.encode() if self._key.secret else b""

    def saw(self, model, by) -> None:
        """A response named the model that served it (and OpenRouter its provider): status
        `served` when it first appears or changes, and a `served` event."""
        if not isinstance(model, str) or not model:
            return
        now = {"model": model, "by": by if isinstance(by, str) and by else None}
        with self._lock:
            if now == self.served:
                return
            self.served = now
        if self.task is None:
            return
        self.task.set_status(served=now)
        via = f" (via {_printable(now['by'])})" if now["by"] else ""
        self.task.event({"ts": store.now(), "round": self.task.status.get("round", 1),
                         "kind": "served", **now,
                         "text": f"the provider served {_printable(model)}{via}"})
        # the operator's log: the names are the provider's own words (console.foreign), said
        # when they first appear or change, never once a response
        self.say("the provider names the model it serves",
                    asked=self.model.id, served=console.foreign(model, 80),
                    by=console.foreign(now["by"], 60) or None)
        if self.model.provider == privacy.OPENROUTER and privacy.outside_order(now["by"], self.order):
            self.task.event({"ts": store.now(), "round": self.task.status.get("round", 1),
                             "kind": "backend", "by": now["by"],
                             "text": f"OpenRouter served {_printable(now['by'])}, not "
                                     f"{', '.join(_printable(b) for b in self.order)}"})
            self.say("OpenRouter served a backend outside the role's order",
                        by=console.foreign(now["by"], 60), order=len(self.order))

    def route_body(self, body: dict, raw: bytes) -> bytes:
        """The bytes forwarded: an OpenRouter request's `provider` routing set here, not trusted
        to OpenCode (2.3.2 builds it from the model's `settings.provider`, which its resolver
        replaces with the catalog's `canonical` provider id when one is set, model-resolver.ts):
        the role's `order` and `allow_fallbacks: false` over whatever the body had; the rest of
        its `provider` object (data_collection, zdr, only, ignore: each only narrows) kept.
        Any other provider's body goes on byte for byte."""
        if self.model.provider != privacy.OPENROUTER:
            return raw
        given = body.get("provider") if isinstance(body.get("provider"), dict) else {}
        routing = privacy.routing(self.order)
        if not self.order:  # none chosen (a gated --model start): no fallback all the same
            routing.pop("order")
        body["provider"] = {**given, **routing}
        return json.dumps(body).encode()

    def health(self, state: str, why: str = "", until: float | None = None) -> None:
        try:
            self.on_health(state, why, until)
        except Exception as e:  # a hook's failure never fails a model request
            # the provider's state in api-health.json is stale from here: said once (2026-12-06)
            if self.once("health"):
                self.say("the provider's health was not recorded",
                            state=state, err=console.err(e))

    def cooldown(self) -> float:
        """The provider's rate limit as recorded in api-health.json (by any task's keyhole: three
        API tasks of a provider share one account's limit): its `until`, or 0."""
        try:
            from . import models
            row = models.api_health(self.model.provider)
        except Exception as e:
            if self.once("cooldown"):
                self.detail("the provider's cooldown could not be read: none waited", err=console.err(e))
            return 0.0
        if row and row.get("state") == "rate_limited" and isinstance(row.get("until"), (int, float)):
            return float(row["until"])
        return 0.0

    def held(self, kind: str, code, wait: float | None, why: str = "") -> None:
        """Status for a held answer or a queued stretch (#1020): `ratelimit_until` (now + the wait,
        at least HOLD_FLOOR_S) and `ratelimit` {kind, provider, code, since, retry_after}, `since`
        kept while the run goes on; `last` says it. Never the upstream body."""
        if self.task is None:
            return
        now, p = time.time(), self.model.provider
        with self._lock:
            prev = self.task.status.get("ratelimit")
            prev = prev if isinstance(prev, dict) else None
            same = prev is not None and (prev.get("kind") == "queued") == (kind == "queued")
            since = prev["since"] if same and isinstance(prev.get("since"), (int, float)) else now
            row = {"kind": kind, "provider": p, "code": code, "since": since,
                   "retry_after": None if wait is None else round(wait), **({"why": why} if why else {})}
            if kind == "rate_limited":
                last = f"rate-limited by {p} (HTTP {code}): waiting, retry in {wait:.0f} s"
            elif kind == "outage":
                last = f"{p} isn't answering ({f'HTTP {code}' if code else why}): waiting, retry in {wait:.0f} s"
            else:
                last = f"{p} holds the request in its queue: waiting for it to start"
            self.task.set_status(ratelimit_until=now + max(wait or 0, HOLD_FLOOR_S), ratelimit=row,
                                 last=last)
            self._marked = True
        # outside the lock: the operator's log (2026-12-06) gets a hold's start at normal (until
        # now only status `last` said it, overwritten), each later pass of it at verbose. `why` is
        # _short_why's few words, never the upstream's text
        (self.detail if same else self.say)(
            "the provider holds the request" if same else "a provider hold began",
            provider=p, kind=kind, status=code, why=why or None,
            wait_s=None if wait is None else round(wait))

    def answered(self) -> None:
        """The first data after a hold or a queue: both status keys cleared."""
        if self.task is None or not self._marked:
            return
        with self._lock:
            self._marked = False
            self.task.set_status(ratelimit_until=None, ratelimit=None)
        self.say("the provider answered: the hold ended", provider=self.model.provider)

    def quota(self, code: int) -> str:
        """A spent balance or plan: `api_stop` (the runner stops the round, shared with #1019's
        spend stop) and the text OpenCode is answered with."""
        text = f"{self.model.provider} says the account is out of credit (HTTP {code})"
        if self.task is not None:
            self.task.set_status(api_stop={"guard": "quota", "text": text})
        self.say("the provider says the account is out of credit: the round stops",
                 provider=self.model.provider, host=self._up.hostname, status=code)
        return text

    def too_large(self, code: int, text: str) -> str:
        """A request over the per-minute token limit by itself (#1380): `api_stop` with guard
        `refused`, the provider's words in its text, and the text OpenCode is answered with."""
        said = _error_said(text)
        text = f"{self.model.provider} refused the request (HTTP {code})" + (f": {said}" if said else "")
        if self.task is not None:
            self.task.set_status(api_stop={"guard": "refused", "text": text})
        # its status, never the provider's words (they quote the request's size, and may more)
        self.say("the provider refused a request over its per-minute limit: the round stops",
                 provider=self.model.provider, host=self._up.hostname, status=code)
        return text

    def unreachable(self, why: str) -> str:
        """This machine's setup can't reach the provider (a certificate that doesn't verify, a
        proxy refusing the tunnel): `api_stop` with guard `setup`, so the round stops at once and
        isn't revived, and the text OpenCode is answered with. As a 502 it was held, read as the
        provider's outage for 10 minutes, then run again (#1080, 2026-11-23)."""
        text = f"this machine can't reach {self.model.provider} ({self._up.hostname}): {why}"
        if self.task is not None:
            self.task.set_status(api_stop={"guard": "setup", "text": text})
        # the exception's words are urllib's or ssl's: as foreign text (console.foreign)
        self.say("this machine's setup can't reach the provider: the round stops",
                 provider=self.model.provider, host=self._up.hostname, why=console.foreign(why, 120))
        return text

    def usage(self, usage) -> None:
        try:
            self.on_usage(usage)
        except Exception as e:
            # a response's spend was not booked, and nothing said so (2026-12-06): said at the
            # request's end (Handler.tell) or at close, never here, under the booking lock
            self.usage_failed = e

    def refusal(self, body: dict, size: int, flying: float = 0.0) -> str | None:
        """Why this request isn't sent on, or None: the keyhole was closed with a reason, or
        the meter's room for it is negative (the day cap, #1019); IN_FLIGHT when it is less than
        ``flying``, the worst cases of the requests still in flight (#1778)."""
        if self.stopped:
            return self.stopped
        if self.room is None:
            return None
        try:
            left = self.room(body, size)
        except Exception as e:  # the meter's failure never fails a request
            # ... and the request goes out with the day cap unchecked: said at the request's end
            # (Handler.tell), never here, under the lock that admits the requests one at a time
            self.room_failed = e
            return None
        if not isinstance(left, (int, float)):
            return None
        return SPEND_REFUSED if left < 0 else IN_FLIGHT if left < flying else None

    def worst(self, body, size: int) -> float:
        """A request's worst case in dollars as the room prices it (the meter's `worst`), held
        against the room while it is in flight (#1778); 0 without the hook or on its failure."""
        try:
            w = self.worst_hook(body, size) if self.worst_hook is not None else 0.0
        except Exception as e:
            if self.once("worst"):
                self.detail("the meter's worst case failed: none held for the request", err=console.err(e))
            return 0.0
        return float(w) if isinstance(w, (int, float)) and w > 0 else 0.0

    def connection(self) -> http.client.HTTPConnection:
        """A fresh upstream connection (one per request: parallel requests never share one),
        through wb's own https_proxy (CONNECT) unless NO_PROXY covers the host or it is this
        machine."""
        up = self._up
        host, port = up.hostname, up.port or (443 if up.scheme == "https" else 80)
        if up.scheme == "http":  # a server of the user's own (or a test's): no proxy, no TLS
            return http.client.HTTPConnection(host, port, timeout=self.timeout)
        proxy = None
        if host not in LOOPBACK and not urllib.request.proxy_bypass_environment(host):
            proxy = urllib.request.getproxies_environment().get("https")
        # webpush's context: the default one, plus macOS's own bundle when Python's store is empty
        # (python.org's Python before Install Certificates.command). The bare default failed every
        # request there while OpenCode, with Bun's CAs, worked (#1080, 2026-11-23).
        from .webpush import tls
        ctx = tls()
        if not proxy:
            return http.client.HTTPSConnection(host, port, timeout=self.timeout, context=ctx)
        p = urllib.parse.urlsplit(proxy if "://" in proxy else f"http://{proxy}")
        conn = http.client.HTTPSConnection(p.hostname, p.port or 80, timeout=self.timeout,
                                           context=ctx)
        tunnel = {}
        if p.username is not None:
            cred = f"{urllib.parse.unquote(p.username)}:{urllib.parse.unquote(p.password or '')}"
            tunnel["Proxy-Authorization"] = "Basic " + base64.b64encode(cred.encode()).decode()
        conn.set_tunnel(host, port, headers=tunnel)
        return conn

    @property
    def upstream_host(self) -> str:
        return self._up.netloc.rpartition("@")[2]


def _timeout(task) -> float:
    """The upstream socket's timeout: the task's silence limit + 60 s (a reasoning model is silent
    as long as it thinks)."""
    if task is None:
        return 960.0
    from . import runner
    try:
        return runner.limit(task, "silence") + 60
    except Exception:
        return 960.0


def _printable(text: str) -> str:
    return redact(re.sub(r"[^\x20-\x7e]", "?", str(text)))[:120]


def _too_large(text: str) -> bool:
    """Whether a 429's body says the request alone is over a per-minute limit (#1380)."""
    if TOO_LARGE.search(text):
        return True
    m = LIMIT_ASKED.search(text)
    return bool(m) and int(m[2].replace(",", "") or 0) > int(m[1].replace(",", "") or 0)


def _error_said(text: str) -> str:
    """An error body's message (`error.message` or `message` of its JSON), else its first line:
    redacted, printable, at most 200 characters."""
    try:
        doc = json.loads(text)
    except ValueError:
        doc = None
    err = doc.get("error") if isinstance(doc, dict) else None
    said = err.get("message") if isinstance(err, dict) else doc.get("message") if isinstance(doc, dict) else None
    said = said if isinstance(said, str) and said.strip() else text
    return _first_line(re.sub(r"[^\x20-\x7e\n]", "?", said))


def _retry_after(value: str | None) -> float:
    """Retry-After (seconds or an HTTP date) as an epoch time; RATE_LIMIT_SECS without one."""
    now = time.time()
    if value:
        try:
            return now + max(0.0, float(value))
        except ValueError:
            try:
                return parsedate_to_datetime(value).timestamp()
            except (TypeError, ValueError, IndexError):
                pass
    return now + RATE_LIMIT_SECS


def _after_secs(value: str | None) -> float | None:
    """Retry-After as seconds from now (seconds or an HTTP date), or None without one."""
    if not value:
        return None
    return max(0.0, _retry_after(value) - time.time())


# Google's rate signals in a 429 body (google.rpc QuotaFailure and RetryInfo): a quota id per
# minute (`GenerateRequestsPerMinutePerProjectPerModel-FreeTier`), and the wait it asks
_PER_MINUTE = re.compile(r"PerMinute")
_RETRY_DELAY = re.compile(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"')


def _google_rate(text: str) -> tuple[bool, float | None]:
    """(a per-minute quota, RetryInfo's retryDelay in seconds or None) of an upstream error's
    body. Only a per-minute quota is a rate: a daily one waits past any hold, as a spent
    balance does."""
    delay = _RETRY_DELAY.search(text or "")
    return bool(_PER_MINUTE.search(text or "")), float(delay.group(1)) if delay else None


def _unreachable_why(kh: Keyhole, e: Exception) -> str:
    if isinstance(e, ssl.SSLCertVerificationError):
        return (f"its certificate didn't verify ({getattr(e, 'verify_message', '') or e})"
                + ("; Python has no CA certificates: on macOS run its Install "
                   "Certificates command" if sys.platform == "darwin" else ""))
    if isinstance(e, socket.gaierror):
        return f"no address for it ({e.strerror or e})"
    return str(e) or type(e).__name__


def _transient(e: Exception) -> bool:
    """A failure that may pass on its own (refused, reset, DNS, TLS, a timeout): held. Not a
    certificate that doesn't verify, nor a proxy refusing the tunnel: those are the setup's, and
    stop the round at once (_setup_failure, #1080)."""
    if isinstance(e, ssl.SSLCertVerificationError):
        return False
    return isinstance(e, (ConnectionError, socket.gaierror, socket.timeout, TimeoutError,
                          ssl.SSLError, http.client.IncompleteRead))


def _setup_failure(e: Exception) -> bool:
    """A transport failure that is this machine's setup, never passing on its own: a certificate
    that doesn't verify, or the proxy refusing the tunnel (http.client's "Tunnel connection
    failed: 403 …", or 407 for its login). Only a 4xx: a proxy's 502, 503 or 504 is the
    provider's host down or slow behind it, an outage that keeps its old path (the review of
    #1080, 2026-11-23)."""
    return isinstance(e, ssl.SSLCertVerificationError) or (
        isinstance(e, OSError) and str(e).startswith("Tunnel connection failed: 4"))


def _short_why(e: Exception) -> str:
    """A transport failure in a few words, for status `ratelimit` and the stop's text."""
    if isinstance(e, ConnectionRefusedError):
        return "connection refused"
    if isinstance(e, ConnectionResetError):
        return "connection reset"
    if isinstance(e, socket.gaierror):
        return "no address"
    if isinstance(e, ssl.SSLError):
        return "TLS error"
    if isinstance(e, (socket.timeout, TimeoutError)):
        return "timed out"
    return "no connection"


def _handler(kh: Keyhole):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "workbench-keyhole"
        sys_version = ""
        retry_delay = None  # the last upstream error's RetryInfo wait (read_error, Google's)

        # one request's answer (lift): its usage so far, its end marker seen, what streamed
        flight = False  # sent on and not yet answered in full or with an error: in kh._flying
        settled = False  # booked by kh.close(): nothing more of it is booked (#1349)
        note = None  # its file in kh.flying while in flight, None once booked or landed (#1801)
        ours = True  # its booking is this keyhole's: False once meter.book_left claimed its note
        noted = 0.0  # when the note was last written (monotonic)
        rnd = None   # the task's round when it went out
        reserve = 0.0  # its worst case in dollars, held against the room while in flight (#1778)
        used, ended, sse, tokens = None, False, False, 0
        said = deltas = streamed = 0
        started = queued = booked = False  # booked: some usage of this answer went to kh.usage
        # one request's line in the operator's log (tell): the status answered, why an error
        # was (REFUSALS, else the provider's or the network's), when it came, the passes sent
        # upstream, its body's size, the usage booked for it and whether its answer was cut
        sent = why = None
        came = 0.0
        passes = size_in = 0
        counted, cut = None, False

        def log_message(self, *args):  # nothing about a request reaches runner.log
            pass

        def handle_one_request(self):
            """A request, and its one line in the operator's log once it is answered (tell):
            the one place every answer passes, whatever refused, forwarded or failed it."""
            self.sent = self.why = self.counted = None
            self.came, self.passes, self.size_in, self.cut = 0.0, 0, 0, False
            try:
                super().handle_one_request()
            finally:
                self.tell()

        def parse_request(self):
            # The request's clock starts once its first line is read, never before the wait for
            # it: the connection is kept open (HTTP/1.1) and handle_one_request blocks reading
            # the next request's line, so stamped there a request's ms counted the idle time
            # before it. Two POSTs on one connection, 1.5 s apart, to an upstream answering in
            # 15 ms said ms=15 then ms=1512: every request after a tool run carried the tool's
            # time as the provider's (the review of 2026-12-06).
            self.came = time.monotonic()
            return super().parse_request()

        def took(self):
            """Milliseconds since the request's first line was read; None when none was parsed
            (a line over the limit is answered 414 before parse_request: its wait is no time)."""
            return _ms(self.came) if self.came else None

        def send_response(self, code, message=None):
            self.sent = code  # every answer's status passes here: tell's
            super().send_response(code, message)

        def route_word(self) -> str:
            """The request's route as a line may say it: one of the protocol's own words, never
            the path as it came (a refused one is whatever the agent's shell wrote)."""
            try:
                rest = self.route(self.command) if self.command in ("GET", "POST") else None
            except Exception:
                rest = None
            if rest is None:
                return "other"
            if kh.protocol == "google":
                return "streamGenerateContent"
            return "converse-stream" if kh.protocol == "converse" else rest

        def tell(self) -> None:
            """This request in the operator's log (console.py, 2026-12-06), one line whatever
            it was, never a line a chunk: at verbose each request (its model, route, status,
            milliseconds, passes upstream, bytes and the tokens booked); at normal the first
            refusal or failure of each kind (Keyhole.once), which until now only the client
            was told. Names, counts and sizes: no path as it came, no header, no body."""
            try:
                code = self.sent
                if code is None:
                    # the connection closed with no request on it; or one came and got no
                    # answer (drop: OpenCode hung up while it was held, or the keyhole closed)
                    if self.size_in:
                        kh.detail("a request was dropped unanswered: its client or the keyhole had gone",
                                  model=kh.model.id, route=self.route_word(), ms=self.took(),
                                  passes=self.passes or None, bytes_in=self.size_in)
                    return
                bad = isinstance(code, int) and code >= 400
                why = self.why or ("upstream" if bad else None)
                kh.tally(code, why, self.cut)
                kh.unsaid()  # a hook's failure met under a lock on the way
                # a refused model or option is said already, once a name (Keyhole.refused)
                first = bad and why not in ("model", "unmetered") and kh.once(code, why)
                if not first and not console.verbose():
                    return
                used = self.counted if isinstance(self.counted, dict) else {}
                (kh.say if first else kh.detail)(
                    ("refused a request" if why in REFUSALS else "a request failed")
                    if bad else "request", model=kh.model.id,
                    method=getattr(self, "command", None), route=self.route_word(), status=code,
                    why=why, ms=self.took(), passes=self.passes or None,
                    upstream=kh._up.hostname if self.passes else None,
                    # `streamed` is the last pass's (lift zeroes it): none sent on, none to say
                    bytes_in=self.size_in or None, bytes_out=(self.streamed if self.passes else 0) or None,
                    in_tokens=_tokens(used, "prompt_tokens", "input_tokens", "inputTokens",
                                      "promptTokenCount"),
                    out_tokens=_tokens(used, "completion_tokens", "output_tokens", "outputTokens",
                                       "candidatesTokenCount"),
                    cut=1 if self.cut else None)
            except Exception:  # a line lost, never a request
                pass

        def lift(self, tokens: int, reserve: float = 0.0) -> bool:
            """A request about to go out, ``tokens`` its input as the room reckons it (a cut's
            estimate), ``reserve`` its worst case held against the room (#1778): in flight
            (kh._flying) until land(); False once the keyhole is closed (it isn't sent)."""
            with kh._lock:
                if kh.closed:
                    return False
                self.reserve = reserve
                self.used, self.ended, self.sse, self.tokens = {}, False, False, tokens
                self.said = self.deltas = self.streamed = 0
                self.started = self.queued = self.booked = False
                self.ours = True
                self.flight = True
                kh._flying.add(self)
                # named under the lock: a close() from here on books it and unnotes it, and the
                # write below then finds it None, never a note left behind for a booked request
                self.note = kh.flying / f"{secrets.token_hex(8)}.json" if kh.flying else None
            self.rnd = kh.task.status.get("round") if kh.task is not None else None
            self.write_note(force=True)  # before it goes out: a kill from here on finds it
            return True

        def write_note(self, force: bool = False):
            """This request's note (#1801): what book_cut would book from it, written at once
            (``force``) or at most every FLYING_EVERY_S. Under kh._booking, so never after it was
            booked and unnoted, nor once meter.book_left claimed it (its runner taken for dead)."""
            if self.note is None or (not force and time.monotonic() - self.noted < FLYING_EVERY_S):
                return
            with kh._booking:
                if self.note is None:
                    return
                if self.note.with_suffix(CLAIM).exists():  # booked by book_left: never noted again
                    self.note, self.ours = None, False
                    return
                self.noted = time.monotonic()
                try:
                    store.write_json(self.note, {
                        **kh.priced, "ts": round(time.time(), 3), "round": self.rnd,
                        "tokens": self.tokens, "out": self.out_so_far(), "used": self.used or {},
                        "queued": self.queued, "started": self.started})
                except OSError as e:  # a full disk never fails the request: close() still books it
                    kh.note_failed = e  # said at the request's end (tell), never under this lock

        def unnote(self) -> bool:
            """Its note claimed and removed (under kh._booking), before its usage is booked: a
            kill between the two loses a booking, never makes two (#1801). False when
            meter.book_left claimed it first (a reap took the runner for dead: another machine's
            asleep): its booking is that one, and none of it is booked here."""
            with kh._booking:
                note, self.note = self.note, None
                if note is None:
                    return self.ours
                claim = note.with_suffix(CLAIM)
                try:
                    os.close(os.open(claim, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600))
                except FileExistsError:
                    self.ours = False
                except OSError:  # no room for the claim: booked here, as before the notes
                    claim = None
                for p in (note, claim) if self.ours else (note,):
                    if p is not None:
                        with contextlib.suppress(OSError):
                            p.unlink(missing_ok=True)
                return self.ours

        def land(self):
            """Answered in full, or with an error (no cut to book): out of flight, its worst case
            no longer held, and a request waiting for room woken (#1778)."""
            self.unnote()
            with kh._lock:
                self.flight = False
                kh._flying.discard(self)
                kh._landed += 1
                kh._moved.notify_all()

        def admit(self, tokens: int, body: dict | None, size: int, reserve: float):
            """Put this request in flight (lift) once the room, less the worst cases of the
            requests already in flight, fits it: asked and lifted as one step, so two requests at
            once never both pass a room that counted neither. N parallel requests (an agent's
            own, straight to the keyhole's port) each passed the room alone, and a task overshot
            the cap by all of them (#1778, 2026-12-04). Room only once one in flight lands: wait
            for it, as OpenCode's own parallel requests near the cap would otherwise stop the
            round. (True, None): in flight; (False, why): refused; (False, None): closed, or
            OpenCode hung up. The room is asked here every time, never left to do_POST's: one
            in flight that lands between them books its spend after that check, and a request
            napping through another task's 429 meanwhile went out on a room that counted neither
            its reserve nor its cost (#1778's review, 2026-12-04)."""
            while True:
                with kh._admit:
                    with kh._lock:  # read as one: a landing after them wakes the wait below
                        flying = sum(h.reserve for h in kh._flying) if body is not None else 0.0
                        seen = kh._landed
                    # the whole room each time: a spend stop or a booking since any earlier check
                    why = kh.refusal(body, size, flying) if body is not None else None
                    if why != IN_FLIGHT:
                        if why:
                            return False, why
                        return self.lift(tokens, reserve), None
                while kh._landed == seen:
                    if kh.closed or kh.stopped or self.gone():
                        break
                    with kh._lock:
                        if kh._landed == seen:
                            kh._moved.wait(0.25)
                if kh.closed or self.gone():
                    return False, None

        def book_cut(self, closing: bool = False):
            """This answer cut before its end booked as the usage it is billed at least (#1276),
            once: from its own failed write or read, or from kh.close() (``closing``) when the
            runner exits with it waiting on a silent provider, or on the head of an answer the
            provider is still thinking over (#1349). One still in the provider's queue never ran,
            so isn't billed; usage that came after its end marker is booked as it came."""
            with kh._booking:
                if self.settled:
                    return
                if self.flight and not self.ended and not (self.queued and not self.started):
                    self.used = _cut_usage(self.used, self.tokens, self.out_so_far())
                    self.ended = True  # its cut booked: never a second
                self.settled = closing
                # booked here or not at all: meter.book_left never books it, or booked it (#1801)
                mine = self.unnote()
                used, self.used = self.used, {}
                if used and mine:
                    self.booked = True
                    self.counted = used  # for the request's line (tell): the counts alone
                    kh.usage(used)

        def out_so_far(self) -> int:
            """This answer's output as streamed so far, in tokens at least: its deltas'
            characters / 4, at least one a delta (SSE); a body that isn't SSE, its bytes / 4."""
            return max(self.deltas, -(-self.said // 4)) if self.sse else -(-self.streamed // 4)

        def handle(self):
            try:
                super().handle()
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                pass

        def send_json(self, code: int, message: str, close: bool = False, etype=None, why=None):
            """``why``: the answer's kind for the operator's log (tell), one word, never the
            message, which may quote the path or the provider."""
            self.why = why
            body = json.dumps({"error": {"type": etype or "invalid_request_error",
                                         "message": message}}).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            if close:
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            self.wfile.write(body)

        def route(self, method: str) -> str | None:
            """The model path under the keyhole's base (exactly the base plus one of the
            protocol's model paths: MODEL_PATHS, GEMINI_PATH, CONVERSE_PATH; or `/models` for a
            GET, none for Converse's), or None. No segment between: the base mirrors the
            upstream's, so OpenCode never posts one, and `/v1/threads/<id>/messages` went on with
            the key (the reviews, 2026-11-23). A path-model one's model is do_POST's to check."""
            path = urllib.parse.urlsplit(self.path).path
            base = kh.upstream_path
            rest = path[len(base):] if path.startswith(base + "/") else ""
            if method == "GET":
                return rest if rest == "/models" and kh.protocol not in ("converse", CLAUDE_CODE) else None
            if kh.protocol == CLAUDE_CODE:  # Claude Code posts these two alone (claude_code.PATHS)
                from . import claude_code
                return rest if rest in claude_code.PATHS else None
            if kh.protocol == "google":
                return rest if GEMINI_PATH.fullmatch(rest) else None
            if kh.protocol == "converse":
                return rest if CONVERSE_PATH.fullmatch(rest) else None
            return rest if rest in MODEL_PATHS else None

        def query_ok(self) -> bool:
            query = urllib.parse.urlsplit(self.path).query
            if not QUERY.fullmatch(query):
                self.send_json(400, "keyhole: a query that isn't printable ASCII", close=True, why="query")
                return False
            if kh.protocol == CLAUDE_CODE:  # `?beta=true` or none (claude_code.QUERIES): nothing else rides on
                from . import claude_code
                if query in claude_code.QUERIES:
                    return True
                self.send_json(400, "keyhole: Claude Code's model path takes only ?beta=true", close=True,
                               why="query")
                return False
            if kh.protocol != "google" or self.command == "GET" and not query:
                return True
            # Gemini takes a key in the query too (`?key=`): a second way in, beside the
            # header the keyhole swaps; OpenCode 2.3.2 sends `alt=sse` alone (#1192)
            names = [k.lower() for k, _ in urllib.parse.parse_qsl(query, keep_blank_values=True)]
            if "key" in names:
                self.send_json(400, "keyhole: a key in the query is refused", close=True, why="query")
                return False
            if query != "alt=sse" and self.command == "POST":
                self.send_json(400, "keyhole: Gemini's model path takes only ?alt=sse", close=True,
                               why="query")
                return False
            return True

        def refuse_path(self):
            path = urllib.parse.urlsplit(self.path).path
            self.send_json(404, f"keyhole: {_printable(path)} isn't a model request", close=True,
                           why="path")

        def do_GET(self):
            if self.route("GET") is None:
                return self.refuse_path()
            if not self.query_ok():
                return
            if not kh.token_ok(self.headers):
                return self.send_json(401, "keyhole: not this task's token", close=True, why="token")
            name = kh.model.name
            if kh.protocol == "anthropic":
                listing = {"data": [{"type": "model", "id": name, "display_name": name}],
                           "has_more": False, "first_id": name, "last_id": name}
            elif kh.protocol == "google":  # Google's listing shape (models.list)
                listing = {"models": [{"name": f"models/{name}", "displayName": name,
                                       "supportedGenerationMethods": ["streamGenerateContent"]}]}
            else:
                listing = {"object": "list", "data": [{"id": name, "object": "model",
                                                       "owned_by": kh.model.provider}]}
            body = json.dumps(listing).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            if self.route("POST") is None:
                return self.refuse_path()
            if not self.query_ok():
                return
            if not kh.token_ok(self.headers):
                return self.send_json(401, "keyhole: not this task's token", close=True, why="token")
            raw = self.read_body()
            if raw is None:
                return
            self.size_in = len(raw)
            try:
                body = _strict_json(raw)
            except _Ambiguous as e:
                kh.refused(str(e))
                return self.send_json(403, f"keyhole: this task may use only {kh.model.id}", why="model")
            except ValueError:
                return self.send_json(400, "keyhole: the body isn't JSON", why="body")
            if not isinstance(body, dict):
                return self.send_json(400, "keyhole: the body isn't a JSON object", why="body")
            if (other := self.other_model(body)) is not None:
                kh.refused(other)
                return self.send_json(403, f"keyhole: this task may use only {kh.model.id}", why="model")
            if why := unmetered(body):  # what the meter would never see (#1778)
                kh.refused(why)
                return self.send_json(400, f"keyhole: {why} is refused: the day's API spend cap "
                                           "can't see what it spends", why="unmetered")
            if why := kh.refusal(body, len(raw)):  # a 400: OpenCode doesn't retry it (#1019)
                return self.send_json(400, f"workbench: {_printable(why)}", why="cap")
            self.forward(kh.route_body(body, raw), body, len(raw))

        def other_model(self, body: dict) -> str | None:
            """What the request names in place of the task's model (logged), or None. The body's
            `model`, and no fallback list; for Gemini and Converse the path's, as the model is
            there (#1192): Gemini's only under `models/` (a `tunedModels/` one is another model),
            Converse's as OpenCode writes it (encodeURIComponent: one written otherwise, or a
            body's `modelId` other than it, may name another), and a body naming any `model`."""
            name = kh.model.name
            if "models" in body:  # a fallback list routes elsewhere
                return "a fallback list"
            rest = self.route("POST") or ""
            if kh.protocol == "google":
                kind, asked = GEMINI_PATH.fullmatch(rest).groups()
                if kind != "models" or asked != name:
                    return f"{kind}/{asked}"
            elif kh.protocol == "converse":
                asked = CONVERSE_PATH.fullmatch(rest).group(1)
                if asked != urllib.parse.quote(name, safe="-_.!~*'()"):
                    return urllib.parse.unquote(asked)
                if body.get("modelId", name) != name:
                    return str(body.get("modelId"))
            else:
                return None if body.get("model") == name else str(body.get("model"))
            return str(body["model"]) if "model" in body else None

        def do_PUT(self):
            self.refuse_path()

        do_DELETE = do_PATCH = do_HEAD = do_OPTIONS = do_PUT

        def read_body(self) -> bytes | None:
            if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
                out = bytearray()
                while True:
                    line = self.rfile.readline(LINE_CAP).split(b";")[0].strip()
                    if not CHUNK_SIZE.fullmatch(line):  # "-1" read to EOF, "zz" a traceback
                        self.send_json(400, "keyhole: a bad chunk size", close=True, why="body")
                        return None
                    size = int(line, 16)
                    if size == 0:
                        for _ in range(100):  # the trailer, bounded
                            if self.rfile.readline(LINE_CAP) in (b"\r\n", b"\n", b""):
                                break
                        return bytes(out)
                    if len(out) + size > BODY_CAP:
                        self.send_json(413, "keyhole: the request is over 32 MB", close=True, why="body")
                        return None
                    piece = self.rfile.read(size)
                    if len(piece) < size:
                        self.send_json(400, "keyhole: the body ended early", close=True, why="body")
                        return None
                    out += piece
                    self.rfile.readline(LINE_CAP)
            try:
                n = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                n = -1
            if n < 0:
                self.send_json(400, "keyhole: a bad Content-Length", close=True, why="body")
                return None
            if n > BODY_CAP:
                self.send_json(413, "keyhole: the request is over 32 MB", close=True, why="body")
                return None
            return self.rfile.read(n)

        def forward(self, raw: bytes, body: dict | None = None, size: int = 0):
            """Send ``raw`` on, holding through rate limits and outages (#1020). ``body``, ``size``:
            the request as asked, whose spend room (kh.refusal, #1019) is asked again before each
            pass after the first: a hold once sent a request on after another task, or the wait,
            had used the day's room up (wave 2's review)."""
            heads = {}
            named = {h.strip().lower() for h in (self.headers.get("Connection") or "").split(",")}
            for k, v in self.headers.items():
                lk = k.lower()
                if lk in HOP or lk in named or lk in CLIENT_AUTH or lk in (
                        "host", "content-length", "accept-encoding"):
                    continue
                heads[k] = v
            if (auth := kh.auth_header()) is not None:
                heads[auth[0]] = auth[1]
            heads["Host"] = kh.upstream_host
            heads["Accept-Encoding"] = "identity"
            heads["Content-Length"] = str(len(raw))
            query = urllib.parse.urlsplit(self.path).query
            if kh.query:  # Azure's api-version (upstream_query), over any OpenCode sent
                pairs = [(k, v) for k, v in urllib.parse.parse_qsl(query, keep_blank_values=True)
                         if k not in kh.query]
                query = urllib.parse.urlencode(pairs + list(kh.query.items()))
            target = urllib.parse.urlsplit(self.path).path + (f"?{query}" if query else "")
            deadline = time.monotonic() + kh.hold
            backoff = BACKOFF[0]
            first = True
            # a cut's input as the room counts it, each image at IMAGE_TOKENS: at the body's
            # bytes / 4 one 3 MiB image booked 1M tokens, $3.15 at $3/M, on a cut (#1474, 2026-11-26);
            # input fetched by reference at the model's window: at its bytes a URL image's answer
            # with no usage was booked at 51 tokens, and 20 in a row passed a $5 cap (#1809's review)
            tokens = int(-(-input_worst(body, size or len(raw), kh.model) // 1))
            reserve = kh.worst(body, size or len(raw)) if body is not None else 0.0
            while True:
                if not first and body is not None and (why := kh.refusal(body, size)):
                    return self.send_json(400, f"workbench: {_printable(why)}", why="cap")  # as do_POST's
                first = False
                # another task's 429 on this provider (api-health.json): wait it out first, within
                # this request's hold
                cool = kh.cooldown() - time.time()
                if cool > 0 and (left := deadline - time.monotonic()) > 0:
                    kh.held("rate_limited", 429, cool)
                    if not self.nap(min(cool, left)):
                        return self.drop()
                asked = time.monotonic()
                flying, why = self.admit(tokens, body, size or len(raw), reserve)
                if why:  # no room beside the requests in flight, nor once they landed (#1778)
                    return self.send_json(400, f"workbench: {_printable(why)}", why="cap")
                if not flying:  # closed: the runner is going (#1349); or OpenCode hung up
                    return self.drop()
                if (waited := _ms(asked)) >= 250:  # it waited for one in flight to land (#1778)
                    kh.detail("a request waited for spend room", ms=waited)
                conn = kh.connection()
                self.passes += 1
                sent_at = time.monotonic()
                try:
                    try:
                        conn.request("POST", target, body=raw, headers=heads)
                        resp = conn.getresponse()
                    except Exception as e:
                        self.land()  # nothing answered: nothing billed
                        # this pass in the operator's log: the host and how it failed in
                        # _short_why's words or the exception's type, never its message (a
                        # ValueError from http.client quotes the header, the key in it)
                        kh.detail("POST", host=kh._up.hostname,
                                       route=self.route_word(), failed=_short_why(e)
                                       if isinstance(e, OSError) else type(e).__name__,
                                       ms=_ms(sent_at), **{"pass": self.passes})
                        if isinstance(e, (OSError, http.client.HTTPException)) and not isinstance(
                                e, http.client.InvalidURL):
                            why = kh.redact(_unreachable_why(kh, e))
                            kh.health("unreachable", why)
                            if _setup_failure(e):  # the round stops: no wait or retry helps (#1080)
                                return self.send_json(400, f"keyhole: {kh.unreachable(why)}: "
                                                           "the round stops", why="setup")
                            how = (self.hold_on("outage", None, backoff, deadline, _short_why(e))
                                   if _transient(e) else "pass")
                            if how == "again":
                                backoff = min(backoff * 2, BACKOFF[1])
                                continue
                            if how == "gone":
                                return self.drop()
                            return self.send_json(502, f"keyhole: can't reach {kh._up.hostname}: {why}",
                                                  etype="api_error", why="unreachable")
                        # nothing was sent, and not the upstream's fault (InvalidURL, a ValueError or
                        # UnicodeError from http.client): never `unreachable`, and only the type, since
                        # putheader's ValueError quotes the header, the key in it (the reviews,
                        # 2026-11-23)
                        return self.send_json(502, f"keyhole: can't send this request on "
                                                   f"({type(e).__name__})", etype="api_error", why="send")
                    if 200 <= resp.status < 300:
                        return self.stream(resp)
                    self.land()  # an error answer: not billed
                    # an error's pass (the answered one is the request's own line, tell): the
                    # host and the status, never the body
                    kh.detail("POST", host=kh._up.hostname,
                                   route=self.route_word(), status=resp.status, ms=_ms(sent_at),
                                   **{"pass": self.passes})
                    # without Retry-After, the provider's cooldown is the backoff this keyhole
                    # waits itself, not RATE_LIMIT_SECS: its own next pass reads it back (cooldown)
                    status, sent, text, kind = self.read_error(
                        resp, backoff if backoff <= deadline - time.monotonic() else None)
                    if kind == "quota":  # no wait helps: the round stops, and OpenCode doesn't retry a 400
                        return self.send_json(400, f"keyhole: {kh.quota(status)}: the round stops",
                                              why="quota")
                    if kind == "too_large":  # nor here (#1380): never held, sent again or a cooldown
                        return self.send_json(400, f"keyhole: {kh.too_large(status, text)}: the round "
                                                   "stops", why="too_large")
                    if kind in ("rate_limited", "outage"):
                        after = _after_secs(resp.getheader("Retry-After"))
                        if after is None:
                            after = self.retry_delay
                        how = self.hold_on(kind, status, backoff if after is None else after, deadline)
                        if how == "again":
                            if after is None:
                                backoff = min(backoff * 2, BACKOFF[1])
                            continue
                        if how == "gone":
                            return self.drop()
                    return self.send_error(status, sent, text)
                finally:
                    self.land()
                    conn.close()

        def hold_on(self, kind: str, code, wait: float, deadline: float, why: str = "") -> str:
            """A held answer: status written; "again" once ``wait`` has passed, "pass" when it
            would run past the request's hold (the answer goes back to OpenCode), "gone" when
            OpenCode hung up meanwhile (stopped, or steered)."""
            kh.held(kind, code, wait, why)
            if wait > deadline - time.monotonic():
                return "pass"
            return "again" if self.nap(wait) else "gone"

        def nap(self, secs: float) -> bool:
            """Sleep ``secs`` in short steps; False as soon as OpenCode hangs up or the keyhole
            closes: a held request is dropped with its client, never sent on for no one. A spend
            stop (close with a reason, #1019) ends a hold too: what it waited for may not go out."""
            end = time.monotonic() + secs
            while (left := end - time.monotonic()) > 0:
                if kh.closed or kh.stopped or self.gone():
                    return False
                time.sleep(min(0.25, left))
            return not (kh.closed or kh.stopped or self.gone())

        def gone(self) -> bool:
            try:
                ready, _, _ = select.select([self.connection], [], [], 0)
                return bool(ready) and not self.connection.recv(1, socket.MSG_PEEK)
            except (OSError, ValueError):
                return True

        def drop(self):
            self.close_connection = True

        def read_error(self, resp, wait: float | None = None):
            """(status, headers, redacted body, kind) of an upstream error: kind `quota`,
            `too_large`, `rate_limited`, `outage` or None (HOLD_CODES, QUOTA, CREDIT, _too_large),
            and the provider's health (none for `too_large`: the account isn't limited): a
            rate limit until Retry-After, else ``wait`` (the hold's backoff) when given, else
            RATE_LIMIT_SECS; any 5xx unreachable, held or not."""
            data = resp.read(ERROR_CAP + 1)
            text = data[:ERROR_CAP].decode("utf-8", "replace")
            # read before redact, which takes Google's quota ids (52 letters) for a key
            per_minute, self.retry_delay = _google_rate(text)
            if len(data) > ERROR_CAP:
                # cut: a key straddling the cut would leave its first characters, which no
                # pattern knows (7 of a 32-character key passed, the review, 2026-11-23), so drop
                # as much as a key (twice: JSON may escape it) from the end
                text = text[:-2 * max(len(kh._key.value), 64)]
            text = kh.redact(text)
            status = resp.status
            kind = ("quota" if status == 402 or (status in (429, 403) and QUOTA.search(text))
                    or (status in (400, 403, 429) and CREDIT.search(text))
                    or (kh.model.provider == COPILOT and status in (403, 429)
                        and COPILOT_QUOTA.search(text))
                    else "too_large" if status == 429 and _too_large(text) else HOLD_CODES.get(status))
            if kind == "quota" and status == 429 and per_minute:
                # Gemini's per-minute limit says "You exceeded your current quota" as its daily
                # one does, which read as a spent balance and stopped the round (#1192): a rate
                kind = "rate_limited"
            if kind == "quota" or "insufficient_quota" in text:
                kh.health("no_credit", _first_line(text))
            elif kind == "rate_limited":
                after = resp.getheader("Retry-After")
                if not after and self.retry_delay is not None:  # Google's RetryInfo, as Retry-After
                    after = f"{self.retry_delay:g}"
                # a 429 without Retry-After read back as 60 s held every retry 60 s, never
                # BACKOFF's 2, 4, 8 (the review of #1020, 2026-11-23)
                kh.health("rate_limited", _first_line(text),
                          time.time() + wait if wait is not None and not after else _retry_after(after))
            elif kind == "outage" or status >= 500:  # a 501, a 505 or a 525: not held, still told
                kh.health("unreachable", f"{status} {_first_line(text)}".strip())
            sent = [(k, kh.redact(v)) for k, v in resp.getheaders()
                    if k.lower() not in HOP and k.lower() not in ("content-length", "content-encoding",
                                                                  "connection")]
            return status, sent, text, kind

        def send_error(self, status: int, sent, text: str):
            out = text.encode()
            self.send_response(status)
            for k, v in sent:
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)

        def stream(self, resp):
            """A 2xx answer on to OpenCode, its usage to kh.usage once (lift's state: `used`,
            merged, booked before its end, #1114; `ended`, its end marker seen; `said`, `deltas`,
            its output so far; `streamed`, a body that isn't SSE, its bytes; `started`, its first
            data; `queued`, keep-alives alone past QUEUED_AFTER_S, in the provider's queue), or
            cut short, book_cut's (#1276)."""
            kh.health("ok")
            ctype = (resp.getheader("Content-Type") or "").lower()
            sse = self.sse = "event-stream" in ctype and "amazon.eventstream" not in ctype
            frames = bytearray() if "amazon.eventstream" in ctype else None  # Bedrock's (#1192)
            key = kh.secret_bytes()
            hold = bytearray()  # SSE: a partial line; else the last len(key) - 1 bytes
            whole = bytearray()
            marked = time.monotonic()  # the queue's last mark

            def send(data: bytes):
                if data:
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(data), data))
                    self.wfile.flush()

            try:
                # the head inside the try: OpenCode stopped while the provider was still
                # thinking fails here, and the request's input is billed all the same (#1276)
                self.send_response(resp.status)
                for k, v in resp.getheaders():
                    lk = k.lower()
                    if lk in HOP or lk in ("content-length", "connection"):
                        continue
                    self.send_header(k, v)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                while True:
                    self.write_note()  # what streamed and was read so far, for a kill to book (#1801)
                    piece = resp.read1(65536)
                    if not piece:
                        break
                    hold += piece
                    self.streamed += len(piece)
                    if sse:  # whole lines on: an error event's line goes through redact
                        *done, rest = bytes(hold).split(b"\n")
                        if len(rest) > SNIFF_CAP:  # no line end in sight: pass it on, key out
                            done, rest = done + [rest], b""
                        hold = bytearray(rest)
                        if done:
                            send(b"\n".join(self.data_line(ln) for ln in done) + b"\n")
                        if not self.started and any(ln.strip() and not ln.startswith(b":")
                                                    for ln in done):
                            self.started = True  # an event, not a keep-alive comment: it has begun
                            # noted at once: a note left saying queued is booked as never run, and
                            # a provider working silently from here wrote none for its throttle
                            self.write_note(force=True)
                            kh.answered()
                        elif not self.started and time.monotonic() - marked >= QUEUED_AFTER_S:
                            marked, self.queued = time.monotonic(), True  # keep-alives only: its queue
                            self.write_note(force=True)
                            kh.held("queued", resp.status, None)
                    else:  # the key never passes, even split across two pieces
                        if not self.started:
                            self.started = True
                            self.write_note(force=True)  # as an SSE answer's start (#1801)
                            kh.answered()
                        if frames is not None:
                            rest = self.frames(bytes(frames + piece))
                            frames = None if rest is None else bytearray(rest)
                        elif len(whole) < SNIFF_CAP and "eventstream" not in ctype:
                            whole += piece
                        out = bytes(hold).replace(key, REDACTED.encode()) if key else bytes(hold)
                        cut = max(0, len(out) - max(len(key) - 1, 0))
                        send(out[:cut])
                        hold = bytearray(out[cut:])
                if sse and hold:
                    send(self.data_line(bytes(hold)))
                elif hold:
                    send(bytes(hold).replace(key, REDACTED.encode()) if key else bytes(hold))
                hold = bytearray()
                if not sse and whole:
                    try:
                        self.sniff(json.loads(whole))
                    except ValueError:
                        pass
                # usage that came after the end's marker, or with none (a non-SSE body): booked
                # before the last byte (#1019); with a marker it went at the marker (data_line)
                self.ended = True  # a last write that fails is no cut: the whole answer came
                self.flush_usage(last=True)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except (OSError, http.client.HTTPException):
                self.close_connection = True  # the client or the upstream went away mid-answer
                self.cut = True  # said in the request's line (tell)
                # cut before its end, where Chat Completions and the Responses API put their
                # usage: wb stopping OpenCode (the think nudge, steer --now, wb stop, a guard, the
                # spend stop) booked $0 for a request the provider bills (#1276, 2026-11-24); what
                # the provider counted so far is still spent
                self.book_cut()
                return

        def frames(self, buf: bytes) -> bytes | None:
            """AWS event-stream frames read for their payload's usage (Converse's `metadata`
            event: `{"usage": {inputTokens, …}}`): each `[total:4][headers:4][crc:4][headers]
            [payload][crc:4]`, big-endian; what isn't a whole frame yet is returned. A frame that
            can't be one (its length past SNIFF_CAP, or under the prelude's) is None: the stream
            still goes on, unread, and OpenCode's figure books it (Meter.step)."""
            while len(buf) >= 12:
                total, heads = int.from_bytes(buf[:4], "big"), int.from_bytes(buf[4:8], "big")
                if total > SNIFF_CAP or total < 16 + heads:
                    return None
                if len(buf) < total:
                    break
                try:
                    self.sniff(json.loads(buf[12 + heads:total - 4]))
                except ValueError:
                    pass
                buf = buf[total:]
            return buf

        def flush_usage(self, last: bool = False):
            """This answer's usage so far to kh.usage. ``last``: its whole body has come; one
            that carried no usage at all is booked as _cut_usage's estimate (its input as the
            room counts it, what streamed), as a cut is. A Chat Completions stream sent without
            `stream_options.include_usage` gets no usage chunk from OpenAI or Azure, so an
            agent's own loop of them at the keyhole's port reached [DONE] with nothing booked:
            10 sent on with the key past a $1 cap, today $0.00 (#1778's second review,
            2026-12-04). Never for count_tokens, which is free and answers with no usage, nor
            for an answer with no event at all (a queue's keep-alives alone ran nothing)."""
            with kh._booking:  # never alongside book_cut, nor after kh.close() booked it (#1349)
                used, self.used = self.used, {}
                if self.settled:
                    return
                if not used and last and not self.booked and self.started \
                        and self.route("POST") != COUNT_TOKENS_PATH:
                    used = _cut_usage({}, self.tokens, self.out_so_far())
                # booked from now on, never again from its note; or book_left's already (#1801)
                if used and self.unnote():
                    self.booked = True
                    self.counted = used  # for the request's line (tell): the counts alone
                    kh.usage(used)

        def data_line(self, ln: bytes) -> bytes:
            """One SSE line read for the model and usage, and as it goes on: with the key out,
            and through redact when it carries an `error` (a mid-stream error arrives inside a
            200: Anthropic's `event: error`, OpenRouter's `data: {"error": …}`)."""
            key = kh.secret_bytes()
            safe = ln.replace(key, REDACTED.encode()) if key else ln
            s = ln.strip()
            if not s.startswith(b"data:"):
                return safe
            payload = s[5:].strip()
            if payload == b"[DONE]":
                # booked before the end's marker goes on: OpenCode prints the step's step_finish
                # when it reads [DONE], not at the body's last byte, and a provider sending its
                # last byte late had the response booked twice, OpenCode's row and then ours
                # (#1114, 2026-11-23; checked on 2.3.2: Anthropic's waits for the last byte)
                self.ended = True
                self.flush_usage()
            if not payload or payload == b"[DONE]":
                return safe
            try:
                obj = json.loads(payload)
            except ValueError:
                return safe
            self.sniff(obj)
            if n := _said(obj):
                self.said, self.deltas = self.said + n, self.deltas + 1
            if isinstance(obj, dict) and obj.get("type") in ("message_stop", "response.completed"):
                self.ended = True
                self.flush_usage()  # the end of Anthropic's and the Responses API's stream (#1114)
            if isinstance(obj, dict) and "error" in obj:
                return kh.redact(ln.decode("utf-8", "surrogateescape")).encode(
                    "utf-8", "surrogateescape")
            return safe

        def sniff(self, obj):
            if not isinstance(obj, dict):
                return
            msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
            # the Responses API (OpenAI's package, xAI, OpenRouter): under `response`, in
            # response.created and response.completed
            res = obj.get("response") if isinstance(obj.get("response"), dict) else {}
            # Gemini's (#1192): `modelVersion` and `usageMetadata` in each chunk, the counts a
            # running total; no `[DONE]` and no end event, so it is booked at the stream's end,
            # which is where OpenCode ends the step too (gemini.ts: no terminal event, onHalt)
            served = (obj.get("model") or res.get("model") or obj.get("modelVersion")
                      or (msg.get("model") if obj.get("type") == "message_start" else None))
            if served:
                kh.saw(served, obj.get("provider"))
            usage = obj.get("usage") or msg.get("usage") or res.get("usage") or obj.get("usageMetadata")
            if isinstance(usage, dict) and usage:
                # one response, one usage: Anthropic's message_start and message_delta each carry
                # part, and some servers send a running total in every chunk (counts only grow)
                self.used = _merged(self.used or {}, usage)

    return Handler


def unmetered(body: dict) -> str | None:
    """What in a request the meter would never see, or None (#1778, 2026-12-04's scan). A
    `background` Responses request is answered at once, `queued` with no usage, and runs and is
    billed upstream afterwards: an agent looping one through the keyhole's port spent past the day
    cap with nothing booked. More than one choice (`n`, Gemini's `candidateCount`, either
    spelling: `nested`) multiplies the output the room prices for one. OpenCode sends neither; anything but absent (or 1) is refused."""
    if body.get("background") not in (None, False):
        return "a background request"
    for v in (body.get("n"), *nested(body, "generationConfig", "candidateCount")):
        if v is not None and (isinstance(v, bool) or v != 1):
            return "more than one choice per request"
    return None


def _snake(name: str) -> str:
    return re.sub(r"(?<!^)([A-Z])", lambda m: "_" + m.group(1).lower(), name)


def nested(body, outer: str, inner: str) -> list:
    """Every value ``body`` gives ``outer.inner`` under either spelling: Google's JSON API reads a
    proto3 field as its lowerCamelCase name or its own snake_case one, so
    `generation_config.candidate_count: 8` reached Gemini as eight choices past a check that read
    only `generationConfig.candidateCount` (#1778's review, 2026-12-04). Every spelling present is
    returned (a body with two, each read as the dearer)."""
    out = []
    if not isinstance(body, dict):
        return out
    for o in dict.fromkeys((outer, _snake(outer))):
        if isinstance(got := body.get(o), dict):
            out += [got[k] for k in dict.fromkeys((inner, _snake(inner))) if k in got]
    return out


def _said(obj, under: bool = False) -> int:
    """The characters of the model's output one stream event carries: every string under a
    `delta` (Chat Completions' choices[].delta, Anthropic's content_block_delta, the Responses
    API's string `delta`), text, reasoning and tool arguments alike."""
    if isinstance(obj, str):
        return len(obj) if under else 0
    if isinstance(obj, dict):
        return sum(_said(v, under or k == "delta") for k, v in obj.items())
    if isinstance(obj, list):
        return sum(_said(v, under) for v in obj)
    return 0


# An image in a request (#1199's review): OpenCode sends each `run -f` image, and the read tool's,
# as base64, a data: URI (OpenAI's image_url, an OpenAI-compatible server's) or a `data` field
# beside its image media type (Anthropic's source, Google's inlineData). At its bytes / 4 one
# 10 MiB image read as 3.5M tokens, $10.49 at $3/M input: past a $10 cap every request carrying
# it was refused, and wb start, counting no image, had let the task start (#1118's failure
# again). A provider counts an image by its pixels after its own downscale, a few thousand
# tokens (Anthropic's about 1,600, OpenAI's tiles about 1,100, a Qwen-VL's up to 16,384): the
# room and runner.first_tokens count each at that worst, its base64 left out.
IMAGE_TOKENS = 16_384
MEDIA_KEYS = ("media_type", "mimeType", "mime_type", "mediaType")


def _converse_image(x: dict) -> str | None:
    """A Bedrock Converse image block's base64, as OpenCode builds it: `{image: {format, source:
    {bytes}}}`, its type in `format` and no media type key, so images_in's other shapes missed it
    and the room priced a 3 MiB one at 1M tokens, $3.15 at $3/M (#1483, 2026-11-26)."""
    img = x.get("image")
    src = img.get("source") if isinstance(img, dict) and isinstance(img.get("format"), str) else None
    data = src.get("bytes") if isinstance(src, dict) else None
    return data if isinstance(data, str) else None


def images_in(body) -> tuple[int, int]:
    """A request body's images: how many, and the characters of their base64 (each a data: URI,
    a `data` string beside an image/ media type, or Converse's `image.source.bytes`), which the
    room leaves out of its bytes / 4."""
    n = chars = 0
    todo = [body]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            data = x.get("data")
            if isinstance(data, str) and any(isinstance(x.get(k), str) and x[k].startswith("image/")
                                             for k in MEDIA_KEYS):
                n, chars = n + 1, chars + len(data)
            elif (data := _converse_image(x)) is not None:
                n, chars = n + 1, chars + len(data)
                todo.extend(v for k, v in x.items() if k != "image")
            else:
                todo.extend(x.values())
        elif isinstance(x, list):
            todo.extend(x)
        elif isinstance(x, str) and x.startswith("data:image/") and ";base64," in x[:128]:
            n, chars = n + 1, chars + len(x)
    return n, chars


def body_tokens(body, size: int) -> float:
    """A request's input as the room reckons it: its bytes / 4, each image at IMAGE_TOKENS in
    place of its base64 (images_in)."""
    n, chars = images_in(body) if isinstance(body, (dict, list)) else (0, 0)
    return max(size - chars, 0) / 4 + n * IMAGE_TOKENS


# Input the provider fetches itself, by reference (#1809, #1737's third scan, 2026-12-04): a URL
# PDF or image, a file id, Gemini's fileData (a YouTube or gs:// URI), Converse's S3 location, a
# stored Responses context (previous_response_id, conversation, item_reference), Gemini's cached
# content, a stored prompt, or a server-side tool that pulls pages and files into the context.
# Its body is a few bytes and the provider bills it at up to the whole window: priced at bytes / 4,
# an agent's 20 parallel posts of a 100-page URL PDF to the keyhole's port each held $0.0002 of a
# $5 cap and spent $10-15 before any landed. OpenCode inlines every file and image as base64 (a
# data: URI) and sends none of these, so its own requests are priced as before: the meter prices
# a body holding one at the model's whole window (meter.Meter._dearest).
REF_KEYS = ("file_id", "fileId", "file_url", "fileUri", "file_uri", "s3Location", "s3_location")
REF_URLS = ("image_url", "video_url", "audio_url", "document_url")
# a file's data as a URL: OpenRouter's PDF by URL (`file: {filename, file_data: "https://…"}`);
# OpenCode's and Responses' own file_data is a data: URI, never a reference (#1809's review)
REF_DATA = re.compile(r"[a-z][a-z0-9+.-]*://", re.I)
REF_TOP = ("previous_response_id", "conversation", "cachedContent", "cached_content",
           "mcp_servers", "web_search_options", "container")
# A tool the provider runs: Anthropic's typed server tools, OpenAI's built-in ones, Gemini's
SERVER_TOOL = re.compile(r"(web_search|web_fetch|code_execution|code_interpreter|file_search|mcp"
                         r"|tool_search|x_search|collections_search)(_\w*)?")  # the last two xAI's
GEMINI_TOOLS = tuple(n for g in ("googleSearch", "googleSearchRetrieval", "urlContext", "codeExecution",
                                  "fileSearch", "googleMaps", "retrieval", "enterpriseWebSearch")
                     for n in dict.fromkeys((g, _snake(g))))  # either spelling: nested
# what the model wrote (a tool call's arguments: a webfetch call's `url`) and a tool's schema
# are never input the provider fetches
NOT_INPUT = ("input_schema", "inputSchema", "parameters", "functionDeclarations",
             "function_declarations", "functionCall", "function_call", "toolUse", "arguments")


def _ref_url(v) -> bool:
    """A URL that isn't the bytes themselves: anything but a data: URI (OpenCode's, always)."""
    if isinstance(v, dict):
        v = v.get("url")
    return isinstance(v, str) and bool(v.strip()) and not v.lstrip().startswith("data:")


def by_reference(body) -> str | None:
    """The first input in a request body that the provider fetches by reference (REF_KEYS,
    REF_URLS, REF_TOP, a source of type url or file, a file_data URL, a server-side tool), named,
    or None."""
    if not isinstance(body, dict):
        return None
    for k in REF_TOP:
        if body.get(k) not in (None, False, ""):  # Chat's `web_search_options: {}` searches
            return k
    if isinstance(body.get("prompt"), dict) and body["prompt"].get("id"):
        return "a stored prompt"
    plugins = body.get("plugins") if isinstance(body.get("plugins"), list) else ()
    if any(isinstance(p, dict) and p.get("id") == "web" for p in plugins):
        return "OpenRouter's web plugin"
    for t in body.get("tools") if isinstance(body.get("tools"), list) else ():
        if isinstance(t, dict):
            kind = t.get("type")
            if isinstance(kind, str) and SERVER_TOOL.fullmatch(kind):
                return f"a {kind} tool"
            if hit := next((g for g in GEMINI_TOOLS if g in t), None):
                return f"a {hit} tool"
    todo = [v for k, v in body.items() if k not in ("tools", *NOT_INPUT)]
    while todo:
        x = todo.pop()
        if isinstance(x, list):
            todo.extend(x)
            continue
        if not isinstance(x, dict):
            continue
        if x.get("type") == "item_reference":
            return "item_reference"
        src = x.get("source")
        if isinstance(src, dict) and src.get("type") in ("url", "file"):
            return f"a {src['type']} source"
        for k in REF_KEYS:
            if x.get(k) not in (None, ""):
                return k
        for k in REF_URLS:
            if _ref_url(x.get(k)):
                return k
        if isinstance(x.get("file_data"), str) and REF_DATA.match(x["file_data"].lstrip()):
            return "a file_data URL"
        skip = NOT_INPUT + (("input",) if x.get("type") in ("tool_use", "server_tool_use") else ())
        todo.extend(v for k, v in x.items() if k not in skip)
    return None


def _count(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0


# a model whose entry gives no window (wb models says it can't run): the largest windows sold
REF_WINDOW = 1 << 20


def ref_window(m) -> int:
    """Model ``m``'s own input window, before the layer capped it (`extra.catalog_limit`: an
    agent's own request to the keyhole's port isn't held to the layer), else its entry's, else
    REF_WINDOW."""
    own = (getattr(m, "extra", None) or {}).get("catalog_limit")
    lim = (getattr(m, "config", None) or {}).get("limit")
    return max([int(d[k]) for d in (own, lim) if isinstance(d, dict) for k in ("context", "input")
                if _count(d.get(k))] or [0]) or REF_WINDOW


def input_worst(body, size: int, m=None) -> float:
    """A request's input at its worst, as the room prices it and a cut's estimate books it:
    body_tokens, or model ``m``'s whole window (ref_window) when the body holds input the
    provider fetches by reference (by_reference: a URL document, a file id, a stored context),
    which its bytes never measure (#1809, 2026-12-04: a 100-page URL PDF held $0.0002 of a $5
    cap, 20 at once spent $10-15; its review: 20 in a row with no usage in their answers were
    each booked at 51 tokens once landed, $0.0034 for a $12 bill)."""
    tokens = body_tokens(body, size)
    return max(tokens, ref_window(m)) if by_reference(body) else tokens


def _cut_usage(used: dict, inp: int, out: int) -> dict:
    """A response cut short (OpenCode stopped mid-stream, the provider gone) as the usage it is
    billed at least (#1276): what its stream said, its input at least ``inp`` (the body's length
    / 4, each image at IMAGE_TOKENS, input fetched by reference at the model's window:
    input_worst, as the meter's room reckons a request) and its
    output at least ``out`` (what was streamed: its deltas' characters / 4), marked `cut`.
    Anthropic's message_start gives the input (and its cache); Chat Completions and the Responses
    API give nothing before their end, so the estimate is in Chat Completions' names, which the
    meter reads for any protocol."""
    u = dict(used or {})
    chat = not u or "prompt_tokens" in u or "completion_tokens" in u
    i, o = ("prompt_tokens", "completion_tokens") if chat else ("input_tokens", "output_tokens")
    if not (_count(u.get(i)) or _count(u.get("cache_read_input_tokens"))
            or _count(u.get("cache_creation_input_tokens"))):
        u[i] = inp
    u[o] = max(u[o] if _count(u.get(o)) else 0, out)
    u["cut"] = True
    return u


def _merged(a: dict, b: dict) -> dict:
    """Two usage objects of one response as one: numbers the larger, objects merged alike."""
    out = dict(a)
    for k, v in b.items():
        old = out.get(k)
        if isinstance(v, dict) and isinstance(old, dict):
            out[k] = _merged(old, v)
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and \
                isinstance(old, (int, float)) and not isinstance(old, bool):
            out[k] = max(old, v)
        elif v is not None or k not in out:
            out[k] = v
    return out


class _Ambiguous(ValueError):
    """A body another JSON parser could read as naming another model."""


def _no_constant(name):
    raise ValueError(f"{name} isn't JSON")


def _pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise _Ambiguous("a duplicate key")
        out[k] = v
    return out


def _strict_json(raw: bytes):
    """The body as every JSON parser reads it alike, else _Ambiguous (refused: 403) or ValueError
    (400). Go's encoding/json matches a key case-insensitively (with Unicode folding: `ſ` is `s`)
    and some parsers keep the first duplicate, so `{"model":"ok","MODEL":"other"}`,
    `{"model":"other","model":"ok"}` and `{"model":"ok","Models":[…]}` passed here and went on
    to route elsewhere (the leak review, 2026-11-23)."""
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_pairs, parse_constant=_no_constant)
    if isinstance(body, dict):
        import unicodedata
        for k in body:
            if k != "model" and unicodedata.normalize("NFKC", k).casefold() in ("model", "models"):
                raise _Ambiguous("a fallback list" if k.casefold().endswith("s") else
                                 f"a key spelled {k!r}"[:60])
    return body


def start(task, m, *, log=None, on_usage=None, on_health=None, room=None, worst=None) -> Keyhole:
    """The keyhole for task ``task``'s API model ``m`` (models.Model: id, provider, name,
    base_url, and the catalog's package as ``package``: the model's own, else its provider's,
    #1387): its key loaded (load_key), its protocol from the package, its upstream the catalog's
    base. Logs one line, no key and no token. Raises KeyholeError when there is no key wb can hold, or no API base."""
    if m.provider == CLAUDE_CODE:
        return _start_claude_code(task, m, log=log, on_usage=on_usage, on_health=on_health, room=room, worst=worst)
    package = getattr(m, "package", "") or ""
    if _signs(m.provider, package):
        raise KeyholeError(f"{NEEDS}: {m.provider} signs each request (Vertex)")
    protocol = protocol_of(package)
    if protocol is None:
        raise KeyholeError(f"{NEEDS}: {m.provider} takes its key in a way the keyhole doesn't "
                           f"speak ({_printable(package) or 'no provider package'})")
    if not m.base_url:
        raise KeyholeError(f"{m.id} has no API base in OpenCode's catalog")
    copilot = m.provider == COPILOT
    if copilot and m.name == "auto":  # models.COPILOT_AUTO: its router picks another model
        raise KeyholeError(f"{NEEDS}: Copilot's Auto model picks another model each session, and "
                           "a task keeps to one: pick a Copilot model by name")
    from . import models
    # Zen's free tier with no key stored (#1193): OpenCode's own "public", never `auth export`
    key = Key(m.provider, PUBLIC, secret=False) if models.keyless_free(m) else load_key(m.provider, package)
    upstream, via = mirror_path(package, m.base_url), ""
    if copilot:  # the account's own endpoint, asked once per task; Bearer on every route (#1191)
        root = copilot_endpoint(key)
        upstream, protocol = copilot_upstream(m.base_url, root), "bearer"
        via = f" (the account's endpoint, {urllib.parse.urlsplit(upstream).hostname})" if root else ""
    kh = Keyhole(task, m, key, upstream, protocol, log=log,
                 on_usage=on_usage, on_health=on_health, room=room, worst=worst,
                 query=upstream_query(package, m.base_url),
                 order=task.spec.get("order") if task is not None else None)  # #1021
    # what it decided on, for the operator's log at verbose: names and counts, the key's source
    # as the start line says it (the variable's name, or its store), never the key. The protocol
    # last: one of them is the word `bearer`, and the log's scrubber takes whatever follows that
    # word for a credential (console.py's shapes)
    kh.detail("serving", model=m.id, provider=m.provider,
                   upstream=kh._up.hostname, key=key.source or ("public" if not key.secret else "stored"),
                   order=len(kh.order) or None, protocol=protocol)
    # the variable's name, never its value: where the key came from, for runner.log (#1189)
    kh.log(f"keyhole: {m.provider} on 127.0.0.1:{kh.port} for {m.id}{via}"
           + (f" (key from {key.source})" if key.source else ""))
    return kh


def _start_claude_code(task, m, *, log=None, on_usage=None, on_health=None, room=None, worst=None) -> Keyhole:
    """The keyhole for a sandboxed turn on the Claude Code subscription (#1895, claude_code.py):
    the subscription's OAuth token held here (claude_code.key: wb's own file, or the runner's
    CLAUDE_CODE_OAUTH_TOKEN; never Claude Code's credential store), Anthropic's API its upstream,
    Claude Code's two paths with `?beta=true` alone, every client header but the auth headers
    passed (its `anthropic-beta`, which carries the OAuth beta an OAuth token needs), and the
    model check, the body checks and redaction as for any model. The meter's hooks as given: a
    plan's (meter.PLAN_PROVIDERS), so no request meets the day cap. KeyholeError, naming `wb
    setup --claude-code`, with no token."""
    from . import claude_code
    key = claude_code.key()
    kh = Keyhole(task, m, key, claude_code.UPSTREAM, CLAUDE_CODE, log=log, on_usage=on_usage,
                 on_health=on_health, room=room, worst=worst)
    kh.detail("serving", model=m.id, provider=m.provider, upstream=kh._up.hostname,
              key=key.source or "stored", protocol=CLAUDE_CODE)
    kh.log(f"keyhole: {m.provider} on 127.0.0.1:{kh.port} for {m.id} (the Claude Code subscription"
           + (f", token from {key.source})" if key.source else ")"))
    return kh


LOCAL_SECRET_MIN = 12  # a local model's key this long or longer is redacted from answers (start_local)


def start_local(task, m, *, log=None) -> Keyhole:
    """The keyhole in front of a sandboxed conversation's LOCAL model ``m`` (a GPU model on this
    machine's loopback), keyless (the review of 2026-12-07): the module's three steps and
    nothing of the API's (no meter, no health record, no in-flight notes), so the agent reaches
    the model's inference and none of the rest of its server's API. Its key is the server's own,
    held here (``m.api_key``, else OpenCode's stored one, models.stored_key), or none: no
    Authorization goes on. The package says the protocol, an OpenAI-compatible one when none is
    named (OpenCode's default for a provider with no npm). Raises KeyholeError for a server off
    this machine's loopback or a package the keyhole can't speak."""
    from . import models, runner
    package = getattr(m, "package", "") or ""
    protocol = protocol_of(package) if package else "bearer"
    if protocol is None:
        raise KeyholeError(f"the keyhole can't carry {m.id}'s requests ({_printable(package)})")
    if not m.base_url or not runner._loopback(m.base_url):
        raise KeyholeError(f"{m.id} isn't served on this machine's loopback")
    value = str(getattr(m, "api_key", "") or "") or models.stored_key(m.provider)
    # a local server's key is mostly a placeholder ("x", "ollama", "EMPTY"): scrubbed from every
    # answer as a secret, each "x" a model wrote became [key redacted] (a path in a tool call's
    # arguments, 2026-12-07). Only one as long as redact's fragments is a secret here
    key = Key(m.provider, value, source="", secret=len(value) >= LOCAL_SECRET_MIN)
    kh = Keyhole(task, m, key, mirror_path(package, m.base_url), protocol, log=log,
                 query=upstream_query(package, m.base_url))
    kh.flying = None  # nothing to book: no note of a request in flight under the task
    kh.detail("serving a local model", model=m.id, provider=m.provider, upstream=kh._up.hostname,
              key="stored" if value else "none", protocol=protocol)
    kh.log(f"keyhole: {m.provider} on 127.0.0.1:{kh.port} for {m.id} (a local model)")
    return kh
