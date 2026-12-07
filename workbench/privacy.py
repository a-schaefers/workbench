"""Privacy for API roles (#1021): the per-repo `local_only`, what an API task may not take
along, and the OpenRouter routing the keyhole enforces.

With a GPU model everything the agent reads stays on this machine. With an API model every file
it reads and every command's output is model input, sent to the provider. Setting a role is the
user's consent (its dialog says where the code goes); this module refuses an API model for a
repo the user marked local-only, and a standing copy that holds a credential.

Standard library only."""
from __future__ import annotations

import glob
import json
import os
import re
import shlex
import stat
from pathlib import Path

from . import store

# The operator's log (console.py, the 2026-12-06 design), src `lane`: a verdict and the path it is
# about, never a line of the file it was read from. These are asked for every token file at every
# lane and layer, so a file that can't be read is said once a process (_once). console.py is
# imported where a line is written, never at the top: routes imports this module, and `wb
# complete roles` (a TAB, completion.live) loads no log.
_SAID: set = set()


def _once(*key) -> bool:
    if key in _SAID:
        return False
    if len(_SAID) > 512:
        _SAID.clear()
    _SAID.add(key)
    return True

FREE_LINE = "free: the provider may keep or train on your code"
OPENROUTER = "openrouter"


def parse_order(text: str | None) -> list[str]:
    """`--order baseten,deepinfra/fp8` as a list, blanks and repeats dropped."""
    return list(dict.fromkeys(x.strip() for x in (text or "").split(",") if x.strip()))


def routing(order) -> dict:
    """The OpenRouter `provider` object an API task's requests carry: the chosen backends, in
    order, and no fallback to any other (OpenRouter's `allow_fallbacks` is true by default)."""
    return {"order": [str(b) for b in order or ()], "allow_fallbacks": False}


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", name.split("/", 1)[0].lower())


# OpenRouter's backends whose display name doesn't fold to their slug, by the folded name: of the
# 123 its /api/v1/providers listed on 2026-11-23, these five. Without them a role ordered to
# `google-vertex` read a response served by "Google" as a backend outside the order (#1021's
# review). A backend added later with such a name reads as outside until it is listed here.
OPENROUTER_SLUGS = {"google": "googlevertex", "sakanaai": "sakana", "claudeplatformonaws": "claudeonaws",
                    "mancer2": "mancer", "voyageaibymongodb": "voyageai"}


def outside_order(served_by, order) -> bool:
    """Whether OpenRouter's `provider` field names a backend outside the role's order. It
    answers with a display name ("DeepInfra", "Google AI Studio") where the order holds slugs
    ("deepinfra", "google-ai-studio", "deepinfra/fp8"), so both are compared folded, through
    OPENROUTER_SLUGS for a name that folds to something else."""
    if not order or not isinstance(served_by, str) or not served_by:
        return False
    name = _slug(served_by)
    return OPENROUTER_SLUGS.get(name, name) not in {_slug(str(b)) for b in order}


# What names a credential in the environment: runner.agent_env leaves these out of the agent's
# environment, and an API lane hides a shell startup file that sets one (#1777). Here, not in
# runner, so the two can't drift.
SECRET_ENV = re.compile(r"TOKEN|SECRET|PASSW|CREDENTIAL|API_?KEY|ACCESS_KEY|PRIVATE_KEY|"
                        r"_(PASS|PASSPHRASE|PWD|DSN|JWT|PAT|KEY)$|^(PASS|PASSPHRASE|KEY)$|"
                        r"(^|_)PASS_|WEBHOOK|^BW_SESSION$|^OP_SESSION_|^KRB5CCNAME$|"
                        r"^(ANTHROPIC|CLAUDE|GH|GITHUB|GITLAB|AWS|AZURE|GOOGLE|OPENAI|HF)_|"
                        r"^(SSH_AUTH_SOCK|SSH_AGENT_PID|GPG_AGENT_INFO|DBUS_SESSION_BUS_ADDRESS|"
                        r"DBUS_SYSTEM_BUS_ADDRESS)$", re.I)
# configuration, not credentials, under SECRET_ENV's prefixes (runner.env_kept passes them on)
ENV_KEEP = frozenset({"HF_HOME", "HF_HUB_CACHE", "HF_HUB_OFFLINE", "HF_DATASETS_OFFLINE",
                      "HF_ENDPOINT", "HF_HUB_DISABLE_TELEMETRY", "TRANSFORMERS_OFFLINE",
                      "TOKENIZERS_PARALLELISM", "AWS_REGION", "AWS_DEFAULT_REGION",
                      "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_REGION"})


