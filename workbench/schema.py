"""Structured results (#1278): a small JSON Schema subset, checked outside the agent's lane.

A report task ends with one JSON object: the `submit_result` tool's argument (ask_mcp.py), else
the last object in its final message (final.md). OpenCode validates an MCP tool's arguments
against its inputSchema and hands the errors back to the model (its tool runtime, 2.3.2), but
nothing the agent writes is trusted outside the lane: the runner checks the object again here.
Standard library only, so only the keywords a result needs: `type`, `properties`, `required`,
`additionalProperties` (a bool), `items`, `enum`, `minItems`, `maxItems`, `minLength`,
`maxLength`, `minimum`, `maximum`, `pattern` (searched, ASCII, as JSON Schema's) and `format`
(FORMATS alone, asserted here, never an annotation), plus `description` and `title`, which say
and check nothing. A schema naming any other keyword, or another format, is refused (`valid`),
never half-checked.

`free_text` (the orchestrator's door, 2026-12-07, Phase 7 of the 2026-12-06 plan: its 4.4): where
a result could carry words of what the agent read. A card on a profile that holds the user's data
(its model "local", or "private": true: mail) may have none, so only ids, counts, dates, yes/no and fixed choices
leave its sandbox.
"""
import datetime
import json
import re
from pathlib import Path

TYPES = {"object": dict, "array": list, "string": str, "boolean": bool, "null": type(None)}
KEYWORDS = frozenset({"type", "properties", "required", "additionalProperties", "items", "enum",
                      "minItems", "maxItems", "minLength", "maxLength", "minimum", "maximum",
                      "pattern", "format", "description", "title", "$schema"})
# `format`'s, each checked by its shape and then the calendar (2026-02-30 is no date): RFC 3339's
FORMATS = {"date": re.compile(r"\d{4}-\d{2}-\d{2}\Z", re.ASCII),
           "date-time": re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})\Z", re.ASCII),
           "time": re.compile(r"\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})?\Z", re.ASCII)}
ERRORS_MAX = 20  # errors one check reports: the repair prompt carries them, and a 9B model
                 # given 200 lines of them fixes none (each is a path, a few words)
TEXT_MAX = 512 * 1024  # of a final message's end, read for its last object
ID_MAX = 256  # characters of an id a closed schema's `pattern` string may hold at most (its maxLength)
# A strict id pattern (strict_pattern): anchored at both ends, built only of character classes of
# ID_CHARS (with `\-` and `\.`), those characters (`.` and `+` escaped), `\d`, groups, alternation
# inside a group and quantifiers. None of those matches whitespace or anything past ASCII (every
# allowed character, and so every range between two of them, lies from `%` to `z`), so no sentence
# fits, whatever the pattern says. Never `.`, `\S`, `\w`, `\W`, `\D`, `\s`, `\p`, a negated class,
# a backreference, nor `|` outside a group (`^a|b$` holds any text that ends in b).
ID_CHARS = "A-Za-z0-9_.@+=/:<>%-"
_ID_ATOM = (r"\[(?:[A-Za-z0-9_.@+=/:<>%-]|\\[-.])+\]"  # a class, never `[^`, no escape but \- and \.
            r"|\\[d.\-+@/=:<>%_]"                    # \d, or one escaped character of ID_CHARS
            r"|[A-Za-z0-9_@=/:<>%\-]"                # a literal character (`.` and `+` only escaped)
            r"|\{\d+(?:,\d*)?\}|[?*+]"               # a quantifier
            r"|\((?:\?:)?|\)|\|")                    # a group, alternation
_STRICT = re.compile(rf"\^(?:{_ID_ATOM})+\$\Z")
_ATOMS = re.compile(_ID_ATOM)


