"""The orchestrator's door (door.py, Phase 7 of the 2026-12-06 plan, its 4.4; 2026-12-07): a role
card that names a sandbox profile starts a report task whose agent runs as a sandboxed
conversation's turn does (the profile's empty lane, its one server, its role's model under its
rule), and only the object checked outside the lane against the card's schema leaves. A profile
that holds the user's data (mail, its model "local") answers through a schema with no free text
alone (schema.free_text), and only once its network is closed (context.profile_net_closed, Phase
3b: mocked True where a test needs it).

The OpenCode is the fake's (`serve --stdio`, `run --server`, its `door` scenario), the lane drawn
as context draws it but not entered, and the runner's spawn recorded: each test drives the task in
this process (door.drive), as test_sandbox_turn runs a turn."""
import contextlib
import io
import json
import os
import re
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import cards, cli, console, context, door, models, netns, profiles, runner, runs, schema, store
from tests import test_profile_lane as pl
from tests import test_sandbox_turn as st

MAIL_OK = {"needs_answer": ["4", "<CAFE.1@mail.example.org>"], "count": 2, "oldest": "2026-12-02"}
BROWSE_OK = {"answer": "It opens at nine.", "sources": ["https://example.org/hours"]}
REAL_VERDICT = profiles._verdict  # as it is, before SandboxCase stands in for it


def wb(*argv) -> tuple[int, str]:
    """`wb <argv>` in this process: its exit code and what it printed, both streams."""
    out, err = io.StringIO(), io.StringIO()
    code = 0
    with redirect_stdout(out), redirect_stderr(err):
        try:
            cli.main(list(argv))
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else 1
    return code, out.getvalue() + err.getvalue()


class DoorCase(st.SandboxCase):
    """A profile on a machine that holds one (SandboxCase's), the role on a GPU model on this
    machine's loopback, the fake's `door` scenario, and the runner's spawn recorded."""

    def setUp(self):
        super().setUp()
        self.routed(self.gpu())
        self.roles = Path(self.tmp.name) / "roles"
        (self.roles / "schemas").mkdir(parents=True)
        os.environ["WB_ROLES"] = str(self.roles)
        self.spawned = []
        patch = mock.patch.object(cli, "spawn_runner", lambda task: self.spawned.append(task.name) or 0)
        patch.start()
        self.addCleanup(patch.stop)
        self.result(BROWSE_OK)

    def result(self, obj, fix=None) -> None:
        """What the fake's agent ends its message with (and its repair round, ``fix``)."""
        more = {"FAKE_RESULT": obj if isinstance(obj, str) else json.dumps(obj)}
        if fix is not None:
            more["FAKE_RESULT_FIX"] = json.dumps(fix)
        self.scenario("door", **more)

    def mail(self, closed=True) -> None:
        """The profile is mail: its model "local", its network closed (Phase 3b's: the probe's
        verdict said yes when ``closed``, this machine's own probe's verdict when None). A mail
        turn's lane then draws the agent's own namespace, which the turn really enters: a test
        that drives one asks for it (in_namespace), since a "local" profile never runs on the lane
        alone (the 3b review, 2026-12-07: profile_lane reads that verdict once, and refuses)."""
        self.p = pl.profile(self.sock, name="mail", server="emacs-mail", model="local")
        if closed:
            patch = mock.patch.object(context, "profile_net_why", lambda: "")
            patch.start()
            self.addCleanup(patch.stop)

    def in_namespace(self) -> None:
        """Skipped where this machine makes no namespace for an unprivileged user: a mail turn's
        server runs in one (CI's workflows lift Ubuntu's AppArmor rule, so it runs there)."""
        if why := netns.probe():
            self.skipTest(f"a mail turn runs in the agent's own network namespace, which this machine doesn't make: {why}")

    def start(self, name="ask-1", card="browse-report", question="When does the library open?", *flags):
        q = Path(self.tmp.name) / f"{name}.question"
        q.write_text(question)
        return wb("start", name, "--card", card, "--spec", str(q), "--repo", str(self.repo), *flags)

    def drive(self, name="ask-1") -> store.Task:
        """The task's runner, in this process (door.drive), its pid let go after as main's does."""
        task = store.Task(name)
        door.drive(task)
        task.set_status(pid=None, beat=None)
        return task

    def notices(self, name="ask-1") -> list[dict]:
        return [r for r in store.read_jsonl(store.home() / "notify.jsonl")[0] if r.get("task") == name]

    def sent(self) -> str:
        """Every prompt the fake's runs were sent (FAKE_PROMPTS: one JSON string a line), joined."""
        return "\n".join(json.loads(x) for x in self.prompts.read_text().splitlines()) if self.prompts.exists() else ""

    def user_card(self, name: str, profile: str, sch: dict) -> None:
        (self.roles / "schemas" / f"{name}.json").write_text(json.dumps(sch))
        (self.roles / f"{name}.md").write_text(f"---\ndescription: a test's\nprofile: {profile}\nschema: {name}\n---\n"
                                               "Answer the question.\n")