# what makes a registry config hold a credential (context.API_HIDDEN)

# An API task's lane hides a token file only when it holds a credential (#1021's decision,
# 2026-11-23: the owner wants "just works", and Maven, Gradle, dotnet, Yarn Berry, poetry,
# composer, Bundler and `dart pub get` stop on every run with their file unreadable). The matcher
# is conservative: a line whose key says secret, a Bearer or Basic value, a private key, a URL
# with a user in it, or a Bundler host's login is one; so is a file it can't read or parse.
# Whole-line comments (and XML comments: Maven's settings.xml template is full of commented
# <password>s) don't count, nor a value that is only an environment reference (npm's and Yarn's
# `${NPM_TOKEN}`, bun's `$NPM_TOKEN`), which leaves the secret out of the file.
CREDENTIAL_MAX = 1 << 20      # bigger than any registry config: read as holding one
_SECRET_KEY = re.compile(r"(?i)_auth|password|passwd|passphrase|token|secret|bearer|oauth|credential"
                         r"|authident|api[_.-]?keys?|(?:write|read|auth|access|private|encrypted|signing)[_.-]?key"
                         r"|^[\w.-]*\.key\s*[=:]|^key\s*[=:]")  # gradle.properties' `gpr.key=`, not NuGet's key="…"
_SECRET_VALUE = re.compile(r"(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]{8,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"
                           r"|://[^\s/@'\"<>]+@")
_ENV_REF = re.compile(r"""^(["']?)\$(?:\{[A-Za-z_]\w*\}|[A-Za-z_]\w*)\1$""")
# Bundler keeps a host's login under the host's name (BUNDLE_GEMS__EXAMPLE__COM: "user:pass",
# or the URL's); of its own settings, only these spell `__` (build.<gem>, mirror.<url>…)
_BUNDLE_HOST = re.compile(r"""(?i)^["']?BUNDLE_(?!(?:BUILD|MIRROR|LOCAL|PATH|GEM)__)\S*(?:__|://)""")
_JSON_HEADER = re.compile(r"(?i)header")   # composer's custom-headers: an auth header, as a rule


def holds_credential(path, shell: bool = False, _seen: set[str] | None = None) -> bool:
    """Whether the registry config at ``path`` (a file, or NuGet's config/ folder of them)
    holds a credential, by the conservative matcher above: one that can't be read, decoded or
    (JSON) parsed counts as holding one; one that isn't there holds none. ``shell``: a shell
    startup or env file (context.API_HIDDEN_SHELL), where a variable SECRET_ENV names, set to a
    value, is one too (_shell_line_holds, #1777), and so is one that sources a file that holds
    one (shell_sourced) or reads a key from a file that isn't empty (`$(cat f)`: _key_reads)."""
    p = str(path)
    if not os.path.lexists(p):
        return False
    if os.path.isdir(p):
        try:
            files = [os.path.join(d, f) for d, _, fs in os.walk(p) for f in fs]
        except OSError:
            return True
        return len(files) > 200 or any(holds_credential(f, shell, _seen) for f in files)
    try:
        with open(p, "rb") as f:
            data = f.read(CREDENTIAL_MAX + 1)
        text = data.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        if _once("unread", p):  # the type alone: a decode error quotes the bytes it stopped at
            from . import console
            console.detail("lane", "a config file can't be read: it counts as holding a credential",
                           path=console.where(p), err=console.err(e) if isinstance(e, OSError)
                           else type(e).__name__)
        return True
    if len(data) > CREDENTIAL_MAX:
        return True
    if p.endswith(".json"):
        try:
            return _json_holds(json.loads(text), False)
        except ValueError:
            return True
    if shell:
        if any(_shell_line_holds(line.strip()) for line in text.splitlines()):
            return True
        # or a key's `$(cat f)` reads a file with something in it (#1777's second review)
        if any(_filled(f) for f in _key_reads(text)):
            return True
        # or a file it sources does (#1777's review): `. ~/.secrets` names the key's file, and a
        # ~/.zshenv or BASH_ENV left readable would print "permission denied" on every command
        seen = _seen if _seen is not None else {os.path.realpath(p)}
        for f in _sourced(text):
            if f not in seen and len(seen) < SOURCED_MAX:
                seen.add(f)
                if holds_credential(f, True, seen):
                    return True
        return False
    return any(_line_holds(line.strip()) for line in re.sub(r"(?s)<!--.*?-->", "", text).splitlines())