def strict_pattern(pat) -> bool:
    """Whether ``pat`` is a strict id pattern (the note above): its grammar, its groups balanced,
    no `|` outside one, and it compiles."""
    if not isinstance(pat, str) or not _STRICT.match(pat):
        return False
    depth = 0
    for m in _ATOMS.finditer(pat[1:-1]):
        a = m.group()
        if a.startswith("("):
            depth += 1
        elif a == ")":
            depth -= 1
            if depth < 0:
                return False
        elif a == "|" and depth == 0:
            return False
    try:
        re.compile(pat, re.ASCII)
    except re.error:
        return False
    return depth == 0


def _is(v, t: str) -> bool:
    if t == "integer":
        return isinstance(v, int) and not isinstance(v, bool)
    if t == "number":
        return isinstance(v, (int, float)) and not isinstance(v, bool)
    return isinstance(v, TYPES.get(t, ()))


def check(obj, schema: dict, path: str = "$") -> list[str]:
    """What is wrong with ``obj`` against ``schema``, as `<path>: <error>` lines (`$.findings[0]:
    missing required 'id'`), at most ERRORS_MAX; [] when it holds."""
    out: list[str] = []
    _check(obj, schema if isinstance(schema, dict) else {}, path, out)
    return out[:ERRORS_MAX]


def _check(v, s: dict, path: str, out: list) -> None:
    if len(out) >= ERRORS_MAX:
        return
    want = s.get("type")
    types = [want] if isinstance(want, str) else list(want) if isinstance(want, list) else []
    if types and not any(_is(v, t) for t in types):
        out.append(f"{path}: expected {' or '.join(types)}, got {_kind(v)}")
        return
    if "enum" in s and v not in s["enum"]:
        out.append(f"{path}: {json.dumps(v)[:60]} is not one of {json.dumps(s['enum'])[:200]}")
    if isinstance(v, str):
        if isinstance(s.get("minLength"), int) and len(v) < s["minLength"]:
            out.append(f"{path}: shorter than {s['minLength']} characters")
        if isinstance(s.get("maxLength"), int) and len(v) > s["maxLength"]:
            out.append(f"{path}: longer than {s['maxLength']} characters ({len(v)})")
        # neither quotes the value: the door's failure says these lines (door.said_errors)
        if isinstance(s.get("pattern"), str) and not _matches(s["pattern"], v):
            out.append(f"{path}: doesn't match its pattern")
        if isinstance(s.get("format"), str) and not is_format(v, s["format"]):
            out.append(f"{path}: not a {s['format']} ({FORMAT_SAID.get(s['format'], s['format'])})")
    if _is(v, "number"):
        if _is(s.get("minimum"), "number") and v < s["minimum"]:
            out.append(f"{path}: below the minimum {s['minimum']}")
        if _is(s.get("maximum"), "number") and v > s["maximum"]:
            out.append(f"{path}: above the maximum {s['maximum']}")
    if isinstance(v, dict):
        props = s.get("properties") if isinstance(s.get("properties"), dict) else {}
        for k in s.get("required") or ():
            if k not in v:
                out.append(f"{path}: missing required {k!r}")
        for k, sub in props.items():
            if k in v and isinstance(sub, dict):
                _check(v[k], sub, f"{path}.{k}", out)
        if s.get("additionalProperties") is False:
            for k in v:
                if k not in props:
                    out.append(f"{path}: unexpected key {k!r}")
    if isinstance(v, list):
        if isinstance(s.get("minItems"), int) and len(v) < s["minItems"]:
            out.append(f"{path}: fewer than {s['minItems']} items")
        if isinstance(s.get("maxItems"), int) and len(v) > s["maxItems"]:
            out.append(f"{path}: more than {s['maxItems']} items ({len(v)})")
        if isinstance(s.get("items"), dict):
            for i, item in enumerate(v):
                _check(item, s["items"], f"{path}[{i}]", out)


FORMAT_SAID = {"date": "YYYY-MM-DD", "date-time": "YYYY-MM-DDThh:mm:ss with Z or an offset",
               "time": "hh:mm:ss"}