class TheDoor(DoorCase):
    def test_a_browse_card_runs_its_question_as_a_sandboxed_turn_and_hands_back_the_checked_object(self):
        code, out = self.start()
        self.assertEqual(code, 0, out)
        self.assertIn("card browse-report on sandbox profile browse", out)
        self.assertIn("what the question says is published", out)   # browse has the web
        self.assertEqual(self.spawned, ["ask-1"])
        task = self.drive()
        st_ = task.status
        self.assertEqual(st_["phase"], "review", st_)
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), BROWSE_OK)
        # the sandboxed turn's shape: the server alone in the lane, the client outside it
        self.assertEqual(len(self.wrapped), 1)
        self.assertEqual(self.wrapped[0][-6:], ["serve", "--stdio", "--port", "0", "--hostname", "127.0.0.1"])
        argv = self.served("run")[0]["argv"]
        self.assertEqual(argv[argv.index("--agent") + 1], context.AGENT)
        self.assertEqual(argv[argv.index("--title") + 1], "door: browse-report")  # never anyone's words
        # its one port the turn's keyless keyhole's, never the loopback model server's 11434 (the
        # 3b review, 2026-12-07: that port carried the server's whole API)
        self.assertEqual(self.drawn[0]["ports"], [self.drawn[0]["keyhole"].port])
        self.assertNotIn(11434, self.drawn[0]["ports"])
        self.assertEqual(self.drawn[0]["task"], door.backing_name("ask-1"))
        self.assertEqual(models.holders(), {})                       # the GPU given back
        # the prompt went on stdin: the card's text, the question, the protocol and the schema
        sent = self.sent()
        for part in ("When does the library open?", door.MARK, '"sources"', "You answer the task's question"):
            self.assertIn(part, sent)
        self.assertNotIn(door.CLOSED.strip(), sent)                 # browse may answer in words
        # the notice carries the object; the agent's words stay in its backing task
        [n] = self.notices()
        self.assertEqual(n["kind"], "review")
        self.assertIn('"It opens at nine."', n["text"])
        self.assertNotIn("canary", n["text"])
        box = door.backing(task)
        self.assertIn("canary-TOOL-out-9q", (box.dir / f"turn1.{st.headless.EVENTS}").read_text())
        self.assertEqual(task.spec["model"], self.gpu().id)

    def test_a_result_that_fails_its_schema_gets_one_repair_round_in_the_same_session(self):
        self.result({"answer": "nine", "sources": ["not a url"]}, fix=BROWSE_OK)
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual(task.status["phase"], "review")
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), BROWSE_OK)
        first, second = [r["argv"] for r in self.served("run")]
        self.assertEqual(first[first.index("--session") + 1], second[second.index("--session") + 1])
        self.assertNotIn("--title", second)
        self.assertIn("rejected: $.sources[0]: doesn't match its pattern", self.sent())
        self.assertEqual([r["kind"] for r in self.served()], ["run", "run", "eof"])  # one server for both

    def test_a_result_that_fails_twice_fails_the_task_saying_paths_and_never_the_agents_values(self):
        self.in_namespace()
        self.mail()
        bad = {"needs_answer": ["canary-VALUE with words"], "count": "canary-COUNT", "oldest": "canary-DATE",
               "canary-KEY": 1}
        self.result(bad, fix=bad)
        self.assertEqual(self.start(card="mail-triage")[0], 0)
        task = self.drive()
        self.assertEqual(task.status["phase"], "failed")
        self.assertFalse((task.dir / runner.RESULT).exists())
        [n] = self.notices()
        self.assertEqual(n["kind"], "failed")
        for said in ("$.needs_answer[0]: doesn't match its pattern", "$.count: expected integer, got string",
                     "$.oldest: not a date", "$: a key the schema doesn't have"):
            self.assertIn(said, n["text"])
        self.assertNotIn("canary", n["text"])
        self.assertNotIn("canary", task.status["last"])
        self.assertNotIn("canary", task.report(1))

    def test_the_status_line_counts_the_turns_tool_calls_as_they_come_and_never_says_what_they_read(self):
        # the first real mail door run (2026-12-07): `last` said "waiting for the GPU first" for the
        # whole 25-minute turn while its agent made 148 calls, 96 of them refused
        self.result({"answer": "nine", "sources": ["not a url"]}, fix=BROWSE_OK)
        self.assertEqual(self.start()[0], 0)
        real, said = store.Task.set_status, []

        def recorded(task, **fields):  # every status write of the turn, the progress thread's too
            if task.name == "ask-1":
                said.append(fields)
            return real(task, **fields)
        with mock.patch.object(store.Task, "set_status", recorded):
            task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        lasts = [f["last"] for f in said if "last" in f]
        for line in ("asking sandbox browse: the model loaded, its agent at work",
                     "asking sandbox browse: 2 tool calls, 1 refused or failed",
                     "asking sandbox browse again (its answer didn't hold its schema): 2 tool calls, 1 refused or failed",
                     "asking sandbox browse again (its answer didn't hold its schema): 4 tool calls, 2 refused or failed"):
            self.assertIn(line, lasts)
        self.assertEqual(task.status["tools"], 4)          # both runs', as `wb status` and the pane read it
        for f in said:  # wb's counts alone: no tool's name, input, output or error, no word of the agent's
            for word in ("canary", "emacs-mail", "shell", "refused:", "I read"):
                self.assertNotIn(word, json.dumps(f))

    def test_a_turn_with_no_object_fails_and_says_so_without_its_words(self):
        self.result("no object here, canary-PROSE-9q")
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual(task.status["phase"], "failed")
        self.assertIn(door.NO_RESULT, self.notices()[0]["text"])
        self.assertNotIn("canary", self.notices()[0]["text"])