# commands.json's standing `copy` entries an API task takes (cli._standing_gap, #1322's review):
# holds_credential reads any file it can't read or that is over the cap as holding one, right for
# a token file the lane hides but not for a copy, where it refused every API start for a test.db,
# a .so or a big .csv. A directory is walked (an entry like config/local/ went along unread), but
# not the package trees in it, whose code is others' and full of `token = …`. In it, only the
# strong signals count (#1322's second review): holds_credential's matcher, its bare keyword and
# its every key with `token` in it, refused a models/ copy for tokenizer_config.json's
# `bos_token`, a vocab.txt's `password`, a NOTES.txt's "your API token" and a deps/ copy for a
# hex_metadata.config, on every start. So a directory's .txt, extensionless and .config files
# aren't read; a dotfile or COPY_CONFIG_SUFFIXES file counts for a Bearer or Basic token, a
# private key or a URL with a password, or a key that ends in a secret's name (COPY_SECRET_KEY:
# `db_password`, `api_key`, `auth_token`, `GITHUB_TOKEN`, npm's `:_authToken`, never a
# tokenizer's `bos_token` (COPY_SPECIAL_TOKEN) or `max_tokens`) with a value that isn't `<s>`-shaped.
# The third review (2026-11-24) found the strong-signal pass let real credentials through: a
# provider's `*_TOKEN`, an .npmrc's `//registry…:_authToken` line (read as a `//` comment), an
# AWS `credentials` file and a web.config's connection-string `Password=` (neither file read). So
# `//` is a comment only in JSON, COPY_CREDENTIAL_NAMES and any file under a dot-directory are
# read, and a `Password=`/`Pwd=` inside a line counts (_CONN_PASSWORD).
COPY_SKIP_DIRS = frozenset({"node_modules", "bower_components", "vendor", ".venv", "venv",
                            "site-packages", "__pycache__", ".git", "target", ".gradle", "Pods",
                            ".tox", ".mypy_cache", ".pytest_cache", ".cache", "deps", "_build",
                            ".dart_tool", ".stack-work"})
COPY_CONFIG_SUFFIXES = frozenset({".env", ".ini", ".yml", ".yaml", ".toml", ".properties",
                                  ".netrc", ".json", ".pem", ".key"})
COPY_SECRET_KEY = re.compile(r"(?i)(?:password|passwd|passphrase|secret|api[_.-]?key|"
                             r"(?:secret|access|private|signing|encryption)[_.-]?key|"
                             r"token|^_auth)$")
COPY_SPECIAL_TOKEN = re.compile(r"(?i)(?:^|[_.-])(?:bos|eos|pad|unk|sep|cls|mask)[_.-]?token$")
COPY_CREDENTIAL_NAMES = frozenset({"credentials", ".git-credentials", "web.config", "app.config"})
_PLACEHOLDER = re.compile(r"^(?:<[^<>]*>|\[[A-Z_]+\])$")
_CONN_PASSWORD = re.compile(r"""(?i)(?:^|[;"'\s])(?:password|pwd)\s*=\s*(?![;"'\s$]|\$\{)[^;"'\s<>]+""")
_COPY_VALUE = re.compile(r"(?i)\b(?:bearer|basic)\s+(?=[a-z0-9._~+/-]*\d)[a-z0-9._~+/=-]{12,}"
                         r"|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|://[^\s/@:'\"<>]+:[^\s/@'\"<>]+@")
_NETRC_LOGIN = re.compile(r"(?i)\bpassword\s+\S")


def copy_holds_credential(path) -> bool:
    """Whether a standing `copy` entry at ``path`` holds a credential: a file, whatever its name,
    or one of a directory's dotfiles or COPY_CONFIG_SUFFIXES files outside COPY_SKIP_DIRS, if it
    shows a strong signal (_copy_file_holds, _dir_file_holds). A binary file, one over the cap, a
    FIFO or one that can't be read goes along as configured."""
    from . import console
    p = str(path)
    if not os.path.isdir(p):
        held = _copy_file_holds(p)
        if held:
            console.detail("lane", "a standing copy entry holds a credential", path=console.where(p))
        return held
    if os.path.basename(os.path.normpath(p)) in COPY_SKIP_DIRS:
        return False
    for d, dirs, files in os.walk(p):           # links to directories aren't followed
        dirs[:] = [x for x in dirs if x not in COPY_SKIP_DIRS]
        for f in files:
            under_dot = any(part.startswith(".") for part in os.path.relpath(d, p).split(os.sep)
                            if part != ".")
            if (f.startswith(".") or under_dot or f.lower() in COPY_CREDENTIAL_NAMES
                    or os.path.splitext(f)[1].lower() in COPY_CONFIG_SUFFIXES) \
                    and _dir_file_holds(os.path.join(d, f)):
                console.detail("lane", "a standing copy entry holds a credential", path=console.where(p),
                               file=console.where(os.path.join(d, f)))
                return True
    return False