def _matches(pattern: str, v: str) -> bool:
    """Whether ``v`` holds ``pattern`` as JSON Schema's `pattern` does (searched, not anchored by
    itself), ASCII alone: `\\d` is 0-9, never another script's digits. A pattern that doesn't
    compile holds nothing (`valid` refuses one before any result is checked). A last `$` is the
    end of the string, as ECMAScript's: Python's also matched before a final newline."""
    if pattern.endswith("$") and not pattern.endswith("\\$"):
        pattern = pattern[:-1] + r"\Z"
    try:
        return re.search(pattern, v, re.ASCII) is not None
    except re.error:
        return False


def is_format(v: str, fmt: str) -> bool:
    """Whether ``v`` is a ``fmt`` (FORMATS): its shape, then a real date and time."""
    shape = FORMATS.get(fmt)
    if shape is None or not shape.match(v):
        return False
    try:
        if fmt == "date":
            datetime.date.fromisoformat(v)
        elif fmt == "date-time":
            datetime.datetime.fromisoformat(v.replace("Z", "+00:00"))
        else:
            datetime.time.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _kind(v) -> str:
    if isinstance(v, bool):
        return "boolean"
    if isinstance(v, int):
        return "integer"
    if isinstance(v, float):
        return "number"
    return next((t for t, c in TYPES.items() if isinstance(v, c)), type(v).__name__)


def valid(schema) -> list[str]:
    """What makes ``schema`` unusable for a result: not an object schema at its top (an MCP tool's
    inputSchema must be one, and a result is one object), or a keyword outside KEYWORDS, which
    `check` would silently skip. [] when it can be used."""
    if not isinstance(schema, dict):
        return ["$: a schema is a JSON object"]
    out: list[str] = []
    if schema.get("type") != "object":
        out.append('$: the top must be {"type": "object", …}: a result is one object')
    _valid(schema, "$", out)
    return out


def _valid(s, path: str, out: list) -> None:
    if not isinstance(s, dict):
        out.append(f"{path}: a schema is a JSON object")
        return
    for k in s:
        if k not in KEYWORDS:
            out.append(f"{path}: {k!r} isn't checked here (only {', '.join(sorted(KEYWORDS - {'$schema'}))})")
    t = s.get("type")
    for one in [t] if isinstance(t, str) else t if isinstance(t, list) else []:
        if one not in (*TYPES, "integer", "number"):
            out.append(f"{path}: unknown type {one!r}")
    if t is not None and not isinstance(t, (str, list)):
        out.append(f"{path}: `type` is a name or a list of names")
    if "enum" in s and not isinstance(s["enum"], list):
        out.append(f"{path}: `enum` is a list")
    if "required" in s and not (isinstance(s["required"], list) and all(isinstance(x, str) for x in s["required"])):
        out.append(f"{path}: `required` is a list of names")
    if "additionalProperties" in s and not isinstance(s["additionalProperties"], bool):
        out.append(f"{path}: `additionalProperties` is true or false here")
    for k in ("minItems", "maxItems", "minLength", "maxLength"):
        if k in s and not (isinstance(s[k], int) and not isinstance(s[k], bool) and s[k] >= 0):
            out.append(f"{path}: `{k}` is a whole number")
    if "pattern" in s:
        try:
            re.compile(s["pattern"], re.ASCII)
        except (re.error, TypeError):
            out.append(f"{path}: `pattern` is a regular expression")
    if "format" in s and s["format"] not in FORMATS:
        out.append(f"{path}: `format` is one of {', '.join(FORMATS)} here, not {json.dumps(s['format'])[:40]}")
    props = s.get("properties")
    if props is not None:
        if not isinstance(props, dict):
            out.append(f"{path}: `properties` is an object")
        else:
            for k, sub in props.items():
                _valid(sub, f"{path}.{k}", out)
    if "items" in s:
        _valid(s["items"], f"{path}[]", out)