class TheMailDoor(DoorCase):
    def test_mail_through_the_door_runs_on_its_closed_schema_and_only_ids_counts_and_dates_leave(self):
        self.in_namespace()
        self.mail()
        self.result(MAIL_OK)
        code, out = self.start(card="mail-triage", question="which unread mails need an answer?")
        self.assertEqual(code, 0, out)
        self.assertIn("its profile holds your data", out)
        task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), MAIL_OK)
        self.assertIn(door.CLOSED.strip(), self.sent())  # told: no words of what it read
        self.assertEqual(self.drawn[0]["ports"], [self.drawn[0]["keyhole"].port])   # the keyless keyhole's
        self.assertNotEqual(self.served("run")[0]["netns"], os.readlink("/proc/self/ns/net"))  # in its own

    def test_a_mail_card_is_refused_while_the_agents_network_is_not_closed(self):
        # PLAN 4.1 and 4.4 (2026-12-06): mail does not start without its own network namespace,
        # Phase 3b's, which says so through context.profile_net_closed (False until 3b lands)
        self.mail(closed=False)
        doc = cards.load_schema("mail-triage")
        with mock.patch.object(profiles, "_verdict", REAL_VERDICT):  # profiles.ready's own steps
            code, why = door.refusal("mail-triage", self.p, doc)
            self.assertEqual(code, "profile_local_net", why)
            self.assertIn("network", why)
            started = self.start(card="mail-triage")
            self.assertEqual(started[0], 3, started[1])
            self.assertIn("can't run now", started[1])
            self.assertFalse(store.Task("ask-1").dir.exists())        # nothing made
            with mock.patch.object(context, "profile_net_why", lambda: ""):
                code, why = door.refusal("mail-triage", self.p, doc)
                self.assertNotEqual(code, "profile_local_net")      # past the machine's rule now
        self.assertEqual(self.spawned, [])

    def test_the_turns_lane_refuses_mail_while_its_network_is_not_closed_whatever_ready_said(self):
        # the lane is the last word: context.profile_lane reads the namespace's verdict again, once,
        # as it is drawn (the 3b review, 2026-12-07)
        self.mail(closed=True)
        self.result(MAIL_OK)
        self.assertEqual(self.start(card="mail-triage")[0], 0)
        with mock.patch.object(context, "profile_net_why", lambda: pl.NO_NET):
            task = self.drive()
        self.assertEqual((task.status["phase"], task.status.get("code")), ("failed", "profile_local_net"))
        self.assertEqual(self.wrapped, [])                            # no server started
        self.assertEqual(models.holders(), {})

    def test_a_card_whose_profile_turned_to_holding_data_is_refused_before_its_turn(self):
        # the profile file read again at the turn: a browse card's profile made "local" since its
        # start may not answer in words
        self.assertEqual(self.start()[0], 0)
        self.mail()
        self.p.name = "browse"
        task = self.drive()
        self.assertEqual((task.status["phase"], task.status.get("code")), ("failed", door.FREE_TEXT))
        self.assertIn("$.answer", task.status["last"])
        self.assertEqual(self.wrapped, [])

    def test_a_card_on_a_profile_that_holds_data_with_free_text_is_refused_at_check_and_at_start(self):
        self.mail()
        sch = {"type": "object", "additionalProperties": False, "required": ["ids"],
               "properties": {"ids": {"type": "array", "maxItems": 5, "items": {"type": "integer"}},
                              "summary": {"type": "string", "maxLength": 200}}}
        self.user_card("mail-chat", "mail", sch)
        code, out = wb("card", "check", "mail-chat")
        self.assertEqual(code, 1, out)
        self.assertIn("profile mail holds your data", out)
        self.assertIn("$.summary: a string with no `enum`", out)
        code, out = self.start(card="mail-chat")
        self.assertEqual(code, 1, out)
        self.assertIn("$.summary", out)
        self.assertFalse(store.Task("ask-1").dir.exists())
        # the same schema on a profile that holds nothing (browse): words allowed
        self.p = pl.profile(self.sock)
        self.user_card("web-chat", "browse", sch)
        self.assertEqual(wb("card", "check", "web-chat")[0], 0)
        self.assertEqual(wb("card", "check", "mail-triage")[0], 0)   # the shipped closed one, on any profile


    def test_a_private_profile_on_any_model_is_refused_a_free_text_schema_as_mail_is(self):
        # owner 2026-12-07: mail on an API model (a GPU run of an email took 25 minutes) is
        # "model": "any" with "private": true; its answer stays closed, as a "local" one's
        self.mail()
        self.p = pl.profile(self.sock, name="mail", server="emacs-mail", model="any", private=True)
        sch = {"type": "object", "additionalProperties": False, "required": ["ids"],
               "properties": {"ids": {"type": "array", "maxItems": 5, "items": {"type": "integer"}},
                              "summary": {"type": "string", "maxLength": 200}}}
        self.user_card("mail-chat", "mail", sch)
        code, out = wb("card", "check", "mail-chat")
        self.assertEqual(code, 1, out)
        self.assertIn('profile mail holds your data (its model is any, and it is "private")', out)
        self.assertIn("$.summary: a string with no `enum`", out)
        code, out = self.start(card="mail-chat")
        self.assertEqual(code, 1, out)
        self.assertFalse(store.Task("ask-1").dir.exists())
        # the shipped closed card starts on it, told its answer is closed
        self.result(MAIL_OK)
        code, out = self.start(card="mail-triage")
        self.assertEqual(code, 0, out)
        self.assertIn("its profile holds your data", out)
        self.assertTrue(json.loads((store.Task("ask-1").dir / "task.json").read_text())["closed"])
        # the same profile, not private: words allowed
        self.p = pl.profile(self.sock, name="mail", server="emacs-mail", model="any")
        self.assertEqual(wb("card", "check", "mail-chat")[0], 0)


