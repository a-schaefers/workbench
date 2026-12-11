"""Roles that grow with use (#1733): the orchestrator proposes, tunes and keeps the user's roles from
what it learns; the user sees, corrects and overrides all of it.

Three parts, each a wb route command the skill tells the orchestrator to run, and each refusing what
it may not do (cli.cmd_route; the skill is never the only guard):
- `wb route seen <kind> --what "<one line>"`: a job no role's Used for fitted. roles-seen.jsonl
  ($WB_HOME) tallies it; at PROPOSE_AT sightings in PROPOSE_DAYS the line proposes the role, a
  `wb route add … --learned "<evidence>"` on the GPU (the router picks: nothing spends), or with no
  GPU model here on the API model the user's roles already use (api_for_new), unless the user said
  no role for it (How you work's Roles section), the user's roles are at CUSTOM_MAX, or no model or
  engine here could run it.
- `wb route learn`: each role's model from its own record (results.jsonl rows carrying `role`,
  LEARN_DAYS back): accepts against discards per model, a generator role's kept takes per engine,
  and what an accepted task costs and takes. A move needs LEARN_MIN tasks on each model and a clear gap
  (LEARN_BETTER), or level records and a clearly cheaper or faster model (LEARN_SAME, LEARN_CHEAPER, LEARN_FASTER). A role
  the user set (a stamp with no `learned` record, or their `role` line) is only recommended for.
- `wb route undo <role>`: a learned change reverted, its record (routes.json `learned`) naming
  what came before; the user's line then written so it is never learned again.

`--learned "<evidence>"` marks the orchestrator's own initiative and `--said "<words>"` the user's
words; only the first is held to the guards here (learned_refusal): never a role the user set,
never a day cap set or raised, never an API model or online engine for a GPU-only user, never a
provider none of the user's roles already uses. The day cap, the busy GPU, the Agents switch, a
fallback, thinking, skills and local_only have no learned path at all (cli.NOT_LEARNED).
"""
from __future__ import annotations

import copy
import shlex
import statistics
import time
from pathlib import Path
from typing import Callable

from . import results, routes, store, studio

SEEN = "roles-seen.jsonl"   # $WB_HOME: {ts, kind, what, by, makes?}, one job no role fitted
PROPOSE_DAYS = 7            # how far back a kind's jobs are counted
PROPOSE_AT = 3              # the job that makes a role due (a third sprite edit this week)
# Educated guesses (CLAUDE.md: decide, ship, let real use correct it), in the router's spirit:
LEARN_DAYS = 30             # a role's record looks back this far (the weekly check's SCOUT_API_DAYS)
LEARN_MIN = 3               # tasks on each model before either is judged (router.py's three)
LEARN_BETTER = 0.25         # an accepted share this much higher moves the role
LEARN_SAME = 0.10           # shares within this are level, and then:
LEARN_CHEAPER = 0.7         # a model at most this share of the dollars an accepted task moves it
LEARN_FASTER = 0.7          # a model at most this share of the active step minutes moves it
AGENT_REFUSED = "an agent's call never adds, learns or undoes a role: ask the reviewer (ask_reviewer)"
MAKES = ("image", "audio", "video")


def seen_path() -> Path:
    return store.home() / SEEN


def by_word(by) -> str:
    """Who a role's stamp says set it, as wb route says it (cli._by_word's words)."""
    return {"claude": "Claude", "opencode": "OpenCode", "agent": "an agent",
            "other": "another driver"}.get(by, "you")


def day(ts: float) -> str:
    return time.strftime("%m-%d", time.localtime(ts))


# --- the tally of work no role fits ------------------------------------------------------------

def seen_rows(kind: str | None = None, days: int = PROPOSE_DAYS, now: float | None = None) -> list[dict]:
    """roles-seen.jsonl's rows in the last ``days`` (of ``kind`` when given), oldest first."""
    now = store.now() if now is None else now
    rows, _ = store.read_jsonl(seen_path())
    return [r for r in rows if isinstance(r, dict) and isinstance(r.get("ts"), (int, float))
            and now - r["ts"] <= days * 86400 and (kind is None or r.get("kind") == kind)]


def kind_why(kind: str, doc: dict) -> str:
    """Why ``kind`` can't be tallied as a role to be, or ""."""
    if not routes.CUSTOM_RE.match(kind or ""):
        return f"a kind is a role's name to be: 2 to 24 lowercase letters, digits or dashes, not {kind!r}"
    if kind in routes.RESERVED or kind in routes.WORKFLOW:
        return f"{kind} is a word of wb route's or a deep workflow's role: name the kind of work another way"
    if kind in doc["roles"]:
        return f"{kind} is a role already: wb start <task> --role {kind}"
    return ""