def _copied_text(p: str) -> str | None:
    """A copied file's text, or None if it isn't a regular text file under the cap."""
    try:
        st = os.stat(p)
        if not stat.S_ISREG(st.st_mode) or st.st_size > CREDENTIAL_MAX:
            return None
        with open(p, "rb") as f:
            data = f.read(CREDENTIAL_MAX + 1)
        if len(data) > CREDENTIAL_MAX or b"\0" in data:
            return None
        return data.decode("utf-8-sig")
    except (OSError, UnicodeDecodeError):
        return None


def _dir_file_holds(p: str) -> bool:
    """A file found in a copied directory: a strong signal only (the comment above)."""
    text = _copied_text(p)
    if text is None:
        return False
    if p.endswith(".json"):
        try:
            return _copy_json_holds(json.loads(text), False)
        except ValueError:
            pass
    netrc = os.path.basename(p) in (".netrc", "_netrc") or p.endswith(".netrc")
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;%!" or (line.startswith("//") and p.endswith(".json")):
            continue
        if _COPY_VALUE.search(line) or (netrc and _NETRC_LOGIN.search(line)) \
                or _CONN_PASSWORD.search(line):
            return True
        m = re.search(r"=|:(?=\s|$)", line)
        if not m:
            continue
        key = line[:m.start()].strip().strip("\"'").removeprefix("export ").strip()
        value = line[m.end():].strip().rstrip(",").strip().strip("\"'")
        if _secret_key(key) and value and not _ENV_REF.match(value) and not _PLACEHOLDER.match(value):
            return True
    return False


# A copied file is judged as a copied directory's are: holds_credential's matcher, its bare
# keyword, refused every API start for a .env of TOKENIZERS_PARALLELISM=false, an llm.json's
# "max_tokens": 4096 or a PASSWORD_MIN_LENGTH=8, settings and no secret (#1381, 2026-11-25). Two
# signals a named file can carry that _dir_file_holds doesn't read stay: an XML element whose tag
# ends in a secret's name (Maven's <password>hunter2</password>) and a Bundler host's login.
_XML_ELEMENT = re.compile(r"<([\w.:-]+)>([^<]*)</\1>")


def _copy_file_holds(p: str) -> bool:
    """A file a standing `copy` entry names: a strong signal only (_dir_file_holds), with the
    XML and Bundler ones above."""
    text = _copied_text(p)
    if text is None:
        return False
    if _dir_file_holds(p):
        return True
    text = re.sub(r"(?s)<!--.*?-->", "", text)
    if any(_secret_key(tag) and (v := value.strip()) and not v.startswith("$")
           and not _PLACEHOLDER.match(v) for tag, value in _XML_ELEMENT.findall(text)):
        return True
    return any(_BUNDLE_HOST.match(line.strip()) for line in text.splitlines())


def _secret_key(key: str) -> bool:
    return bool(COPY_SECRET_KEY.search(key)) and not COPY_SPECIAL_TOKEN.search(key)


def _copy_json_holds(node, secret: bool) -> bool:
    if isinstance(node, dict):
        return any(_copy_json_holds(v, _secret_key(k)) for k, v in node.items())
    if isinstance(node, list):
        return any(_copy_json_holds(v, secret) for v in node)
    if isinstance(node, str):
        v = node.strip()
        return bool(_COPY_VALUE.search(v)) or secret and bool(v) and not _ENV_REF.match(v) \
            and not _PLACEHOLDER.match(v)
    return False


def _line_holds(line: str) -> bool:
    if not line or line[0] in "#;%!":
        return False
    if _SECRET_VALUE.search(line) or _BUNDLE_HOST.match(line):
        return True
    if not _SECRET_KEY.search(line):
        return False
    m = re.search(r"=|:(?=\s|$)", line)         # npm's keys hold `:` (//host/:_authToken=…)
    if not m:
        return True                              # <password>…</password>, a [pypi-token] table
    value = line[m.end():].strip()
    return bool(value) and not _ENV_REF.match(value)