class Canary(DoorCase):
    """The reach review's canary rule (test_sandbox_turn.Canary), for the door: the agent's tool
    output and prose are only in the backing task, never under tasks/, in results.jsonl, the
    console log, any other state file or a wb command's output; and at accept or discard the
    backing task goes."""

    CANARIES = (b"canary-TOOL-out-9q", b"canary-REPLY-9q", b"canary-TOOLIN-9q", b"canary-TOOL-err-9q")

    def outside(self, box: Path) -> dict:
        found = {}
        for root in {Path(store.home()), Path(os.environ["HOME"]), console.path().parent}:
            for f in root.rglob("*"):
                if not f.is_file() or box in f.parents:
                    continue
                with contextlib.suppress(OSError):
                    if hits := [c.decode() for c in self.CANARIES if c in f.read_bytes()]:
                        found[str(f)] = hits
        return found

    def test_the_agents_words_stay_in_its_backing_task_and_go_with_it(self):
        self.in_namespace()
        console.set_level("verbose")
        self.mail()
        self.result(MAIL_OK)
        self.assertEqual(self.start(card="mail-triage", question="which need an answer? canary-ASKED-9q")[0], 0)
        real, returned = door._turn, []

        def turn(*a):  # door's client side, its return recorded: what leaves the sandbox's code
            run = real(*a)
            return lambda *b: returned.append(run(*b)) or returned[-1]
        with mock.patch.object(door, "_turn", turn):
            task = self.drive()
        # what the turn hands out of the sandbox's code is fields and the object, never the agent's text
        self.assertNotIn("text", returned[0])
        self.assertNotIn("canary", json.dumps(returned[0]))
        box = door.backing(task).dir
        self.assertTrue(box.is_dir())
        self.assertEqual(self.outside(box), {})
        # the question is the orchestrator's: its task keeps it, the console log never (a size alone)
        self.assertIn("canary-ASKED-9q", task.round_dir(1).joinpath("prompt.md").read_text())
        logs = "".join(f.read_text() for f in console.path().parent.glob("*") if f.is_file())
        self.assertIn("door task started", logs)
        self.assertNotIn("canary-ASKED-9q", logs)
        for argv in (("status",), ("report", "ask-1"), ("log", "ask-1", "-v"), ("logs", "-n", "500"), ("wait", "ask-1")):
            code, out = wb(*argv)
            self.assertNotIn("canary", out, argv)
        self.assertEqual(wb("accept", "ask-1")[0], 0)
        self.assertEqual(task.status["phase"], "accepted")
        self.assertFalse(box.exists())                                 # its words go with it
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), MAIL_OK)
        self.assertNotIn("ask-1", json.dumps(store.read_jsonl(store.home() / "results.jsonl")[0]))  # no coding step
        self.assertEqual(self.outside(box), {})

    def test_a_discard_removes_the_backing_task_too(self):
        self.assertEqual(self.start()[0], 0)
        task = self.drive()
        self.assertEqual(wb("discard", "ask-1")[0], 0)
        self.assertEqual(task.status["phase"], "discarded")
        self.assertFalse(door.backing(task).dir.exists())