def record_seen(kind: str, what: str, makes: str | None = None) -> dict:
    row = {"ts": store.now(), "kind": kind, "what": " ".join(what.split())[:routes.ABOUT_MAX],
           "by": store.caller_kind(), **({"makes": makes} if makes else {})}
    row = store.append_jsonl(seen_path(), row)
    # the operator's log, at verbose (console.py, the design of 2026-12-06): the kind, who and
    # what it makes; of `what` (the job in the user's or the driver's words) only its size.
    # console is imported here, not at the top: routes is, by completion.live's roles
    from . import console
    if console.verbose():
        console.detail("routes", "a job no role fits, tallied", kind=kind if routes.CUSTOM_RE.match(str(kind)) else "?",
                       by=row.get("by"), makes=makes if makes in MAKES else None, what=console.size(what))
    return row


def api_for_new(doc: dict, ok: Callable[[str], bool] = lambda mid: True) -> str | None:
    """The API model a proposed role for code or prose starts on where it can't start on the GPU (no
    GPU model here, #1733's second review: a laptop whose roles are all API was told "none proposed"
    on every third job, forever): the one the user's roles already run on, `significant`'s first (the
    weekly check's pick for their work), then a role on API before one with an API model kept, in
    the roles' order; never for a GPU-only user, never a model ``ok`` refuses (gone from the
    catalog). None for none."""
    if gpu_only(doc):
        return None
    used = providers_used(doc)  # a GPU role's kept API id on a provider nothing sends to: refused if proposed (#1807)
    order = sorted((r for r in routes.roles_of(doc) if not routes.is_workflow(r, doc)),
                   key=lambda r: (r != "significant", routes.effective_via(doc, r) != "api"))
    for r in order:
        mid = doc["roles"][r].get("api")
        if isinstance(mid, str) and "/" in mid and mid.split("/", 1)[0] in used and ok(mid):
            return mid
    return None


def seen_line(kind: str, doc: dict, rows: list[dict], lines: dict, runnable: str,
              engines: list[str] | None = None, api: str | None = None) -> str:
    """wb route seen's one line for ``kind``, its ``rows`` (this one included). ``runnable``: why
    nothing here could run the kind ("" when something can); ``engines``: a media kind's ready
    engines (None for code or prose); ``api``: the API model a code or prose role starts on where
    there is no GPU model (api_for_new)."""
    n = len(rows)
    head = f"{kind}: {n} in {PROPOSE_DAYS} days"
    if kind in lines["no_role"]:
        return f"{head}, and the user said no role for it (How you work): start it on the role that fits best"
    if n < PROPOSE_AT:
        return head
    if kind in lines["roles"]:  # their line for a role not there: adding it is theirs (learned_refusal)
        return (f"{head}, and How you work has the user's line for it (role {kind}: {lines['roles'][kind]}): "
                f"recommend adding it in one line; it is added on their words")
    if sum(1 for row in doc["roles"].values() if row.get("custom")) >= routes.CUSTOM_MAX:
        return f"{head}: the user's roles are at {routes.CUSTOM_MAX}, the most: none proposed"
    if runnable:
        return f"{head}: {runnable}: none proposed; tell the user in one line"
    whats = list(dict.fromkeys(str(r.get("what") or "") for r in reversed(rows) if r.get("what")))[:3]
    since = time.strftime("%m-%d", time.localtime(rows[0]["ts"]))
    evidence = f"{n} {kind} jobs since {since}, no role fitted"
    add = (f"wb route add {kind} --label \"<a short name>\" --used-for \"<what these have in common>\" "
           f"--learned {shlex.quote(evidence)}")
    if engines is not None:
        mk = next((r.get("makes") for r in reversed(rows) if r.get("makes")), "image")
        ref = {"image": "images.md", "audio": "audio.md", "video": "video.md"}.get(mk, f"{mk}.md")  # the skill's reference
        add += (f", then wb route {kind} --generator {mk}:<the engine {ref} would pick: "
                f"{', '.join(engines)}> --learned {shlex.quote(evidence)}")
    elif api:
        add += f", then wb route {kind} {api} --learned {shlex.quote(evidence)} (no GPU model here: the API model " \
               "the user's roles already use)"
    return (f"{head}, no role fits ({'; '.join(whats)}): {add}; then say it in one line with its undo "
            f"(wb route undo {kind})")