# A shell's or env file's variable set to a value (#1777): `NAME=v` wherever a word starts on the
# line, so `export EDITOR=vim VIDLAB_KEY=…`, `command -v x && export X_KEY=…`, `if …; then export
# X_KEY=…; fi`, `declare -x` (typeset, readonly, local) and an alias's `'GH_TOKEN=… gh'` (#1777's
# review, 2026-12-04: only the line's first name was read, so the first two kept the key
# readable), a .env's `NAME = v`, fish's `set -gx NAME v` (`set --global --export` too) and csh's
# `setenv NAME v`. Only shell files are read this way: a registry config's `GITHUB_USER=me` would
# hide it, and Gradle or Maven then stops on every run, while a hidden ~/.bashrc costs nothing
# (`bash -c` doesn't read it, zsh skips an unreadable ~/.zshenv without a word)
_SHELL_ASSIGN = re.compile(r"""(?:^|(?<=[\s;&|({'"`]))([A-Za-z_]\w*)\+?=(?!=)""")
_SHELL_ENV_LINE = re.compile(r"^(?:export\s+)?([A-Za-z_]\w*)\s+=")
_SHELL_SET_WORDS = re.compile(r"(?:^|(?<=[\s;&|({]))(?:set(?:\s+--?[A-Za-z][\w-]*)+|setenv)\s+"
                              r"([A-Za-z_]\w*)(?=\s)")
_SHELL_COMMENT = re.compile(r"(?:^|\s)#.*$")
# fish's universal variables (#1777's second review, 2026-12-04): `set -Ux OPENAI_API_KEY sk-…`,
# typed once at a prompt, is kept in ~/.config/fish/fish_variables as `SETUVAR --export
# NAME:value` (fish 3; fish 2's `SET_EXPORT NAME:value`), its value escaped (`\x2d`) and never
# a command, so any value there is the key itself
_FISH_UVAR = re.compile(r"^(?:SETUVAR(?:\s+--export)?|SET_EXPORT|SET)\s+([A-Za-z_]\w*):(.*)$")


def _shell_line_holds(line: str) -> bool:
    """Whether a shell file's ``line`` holds a credential: a line that sets a variable holds one
    when one of them is set to a Bearer or Basic value or a URL with a user (_SECRET_VALUE), or
    SECRET_ENV names it (not ENV_KEEP's) and its value is a literal: not empty, nor a reference
    to another variable, nor a command that fetches it (`$(pass show …)`, a backquote, fish's
    `(…)`), which leaves the secret out of the file. A line that sets none by _line_holds."""
    if not line or line[0] in "#;%!":
        return False
    if m := _FISH_UVAR.match(line):            # fish_variables: a value is always written out
        return bool(m[2]) and (bool(_SECRET_VALUE.search(m[2]))
                               or m[1] not in ENV_KEEP and bool(SECRET_ENV.search(m[1])))
    code = _SHELL_COMMENT.sub("", line)
    sets = [(m[1], code[m.end():]) for m in _SHELL_ASSIGN.finditer(code)]
    sets += [(m[1], code[m.end():]) for m in (_SHELL_ENV_LINE.match(code),) if m]
    sets += [(m[1], code[m.end():]) for m in _SHELL_SET_WORDS.finditer(code)]
    if not sets:
        return _line_holds(line)
    if _SECRET_VALUE.search(code):
        return True
    return any(name not in ENV_KEEP and SECRET_ENV.search(name) and _shell_literal(rest)
               for name, rest in sets)


def _shell_literal(rest: str) -> bool:
    """Whether the value at the start of ``rest`` (what follows a `NAME=`) is written out."""
    rest = rest.lstrip()
    if rest[:1] in ("'", '"'):
        end = rest.find(rest[0], 1)
        value = rest[1:end] if end > 0 else rest[1:]
    else:
        value = re.match(r"[^\s;&|)]*", rest)[0].strip("\"'")
    return bool(value) and not value.startswith(("`", "(")) \
        and not (value.startswith("$") and not value.startswith(("$'", '$"')))


# The files a shell file sources (#1777's review, 2026-12-04): `source ~/.secrets`, `. ~/.keys`,
# at a line's start or after `;`, `&&`, `||`, `then`, `do`, `else`, fish's `and`/`or`; a key kept
# there stayed readable, and the line pointed the agent at it. Only ~, $HOME, $ZDOTDIR and
# $XDG_CONFIG_HOME are expanded (`${ZDOTDIR:-$HOME}` too), a relative path is the home's (where
# a shell starts), a glob is expanded, and only files under the home, ZDOTDIR or
# XDG_CONFIG_HOME are followed: a plugin manager's scripts under /usr hold none of the user's.
_SHELL_SOURCE = re.compile(r"(?:(?:^|[;&|({])\s*|\b(?:then|do|else|and|or)\s+)(?:source|\.)\s+(\S+)")
_SHELL_VAR = re.compile(r"\$\{(\w+)(?::?-[^}]*)?\}|\$(\w+)")
SOURCED_MAX = 32      # files followed from one shell file: a loop of sources ends, as a huge tree