@unittest.skipUnless(sys.platform.startswith("linux") and not netns.probe(),
                     "this machine makes no network namespace for an unprivileged user (netns.probe)")
class TheDoorInItsNamespace(DoorCase):
    """A mail door task where this machine closes the agent's network (Phase 3b, 2026-12-07):
    context.profile_net_closed() is the probe's own verdict, never mocked, and the server runs in
    a namespace of its own through sandbox._serve_and_run, the one copy (a door copy of it missed
    the namespace, the coordinator's review, 2026-12-07)."""

    NETNS = True

    def test_a_mail_door_task_runs_its_server_in_a_namespace_of_its_own_and_answers_through_the_bridge(self):
        self.mail(closed=None)
        self.assertTrue(context.profile_net_closed())                 # this machine's probe, not a mock
        self.result(MAIL_OK)
        code, out = self.start(card="mail-triage")
        self.assertEqual(code, 0, out)
        task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        self.assertEqual(json.loads((task.dir / runner.RESULT).read_text()), MAIL_OK)
        inside = netns.serve_port(self.drawn[0]["ports"])
        self.assertEqual(self.wrapped[0][-6:], ["serve", "--stdio", "--port", str(inside), "--hostname", "127.0.0.1"])
        run = self.served("run")[0]
        self.assertNotEqual(run["netns"], os.readlink("/proc/self/ns/net"))  # the server's namespace isn't ours
        # the bridges' directory is the backing task's, and nothing of them is left: sockets, threads
        self.assertEqual(os.listdir(door.backing(task).dir / context.PROFILE_NET), [])
        self.assertFalse([th for th in threading.enumerate() if th.name.startswith("netns-")])