# --- who set a role ------------------------------------------------------------------------------

def user_set(doc: dict, role: str, lines: dict | None = None) -> str:
    """Why ``role`` is the user's own choice, which a learned change never touches, or "" when it may
    be learned: their `role` line in How you work; else a stamp (a change made by anyone on their
    words, `by`/`gpu_by`) with no `learned` record after it. A role never changed, or whose last
    change was learned, may be."""
    lines = studio.role_lines() if lines is None else lines
    if role in lines["roles"]:
        note = lines["notes"].get(("role", role)) or ""
        return f"your line in How you work: role {role}: {lines['roles'][role]}" + (f" ({note})" if note else "")
    row = doc["roles"].get(role)
    if not isinstance(row, dict) or row.get("learned"):
        return ""
    made = [(row[t], row.get(b)) for t, b in (("ts", "by"), ("gpu_ts", "gpu_by")) if isinstance(row.get(t), (int, float))]
    if not made:
        return ""
    ts, by = max(made, key=lambda x: x[0])
    return f"set by {by_word(by)} {day(ts)}"


def gpu_only(doc: dict) -> bool:
    """Whether the user keeps to the GPU, so a learned change gives no role an API model or an online
    engine: Agents on GPU, deep workflows on the GPU only, or no role on the API (providers_used: an
    API id a GPU role keeps counts for nothing, #1807) and starts waiting for a busy GPU."""
    if doc.get("use") == "gpu" or routes.run_side() == "gpu":
        return True
    return not providers_used(doc) and doc.get("busy", "wait") == "wait"


def sends(doc: dict, role: str) -> set[str]:
    """The API models ``role``'s code goes to on ``doc``: its API model and API fallback where its
    tasks run on the API (routes.effective_via, routes.fallback_of), its API model where the busy
    opt-in sends it there (routes.busy_api). A role on the GPU sends nothing to the API id its row
    keeps (routes.change keeps it when the role goes back to the GPU, #1807)."""
    row = doc["roles"].get(role)
    if not isinstance(row, dict):
        return set()
    if routes.effective_via(doc, role) == "api":
        mids = (row.get("api"), routes.fallback_of(doc, role))
    else:
        mids = (routes.busy_api(doc, role),)
    return {m for m in mids if isinstance(m, str) and "/" in m and m != routes.FALLBACK_GPU}


def providers_used(doc: dict) -> set[str]:
    """The providers the user's roles already send code to (sends). A GPU role's kept API id
    counted, a user who put every role back on the GPU read as using that provider, so a learned
    change moved a role onto it with no yes (#1807)."""
    return {mid.split("/", 1)[0] for role in doc["roles"] for mid in sends(doc, role)}


def learned_refusal(doc: dict, ch: routes.Change, role: str, lines: dict | None = None,
                    online: Callable[[str], bool] = lambda gen: False) -> str:
    """Why the learned change ``ch`` (of ``role``, on ``doc``) can't be made, or "": a role the user
    set or said no to, a day cap set or raised (the first API role's suggested cap too), an API
    model or online engine for a GPU-only user, a provider none of their roles uses."""
    lines = studio.role_lines() if lines is None else lines
    if role in doc["roles"]:
        if why := user_set(doc, role, lines):
            return (f"the user set {role} ({why}): a learned change never reverses it; recommend instead, in one "
                    "line, and change it only on their words (--said)")
    elif role in lines["no_role"]:
        return f"the user said no role {role} (How you work): never proposed again; start it on the role that fits best"
    elif role in lines["roles"]:
        # their line for a role not there: a learned add went through, then its model or engine was
        # refused as theirs, a role left half made (#1733's second review)
        return (f"the user has a line for {role} in How you work (role {role}: {lines['roles'][role]}): adding it is "
                "theirs; recommend it in one line, and add it only on their words (--said)")
    newly = []
    for r in ch.doc["roles"]:
        # an API model a role newly sends code to: a new id, or the id its GPU row kept put back on the
        # API (`wb route <role> api`, or its own id: compared by id alone, that passed for a GPU-only
        # user with no dialog, #1807's review), or a fallback that newly applies
        newly += sorted(sends(ch.doc, r) - sends(doc, r))
    for r in ch.roles:
        new, old = ch.doc["roles"].get(r), doc["roles"].get(r) or {}
        if not new:
            continue
        gen = new.get("generator")
        if gen and gen != old.get("generator") and online(gen) and gpu_only(doc):
            return (f"the user keeps to the GPU, and {gen} is an online engine: a learned change never sends their "
                    "work off this machine; recommend it in one line")
    if newly and gpu_only(doc):
        return (f"the user keeps to the GPU: a learned change never gives a role an API model ({', '.join(newly)}); "
                "recommend it in one line")
    used = providers_used(doc)
    if fresh := [m for m in newly if m.split("/", 1)[0] not in used]:
        return (f"{fresh[0]} is on {fresh[0].split('/', 1)[0]}, which none of the user's roles uses: a new "
                "provider is their yes; recommend it in one line")
    was, cap = routes._cap_was(doc), routes._cap_was(ch.doc)
    if cap != was and (was is None or cap is None or cap > was):
        return ("a learned change never sets or raises the day cap: an API model where there is no cap yet is the "
                "user's choice (recommend it in one line)")
    return ""