def free_text(doc) -> list[str]:
    """Where ``doc`` (a schema `valid` takes) lets a result carry free text, as `<path>: <why>`
    lines; [] when it is closed (the door, 2026-12-07): every leaf an integer, a number, a boolean,
    a null, a string of a FORMATS `format`, a string of a strict id pattern (strict_pattern) and a
    `maxLength` of at most ID_MAX, or anything with an `enum`; every array's `items` closed and
    its `maxItems` set; every object's `properties` closed and `additionalProperties` false (its
    keys are the schema's alone). A `type` list is closed when each of its types is."""
    out: list[str] = []
    _free(doc, "$", out)
    return out


def _free(s, path: str, out: list) -> None:
    if not isinstance(s, dict):
        out.append(f"{path}: not a schema")
        return
    if isinstance(s.get("enum"), list) and s["enum"]:
        return  # a fixed choice, whatever its type: the card's words, never the agent's
    t = s.get("type")
    types = [t] if isinstance(t, str) else t if isinstance(t, list) and t else None
    if not types:
        out.append(f"{path}: any value (no `type` and no `enum`)")
        return
    for one in types:
        if one in ("integer", "number", "boolean", "null"):
            continue
        if one == "string":
            if s.get("format") in FORMATS:
                continue
            pat = s.get("pattern")
            if not isinstance(pat, str):
                out.append(f"{path}: a string with no `enum`, `format` ({', '.join(FORMATS)}) or id `pattern`")
            elif not strict_pattern(pat):
                out.append(f"{path}: its `pattern` isn't a strict id's (anchored ^…$, of {ID_CHARS} and \\d "
                           "alone: no `.`, `\\S`, `\\w`, space or `[^…]`)")
            elif not (isinstance(s.get("maxLength"), int) and 0 <= s["maxLength"] <= ID_MAX):
                out.append(f"{path}: an id string needs a `maxLength` of at most {ID_MAX}")
        elif one == "array":
            if not isinstance(s.get("maxItems"), int):
                out.append(f"{path}: an array needs a `maxItems`")
            if not isinstance(s.get("items"), dict):
                out.append(f"{path}: an array needs its `items` schema")
            else:
                _free(s["items"], f"{path}[]", out)
        elif one == "object":
            if s.get("additionalProperties") is not False:
                out.append(f"{path}: an object needs `additionalProperties: false` (else any key and value)")
            props = s.get("properties") if isinstance(s.get("properties"), dict) else {}
            for k, sub in props.items():
                _free(sub, f"{path}.{k}", out)
        else:
            out.append(f"{path}: type {json.dumps(one)[:40]}")


def last_object(text: str | None) -> dict | None:
    """The last JSON object in ``text`` (a final message: prose, then the object, maybe in a
    ```json fence), whole; None when there is none. Objects inside it aren't candidates: the
    scan jumps past each one it reads. DeepSeek put the object last after prose in 31 of 31
    rounds (#1278's study, 2026-11-25), and the report's 2,500-character cut lost it in 13."""
    if not text:
        return None
    text = text[-TEXT_MAX:]
    dec = json.JSONDecoder()
    found, i = None, 0
    while (i := text.find("{", i)) >= 0:
        try:
            obj, end = dec.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(obj, dict):
            found = obj
        i = end
    return found


def load(path) -> dict:
    """A schema file, checked (`valid`); RuntimeError with what is wrong."""
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as e:
        raise RuntimeError(f"{path}: {e.strerror}") from None
    except ValueError as e:
        raise RuntimeError(f"{path}: not JSON ({e})") from None
    if isinstance(doc, dict) and isinstance(doc.get("from"), str):
        doc.pop("from")  # `wb card copy --schema`'s record of the shipped blob (#1295): never the agent's
    if errs := valid(doc):
        raise RuntimeError(f"{path}: " + "; ".join(errs[:5]))
    return doc