class TheCommands(DoorCase):
    def test_flags_that_would_give_its_agent_more_or_pick_its_model_are_refused_by_name(self):
        for flags, said in ((("--model", "x/y"), "--model"), (("--allow", "make *"), "--allow"),
                            (("--test", "true"), "--test"), (("--allow-path", "/srv"), "--allow-path"),
                            (("--skill", "a"), "--skill"), (("--schema", "verdict"), "--schema")):
            with self.subTest(flags):
                code, out = self.start("ask-1", "browse-report", "q", *flags)
                self.assertEqual(code, 2, out)
                self.assertIn(said, out)
        self.assertFalse(store.Task("ask-1").dir.exists())

    def test_no_command_reaches_its_agent_and_resume_asks_again(self):
        self.assertEqual(self.start()[0], 0)
        self.drive()
        for argv in (("feedback", "ask-1", "--text", "more"), ("takeover", "ask-1"), ("steer", "ask-1", "--text", "x"),
                     ("watch", "ask-1", "--once"), ("allow", "ask-1", "ls")):  # --once: a regression fails, never follows
            with self.subTest(argv):
                code, out = wb(*argv)
                self.assertEqual(code, 2, out)
                self.assertIn("never in a terminal", out)
        store.Task("ask-1").set_status(phase="failed")
        self.spawned.clear()
        code, out = wb("resume", "ask-1")
        self.assertEqual(code, 0, out)
        self.assertEqual(self.spawned, ["ask-1"])
        self.assertIn("asked again", out)

    def test_a_flow_may_not_name_a_door_card(self):
        flow = {"name": "x", "stages": [{"id": "a", "card": "browse-report", "items": ["1"]}]}
        self.assertTrue(any("door card" in e for e in runs.validate(flow)), runs.validate(flow))




def effect(rules: list[dict], action: str) -> str:
    """What OpenCode's rules decide for tool ``action``: the LAST rule whose action matches it,
    anchored, `*` matching anything; none matches: ask."""
    hit = [r["effect"] for r in rules
           if re.fullmatch(".*".join(map(re.escape, r["action"].split("*"))), action, re.S)]
    return hit[-1] if hit else "ask"