def record(before: dict | None, why: str, now: float | None = None) -> dict:
    """routes.json's `learned` for a role whose row was ``before`` (None: the change added it): its
    undo. A learned change on a role already learned keeps the first one's `was`, so one undo puts it
    back as the user last had it."""
    ts = store.now() if now is None else now
    prior = (before or {}).get("learned") if isinstance(before, dict) else None
    if isinstance(prior, dict):
        return {"ts": ts, "why": why, "was": copy.deepcopy(prior.get("was")), "added": bool(prior.get("added"))}
    if before is None:
        return {"ts": ts, "why": why, "was": None, "added": True}
    was = {k: copy.deepcopy(v) for k, v in before.items() if k != "learned"}
    return {"ts": ts, "why": why, "was": was, "added": False}


def side_text(row: dict) -> str:
    """A role's model as its Roles line says it: `generator image:<e>`, `API <id>`, `GPU <id>` or
    `GPU (the router picks)`."""
    if row.get("generator"):
        return f"generator {row['generator']}"
    if row.get("via") == "api":
        return f"API {row.get('api')}"
    return "GPU (the router picks)" if row.get("gpu", routes.AUTO) == routes.AUTO else f"GPU {row['gpu']}"


def undo_change(doc: dict, role: str, who: Callable[[str], str] = lambda mid: mid.split("/", 1)[0],
                free: Callable[[str], bool] = lambda mid: False,
                thinks: Callable[[str, str], str] = routes.plain_thinks) -> routes.Change:
    """`wb route undo <role>`: its learned change reverted: an added role removed whole, else its row
    as it was before (`was`), gated as that change would be (routes._role_part). RoutesError when it
    has no learned record."""
    row = doc["roles"].get(role)
    rec = row.get("learned") if isinstance(row, dict) else None
    if not isinstance(rec, dict):
        raise routes.RoutesError(f"{role} has no learned change to undo" if row is not None else
                                 f"no role {role!r}: the roles are {', '.join(routes.roles_of(doc))}")
    new = copy.deepcopy(doc)
    when = day(rec["ts"]) if isinstance(rec.get("ts"), (int, float)) else "?"
    if rec.get("added") or not isinstance(rec.get("was"), dict):
        del new["roles"][role]
        return routes.Change(new, f"{role}: removed, undoing its learned add of {when} ({rec.get('why')})", False, [role])
    was = copy.deepcopy(rec["was"])
    was.pop("learned", None)
    new["roles"][role] = was
    clauses, gated = routes._role_part(role, row, was, routes._cap_was(new), who, new, free, thinks)
    if row.get("generator") != was.get("generator"):
        clauses.append(f"generator {row.get('generator') or 'none'} → {was.get('generator') or 'none'}")
    to_api = routes.effective_via(new, role) == "api" and (routes.effective_via(doc, role) != "api"
                                                          or row.get("api") != was.get("api"))
    topics = [*(["roles"] if gated else []), *(["spend"] if to_api and not free(was.get("api") or "") else [])]
    line = f"{role}: back as before its learned change of {when}" + (f" ({' · '.join(clauses)})" if clauses else "")
    return routes.Change(new, line, gated or bool(topics), [role], topics)


# --- learning a role's model from its record ----------------------------------------------------

def current(doc: dict, role: str) -> str | None:
    """The model ``role``'s next task runs on, as results rows name it: a generator `image:<e>`, its
    API id, its pinned GPU model; None for the router's pick (left to the router, which ranks per
    role already: router.of_role)."""
    row = doc["roles"][role]
    if row.get("generator"):
        return row["generator"]
    if routes.effective_via(doc, role) == "api":
        return row.get("api") or None
    return None if row["gpu"] == routes.AUTO else row["gpu"]