def _shell_places() -> dict[str, str]:
    home = os.path.expanduser("~")
    return {"HOME": home, "ZDOTDIR": os.environ.get("ZDOTDIR") or home,
            "XDG_CONFIG_HOME": os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")}


def _sourced(text: str) -> list[str]:
    """The real paths of the files ``text``'s `source` and `.` lines name, as above."""
    places = _shell_places()
    roots = [os.path.realpath(v) for v in places.values()]
    out: list[str] = []
    for line in text.splitlines():
        line = _SHELL_COMMENT.sub("", line.strip())
        for m in _SHELL_SOURCE.finditer(line):
            out += [r for r in _shell_path(m[1], places, roots) if r not in out]
    return out


# The files a key's command substitution reads (#1777's second review, 2026-12-04): `export
# DEEPSEEK_API_KEY="$(cat ~/.keys/deepseek)"`, `$(< ~/.openai_key)`, a backquoted `cat f`,
# fish's `(cat f)`: the value isn't written out, so the shell file holds no key, but the file
# it reads is the key alone, and `grep API_KEY ~/.bashrc` named it. Only a variable SECRET_ENV
# names (not ENV_KEEP's) is followed, so `export PATH=$(cat ~/.paths)` hides nothing; in its
# substitution, cat's, head's and tail's files, a `<` redirection's, and any other word with a
# `/` or a leading `~` (`$(jq -r .key ~/.config/k.json)`), expanded and kept as _sourced's
# paths are. Each is hidden when it isn't empty (as API_HIDDEN_BARE's), and the shell file
# with it, so a ~/.zshenv's `$(cat …)` can't print "permission denied" on every command.
_SHELL_SUBST = re.compile(r"""\$\(([^)]*)\)|`([^`]*)`|^\(([^)]*)\)""")
_SHELL_READERS = frozenset({"cat", "head", "tail"})


def _shell_path(word: str, places: dict[str, str], roots: list[str]) -> list[str]:
    """The real paths a shell file's ``word`` names, as _sourced takes them: ~, $HOME, $ZDOTDIR
    and $XDG_CONFIG_HOME expanded, relative to the home, globbed, under ``roots`` only."""
    word = word.rstrip(";").strip("\"'")
    word = _SHELL_VAR.sub(lambda v: places.get(v[1] or v[2], "\0"), word)
    if not word or "\0" in word or "$" in word or "`" in word:
        return []
    if word == "~" or word.startswith("~/"):
        word = places["HOME"] + word[1:]
    elif not os.path.isabs(word):
        word = os.path.join(places["HOME"], word)
    out = []
    for f in (sorted(glob.glob(word))[:SOURCED_MAX] if glob.has_magic(word) else [word]):
        r = os.path.realpath(f)
        if os.path.isfile(r) and any(r.startswith(root + os.sep) for root in roots):
            out.append(r)
    return out


def _key_reads(text: str) -> list[str]:
    """The real paths of the files a key's command substitution in ``text`` reads, as above."""
    places = _shell_places()
    roots = [os.path.realpath(v) for v in places.values()]
    out: list[str] = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;%!":
            continue
        code = _SHELL_COMMENT.sub("", line)
        sets = [(m[1], code[m.end():]) for m in _SHELL_ASSIGN.finditer(code)]
        sets += [(m[1], code[m.end():]) for m in _SHELL_SET_WORDS.finditer(code)]
        for name, rest in sets:
            if name in ENV_KEEP or not SECRET_ENV.search(name):
                continue
            m = _SHELL_SUBST.search(rest.lstrip().lstrip("\"'"))
            if not m or m.start() != 0:
                continue
            body = (m[1] if m[1] is not None else m[2] if m[2] is not None else m[3]).replace("<", " < ")
            try:
                words = shlex.split(body)
            except ValueError:
                words = body.split()
            reader = bool(words) and words[0] in _SHELL_READERS
            for i, w in enumerate(words):
                if w.startswith("-") or w in ("<", "|", "&&", "||", ";", ">"):
                    continue
                if (i and words[i - 1] == "<") or (reader and i) or "/" in w or w.startswith("~"):
                    out += [r for r in _shell_path(w, places, roots) if r not in out]
    return out


def shell_key_reads(path) -> list[str]:
    """The files a key's command substitution reads (_key_reads) in the shell file at ``path``
    and in those it sources (shell_sourced), real paths: an API lane hides each that isn't
    empty (context._api_hidden_tools)."""
    out: list[str] = []
    for f in [os.path.realpath(str(path)), *shell_sourced(path)]:
        try:
            with open(f, "rb") as fh:
                text = fh.read(CREDENTIAL_MAX).decode("utf-8", "replace")
        except OSError:
            continue
        out += [r for r in _key_reads(text) if r not in out]
    return out


def _filled(real: str) -> bool:
    """Whether ``real`` is a file and not empty (an unreadable one counts)."""
    try:
        return os.path.isfile(real) and os.path.getsize(real) > 0
    except OSError:
        return True


def shell_sourced(path) -> list[str]:
    """The files the shell file at ``path`` sources, and those they source, real paths (at most
    SOURCED_MAX): an API lane hides each that holds a credential (context._api_hidden_tools)."""
    out: list[str] = []
    todo = [os.path.realpath(str(path))]
    seen = set(todo)
    while todo and len(seen) <= SOURCED_MAX:
        try:
            with open(todo.pop(0), "rb") as f:
                text = f.read(CREDENTIAL_MAX).decode("utf-8", "replace")
        except OSError:
            continue
        for r in _sourced(text):
            if r not in seen:
                seen.add(r)
                out.append(r)
                todo.append(r)
    return out


def _json_holds(node, secret: bool) -> bool:
    if isinstance(node, dict):
        return any(_json_holds(v, secret or bool(_SECRET_KEY.search(k) or _JSON_HEADER.search(k)))
                   for k, v in node.items())
    if isinstance(node, list):
        return any(_json_holds(v, secret) for v in node)
    if isinstance(node, str):
        return bool(node.strip()) and secret or bool(_SECRET_VALUE.search(node))
    return secret and isinstance(node, (int, float)) and not isinstance(node, bool)


# local_only (commands.json `repos.<path>.local_only`, wb start --local-only)

def _marks() -> list[str]:
    """commands.json's `repos` keys that say `local_only: true`."""
    from . import context
    return [k for k, v in (context.commands_conf().get("repos") or {}).items()
            if v.get("local_only") is True]


def local_only(repo, sub: str | None = None, base: str | None = None) -> str | None:
    """The commands.json key that keeps this repo's tasks off API models, or None: any entry at
    or under the repo's top that says `local_only: true` (context.repo_entries ``whole``: by
    real path and by git dir), the spot's nearest first. A task's checkout holds the whole repo,
    whichever directory it starts in, so a package marked alone once went to the API model with
    every task started at the root, or in it when it had no CLAUDE.md of its own (#1255, the bar
    loop, 2026-11-24); a `false` lifts no other entry's `true` for the same reason. Its
    submodules' too (gitops.submodule_sources at ``base``, else HEAD), which fill_submodules
    puts in every task's worktree, and an entry at or above the repo in each repo it is a
    submodule of: repo_entries leaves a repo of its own out, so a marked submodule went to the
    API model with every task of the superproject, and a marked superproject's submodule with
    every task started in it (#1267, the bar loop, 2026-11-24)."""
    from . import context, gitops
    if not _marks():
        return None
    for top in [repo, *gitops.submodule_sources(Path(repo), base or "HEAD")]:
        for key, v in context.repo_entries(top, sub if top is repo else None, whole=True):
            if v.get("local_only") is True:
                return key
    at = repo
    while (sup := gitops.superproject(at)) is not None:
        rel = os.path.relpath(os.path.realpath(at), os.path.realpath(sup))
        for key, v in context.repo_entries(sup, rel):
            if v.get("local_only") is True:
                return key
        at = sup
    return None


def local_only_place(path) -> str | None:
    """The commands.json key whose `local_only: true` covers a directory an agent's lane reads
    whole beyond its checkout (a sibling, a `wb allow --path` grant, a standing `paths` entry;
    "*", the lane off, reads them all), or None: a key the directory is in or holds, by real
    path (in lower case where the file system ignores case, as repo_entries), then the repo it
    is in: local_only's whole marks when it is that repo's top, else an entry at or above it."""
    from . import context, gitops
    if not (marks := _marks()):
        return None
    if path == "*":
        return marks[0]
    path = Path(path).expanduser()
    fold = store.folds_case(path)
    real = lambda p: os.path.realpath(Path(p).expanduser()).lower() if fold \
        else os.path.realpath(Path(p).expanduser())  # noqa: E731
    place = real(path)

    def within(p: str, d: str) -> bool:
        return p == d or p.startswith(d.rstrip(os.sep) + os.sep)
    for key in marks:
        if within(place, real(key)) or within(real(key), place):
            return key
    try:  # quiet: a place in no repository git can read carries no mark, its answer; asked of
        # every place a lane reads at each start, dry run and round, it is no line of the log's
        top = gitops.toplevel(path, quiet=True)
    except gitops.GitError:
        return None
    if real(top) == place:
        return local_only(top)
    rel = os.path.relpath(place, real(top))
    return next((k for k, v in context.repo_entries(top, rel) if v.get("local_only") is True), None)


def local_only_reach(repo, sub: str | None = None, base: str | None = None,
                     places=()) -> tuple[str, str] | None:
    """The one check of what an API task may read (#1267, #1268, #1269, the bar loop,
    2026-11-24): the first local-only mark on anything its lane holds, as (key, how), or None.
    ``how`` is '' for its checkout (the repo, its submodules, its superprojects: local_only),
    else the word of the ``places`` entry, (path, how), that reaches it: its siblings, its
    `--allow-path`/`wb allow --path` grants, commands.json's standing `paths`. Only the repo was
    asked, so a local-only repo linked as a sibling or granted by path went to the provider.
    wb start, its busy opt-in and the mod's dry run (cli.lane_places), and the runner before
    every round (runner.local_only_now) ask this."""
    from . import console
    if key := local_only(repo, sub, base):
        console.detail("lane", "local-only: the repo is marked, so no API model may read it",
                       repo=console.where(repo), mark=console.where(key))
        return key, ""
    for path, how in places:
        if key := local_only_place(path):
            console.detail("lane", "local-only: a place the lane would read is marked",
                           repo=console.where(repo), mark=console.where(key), how=how,
                           place=console.where(path))
            return key, how
    return None


def home_path(p) -> str:
    """A path as the user typed it: under the home directory with `~`."""
    p = str(p)
    home = str(Path.home())
    return "~" + p[len(home):] if p == home or p.startswith(home.rstrip("/") + "/") else p


def local_only_line(where_: str, why: str, role: str | None, model_id: str, asked: bool,
                    how: str = "") -> str:
    """wb start's exit-3 line for an API model in a local-only spot: the repo, why it is
    local-only, the role (or the --model), and the choices. Never a GPU model instead (#1008's
    decision 2). The role's way off API is routes.off_api's: `wb route <role> gpu` under Agents
    API changed nothing, and the retry was refused the same way (#1218, 2026-11-24). ``how``: a
    place beyond the repo the task's lane would read it by (local_only_reach), and one more
    choice when that is this command line's flag (#1268)."""
    from . import routes  # routes imports this module
    if asked:
        what = f"the task's model is API ({model_id}, --model)"
        fix = "a GPU model"
    else:
        what = f"the {role} role is on API ({model_id})"
        off = routes.off_api(role) or routes.off_api(None)  # a start on API: never None
        fix = f"{off[1]} ({off[2]})"
    lift = ("the user drops --local-only for this task" if why == "--local-only"
            else "the user lifts local_only there" if how
            else "the user lifts local_only for this repo")
    if how:
        where_ += f", which the task's lane reads ({how}),"
        if how.startswith("--"):
            fix += f", without {how}"
    return f"{where_} is local-only ({why}): {what}. Choices: {fix}, or {lift}."


def since_start_line(task, key: str = "", how: str = "") -> str:
    """wb next/feedback/resume's exit-3 line for an API task whose repo became local-only after
    it started: its model is fixed per task, so there is nothing to switch to. ``how``: what
    beyond the repo its lane reads the marked ``key`` by (local_only_reach, #1268)."""
    pid = task.spec.get("provider") or str(task.spec.get("model") or "").split("/", 1)[0]
    what = f"{home_path(key)}, which its lane reads ({how}), is" if how else "this repo is"
    return (f"{what} local-only now; the task's model is API ({pid}): "
            f"wb takeover {task.name} or wb discard {task.name}")


def is_api_task(task) -> bool:
    """An API task, by task.json `via` (#1016), GPU when unset: every older task reads as GPU."""
    return task.spec.get("via") == "api"


def standing_refusal(entry: str, advice: bool = True) -> str:
    """_worktree_setup's exit-3 line for a commands.json `copy` entry that holds a credential
    (holds_credential): an API task never takes it, named or not (#1322; naming every standing
    entry on every start was #1021's way, a step that guarded nothing the user hadn't set up).
    ``advice`` False: the busy opt-in's note, its role on the GPU already."""
    from . import console
    fix = " (run on the GPU, or keep the secret in an environment variable)" if advice else ""
    console.detail("lane", "an API task doesn't take a standing copy entry: it holds a credential",
                   entry=console.where(entry))
    return (f"commands.json copies {entry} into every task and it holds a credential: "
            f"an API task doesn't take it{fix}")