class ServerTools(DoorCase):
    """A door card's `server_tools`: which of its profile's server's tools the agent may call,
    enforced by the turn's layer. A card's words were no guard (2026-12-07): a mail-triage run on
    a local model answered right and also called the mail server's `mail_draft` once, writing a
    draft into the owner's outbox, though its card said to use only the list and read tools."""

    def card(self, name: str, tools: str | None) -> None:
        self.user_card(name, "browse", {"type": "object", "additionalProperties": False, "required": ["answer"],
                                        "properties": {"answer": {"type": "string"}}})
        if tools is not None:
            f = self.roles / f"{name}.md"
            f.write_text(f.read_text().replace("profile: browse\n", f"profile: browse\nserver_tools: {tools}\n"))

    def layer(self, task: store.Task) -> list[dict]:
        return json.loads((context.rules_dir(door.backing(task)) / "opencode.json").read_text())["permissions"]

    def test_a_door_turn_whose_card_lists_tools_may_call_those_alone_so_no_mail_draft_after_the_outbox_incident(self):
        self.card("read-only", "[mail_list, mail_read]")
        self.result({"answer": "nine"})
        code, out = self.start(card="read-only")
        self.assertEqual(code, 0, out)
        self.assertEqual(json.loads((store.Task("ask-1").dir / "task.json").read_text())["server_tools"],
                         ["mail_list", "mail_read"])
        task = self.drive()
        self.assertEqual(task.status["phase"], "review", task.status)
        rules = self.layer(task)
        server = self.p.server
        for action, want in ((f"{server}_mail_draft", "deny"), (f"{server}_mail_send", "deny"),
                             (f"{server}_mail_read", "allow"), (f"{server}_mail_list", "allow"),
                             ("doom_loop", "allow"), ("execute", "deny"), ("opencode_run", "deny"),
                             ("bash", "deny"), ("other-server_mail_read", "deny")):
            with self.subTest(action):
                self.assertEqual(effect(rules, action), want)

    def test_a_door_card_without_the_key_leaves_every_tool_of_its_server_as_before(self):
        self.result(BROWSE_OK)
        self.assertEqual(self.start()[0], 0)       # browse-report: no server_tools
        self.assertNotIn("server_tools", json.loads((store.Task("ask-1").dir / "task.json").read_text()))
        task = self.drive()
        rules = self.layer(task)
        self.assertEqual(effect(rules, f"{self.p.server}_mail_draft"), "allow")
        self.assertEqual(effect(rules, f"{self.p.server}_anything"), "allow")
        self.assertEqual(effect(rules, "execute"), "deny")
        self.assertEqual(rules, context.profile_rules(self.p))  # a sandboxed conversation's, unchanged

    def test_a_task_json_whose_server_tools_were_changed_to_a_pattern_fails_before_any_turn(self):
        self.card("read-only", "[mail_list, mail_read]")
        self.assertEqual(self.start(card="read-only")[0], 0)
        f = store.Task("ask-1").dir / "task.json"
        f.write_text(json.dumps({**json.loads(f.read_text()), "server_tools": ["*"]}))
        task = self.drive()
        self.assertEqual(task.status["phase"], "failed", task.status)
        self.assertEqual(self.served("run"), [])

    def test_the_shipped_mail_triage_card_lists_only_the_mail_list_and_read_tools(self):
        self.assertEqual(cards.load("mail-triage").server_tools, ["mail_list", "mail_read"])
        self.assertEqual(cards.dumps(cards.load("mail-triage"))["server_tools"], ["mail_list", "mail_read"])
        self.assertIn("its server's tools mail_list, mail_read alone", cards.check_said("mail-triage"))

    def test_a_bad_server_tools_value_is_refused_at_card_load_naming_the_card(self):
        for bad in ("[]", "[mail_*]", '["mail list"]', "3", "", "[emacs.mail_read]", '[""]'):
            with self.subTest(bad):
                self.card("bad", bad)
                with self.assertRaisesRegex(RuntimeError, r"bad\.md: server_tools is a non-empty list"):
                    cards.load("bad")
        self.card("ok", "mail_list, mail_read, mail_read")
        self.assertEqual(cards.load("ok").server_tools, ["mail_list", "mail_read"])

    def test_a_card_with_no_profile_may_not_set_server_tools(self):
        (self.roles / "plain.md").write_text("---\ntools: read\nschema: verdict\nserver_tools: [mail_read]\n---\nhi\n")
        with self.assertRaisesRegex(RuntimeError, r"plain\.md: server_tools .* only a card with a profile"):
            cards.load("plain")