def _judged(r: dict) -> bool:
    if r.get("generator"):
        return r.get("outcome") in ("accepted", "discarded") and not r.get("trial")
    from . import tuning  # it imports the router, which imports more than roster needs at import
    return r.get("outcome") in ("accepted", "discarded") and tuning.judged(r)


def _good(r: dict) -> bool:
    if r.get("generator"):
        return r.get("outcome") == "accepted"  # a take kept (wb accept --pick); a discard kept none
    from . import tuning
    return tuning.agent_landed(r)  # a task taken over is the driver's work, not the model's


def tally(rows: list[dict], role: str, now: float | None = None) -> dict[str, dict]:
    """``role``'s own record per model over LEARN_DAYS: {model: {n, ok, usd (dollars over the rows
    with a known cost; None when an API row's is unknown), costs, times}}. A fallback's row is
    the model that finished's, as the router credits it."""
    now = store.now() if now is None else now
    out: dict[str, dict] = {}
    for r in rows:
        if r.get("role") != role or not isinstance(r.get("ts"), (int, float)) or now - r["ts"] > LEARN_DAYS * 86400:
            continue
        m = r.get("model")
        if not isinstance(m, str) or not m or not _judged(r):
            continue
        t = out.setdefault(m, {"n": 0, "ok": 0, "usd": 0.0, "costs": [], "times": []})
        t["n"] += 1
        t["ok"] += _good(r)
        if r.get("generator"):
            t["usd"] = None  # an engine's cost isn't metered (an online one's is the service's): no cheaper rule
            continue
        from . import tuning
        if (mins := tuning._step_minutes(r)) is not None:
            t["times"].append(mins)
        if results.api_row(r):
            c = results.task_cost(r)
            if c is None:
                t["usd"] = None
            else:
                t["costs"].append(c)
                t["usd"] = None if t["usd"] is None else t["usd"] + c
    return out


def per_accept(t: dict) -> float | None:
    """Dollars an accepted task on this record: None for unknown, or with nothing accepted."""
    return None if t["usd"] is None or not t["ok"] else t["usd"] / t["ok"]


def per_minutes(entry: dict) -> float | None:
    """Median active minutes a step on this record: None with fewer than LEARN_MIN timed rows."""
    times = entry.get("times") or ()
    return statistics.median(times) if len(times) >= LEARN_MIN else None


def median_cost(rows: list[dict], role: str, model: str) -> float | None:
    """What a task of ``role`` on ``model`` costs (the median over its rows with a known cost), the
    paid limit's comparison for a learned change that newly spends; None when none is known."""
    t = tally(rows, role).get(model)
    return statistics.median(t["costs"]) if t and t["costs"] else None


def command(role: str, doc: dict, target: str, why: str) -> str:
    """The wb route command that moves ``role`` to ``target``, --learned with ``why``."""
    if routes.GENERATOR_RE.match(target):
        how = f"--generator {target}"
    elif _is_api(target):
        how = target
    else:
        how = (f"gpu --gpu {shlex.quote(target)}" if routes.effective_via(doc, role) == "api"
               else f"--gpu {shlex.quote(target)}")
    return f"wb route {role} {how} --learned {shlex.quote(why)}"


def _is_api(mid: str) -> bool:
    from . import models  # it reads OpenCode's config: not at import
    m = models.lookup(mid)
    return m is not None and m.kind == "api"


def learn(doc: dict, rows: list[dict], lines: dict | None = None, only: str | None = None,
          can_run: Callable[[str], str] = lambda target: "", now: float | None = None) -> list[dict]:
    """Each role's proposal from its own record (``rows``: results rows, generator ones included), at
    most one a role: {role, frm, to, kind ("learn": a --learned command; "recommend": the user's to
    decide), line, command}. ``only``: that role alone. ``can_run``: why a target can't run here
    ("" when it can): a model gone from the catalog or an engine not ready is never proposed.
    At verbose each proposal is a line in the operator's log: the role, from, to and its kind."""
    out = _proposals(doc, rows, lines, only, can_run, now)
    from . import console  # here, as record_seen's
    if out and console.verbose():
        for p in out:
            console.detail("routes", "a role's record argues for another model", role=p.get("role"),
                           frm=p.get("frm"), to=p.get("to"), kind=p.get("kind"), rows=len(rows))
    return out