class FreeText(unittest.TestCase):
    """schema.free_text: where a result could carry words of what the agent read."""

    def closed(self, leaf: dict) -> list[str]:
        return schema.free_text({"type": "object", "additionalProperties": False, "properties": {"x": leaf}})

    def test_each_closed_leaf_kind_passes(self):
        for leaf in ({"type": "integer"}, {"type": "number"}, {"type": "boolean"}, {"type": "null"},
                     {"type": "string", "format": "date"}, {"type": "string", "format": "date-time"},
                     {"type": "string", "format": "time"}, {"type": "string", "enum": ["yes", "later"]},
                     {"enum": [1, "two", None]}, {"type": ["string", "null"], "format": "date"},
                     {"type": "string", "pattern": "^[0-9]{1,10}$", "maxLength": 10},
                     {"type": "string", "pattern": "^<?[A-Za-z0-9][A-Za-z0-9._%+=/:@-]{0,253}>?$", "maxLength": 256},
                     {"type": "array", "maxItems": 3, "items": {"type": "integer"}},
                     {"type": "object", "additionalProperties": False,
                      "properties": {"n": {"type": "integer"}, "d": {"type": "string", "format": "date"}}}):
            with self.subTest(leaf):
                self.assertEqual(self.closed(leaf), [])

    def test_each_open_leaf_is_refused_with_its_path(self):
        for leaf, said in (({"type": "string"}, "$.x: a string with no `enum`"),
                           ({"type": "string", "maxLength": 3}, "$.x: a string with no `enum`"),
                           ({"type": "string", "pattern": "^.*$", "maxLength": 9}, "$.x: its `pattern` isn't a strict id's"),
                           ({"type": "string", "pattern": "^[^,]+$", "maxLength": 9}, "isn't a strict id's"),
                           ({"type": "string", "pattern": "^[\\s]+$", "maxLength": 9}, "isn't a strict id's"),
                           ({"type": "string", "pattern": "^\\S+$", "maxLength": 9}, "isn't a strict id's"),
                           ({"type": "string", "pattern": "^[a-z ]+$", "maxLength": 9}, "isn't a strict id's"),
                           ({"type": "string", "pattern": "^a|b$", "maxLength": 9}, "isn't a strict id's"),
                           ({"type": "string", "pattern": "[0-9]+", "maxLength": 9}, "isn't a strict id's"),
                           ({"type": "string", "pattern": "^[0-9]+$"}, "$.x: an id string needs a `maxLength`"),
                           ({"type": "string", "pattern": "^[0-9]+$", "maxLength": 9999}, "of at most 256"),
                           ({"type": ["integer", "string"]}, "$.x: a string with no"),
                           ({}, "$.x: any value"),
                           ({"type": "array", "items": {"type": "integer"}}, "$.x: an array needs a `maxItems`"),
                           ({"type": "array", "maxItems": 2}, "$.x: an array needs its `items`"),
                           ({"type": "object", "properties": {}}, "$.x: an object needs `additionalProperties: false`")):
            with self.subTest(leaf):
                got = self.closed(leaf)
                self.assertTrue(got and said in got[0], got)

    def test_nested_free_text_is_found_by_its_whole_path(self):
        doc = {"type": "object", "additionalProperties": False, "properties": {
            "groups": {"type": "array", "maxItems": 4, "items": {
                "type": "object", "additionalProperties": False, "properties": {
                    "id": {"type": "integer"}, "note": {"type": "string", "maxLength": 80}}}}}}
        self.assertEqual(schema.free_text(doc), ["$.groups[].note: a string with no `enum`, `format` (date, "
                                                 "date-time, time) or id `pattern`"])

    def test_the_check_holds_pattern_format_and_enum_without_quoting_a_value(self):
        doc = cards.load_schema("mail-triage")
        self.assertEqual(schema.check(MAIL_OK, doc), [])
        errs = schema.check({"needs_answer": ["has a space"], "count": 1, "oldest": "2026-02-30"}, doc)
        self.assertEqual(errs, ["$.needs_answer[0]: doesn't match its pattern", "$.oldest: not a date (YYYY-MM-DD)"])
        self.assertEqual(schema.check({"needs_answer": ["12\n"], "count": 1, "oldest": None}, doc),
                         ["$.needs_answer[0]: doesn't match its pattern"])   # `$` is the end, as ECMAScript's
        self.assertEqual(door.said_errors(["$.v: \"secret words\" is not one of [\"a\"]", "$: unexpected key 'secret'"]),
                         ["$.v: not one of its enum", "$: a key the schema doesn't have"])

    def test_a_schema_with_an_unknown_format_or_a_broken_pattern_is_unusable(self):
        self.assertTrue(schema.valid({"type": "object", "properties": {"d": {"type": "string", "format": "email"}}}))
        self.assertTrue(schema.valid({"type": "object", "properties": {"d": {"type": "string", "pattern": "("}}}))

    def test_the_shipped_mail_card_is_closed_and_the_browse_card_is_not(self):
        self.assertEqual(schema.free_text(cards.load_schema("mail-triage")), [])
        self.assertTrue(schema.free_text(cards.load_schema("browse-report")))


if __name__ == "__main__":
    unittest.main()