def _proposals(doc: dict, rows: list[dict], lines: dict | None = None, only: str | None = None,
               can_run: Callable[[str], str] = lambda target: "", now: float | None = None) -> list[dict]:
    """learn's proposals, unsaid: tipped works them out twice, with and without the newest row."""
    lines = studio.role_lines() if lines is None else lines
    out = []
    for role in routes.roles_of(doc):
        if (only and role != only) or routes.is_workflow(role, doc):
            continue  # a deep workflow's role is its card's and its flows' (#1652)
        cur = current(doc, role)
        if cur is None:
            continue
        rec = tally(rows, role, now)
        a = rec.get(cur)
        if not a or a["n"] < LEARN_MIN:
            continue
        best = None
        for m, b in rec.items():
            if m == cur or b["n"] < LEARN_MIN or can_run(m):
                continue
            if bool(routes.GENERATOR_RE.match(m)) != bool(routes.GENERATOR_RE.match(cur)):
                continue  # an engine for a chat role, or the other way round: never learned
            sa, sb = a["ok"] / a["n"], b["ok"] / b["n"]
            ca, cb = per_accept(a), per_accept(b)
            ma, mb = per_minutes(a), per_minutes(b)
            better = sb - sa >= LEARN_BETTER
            cheaper = abs(sb - sa) <= LEARN_SAME and ca is not None and cb is not None and ca > 0 \
                and cb <= LEARN_CHEAPER * ca
            not_dearer = (cb == 0) if ca == 0 else (ca is not None and cb is not None and cb <= ca * (1 + LEARN_SAME))
            faster = abs(sb - sa) <= LEARN_SAME and ma is not None and mb is not None and ma > 0 \
                and mb <= LEARN_FASTER * ma and not_dearer
            if not (better or cheaper or faster):
                continue
            key = (sb, -(cb if cb is not None else float("inf")), -(mb if mb is not None else float("inf")))
            if best is None or key > best[0]:
                cost = f", ${cb:.2f} vs ${ca:.2f} an accepted task" if cheaper and not better else ""
                speed = f", ~{mb:.1f}m vs ~{ma:.1f}m a step" if faster and not better else ""
                ev = f"accepted {b['ok']}/{b['n']} vs {a['ok']}/{a['n']} on {role}, {LEARN_DAYS} days{cost}{speed}"
                best = (key, m, ev)
        if best is None:
            continue
        _, to, ev = best
        why = user_set(doc, role, lines)
        api_to = "/" in to and not routes.GENERATOR_RE.match(to) and _is_api(to)
        if why:
            out.append({"role": role, "frm": cur, "to": to, "kind": "recommend", "command": "",
                        "line": f"{role}: {why}; its record argues for {to} ({ev}): recommend it, never change it"})
        elif api_to and gpu_only(doc):
            continue  # a GPU-only user's roles stay on the GPU: nothing to propose
        elif api_to and to.split("/", 1)[0] not in providers_used(doc):
            out.append({"role": role, "frm": cur, "to": to, "kind": "recommend", "command": "",
                        "line": f"{role}: its record argues for {to} ({ev}), on {to.split('/', 1)[0]}, which none of "
                                "the user's roles uses: recommend it; it changes on their yes"})
        else:
            cmd = command(role, doc, to, f"{ev}")
            out.append({"role": role, "frm": cur, "to": to, "kind": "learn", "command": cmd,
                        "line": f"{role}: {cur} → {to} ({ev}): {cmd}"})
    return out


def tipped(row: dict, doc: dict, rows: list[dict], lines: dict | None = None,
           can_run: Callable[[str], str] = lambda target: "") -> str:
    """wb accept's and wb discard's note when the row just written (``row``, in ``rows``) makes a
    proposal for its role that wasn't there before it, "" otherwise: nothing is kept between
    calls, the role's proposal is worked out with and without the row."""
    role = row.get("role") if isinstance(row, dict) else None
    if not role or role not in doc["roles"]:
        return ""
    after = _proposals(doc, rows, lines, only=role, can_run=can_run)
    if not after:
        return ""
    before = _proposals(doc, [r for r in rows if r is not row and r != row], lines, only=role, can_run=can_run)
    if before and before[0]["to"] == after[0]["to"]:
        return ""
    from . import console  # here, as record_seen's
    console.detail("routes", "a task's result tipped its role's record", role=role, task=row.get("task"),
                   frm=after[0].get("frm"), to=after[0]["to"], kind=after[0].get("kind"))
    return f"note: the {role} role's record now argues for {after[0]['to']}: wb route learn"
