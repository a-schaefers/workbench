"""The admin table (settings.py, #1279): every row the web app's Settings shows, and the wb call
each one makes, as a child that isn't Claude."""
import io
import json
import os
import re
import sys
import textwrap
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import cli, context, media, models, routes, settings, store
from tests import test_workbench as tw  # the module: its test classes would run here too

FREE_ID = "someprovider/a-model-no-menu-lists"


def expected(key: str, value) -> list[str]:
    """The pane's wb call for each row, written out apart from settings._argv."""
    head, _, rest = key.partition("-")
    fixed = {"agents": ["route", "all", value], "busy": ["route", "busy", value], "coding": ["coding", value],
             "workflows": ["workflows", value], "deep-side": ["workflows", "side", value],  # #1627
             "progress": ["progress", value], "splash": ["splash", value],
             "probe": ["experiment", "probe", value], "optimize": ["optimize", "start"],
             "cap": ["route", "cap", value], "driver": ["route", "driver", value],
             "upstream": ["upstream", "mode", value], "outbox": ["upstream", value],  # Posting to GitHub
             "studio.limit": ["studio", "limit", value],  # Studio's paid limit
             "studio.level": ["studio", "level", value],  # Asking first (#1720)
             "tool-updates": ["studio", "updates", value],  # Keep tools up to date (studio.json)
             "theme": ["server", "theme", value],  # the web app's theme (#1719)
             "decide": ["decide", value], "decide-via": ["decide", "via", value],  # the decision model (#1722)
             "web-answers": ["server", "answers", value],  # OpenCode's prompts answered from the web (#1708)
             "newchat": ["server", "newchat", value],  # New chat from the web app (#1713)
             "web-mirror": ["server", "mirror", value],  # each turn's answer in the chat (#1706)
             "web-boot": ["server", "boot", value], "web-carry-on": ["server", "carry-on", value],  # always on (#1748)
             "web-live": ["server", "live", value],  # Claude live in tmux (#1748's PR 5)
             "lang": ["server", "lang", value],  # its language (docs/translations.md)
             "web-restart": ["server", "restart"],  # Restart the web app (2026-12-04)
             # the Console's (2026-12-06): Stop and Start are the switch, Check and Update wb update's, the log's level
             "console-stop": ["server", "off"], "console-start": ["server", "on"],
             "console-update": ["update", "--check" if value == "check" else "--when-idle"],
             "log-level": ["logs", "level", value]}
    if head == "remove":  # a role of the user's own (#1625)
        return ["route", "remove", rest]
    if head == "undo":  # a learned change's undo (#1733)
        return ["route", "undo", rest]
    if key in fixed:
        return fixed[key]
    if head == "role" and value == "both":  # Runs on: Both, the GPU with its busy-GPU rule api (2026-12-04)
        return ["route", rest, "gpu", "--busy", "api"]
    return {"role": ["route", rest, value], "gpu": ["route", rest, "--gpu", value],
            "fallback": ["route", rest, "fallback", value],  # under a role's More (2026-12-04)
            "api": ["route", rest, "--api", value], "think": ["route", rest, "--thinking", value],
            "review": ["route", rest, "--thinking-review", value],  # #1059
            "skills": ["route", rest, "--skills", value],  # a role's Skills, Auto or Mine (#1652)
            "gen": ["route", rest, "--generator", value],  # a role's generator (#1652)
            "follow": ["route", rest, value],  # a deep workflow's role: follow or own (#1652)
            "size": ["model", "sizes", rest, *([] if value == "all" else [value])],
            "media": [rest if rest in ("image", "video") else "audio", "--default", value],  # video (#1652)
            "ocskill": ["skill", "opencode", rest, value]}[head]  # #1463 P4


class Rows(tw.Base):
    """The rows over a test's own roles and catalog (no tests of its own)."""
    catalog = tw.ApiHarness.catalog

    def setUp(self):
        super().setUp()
        # an API provider with a key stored, so the API group has its rows (ROUTES_CATALOG's)
        self.catalog(tw.ROUTES_CATALOG, tw.ROUTES_AUTH)
        models.hosted(fresh=True)  # hosted.json: the providers the roles' JSON names
        self.routes = Path(os.environ["WB_ROUTES"])
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))
        settings.drop()
        self.addCleanup(settings.drop)
        # the page's driver with none listening is the one host installed (settings._driver_key):
        # never this machine's own Claude Code mod
        patch = mock.patch.object(settings.cli, "mod_listed", return_value=False)
        patch.start()
        self.addCleanup(patch.stop)

    def fake_wb(self) -> Path:
        """A wb that records each write's argv (one JSON line) and passes the two reads to the real
        one, so the rows stay real while nothing changes."""
        log = Path(self.tmp.name) / "wb-calls.jsonl"
        fake = Path(self.tmp.name) / "fake-wb"
        fake.write_text(textwrap.dedent(f"""\
            import json, os, sys
            argv = sys.argv[1:]
            if argv in (["route", "--json"], ["models", "--json"]):
                os.execv(sys.executable, [sys.executable, "-X", "utf8", {str(tw.ROOT / "bin" / "wb")!r}, *argv])
            with open({str(log)!r}, "a") as f:
                f.write(json.dumps(argv) + "\\n")
            print("recorded")
            """))
        patch = mock.patch.object(settings, "WB", fake)
        patch.start()
        self.addCleanup(patch.stop)
        return log


class Settings(Rows):
    def test_every_row_has_a_known_group_and_kind_and_the_groups_come_in_order(self):
        rows = settings.rows()
        self.assertEqual([r for r in rows if r["group"] not in settings.GROUPS or r["kind"] not in settings.KINDS], [])
        order = [settings.GROUPS.index(r["group"]) for r in rows]
        self.assertEqual(order, sorted(order))
        keys = [r["key"] for r in rows]
        self.assertEqual(len(keys), len(set(keys)))
        json.dumps(rows)  # JSON-safe
        for want in ("agents", "busy", "role-significant", "coding", "workflows", "cap",
                     "progress", "gpu-trivial", "optimize", "api-connected", "api-writing",
                     "think-trivial", "review-trivial", "splash", "probe"):
            self.assertIn(want, keys)
        self.assertNotIn("reach", keys)  # the web app listens on localhost only (#1616, 2026-11-27)
        self.assertNotIn("api-spend", keys)  # today's spend is the cap row's note now (#1339)
        self.assertIn("review-writing", keys)  # a GPU role's too now (2026-12-10; #1059 drew it with an API model alone)
        self.assertNotIn("chat", keys)   # the web app is always on now
        self.assertNotIn("wake", keys)   # a plugin option, set with /plugin
        for gone in ("record", "live", "every", "price"):  # the pane's Settings dropped them (#1322)
            self.assertNotIn(gone, keys)
        self.assertTrue(any(k.startswith("size-") for k in keys))
        by = {r["key"]: r for r in rows}
        self.assertEqual((by["cap"]["kind"], by["cap"]["value"], by["cap"]["unit"]), ("number", 5.0, "usd"))
        self.assertTrue(by["api-trivial"]["other"])
        self.assertEqual(by["api-trivial"]["value"], "deepseek/deepseek-flash")
        self.assertEqual(by["role-trivial"]["says"], "Runs on this machine's GPU: your code stays here.")

    def test_the_cap_row_says_todays_api_spend_once_a_role_is_on_api_and_no_row_of_its_own_does(self):
        # #1339's UX review (2026-11-26): the day's spend, which decides whether API tasks stop,
        # was its own "Spend today" row 3.4k px down the page from the cap it is checked against
        says = lambda: {r["key"]: r for r in settings.rows(fresh=True)}["cap"]["says"]
        self.assertEqual(says(), "API tasks stop for the day at $5.")  # all GPU, nothing spent
        doc = json.loads(self.routes.read_text())
        doc["roles"]["trivial"]["via"] = "api"
        self.routes.write_text(json.dumps(doc))
        self.assertEqual(says(), "API tasks stop for the day at $5. Spent today: $0.")
        store.append_jsonl(store.home() / "spend-api.jsonl",
                           {"day": time.strftime("%Y-%m-%d"), "kind": "step", "provider": "deepseek", "usd": 0.12})
        self.assertEqual(says(), "API tasks stop for the day at $5. Spent today: ≈$0.12.")
        self.assertNotIn("api-spend", [r["key"] for r in settings.rows(fresh=True)])

    def test_a_role_of_the_users_own_has_a_card_by_its_label_a_remove_and_agents_and_roles_adds_one_1625(self):
        doc = json.loads(self.routes.read_text())
        doc["roles"]["docs-fr"] = {"via": "gpu", "custom": True, "label": "French docs", "like": "writing",
                                   "about": "French translations"}
        self.routes.write_text(json.dumps(doc))
        rows = settings.rows(fresh=True)
        mine = [r for r in rows if r["group"] == "docs-fr"]
        role = next(r for r in mine if r["key"] == "role-docs-fr")
        self.assertEqual((role["card"], role["label"], role["caption"]), ("French docs", "French docs", "Runs on"))
        used = next(r for r in mine if r["key"] == "usedfor-docs-fr")   # its Used for, a row of its own (#1652)
        self.assertEqual(used["fields"][0]["value"], "French translations")
        self.assertIn("gpu-docs-fr", [r["key"] for r in mine])
        self.assertEqual(settings.label_of("gpu-docs-fr"), "French docs GPU model")
        rm = next(r for r in mine if r["key"] == "remove-docs-fr")
        self.assertTrue(rm["more"])
        self.assertEqual(settings._argv(rm, "remove"), ["route", "remove", "docs-fr"])
        groups = list(dict.fromkeys(r["group"] for r in rows))
        self.assertEqual(groups.index("docs-fr"), groups.index("writing") + 1)   # after the built-ins' cards
        add = next(r for r in rows if r["key"] == "add-role")
        self.assertEqual((add["group"], add["kind"]), ("addrole", "form"))   # a card of its own, after the roles'
        # the required two first, then its name (made from the label), what it does and its side (2026-12-04)
        self.assertEqual([f["name"] for f in add["fields"]][:3], ["label", "about", "name"])
        self.assertEqual(settings._argv(add, json.dumps({"name": "tests", "label": "Tests", "about": "the tests"})),
                         ["route", "add", "tests", "--label", "Tests", "--used-for", "the tests"])
        for bad in ({"name": "Bad Name", "label": "x", "about": "x"}, {"name": "tests", "label": "Tests", "about": " "}):
            with self.assertRaises(ValueError):
                settings._argv(add, json.dumps(bad))
        self.assertEqual(settings.key_for(["route", "add", "tests", "--label", "Tests", "--used-for", "the tests"]),
                         ("add-role", "tests"))
        self.assertEqual(settings.key_for(["route", "remove", "docs-fr"]), ("remove-docs-fr", "remove"))
        self.assertEqual(settings.key_for(["route", "docs-fr", "api"]), ("role-docs-fr", "api"))
        got = settings.apply("add-role", json.dumps({"name": "tests", "label": "Tests", "about": "the tests"}))
        self.assertTrue(got["ok"], got)
        self.assertEqual(json.loads(self.routes.read_text())["roles"]["tests"]["label"], "Tests")
        self.assertTrue(any(ln.startswith("  add-role: Add a role: wb route add <name> --label TEXT")
                            for ln in cli.settings_lines(settings.rows(fresh=True))))

    def test_each_role_card_sets_its_used_for_its_skills_and_takes_an_uploaded_skill_1652(self):
        # #1652 (the owner, 2026-11-28): a role's "used for" the orchestrator calls it by, and "select if
        # they receive skills from the orchestrator automatically or use a skill i upload myself"
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        used, mode, up = by["usedfor-trivial"], by["skills-trivial"], by["skillup-trivial"]
        self.assertEqual((used["group"], used["kind"], used["fields"][0]["value"]),
                         ("trivial", "form", routes.USED_FOR["trivial"]))
        self.assertEqual((mode["value"], [c["value"] for c in mode["choices"]]), ("auto", ["auto", "mine"]))
        self.assertTrue(up["more"])                                     # under More while on Auto
        self.assertEqual(up["fields"][0]["kind"], "file")
        self.assertEqual(settings._argv(used, json.dumps({"used_for": "renames"})),
                         ["route", "trivial", "--used-for", "renames"])
        with self.assertRaises(ValueError):
            settings._argv(used, json.dumps({"used_for": ""}))           # required, as at the add
        self.assertTrue(settings.apply("usedfor-trivial", json.dumps({"used_for": "renames"}))["ok"])
        self.assertEqual(routes.used_for("trivial"), "renames")
        self.assertEqual(settings.current("usedfor-trivial"), "renames")
        # the upload: a SKILL.md's text, into the library and onto the role's list, Mine
        text = "---\nname: house-style\ndescription: Use when renaming anything.\n---\nKeep names short.\n"
        got = settings.apply("skillup-trivial", json.dumps({"skill": text}))
        self.assertTrue(got["ok"], got)
        self.assertEqual(routes.skills_of("trivial"), ("mine", ["house-style"]))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual((by["skills-trivial"]["value"], by["skills-trivial"]["says"]),
                         ("mine", "Every task gets house-style."))
        self.assertTrue(by["skillup-trivial"]["more"])                  # under More, as Skills is (2026-12-04)
        for bad in ("", "no frontmatter at all", "x" * (settings.SKILL_UPLOAD_MAX + 1)):
            with self.assertRaises(ValueError):
                settings._argv(up, json.dumps({"skill": bad}))
        self.assertEqual(settings.key_for(["route", "trivial", "--skills", "auto"]), ("skills-trivial", "auto"))
        self.assertEqual(settings.key_for(["route", "trivial", "--skills", "a,b"]), ("skills-trivial", "mine"))
        self.assertEqual(settings.key_for(["route", "trivial", "--used-for", "x"]), ("usedfor-trivial", "x"))
        self.assertTrue(settings.apply("skills-trivial", "auto")["ok"])
        self.assertEqual(routes.skills_of("trivial"), ("auto", ["house-style"]))

    def test_a_roles_generator_is_a_choice_on_its_card_once_an_engine_is_set_up_1652(self):
        # #1652: a role's model an image or audio engine of the user's, chosen in Settings
        with mock.patch.dict(os.environ, {"WB_IMAGES": str(Path(self.tmp.name) / "images.json"),
                                          "WB_AUDIO": str(Path(self.tmp.name) / "audio.json")}):
            self.assertNotIn("gen-trivial", {r["key"] for r in settings.rows(fresh=True)})   # no engine: no row
            Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": {"command": f"{sys.executable} -c pass {{out}}"}}))
            Path(os.environ["WB_AUDIO"]).write_text(json.dumps({"boom": {"command": f"{sys.executable} -c pass {{out}}",
                                                                         "kind": "sfx"}}))
            by = {r["key"]: r for r in settings.rows(fresh=True)}
            gen = by["gen-trivial"]
            # a built-in writes (2026-12-04): its engine row waits, for wb settings, and no What it does
            self.assertEqual((gen["group"], gen["value"], gen.get("hidden")), ("trivial", "none", True))
            self.assertNotIn("does-trivial", by)
            self.assertEqual([c["value"] for c in gen["choices"]], ["none", "image:sketch", "audio:boom"])
            self.assertEqual(settings._argv(gen, "audio:boom"), ["route", "trivial", "--generator", "audio:boom"])
            self.assertTrue(settings.apply("gen-trivial", "audio:boom")["ok"])
            by = {r["key"]: r for r in settings.rows(fresh=True)}
            self.assertEqual((by["gen-trivial"]["value"], by["gen-trivial"].get("hidden"), by["gen-trivial"]["only"]),
                             ("audio:boom", None, "audio"))                # its kind's engines alone on the card
            self.assertEqual(by["role-trivial"]["says"], "Makes audio with boom.")  # no command: the unslop pass, 2026-12-04
            self.assertEqual((by["does-trivial"]["value"], by["does-trivial"]["says"]), ("audio", "Makes audio with boom (sound effects)."))
            self.assertEqual(settings.current("gen-trivial"), "audio:boom")
            self.assertEqual(settings.key_for(["route", "trivial", "--generator", "none"]), ("gen-trivial", "none"))

    def test_a_video_engine_is_a_roles_generator_choice_and_two_make_a_video_engine_row_1652(self):
        # #1652 (the owner, 2026-11-28): "video is one more generator kind", picked where image and
        # audio engines are: a role's Generator row, and the default engine's row (one engine is enough since 2026-12-04)
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"),  # none: the user's never read
                          WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_VIDEOS"]).write_text(json.dumps({
            "motion": {"command": f"{sys.executable} -c pass {{out}}"},
            "still": {"command": f"{sys.executable} -c pass {{out}}"}}))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual([c["value"] for c in by["gen-trivial"]["choices"]], ["none", "video:motion", "video:still"])
        self.assertTrue(settings.apply("gen-trivial", "video:motion")["ok"])
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual(by["gen-trivial"]["value"], "video:motion")
        self.assertEqual(by["role-trivial"]["says"], "Makes video with motion.")
        media = by["media-video"]
        self.assertEqual((media["label"], media["value"], [c["value"] for c in media["choices"]]),
                         ("Video engine", "motion", ["motion", "still"]))
        self.assertEqual(settings._argv(media, "still"), ["video", "--default", "still"])
        self.assertTrue(settings.apply("media-video", "still")["ok"])
        self.assertEqual(settings.current("media-video"), "still")
        self.assertEqual(settings.key_for(["video", "--default", "still"]), ("media-video", "still"))

    def test_a_deep_workflows_role_follows_the_role_its_card_named_or_has_a_card_of_its_own_1652(self):
        # #1652 (the owner, 2026-11-28): deep workflows' finder, verifier, judge and fixer "become
        # default roles of their own, shown in Settings"
        self.enterContext(mock.patch.dict(os.environ, {"WB_ROLES": str(Path(self.tmp.name) / "roles")}))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        judge = by["follow-judge"]
        self.assertEqual((judge["group"], judge["label"], judge["value"], judge["more"]),
                         ("workflows", "Judge's model", "follow", True))
        self.assertEqual([c["label"] for c in judge["choices"]], ["Follows Trivial coding", "Its own model"])
        self.assertEqual({k for k in by if k.startswith("follow-")}, {f"follow-{r}" for r in routes.WORKFLOW})
        self.assertNotIn("role-judge", by)                               # no card while it follows
        self.assertEqual(settings._argv(judge, "own"), ["route", "judge", "own"])
        self.assertTrue(settings.apply("follow-judge", "own")["ok"])
        self.assertEqual(settings.current("follow-judge"), "own")
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual((by["role-judge"]["card"], by["role-judge"]["label"]), ("Judge (deep workflows)", "Judge"))
        self.assertIn("gpu-judge", by)
        self.assertFalse({"usedfor-judge", "skills-judge", "remove-judge"} & set(by))   # its card's, not rows
        self.assertEqual(settings.key_for(["route", "judge", "follow"]), ("follow-judge", "follow"))

    def test_deep_workflows_side_is_a_row_of_the_workflows_card_and_its_command_is_logged_1627(self):
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        row = by["deep-side"]
        self.assertEqual((row["group"], row["value"]), ("workflows", "roles"))
        self.assertEqual([c["value"] for c in row["choices"]], list(routes.RUN_SIDES))
        self.assertEqual(settings._argv(row, "gpu"), ["workflows", "side", "gpu"])
        for cmd in ("workflows", "deepmode"):
            self.assertEqual(settings.key_for([cmd, "side", "api"]), ("deep-side", "api"))

    def test_each_role_card_shows_runs_on_and_only_the_pickers_that_choice_uses_the_rest_under_more(self):
        # #1553 (2026-11-26): a role's settings were spread over three cards; the owner (2026-12-04): "it
        # should be a choice one or the other … if i click GPU then it shows me my gpu models … if both is
        # selected … gpu is the preferred and api the fallback", and "hard to tell whats required"
        rows = settings.rows()
        self.assertEqual(settings.GROUPS[:3], routes.ROLES)
        for name in routes.ROLES:                                   # every role on the GPU here
            mine = [r for r in rows if r["group"] == name]
            shown = [r["key"] for r in mine if not r.get("more") and not r.get("hidden")]
            self.assertEqual(shown, [f"role-{name}", f"gpu-{name}", f"api-{name}", f"usedfor-{name}"])
            role = mine[0]
            self.assertEqual(([c["value"] for c in role["choices"]], role["caption"]), (["gpu", "api", "both"], "Runs on"))
            self.assertEqual((by := {r["key"]: r for r in mine})[f"gpu-{name}"]["on"], ["gpu", "both"])
            self.assertEqual(by[f"api-{name}"]["on"], ["api", "both"])
            self.assertTrue({f"skills-{name}", f"skillup-{name}"} <= {r["key"] for r in mine if r.get("more")})
        by = {r["key"]: r for r in rows}
        self.assertEqual({by[f"{k}-trivial"]["on"][0] for k in ("think", "review")}, {"api"})   # the API side's
        self.assertEqual((by["fallback-trivial"]["more"], by["fallback-trivial"]["on"]), (True, ["api"]))
        self.assertNotIn("aside", by["gpu-trivial"])
        # Both: the GPU preferred, its API model when the GPU is busy
        doc = json.loads(self.routes.read_text())
        doc["roles"]["trivial"]["busy"] = "api"
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual((by["role-trivial"]["value"], by["gpu-trivial"]["aside"], by["api-trivial"]["aside"]),
                         ("both", "preferred", "when the GPU is busy"))
        self.assertEqual([r["group"] for r in settings.rows() if r["key"].startswith(("size-", "optimize"))],
                         ["gpu"] * len([k for k in by if k.startswith(("size-", "optimize"))]))

    def test_runs_on_writes_the_roles_side_and_busy_rule_and_reads_back_from_routes_json(self):
        # 2026-12-04: Both is a role's own busy-GPU rule (routes.json roles.<role>.busy), GPU clears it
        log = self.fake_wb()
        row = {r["key"]: r for r in settings.rows()}["role-trivial"]
        self.assertEqual(settings._argv(row, "both"), ["route", "trivial", "gpu", "--busy", "api"])
        self.assertEqual(settings._argv(row, "api"), ["route", "trivial", "api"])
        self.assertEqual(settings._argv(row, "gpu"), ["route", "trivial", "gpu"])
        self.assertEqual(settings._argv({**row, "gpu_busy": "api"}, "gpu"), ["route", "trivial", "gpu", "--busy", "wait"])
        self.assertEqual(settings.key_for(["route", "trivial", "gpu", "--busy", "api"]), ("role-trivial", "both"))
        self.assertEqual(settings.key_for(["route", "trivial", "--busy", "wait"]), ("role-trivial", "gpu"))
        self.assertEqual(settings.key_for(["route", "trivial", "gpu", "--api", "x/y", "--busy", "api"]), ("role-trivial", "both"))
        self.assertIsNone(settings.key_for(["route", "trivial", "--busy", "sometimes"]))
        self.assertEqual(settings.key_for(["route", "trivial", "api", "--api", "x/y"]), ("role-trivial", "api"))
        self.assertEqual(settings.key_for(["route", "trivial", "fallback", "gpu"]), ("fallback-trivial", "gpu"))
        self.assertTrue(settings.apply("role-trivial", "both")["ok"])
        self.assertEqual(json.loads(log.read_text().splitlines()[-1]), ["route", "trivial", "gpu", "--busy", "api"])
        doc = json.loads(self.routes.read_text())
        doc["roles"]["trivial"]["busy"] = "api"
        self.routes.write_text(json.dumps(doc))
        self.assertEqual(settings.current("role-trivial"), "both")
        doc = {**doc, "busy": "api", "roles": {"trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}
        self.routes.write_text(json.dumps(doc))
        self.assertEqual(settings.current("role-trivial"), "both")         # the default rule, for a role without its own
        doc["roles"]["trivial"]["busy"] = "wait"
        self.routes.write_text(json.dumps(doc))
        self.assertEqual(settings.current("role-trivial"), "gpu")

    def test_add_a_role_makes_its_name_from_the_label_and_runs_the_add_then_its_side_in_one_more_call(self):
        # the owner, 2026-12-04: "hard to tell whats required and whats optional"; the name is no longer
        # asked first, and Runs on and the engine are the form's (settings.ts's nameFrom mirrors name_from)
        self.assertEqual(routes.name_from("Art on VidLab"), "art-on-vidlab")
        self.assertEqual(routes.name_from("3D Écran art!!"), "ecran-art")      # a name starts with a letter
        self.assertEqual(routes.name_from("Auto"), "auto-2")                    # a reserved word
        self.assertEqual(routes.name_from("Docs (fr)", ["docs-fr"]), "docs-fr-2")
        self.assertEqual(routes.name_from("x"), "")                             # none: the user names it
        self.assertEqual(routes.name_from("a" * 30, ["a" * 24]), "a" * 22 + "-2")
        base = {"label": "Docs (fr)", "about": "French docs"}
        add = ["route", "add", "docs-fr", "--label", "Docs (fr)", "--used-for", "French docs"]
        self.assertEqual(settings._add_argvs(base), [add])                       # GPU, Auto: the add alone
        self.assertEqual(settings._add_argvs({**base, "name": "fr"}), [[*add[:2], "fr", *add[3:]]])
        self.assertEqual(settings._add_argvs({**base, "via": "api", "api": "x/y"}), [add, ["route", "docs-fr", "api", "--api", "x/y"]])
        self.assertEqual(settings._add_argvs({**base, "via": "both", "api": "x/y", "gpu": "m1"}),
                         [add, ["route", "docs-fr", "gpu", "--api", "x/y", "--busy", "api", "--gpu", "m1"]])
        self.assertEqual(settings._add_argvs({**base, "via": "gpu", "gpu": "m1"}), [add, ["route", "docs-fr", "--gpu", "m1"]])
        self.assertEqual(settings._add_argvs({**base, "does": "image", "engine-image": "sketch", "via": "api"}),
                         [[*add, "--generator", "image:sketch"]])                # Makes images: nothing of a side
        for bad in ({**base, "via": "both"}, {**base, "does": "image"}, {**base, "about": " "}, {"label": "!!", "about": "x"},
                    {**base, "via": "sometimes"}, {**base, "via": "api", "api": "--help"}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                settings._add_argvs(bad)
        # the form: its required two first, the name made from the label, Runs on and its pickers by `when`
        add_row = next(r for r in settings.rows() if r["key"] == "add-role")
        fields = {f["name"]: f for f in add_row["fields"]}
        self.assertEqual((fields["name"]["from"], fields["name"]["optional"]), ("label", True))
        self.assertIn("significant", fields["name"]["taken"])
        self.assertEqual([f.get("optional", False) for f in add_row["fields"][:2]], [False, False])
        self.assertEqual(fields["api"]["when"]["via"], ["api", "both"])
        # applied: the add, then its side, one line each
        log = self.fake_wb()
        got = settings.apply("add-role", json.dumps({**base, "via": "api", "api": "deepseek/deepseek-flash"}))
        self.assertTrue(got["ok"], got)
        self.assertEqual([json.loads(x) for x in log.read_text().splitlines()[-2:]],
                         [add, ["route", "docs-fr", "api", "--api", "deepseek/deepseek-flash"]])

    def test_a_role_that_makes_images_shows_its_engine_and_nothing_of_gpu_or_api(self):
        # the owner (2026-12-04): "Art on VidLab" (generator image:vidlab-grok) showed GPU | API, a GPU
        # model picker and "No API model yet: Art on VidLab runs on the GPU."
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd, "grok": {**cmd, "online": True, "key": "{env:K}",
                                                                                      "label": "Grok art"}}))
        doc = json.loads(self.routes.read_text())
        doc["roles"]["art"] = {"custom": True, "label": "Art", "about": "art", "generator": "image:grok",
                               "api": "deepseek/deepseek-flash"}
        self.routes.write_text(json.dumps(doc))
        mine = [r for r in settings.rows(fresh=True) if r["group"] == "art"]
        shown = [r["key"] for r in mine if not r.get("hidden")]
        self.assertEqual(shown, ["does-art", "gen-art", "usedfor-art", "remove-art"])
        by = {r["key"]: r for r in mine}
        for key in ("role-art", "gpu-art", "api-art", "think-art", "review-art", "fallback-art", "skills-art"):
            self.assertTrue(by[key]["hidden"], key)                     # kept for wb settings, never drawn
        does = by["does-art"]
        self.assertEqual(([c["value"] for c in does["choices"]], does["value"], does["caption"]),
                         (["write", "image"], "image", "What it does"))
        self.assertEqual(does["says"], "Makes images with Grok art · paid, online.")
        gen = by["gen-art"]
        self.assertEqual((gen["only"], [c["label"] for c in gen["choices"] if c.get("kind") == "image"]),
                         ("image", ["sketch", "Grok art · paid, online"]))
        self.assertNotIn("No API model yet", " ".join(str(r.get("says")) for r in mine))
        self.assertEqual(settings._argv(does, "write"), ["route", "art", "--generator", "none"])   # Writes again
        self.assertEqual(settings._argv(does, "image"), ["route", "art", "--generator", "image:grok"])
        self.assertEqual(settings.current("does-art"), "image")

    def test_a_paid_engine_set_up_as_the_docs_say_is_marked_paid_and_has_one_name_and_one_sentence_on_the_page(self):
        # the UX review (2026-12-04): `"paid": true` with no `key` (ARCHITECTURE.md's way, the owner's
        # own engine) showed "· online"; Studio and media said "vidlab · off this GPU" where the role's
        # Engine said "Grok art (Hosted) · online"; and Engine repeated What it does, cut at " ("
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({
            "sketch": cmd, "grok": {**cmd, "online": True, "gpu": False, "paid": True, "label": "Grok art (Hosted)"},
            "free": {**cmd, "online": True, "gpu": False, "key": "{env:K}", "paid": False}}))
        self.assertEqual(media.listed("x", {"online": True, "gpu": False, "paid": True})["paid"], True)
        self.assertEqual(media.listed("x", {"online": True, "key": "{env:K}"})["paid"], True)       # a key: paid, as before
        self.assertEqual(media.listed("x", {"online": True, "key": "{env:K}", "paid": False})["paid"], False)
        doc = json.loads(self.routes.read_text())
        doc["roles"]["art"] = {"custom": True, "label": "Art", "about": "art", "generator": "image:grok"}
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual([c["label"] for c in by["media-image"]["choices"]],
                         ["sketch", "Grok art (Hosted) · paid, online", "free · online"])
        self.assertEqual([c["label"] for c in by["gen-art"]["choices"] if c.get("kind") == "image"],
                         ["sketch", "Grok art (Hosted) · paid, online", "free · online"])
        self.assertEqual(by["does-art"]["says"], "Makes images with Grok art (Hosted) · paid, online.")
        self.assertEqual(by["gen-art"]["says"], "")                         # What it does says it, once
        self.assertEqual(next(c["says"] for c in by["gen-art"]["choices"] if c["value"] == "image:grok"),
                         "Makes images with Grok art (Hosted) · paid, online.")   # a pick's own, whole

    def services(self) -> None:
        """pixelforge, a made-up online service (test_services.py's adapter), its models listed: two image
        models (one with a label and a price, one with neither), a video one and a music one."""
        from tests.test_services import ADAPTER
        from workbench import services
        tmp = Path(self.tmp.name)
        adapter = tmp / "pixelforge.py"
        adapter.write_text(ADAPTER)
        py = sys.executable
        Path(os.environ["WB_SERVICES"]).write_text(json.dumps({"pixelforge": {
            "label": "PixelForge", "key": "PIXELFORGE_API_KEY", "models": f"{py} {adapter} models",
            "command": f"{py} {adapter} gen {{model}} {{out}} {{prompt}}"}}))
        os.environ["PF_MODELS"] = json.dumps([{"id": "flux-x", "kind": "image", "label": "Flux X", "price": "$0.04"},
                                              {"id": "pixel-2", "kind": "image"}, {"id": "clip-1", "kind": "video"},
                                              {"id": "tune", "kind": "music"}])
        self.addCleanup(os.environ.pop, "PF_MODELS", None)
        services.refresh()

    def test_a_roles_engine_picker_lists_each_services_models_under_it_with_label_and_price(self):
        # 2026-12-04: a service's models are engines ("<service>/<model>"), and a generator role could pick
        # none of them in Settings; they come after the user's own, under their service, with its price
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd, "paint": cmd}))
        self.services()
        doc = json.loads(self.routes.read_text())
        doc["roles"]["art"] = {"custom": True, "label": "Art", "about": "art", "generator": "image:sketch"}
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        images = [c for c in by["gen-art"]["choices"] if c.get("kind") == "image"]
        self.assertEqual([(c["value"], c["label"], c.get("group"), c.get("service")) for c in images],
                         [("image:sketch", "sketch", None, None), ("image:paint", "paint", None, None),
                          ("image:pixelforge/flux-x", "Flux X · PixelForge · $0.04", "PixelForge", "pixelforge"),
                          ("image:pixelforge/pixel-2", "pixel-2 · PixelForge · paid", "PixelForge", "pixelforge")])
        self.assertEqual(settings._argv(by["gen-art"], "image:pixelforge/flux-x"),
                         ["route", "art", "--generator", "image:pixelforge/flux-x"])
        # Add a role's Engine, the same list
        add = next(f for f in by["add-role"]["fields"] if f["name"] == "engine-image")
        self.assertEqual([(c["value"], c["label"], c.get("group"), c.get("service")) for c in add["choices"]],
                         [("sketch", "sketch", None, None), ("paint", "paint", None, None),
                          ("pixelforge/flux-x", "Flux X · PixelForge · $0.04", "PixelForge", "pixelforge"),
                          ("pixelforge/pixel-2", "pixel-2 · PixelForge · paid", "PixelForge", "pixelforge")])

    def test_a_services_model_names_its_service_once_by_its_label_and_is_grouped_under_that_label(self):
        # the UX review (2026-12-04): a service whose name isn't in its label read "Flux Pro · Bright Forge ·
        # bfx · $0.04", one whose model's label named it "GX (Bright Forge) · Bright Forge", and the list's
        # group heading was the name in lower case
        from tests.test_services import ADAPTER
        from workbench import services
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        adapter = Path(self.tmp.name) / "bfx.py"
        adapter.write_text(ADAPTER)
        Path(os.environ["WB_SERVICES"]).write_text(json.dumps({"bfx": {
            "label": "Bright Forge", "key": "BFX_API_KEY", "models": f"{sys.executable} {adapter} models",
            "command": f"{sys.executable} {adapter} gen {{model}} {{out}} {{prompt}}"}}))
        os.environ["PF_MODELS"] = json.dumps([{"id": "fx", "kind": "image", "label": "Flux Pro", "price": "$0.04"},
                                              {"id": "gx", "kind": "image", "label": "GX (Bright Forge)"}])
        self.addCleanup(os.environ.pop, "PF_MODELS", None)
        services.refresh()
        doc = json.loads(self.routes.read_text())
        doc["roles"]["art"] = {"custom": True, "label": "Art", "about": "art", "generator": "image:bfx/fx"}
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual([(c["value"], c["label"], c.get("group"), c.get("service"))
                          for c in by["gen-art"]["choices"] if c.get("kind") == "image"],
                         [("image:bfx/fx", "Flux Pro · Bright Forge · $0.04", "Bright Forge", "bfx"),
                          ("image:bfx/gx", "GX (Bright Forge) · paid", "Bright Forge", "bfx")])

    def test_what_it_does_never_starts_a_role_on_a_services_model_nobody_named(self):
        # the correctness review (2026-12-04): with no video engine of the user's and no default, a click on
        # Makes video sent `--generator video:<the first of a service's list>`, paid and never chosen; and
        # Add a role's Engine started on it, so it counted as already picked
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd}))
        self.services()
        doc = json.loads(self.routes.read_text())
        doc["roles"]["art"] = {"custom": True, "label": "Art", "about": "art"}
        doc["roles"]["clips"] = {"custom": True, "label": "Clips", "about": "clips", "generator": "video:pixelforge/clip-1"}
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        does = by["does-art"]
        self.assertEqual(([c["value"] for c in does["choices"]], does["pick"]), (["write", "image"], {"image": "sketch"}))
        # a role that makes it already keeps it, on its own engine
        self.assertEqual(by["does-clips"]["pick"], {"image": "sketch", "video": "pixelforge/clip-1"})
        self.assertEqual(settings._argv(by["does-clips"], "video"), ["route", "clips", "--generator", "video:pixelforge/clip-1"])
        add = {f["name"]: f for f in by["add-role"]["fields"]}
        self.assertEqual((add["engine-image"]["value"], add["engine-video"]["value"], add["engine-audio"]["value"]),
                         ("sketch", "", ""))
        # named the default, it is the one a click starts on
        from workbench import videos
        Path(os.environ["WB_VIDEOS"]).write_text("{}")
        videos.set_default("pixelforge/clip-1")
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual(by["does-art"]["pick"], {"image": "sketch", "video": "pixelforge/clip-1"})

    def test_a_kind_with_one_engine_of_its_own_and_a_services_models_gets_a_default_engine_row_listing_them_by_service(self):
        # the owner (2026-12-04) saw only "Media engines … Open Studio": a kind needed two engines of the user's
        # own, and a service's models were left out unless one was the default
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd}))
        self.services()
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        image = by["media-image"]
        self.assertEqual([(c["value"], c["label"], c.get("group"), c.get("service")) for c in image["choices"]],
                         [("sketch", "sketch", None, None),
                          ("pixelforge/flux-x", "Flux X · PixelForge · $0.04", "PixelForge", "pixelforge"),
                          ("pixelforge/pixel-2", "pixel-2 · PixelForge · paid", "PixelForge", "pixelforge")])
        self.assertEqual((image["value"], image.get("none")), ("sketch", None))   # the user's own: wb image's default
        self.assertEqual(settings._argv(image, "pixelforge/flux-x"), ["image", "--default", "pixelforge/flux-x"])
        # `wb settings` counts a service's models, never lists them: hundreds, for Claude to read
        lines = cli.settings_lines([image])
        self.assertIn("      and 2 online service models (wb image, wb audio or wb video --list names them)", lines)
        self.assertFalse(any("pixel-2" in ln for ln in lines))
        # every kind with an engine has its row, so the card is no bare pointer; the kinds with none, one line
        self.assertEqual([r["key"] for r in settings.rows(fresh=True) if r["group"] == "media"],
                         ["media-image", "media-music", "media-video", settings.STUDIO_POINTER])
        self.assertEqual(by[settings.STUDIO_POINTER]["text"], "No engine makes speech or sound effects yet.")

    def test_a_kind_of_only_a_services_models_none_named_says_none_set_chooses_nothing_and_has_no_mark_in_studio(self):
        # the services review's rule (2026-12-04): never a paid model shown as the default when none was named
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        self.services()
        video = {r["key"]: r for r in settings.rows(fresh=True)}["media-video"]
        self.assertEqual(([c["value"] for c in video["choices"]], video["value"], video["none"]),
                         (["pixelforge/clip-1"], None, "None set"))
        self.assertTrue(video["says"].startswith("None set"))
        self.assertEqual(settings.media_defaults(), [])                   # no default anywhere: nothing marked
        self.assertNotIn("video", {d["kind"] for d in settings.media_defaults()})

    def test_an_engine_file_that_does_not_parse_is_never_said_as_no_engine_making_its_kind(self):
        # the review (2026-12-04): images.json set to "{bad" read as "No engine makes images, …" with its
        # engines all there; a kind left out of media is a broken file, not a kind with none
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text("{bad")
        point = {r["key"]: r for r in settings.rows(fresh=True)}[settings.STUDIO_POINTER]
        self.assertEqual(point["text"], "No engine makes speech, sound effects, music or video yet.")
        # every other kind has an engine: no kind to name, the line that points to Studio
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        Path(os.environ["WB_AUDIO"]).write_text(json.dumps({"say": {**cmd, "kind": "speech"}, "boom": {**cmd, "kind": "sfx"},
                                                             "tune": {**cmd, "kind": "music"}}))
        Path(os.environ["WB_VIDEOS"]).write_text(json.dumps({"motion": cmd}))
        point = {r["key"]: r for r in settings.rows(fresh=True)}[settings.STUDIO_POINTER]
        self.assertEqual(point["text"], settings.STUDIO_POINTER_TEXT)

    def test_a_services_model_named_the_default_is_the_rows_value_and_studios_mark(self):
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd, "paint": cmd}))
        self.services()
        from workbench import images
        images.set_default("pixelforge/flux-x")
        image = {r["key"]: r for r in settings.rows(fresh=True)}["media-image"]
        self.assertEqual(([c["value"] for c in image["choices"]], image["value"]),
                         (["sketch", "paint", "pixelforge/flux-x", "pixelforge/pixel-2"], "pixelforge/flux-x"))
        self.assertEqual(settings.media_defaults()[0], {"kind": "image", "label": "Image engine",
                                                        "name": "pixelforge/flux-x", "key": "media-image"})

    def test_a_services_audio_model_set_as_a_default_is_logged_as_its_kinds_row(self):
        # the services review (2026-12-04): _audio_kind read the user's own engines alone, so `wb audio
        # --default <service>/<model>` was no Settings row's change and went unlogged
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))
        self.services()
        self.assertEqual(settings._audio_kind("pixelforge/tune"), "music")
        self.assertEqual(settings.key_for(["audio", "--default", "pixelforge/tune"]), ("media-music", "pixelforge/tune"))

    def test_every_role_on_one_side_draws_the_pickers_of_the_side_a_role_really_runs_on(self):
        # the correctness review (2026-12-04): Runs on is the role's own choice, but Every role on GPU
        # ran a role-on-API on the GPU with its GPU model's picker not drawn, and API only the reverse
        doc = json.loads(self.routes.read_text())
        doc["roles"]["trivial"]["thinking"] = "off"
        for use, want in (("gpu", {"gpu-trivial": ["gpu", "both", "api"], "api-trivial": ["api", "both"]}),
                          ("api", {"gpu-trivial": ["gpu", "both"], "api-trivial": ["api", "both", "gpu"],
                                   "think-trivial": ["api", "both", "gpu"], "review-trivial": ["api", "both", "gpu"],
                                   "fallback-trivial": ["api", "gpu", "both"]}),
                          ("both", {"gpu-trivial": ["gpu", "both"], "api-trivial": ["api", "both"], "fallback-trivial": ["api"]})):
            with self.subTest(use=use):
                self.routes.write_text(json.dumps({**doc, "use": use}))
                by = {r["key"]: r for r in settings.rows(fresh=True)}
                self.assertEqual({k: by[k].get("on") for k in want if k in by}, {k: v for k, v in want.items() if k in by})
                self.assertIn("api-trivial", by)

    def test_an_add_whose_side_is_refused_is_a_role_added_the_page_told_its_side_wasnt_set(self):
        # the correctness review (2026-12-04): "Add a role wasn't changed: Added docs-fr … But: …"
        # while the role was added; the page kept the form, its name taken, and one more Add made docs-fr-2
        answers = iter([(0, "Added docs-fr.\n", ""), (3, "", "wb: deepseek is out of credit: wb route --help\n")])
        settings.rows()                                                    # read first: the writes alone are faked
        with mock.patch.object(settings, "_call", side_effect=lambda *a, **k: next(answers)):
            got = settings.apply("add-role", json.dumps({"label": "Docs (fr)", "about": "French docs", "via": "api",
                                                         "api": "deepseek/deepseek-flash"}))
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["said"], "Added docs-fr. But: wb: deepseek is out of credit: wb route --help")
        self.assertEqual(got["page"], "Docs (fr) was added, but its Runs on and model weren't set: deepseek is out "
                                      "of credit. Set it on its card.")
        settings.rows()
        with mock.patch.object(settings, "_call", return_value=(3, "", "wb: no.\n")):
            self.assertFalse(settings.apply("add-role", json.dumps({"label": "Docs (fr)", "about": "French docs"}))["ok"])

    def test_a_models_add_role_with_a_side_is_refused_naming_its_two_commands_and_both_takes_the_users_words(self):
        # the correctness review (2026-12-04): the dialog was asked of the add alone, so the side's call
        # was refused by the gate and the role left half set up; and Both is the busy-GPU spend
        value = json.dumps({"label": "Docs (fr)", "about": "French docs", "via": "api", "api": "deepseek/deepseek-flash"})
        log = self.fake_wb()
        with mock.patch.object(settings.store, "under_model", return_value=True):
            for call in (lambda: settings.apply("add-role", value, by="claude"), lambda: settings.dry_run("add-role", value)):
                with self.assertRaisesRegex(ValueError, "two changes: run wb route add docs-fr --label 'Docs \\(fr\\)' "
                                                        "--used-for 'French docs', then wb route docs-fr api --api "):
                    call()
            self.assertFalse(log.exists())                                 # nothing ran
            self.assertTrue(settings.apply("add-role", json.dumps({"label": "Docs (fr)", "about": "French docs"}),
                                           by="claude")["ok"])               # the add alone: one call
        self.assertTrue(settings.apply("add-role", value, by="claude")["ok"])   # a terminal's: no gate, both run
        self.assertEqual((settings.needs_said("role-trivial", "both"), settings.needs_said("role-trivial", "gpu"),
                          settings.needs_said("busy", "wait"), settings.needs_said("coding", "ask")), (True, False, True, False))

    def test_a_gpu_role_with_no_api_model_has_thinking_rows_that_say_slower_never_costs_more(self):
        # 2026-12-10: a role's thinking reached API tasks alone, and its rows came only with an API
        # model; a GPU task now thinks as its role says (runner.with_thinking), so a GPU role has
        # both rows, drawn on every Runs on, and a GPU model costs no money
        by = {r["key"]: r for r in settings.rows()}
        for name in ("significant", "writing"):
            think, review = by[f"think-{name}"], by[f"review-{name}"]
            self.assertEqual((think["on"], review["on"]), (["api", "both", "gpu"], ["api", "both", "gpu"]))
            says = " ".join(c["says"] for c in think["choices"] + review["choices"])
            self.assertIn("slower", says)
            self.assertNotIn("cost", says)
            self.assertNotIn("API", says)
            self.assertIn(f"api-{name}", by)                     # its picker stays
        self.assertEqual(settings._argv(by["think-writing"], "on"), ["route", "writing", "--thinking", "on"])

    def test_a_role_with_no_gpu_model_and_no_api_model_has_no_thinking_row(self):
        # the web app's review (2026-11-26): a switch that did nothing; with no model on either side
        # there is still nothing to think
        real = settings._read_json

        def no_gpu(argv):
            doc, why = real(argv)
            return ({**doc, "gpu": []} if argv == ["models", "--json"] and doc else doc), why
        with mock.patch.object(settings, "_read_json", no_gpu):
            keys = [r["key"] for r in settings.rows(fresh=True)]
        self.assertIn("think-trivial", keys)                     # its API model
        for name in ("significant", "writing"):
            self.assertNotIn(f"think-{name}", keys)
            self.assertNotIn(f"review-{name}", keys)

    def test_a_role_on_both_says_its_thinking_costs_more_on_its_api_model_alone(self):
        doc = json.loads(self.routes.read_text())
        doc["roles"]["trivial"] = {**doc["roles"]["trivial"], "busy": "api"}   # Runs on: Both
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        on = next(c for c in by["think-trivial"]["choices"] if c["value"] == "on")
        self.assertIn("slower, and on its API model it costs more", on["says"])
        doc["roles"]["trivial"] = {**doc["roles"]["trivial"], "via": "api"}
        doc["roles"]["trivial"].pop("busy")
        self.routes.write_text(json.dumps(doc))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual([c["says"] for c in by["review-trivial"]["choices"]][0].split(":")[0],
                         "An API task skips its own review round")        # API's own, as before

    def test_with_no_api_provider_one_line_stands_for_every_api_control_and_the_rows_stay_for_wb_settings(self):
        # the web app's review (2026-11-26): on the GPU-only path six API controls came before the
        # line saying there was no provider, and "Use the role's API model" quietly set a cap
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        r, _ = settings._read_json(["route", "--json"])
        real = settings._read_json
        with mock.patch.object(settings, "_read_json", lambda argv: ({**r, "providers": {}}, "") if argv == ["route", "--json"] else real(argv)):
            by = {x["key"]: x for x in settings.rows(fresh=True)}
        self.assertEqual((by["gpu-only"]["kind"], by["gpu-only"]["group"], by["gpu-only"]["text"]),
                         ("note", "shared", "Every role runs on your GPU. To add an API model: /connect in OpenCode, or ask Claude or OpenCode."))
        self.assertEqual([k for k in ("agents", "busy", "cap", "driver") if by[k].get("hidden")], ["agents", "busy", "cap", "driver"])
        for name in routes.ROLES:
            self.assertTrue(by[f"role-{name}"]["fixed"], name)
            self.assertEqual(by[f"role-{name}"]["says"], "Runs on this machine's GPU: your code stays here.")
        self.assertEqual(by["api-none"]["text"], settings.NO_PROVIDER)
        # a provider connected: the controls are drawn, but When the GPU is busy waits for a role's API model
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        by = {x["key"]: x for x in settings.rows(fresh=True)}
        self.assertNotIn("gpu-only", by)
        # the page-wide busy row is never drawn: each role's Runs on: Both says it (2026-12-04)
        self.assertEqual([k for k in ("agents", "busy", "cap") if by[k].get("hidden")], ["busy"])
        self.assertTrue(by["agents"]["more"])                          # Every role on, under More
        self.assertFalse(any(by[f"role-{n}"].get("fixed") for n in routes.ROLES))
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {"trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))
        self.assertTrue({x["key"]: x for x in settings.rows(fresh=True)}["busy"].get("hidden"))

    def test_with_no_gpu_model_a_gpu_role_says_its_tasks_cant_start_and_the_gpu_card_gives_a_next_step(self):
        # the web app's review (2026-11-26): a first `wb start` exited 3 and the page never said why
        m, _ = settings._read_json(["models", "--json"])
        real = settings._read_json
        with mock.patch.object(settings, "_read_json", lambda argv: ({**m, "gpu": []}, "") if argv == ["models", "--json"] else real(argv)):
            by = {x["key"]: x for x in settings.rows(fresh=True)}
        self.assertEqual(by["role-significant"]["says"],
                         "The GPU has no model yet: its tasks can't start.")
        self.assertEqual((by["gpu-none"]["text"], by["gpu-none"]["ask"]),
                         ("No GPU model yet: pick an API model on a role's card, or ask Claude or OpenCode to set up a "
                          "local one.", "Help me set up a local model"))
        self.assertNotIn("gpu-significant", by)
        self.assertEqual({x["key"]: x for x in settings.rows(fresh=True)}["role-significant"]["says"],
                         "Runs on this machine's GPU: your code stays here.")      # with a model: as before

    def test_a_role_put_on_api_before_it_has_a_model_is_told_to_pick_one_by_its_label_1558(self):
        # #1558 (2026-11-26): the refusal the page toasted was `wb: trivial has no API model yet:
        # wb route trivial <provider/model>`, a gated terminal command naming the role's key
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        by = {x["key"]: x for x in settings.rows(fresh=True)}
        api = next(c for c in by["role-trivial"]["choices"] if c["value"] == "api")
        self.assertEqual((api["label"], api["says"], api["needs"]), ("API", "Pick its API model.", "api-trivial"))   # the page opens its list
        both = next(c for c in by["role-trivial"]["choices"] if c["value"] == "both")
        self.assertEqual(both["needs"], "api-trivial")                    # Both too: the side waits for the pick
        got = settings.apply("role-trivial", "api")
        self.assertFalse(got["ok"])
        self.assertEqual(got["page"], "Pick Trivial coding's API model first: tap API or Both and pick it in the list.")
        self.assertNotIn("wb route", got["page"])
        self.assertIn("wb route trivial", got["said"])                    # wb's whole line, for the driver
        self.assertNotIn("page", settings.apply("coding", "ask"))

    def test_wbs_line_reaches_the_page_in_its_words_by_the_rows_label_with_no_wb_and_no_command_1563(self):
        # the web app's review (2026-11-26) and #1563: every toast was wb's stdout, `wb:`, role keys
        # and `wb route …` commands under rows labelled otherwise
        got = settings.apply("api-significant", FREE_ID)                  # the real wb: not in the catalog
        self.assertEqual(got["page"], "Complex coding API model wasn't changed: not in OpenCode's catalog.")
        self.assertTrue(got["said"].startswith("wb: not in OpenCode's catalog: wb models"))   # the driver's, whole
        self.assertEqual(settings.page_line("role-trivial", "trivial: API (Agents is GPU, so this applies once Agents is "
                                                            "Both (wb route all both))", ok=True),
                         "This applies once Every role on (Models and spending, under More) is back to As each role says.")
        self.assertEqual(settings.page_line("coding", "Orchestrator coding: Ask me first.", ok=True), "")
        for key, said in (("gpu-trivial", "wb: x isn't a model trivial can use (wb models)"),
                          ("probe", "wb: probe: run `wb experiment probe` again")):
            line = settings.page_line(key, said)
            self.assertTrue(line.startswith(f"{settings.label_of(key)} wasn't changed"), line)
            self.assertNotRegex(line, r"wb |`|\btrivial\b")

    def test_a_role_on_api_names_its_model_and_provider_once_on_its_card(self):
        # the unslop pass (2026-12-04): the card said "runs on deepinfra/…; your code goes to its
        # provider" and, a row below, "uses deepinfra/… on API; your code goes to Deep Infra"
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "trivial": {"via": "api", "api": "deepseek/deepseek-flash"}}}))
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        api = next(c for c in by["role-trivial"]["choices"] if c["value"] == "api")
        self.assertEqual(api["label"], "API")                             # the model's name is its picker's
        self.assertEqual(by["role-trivial"]["says"], "Runs through the API: your code goes to DeepSeek.")
        self.assertFalse(by["api-trivial"].get("more"))                   # its model row on the card below it
        self.assertEqual(by["api-trivial"]["says"], "")                   # which says none of it again
        text = " ".join(by[k]["says"] for k in ("role-trivial", "api-trivial"))
        self.assertEqual((text.count("DeepSeek"), text.count("deepseek/")), (1, 0))

    def test_a_models_window_is_said_once_when_its_label_already_ends_with_it(self):
        # the unslop pass (2026-12-04): "Qwen3.8 27B UD-Q3_K_XL (Ollama) (40K) (40K)"
        self.assertEqual(settings._window(40960, "Qwen (Ollama) (40K)"), "")
        self.assertEqual(settings._window(40960, "Qwen (Ollama)"), " (40K)")
        stops = settings._gpu_stops("Trivial coding", [{"id": "q", "label": "Qwen (Ollama) (40K)", "window": 40960}], "auto")
        self.assertEqual(stops[1][1], "Qwen (Ollama) (40K)")

    def test_a_gpu_models_tasks_row_names_its_window_as_its_gpu_choice_does(self):
        # the unslop judge (2026-12-04): "MiMo-V2.6 9B Q8 (Ollama) tasks" beside "Qwen3.8 … (Ollama) (40K)
        # tasks": only the model whose own name ended in its window said one
        gpu = [{"id": "m", "label": "MiMo (Ollama)", "window": 32768}, {"id": "q", "label": "Qwen (Ollama) (40K)", "window": 40960}]
        real = settings._read_json
        with mock.patch.object(settings, "_read_json", lambda argv: ({"gpu": gpu, "api": []}, "") if argv == ["models", "--json"]
                               else real(argv)):
            by = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual((by["size-m"]["label"], by["size-q"]["label"]), ("MiMo (Ollama) (32K) tasks", "Qwen (Ollama) (40K) tasks"))

    def test_the_connected_line_names_each_provider_that_runs_and_says_why_only_for_one_that_cant(self):
        # the unslop judge (2026-12-04): "(key stored)", "(key from $XAI_API_KEY)" and Zen's "(no key: its
        # free models need none; /connect …)" said how each was connected, and an Ask sat under a line with
        # nothing wrong in it
        provs = {"opencode": {"name": "opencode", "key": "none", "why": "no key: its free models need none"},
                 "deepinfra": {"name": "Deep Infra", "key": "stored"},
                 "xai": {"name": "xAI", "key": "env", "why": "key from $XAI_API_KEY", "runs": True}}
        self.assertEqual(settings._connected_line({"providers": provs}),
                         "Connected: opencode (free models only) · Deep Infra · xAI")
        cant = {**provs, "google": {"name": "Google", "key": "none", "why": "can't run: no key wb can hold"}}
        self.assertEqual(settings._connected_line({"providers": cant}),
                         "Connected: opencode (free models only) · Deep Infra · xAI · Google (can't run: no key wb can hold)")
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        r, _ = settings._read_json(["route", "--json"])
        real = settings._read_json
        for given, ask in ((provs, None), (cant, True)):
            doc = {**r, "providers": given}
            with mock.patch.object(settings, "_read_json", lambda argv: (doc, "") if argv == ["route", "--json"] else real(argv)):
                row = next(x for x in settings.rows(fresh=True) if x["key"] == "api-connected")
            self.assertEqual(row.get("ask"), ask, given)

    def test_a_spend_under_a_cent_reads_under_a_cent(self):
        # the unslop rules (2026-12-04): approximate money reads "under $0.01", never "≈<$0.01"
        self.assertEqual(settings._money(0.004, "catalog"), "under $0.01")
        self.assertEqual(settings._money(0.12, "catalog"), "≈$0.12")

    def test_add_a_roles_placeholders_are_short_and_a_refused_name_is_told_the_rule(self):
        # the unslop pass (2026-12-04): "lowercase, as tes…" and "what the orchest…" cut in a field a
        # third of the card wide; a name its pattern refuses is told the rule, never the example
        form = next(r for r in settings.rows() if r["key"] == "add-role")
        self.assertTrue(all(len(f.get("hint") or "") <= 16 for f in form["fields"]), form["fields"])
        name = next(f for f in form["fields"] if f["name"] == "name")
        self.assertIn("lowercase", name["rule"])
        self.assertNotIn("starts on the GPU", form["text"])
        used = next(r for r in settings.rows() if r["key"] == "usedfor-trivial")
        self.assertEqual(used["fields"][0]["lines"], 2)                   # its value shown whole, never cut

    def test_a_folded_cards_line_comes_from_its_rows_briefs(self):
        # the web app's review (2026-11-26): the power groups fold, each with one line of its state
        by = {r["key"]: r for r in settings.rows()}
        # today's spend on the Connected row: its Spend today row went to the cap's note (#1339)
        self.assertTrue(by["api-connected"]["brief"].endswith(" · today $0 of $5"), by["api-connected"]["brief"])
        self.assertRegex(by["optimize"]["brief"], r"^\d+ models?, (not measured|measured( .+)?|measuring)$")
        self.assertRegex(by["setup-size"]["brief"], r"^about \d+\.\dK tokens$")
        self.assertTrue(all(r["brief"] == "" for k, r in by.items() if k.startswith("size-")))
        self.assertTrue(by["api-connected"]["brief"])

    def test_what_your_agents_get_is_a_read_only_group_of_what_reaches_them(self):
        # #1295 P1: a global OpenCode skill reached every agent, shown nowhere
        home = Path(self.tmp.name) / "home"
        tw.write_skill(home / ".config" / "opencode" / "skills" / "team", "team", "Use when T.")
        tw.write_skill(home / ".claude" / "skills" / "mine", "mine", "Claude's.")
        os.environ["HOME"] = str(home)
        os.environ.pop("XDG_CONFIG_HOME", None)
        settings.drop()
        rows = [r for r in settings.rows() if r["group"] == "setup"]
        by = {r["key"]: r for r in rows}
        self.assertEqual({r["kind"] for r in rows if not r["key"].startswith("ocskill-")}, {"info"})
        # each global OpenCode skill has its toggle, on by default (#1463 P4)
        self.assertEqual((by["ocskill-team"]["kind"], by["ocskill-team"]["value"], by["ocskill-team"]["label"]),
                         ("choice", "on", "Skill team"))
        self.assertNotIn("ocskill-mine", by)                       # Claude's are denied already
        self.assertEqual(settings._argv(by["ocskill-team"], "off"), ["skill", "opencode", "team", "off"])
        self.assertEqual(settings.key_for(["skill", "opencode", "team", "off"]), ("ocskill-team", "off"))
        self.assertTrue(settings.apply("ocskill-team", "off")["ok"])
        self.assertEqual(settings.current("ocskill-team"), "off")
        self.assertEqual(json.loads(Path(os.environ["WB_COMMANDS"]).read_text())["denied_skills"], ["team"])
        self.assertTrue(settings.apply("ocskill-team", "on")["ok"])
        settings.drop()
        rows = [r for r in settings.rows() if r["group"] == "setup"]
        by = {r["key"]: r for r in rows}
        self.assertTrue(by["setup-instructions"]["text"].startswith("Instructions: the handbook "))
        self.assertIn("team 0.", by["setup-skills"]["text"])
        self.assertIn("and what Claude or OpenCode hands a task from the skill library (0)", by["setup-skills"]["text"])
        # short, and saying the driver itself still has them (the UX panel's spec, 2026-12-02: Studio lists them)
        self.assertRegex(by["setup-kept"]["text"],
                         r"^Kept from subagents: 1 skill\. (Claude|OpenCode|Claude or OpenCode) itself still has them \(Studio\)\.$")
        # the driver Studio names, never only the installed plugin's (the PR B review, 2026-12-02)
        from workbench import chat
        for listening, who in (("claude-code", "Claude"), ("opencode", "OpenCode")):
            with self.subTest(listening=listening), mock.patch.object(settings, "_opencode_path", return_value=True), \
                    mock.patch.object(chat, "driver_state", return_value={"driver": listening}):
                kept = {r["key"]: r for r in settings.setup_rows()}["setup-kept"]["text"]
                self.assertIn(f". {who} itself still has them", kept)
        self.assertRegex(by["setup-size"]["text"], r"^A task starts at about \d+\.\dK tokens with OpenCode's own")
        self.assertNotIn("setup-plugins", by)  # none: no row
        with self.assertRaises(ValueError):
            settings.apply("setup-skills", "x")
        (home / ".config" / "opencode" / "skills" / "team" / "SKILL.md").unlink()
        settings.drop()
        by = {r["key"]: r for r in settings.rows() if r["group"] == "setup"}
        self.assertEqual(by["setup-skills"]["text"], "Skills: what Claude or OpenCode hands a task from the skill library (0).")

    def test_the_driver_row_reads_claude_code_fixed_without_the_opencode_plugin_and_takes_any_id_with_it(self):
        # #1316: the OpenCode path's standing driver (routes.json `driver`, wb route driver),
        # each session's own /models by default; Claude Code's driver is Claude Code
        from workbench import ocplugin
        by = {r["key"]: r for r in settings.rows()}
        self.assertEqual((by["driver"]["kind"], by["driver"]["text"]), ("info", settings.DRIVER_CLAUDE))
        conf = Path(os.environ["WB_OPENCODE_CONFIG"])
        conf.write_text(json.dumps({**json.loads(conf.read_text()), "plugins": [str(ocplugin.DIR)]}))
        settings.drop()
        row = {r["key"]: r for r in settings.rows()}["driver"]
        self.assertEqual((row["kind"], row["group"], row["value"], row["other"]), ("choice", "shared", "session", True))
        values = [c["value"] for c in row["choices"]]
        self.assertEqual(values[0], "session")
        self.assertIn("deepseek/deepseek-flash", values)              # the catalog's
        self.assertIn("ollama/qwen3.8-27b", values)                   # discover()'s
        api = next(c for c in row["choices"] if c["value"] == "deepseek/deepseek-flash")
        self.assertIn("your code in it, goes to DeepSeek", api["says"])
        log = self.fake_wb()
        self.assertTrue(settings.apply("driver", "deepseek/deepseek-flash#high")["ok"])  # any id, a variant too
        self.assertEqual(json.loads(log.read_text().splitlines()[-1]), ["route", "driver", "deepseek/deepseek-flash#high"])
        with self.assertRaises(ValueError):
            settings.apply("driver", "--help")

    def test_each_choice_applied_runs_the_panes_wb_call(self):
        log = self.fake_wb()
        rows = settings.rows()
        with mock.patch.object(settings, "drop", lambda: None):  # the fake changes nothing: keep the read
            for row in rows:
                tries = [c["value"] for c in row.get("choices", [])] if row["kind"] in ("choice", "action") else \
                    [(5, "5"), ("off", "off"), (0.3, "0.3")] if row["kind"] == "number" else []
                for t in tries:
                    value, said = t if isinstance(t, tuple) else (t, t)
                    with self.subTest(key=row["key"], value=value):
                        got = settings.apply(row["key"], value)
                        self.assertTrue(got["ok"], got)
                        self.assertEqual(json.loads(log.read_text().splitlines()[-1]), expected(row["key"], said))
        self.assertGreater(len(log.read_text().splitlines()), 40)

    def test_a_role_changed_from_the_web_is_stamped_by_web(self):
        got = settings.apply("role-trivial", "api")
        self.assertTrue(got["ok"], got)
        self.assertTrue(got["said"].startswith("changed: trivial: GPU → API deepseek/deepseek-flash"), got)
        row = json.loads(self.routes.read_text())["roles"]["trivial"]
        self.assertEqual((row["via"], row["by"]), ("api", "web"))
        self.assertIn("web", routes.BY)
        self.assertEqual(next(r for r in settings.rows() if r["key"] == "role-trivial")["value"], "api")

    def test_a_change_applied_under_claude_code_still_writes_ungated(self):
        # the server may have been started from Claude's Bash: child_env scrubs what wb gates on,
        # so the user's click needs no route-ok.json, as at their own terminal
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_PID": str(os.getpid()),
                                          "CLAUDE_CODE_SESSION_ID": "s-1"}):
            env = settings.child_env()
            got = settings.apply("role-trivial", "api")
        self.assertEqual([k for k in ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_CODE_SESSION_ID") if k in env], [])
        self.assertEqual(env[settings.ACTOR], "web")
        self.assertTrue(got["ok"], got)
        self.assertFalse((store.home() / "route-ok.json").exists())
        self.assertEqual(json.loads(self.routes.read_text())["roles"]["trivial"]["by"], "web")

    def test_claude_setting_wb_actor_is_still_claude(self):
        # CLAUDECODE wins: WB_ACTOR=web under Claude Code is no yes. #1720 (2026-12-03): where Asking
        # first asks about roles (careful) the change still waits for the dialog; at the default it
        # goes, stamped Claude's, never the web's
        from workbench import cli, studio
        studio.set_ask_level("careful")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "WB_ACTOR": "web"}), \
                redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            cli.main(["route", "trivial", "api"])
        self.assertEqual(e.exception.code, 3)
        self.assertEqual(json.loads(self.routes.read_text())["roles"]["trivial"]["via"], "gpu")
        studio.set_ask_level("normal")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1", "WB_ACTOR": "web"}), redirect_stdout(io.StringIO()):
            cli.main(["route", "trivial", "api"])
        row = json.loads(self.routes.read_text())["roles"]["trivial"]
        self.assertEqual((row["via"], row["by"]), ("api", "claude"))

    def test_an_unknown_key_raises_key_error_and_a_value_off_the_choices_value_error(self):
        log = self.fake_wb()
        with self.assertRaises(KeyError):
            settings.apply("no-such-setting", "on")
        for key, value in (("busy", "sometimes"), ("splash", FREE_ID), ("workflows", 3), ("cap", -1), ("cap", "lots"),
                           ("api-trivial", "--day-usd=0"), ("api-trivial", "a b"), ("probe", True)):
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                settings.apply(key, value)
        self.assertFalse(log.exists())  # nothing ran for any of them

    def test_an_api_row_takes_a_free_id_and_leaves_it_to_wb_route(self):
        log = self.fake_wb()
        row = next(r for r in settings.rows() if r["key"] == "api-significant")
        self.assertNotIn(FREE_ID, [c["value"] for c in row["choices"]])
        self.assertTrue(settings.apply("api-significant", FREE_ID)["ok"])
        self.assertEqual(json.loads(log.read_text().splitlines()[-1]), ["route", "significant", "--api", FREE_ID])

    def test_wbs_refusal_is_not_ok_and_says_wbs_line(self):
        got = settings.apply("api-significant", FREE_ID)  # the real wb: not in the catalog
        self.assertFalse(got["ok"])
        self.assertEqual(got["said"], "wb: not in OpenCode's catalog: wb models lists the API models; OpenCode "
                         "lists a provider's models only once it holds its key, and it holds none for someprovider: "
                         "run `opencode auth login someprovider` in a terminal and add it, or check the id")  # #1529
        self.assertNotIn("api", json.loads(self.routes.read_text())["roles"].get("significant", {}))

    def test_a_server_with_no_opencode_on_its_path_keeps_the_good_catalog_and_sets_an_api_model(self):
        # #1342 (bar round 9): the web app's service ran on the manager's PATH, without OpenCode's
        # own install dir, so its read overwrote the terminal's hosted.json with "opencode not
        # found" and every API pick in Settings failed, said OpenCode isn't installed
        empty = Path(self.tmp.name) / "no-opencode"
        empty.mkdir()
        hosted = models.hosted_path()
        good = hosted.read_bytes()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):  # wb runs by its full path
            os.environ.pop("WB_OPENCODE_BIN")
            self.assertIn("deepseek/deepseek-flash", models.hosted_doc(fresh=True)["models"])
            self.assertEqual(hosted.read_bytes(), good)
            got = settings.apply("api-writing", "deepseek/deepseek-flash")
        self.assertTrue(got["ok"], got)
        self.assertEqual(json.loads(self.routes.read_text())["roles"]["writing"]["api"], "deepseek/deepseek-flash")
        self.assertEqual(hosted.read_bytes(), good)

    def test_with_no_catalog_read_the_api_group_says_why_not_connect(self):
        # #1342: with keys stored, a catalog OpenCode couldn't read said "No API provider
        # connected: /connect in OpenCode adds one", and the user connected again
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        empty = Path(self.tmp.name) / "no-opencode"
        empty.mkdir()
        models.hosted_path().unlink()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            os.environ.pop("WB_OPENCODE_BIN")
            models.hosted_doc(fresh=True)                       # no good one to keep: the error written
            note = next(r for r in settings.rows(fresh=True) if r["key"] == "api-none")
        self.assertEqual(note["text"], settings.CATALOG_FAILED.format(
            why="opencode not found (OpenCode isn't installed)"))

    def test_a_copilot_sign_in_or_an_exported_key_that_runs_counts_as_connected_one_that_cant_does_not(self):
        # #1191 and #1189, carried from the pane's Settings tab when 2.0 moved it here: only a
        # stored key or Ollama's login counted, so a Copilot sign-in or a key from $VAR, which run
        # tasks, read "No API provider connected" and offered no API model
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        r, _ = settings._read_json(["route", "--json"])
        for provs, connected in (
                ({"github-copilot": {"name": "GitHub Copilot", "key": "copilot", "why": "signed in to Copilot in OpenCode"}}, True),
                ({"deepseek": {"name": "DeepSeek", "key": "env", "why": "key from $DEEPSEEK_API_KEY", "runs": True}}, True),
                ({"deepseek": {"name": "DeepSeek", "key": "env", "why": "can't run: $DEEPSEEK_API_KEY isn't set"}}, False)):
            doc = {**r, "providers": provs}
            real = settings._read_json
            with mock.patch.object(settings, "_read_json", lambda argv: (doc, "") if argv == ["route", "--json"] else real(argv)):
                keys = {row["key"] for row in settings.rows(fresh=True)}
            self.assertEqual(("api-none" not in keys, "api-connected" in keys), (connected, connected), provs)

    def test_a_role_on_an_api_model_that_cant_run_says_why_in_its_row(self):
        # #1529 (2026-11-26): a role on Anthropic with no Anthropic key read "Complex coding runs on
        # anthropic/claude-haiku-5-5", and nothing on the page said it couldn't
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {}}))
        r, _ = settings._read_json(["route", "--json"])
        why = "not in OpenCode's catalog now: OpenCode lists a provider's models only once it holds its key"
        for status, says in (({"available": False, "resident": False, "why": why},
                              f"Can't run on claude-haiku-5-5: {why}."),  # by its catalog name
                             ({"available": True, "resident": True, "why": "API (Anthropic)"},
                              # the model named on its API choice, the provider here (the unslop pass, 2026-12-04)
                              "Runs through the API: your code goes to Anthropic.")):
            roles = {**r["roles"], "significant": {**r["roles"]["significant"], "via": "api",
                                                   "api": "anthropic/claude-haiku-5-5", "api_status": status}}
            doc = {**r, "roles": roles}
            real = settings._read_json
            with mock.patch.object(settings, "_read_json", lambda argv: (doc, "") if argv == ["route", "--json"] else real(argv)):
                row = next(x for x in settings.rows(fresh=True) if x["key"] == "role-significant")
            self.assertEqual(row["says"], says, status)
            # its fix is a terminal's: the page's Ask link hands it to the driver (the web app's review, 2026-11-26)
            self.assertEqual(bool(row.get("ask")), status["available"] is False, status)

    def test_turning_probe_on_without_probe_returns_the_note_for_claude(self):
        # #1279's addendum (the owner, 2026-11-24): the terminal helps set it up. #1720 (2026-12-03,
        # the nagcheck's settings-offer-wait-yes): the user turning it on is the ask, so at the
        # default the driver sets it up and says what it did in one line; no offer waiting on a yes
        empty = Path(self.tmp.name) / "no-probe"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):  # wb runs by its full path
            got = settings.apply("probe", "on")
            row = next(r for r in settings.rows() if r["key"] == "probe")
        self.assertTrue(got["ok"], got)
        self.assertIn("not set up", got["said"])
        self.assertTrue(got["help"].startswith("Subagent code navigation (the probe experiment) is on, but it can't "
                                               "work yet. wb says: probe: on, but not set up"), got["help"])
        # set up, said: never a second yes (#1720, the nagcheck, 2026-12-03)
        self.assertIn("set it up now, and say what you did in one line", got["help"])
        self.assertNotIn("without their yes", got["help"])
        self.assertEqual((row["value"], row["help"]), ("on", got["help"].replace(
            "; tasks already started keep theirs", "")))
        self.assertNotIn("help", settings.apply("probe", "off"))

    def test_the_probe_note_asks_first_only_when_asking_first_asks_before_installs(self):
        # #1720: "always ask: installs" in How you work (or the careful level) puts the yes back; the
        # same note at the default is test_turning_probe_on_without_probe_returns_the_note_for_claude's
        from workbench import studio
        empty = Path(self.tmp.name) / "no-probe"
        empty.mkdir()
        studio.studio_dir().mkdir(parents=True, exist_ok=True)
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            silent = settings.apply("probe", "on")["help"]
            settings.apply("probe", "off")
            studio.page_path().write_text("## Asking\n- always ask: installs\n")
            self.assertTrue(studio.asks("installs")[0])
            asked = settings.apply("probe", "on")["help"]
        self.assertNotIn("yes", silent)
        self.assertIn("yes", asked)


def menu_model(provider: str, name: str, mid: str, price=None) -> dict:
    """One of `wb models --json`'s `api` entries, as _api_stops reads it."""
    return {"id": f"{provider}/{mid}", "name": name, "provider": provider, "window": 163840,
            "provider_name": {"anthropic": "Anthropic", "deepinfra": "DeepInfra", "xai": "xAI"}[provider],
            **({"price": {"input": price[0], "output": price[1]}} if price else {})}


# #1617 (2026-11-27): the owner's 111 models showed as 12, DeepSeek then 11 of Anthropic's, as a cap
# of 12 filled the list by provider name: DeepInfra's others and every xAI model never showed
MENU = {"api": [*[menu_model("xai", f"Grok {n}", f"grok-{n}") for n in (4, 3, 2)],
                *[menu_model("deepinfra", f"Model {c}", f"m-{c}") for c in "fedcba"],
                menu_model("deepinfra", "DS", "ds", (0.1, 0.2)),
                *[menu_model("anthropic", f"Claude {c}", f"c-{c}") for c in "zyxwvu"]],
        "used": ["xai/grok-3", "gone/not-in-the-catalog"]}


class ApiMenu(unittest.TestCase):
    def test_an_api_row_lists_every_catalog_model_the_ones_in_use_first_then_a_group_per_provider_by_name_1617(self):
        stops = settings._api_stops("Complex coding", MENU, "deepinfra/ds", ["anthropic/c-x"])
        self.assertEqual(len(stops), len(MENU["api"]))  # every one: 16, past the old 12
        self.assertEqual(len({s[0] for s in stops}), len(stops))  # each once: the ones in use not again in their group
        groups = [g for i, (_, _, _, g) in enumerate(stops) if i == 0 or stops[i - 1][3] != g]
        self.assertEqual(groups, [settings.IN_USE, "Anthropic", "DeepInfra", "xAI"])  # each group once, in order
        self.assertEqual([s[0] for s in stops[:3]], ["deepinfra/ds", "anthropic/c-x", "xai/grok-3"])
        self.assertEqual([s[0] for s in stops if s[3] == "xAI"], ["xai/grok-2", "xai/grok-4"])  # by name
        self.assertEqual([s[0] for s in stops if s[3] == "DeepInfra"], [f"deepinfra/m-{c}" for c in "abcdef"])
        self.assertEqual(stops[0][1:3], ("DS · DeepInfra (160K) · $0.1/$0.2 per M",  # the option's text as before
                                        "On API, your code goes to DeepInfra."))  # the card's title names the role
        row = settings._choice("api-significant", "significant", "API model", stops, "deepinfra/ds", other=True)
        self.assertEqual(row["choices"][-1], {"value": "xai/grok-4", "label": "Grok 4 · xAI (160K)",
                                              "says": "On API, your code goes to xAI.",
                                              "group": "xAI"})
        self.assertNotIn("group", settings._choice("x", "shared", "X", [("a", "A", "says a")], "a")["choices"][0])

    def test_a_sandbox_roles_picker_offers_the_claude_subscription_and_a_coding_roles_never_does_1895(self):
        # the owner, 2026-12-07: Settings shows reality and is where a model is picked; the
        # subscription runs a profile's turns alone, so only a sandbox role is offered it
        from workbench import claude_code
        menu = {"api": [menu_model("anthropic", "Claude Sonnet 9", "claude-sonnet-9"), *MENU["api"]]}
        sub = "claude-code/claude-sonnet-9"
        with mock.patch.object(claude_code, "program", return_value="/usr/bin/claude"), \
                mock.patch.object(claude_code, "missing", return_value=""):
            offered = settings._api_stops("Mail", menu, "deepinfra/ds", [], True)
            self.assertEqual([s[0] for s in offered if s[3] == settings.SUBSCRIPTION], [sub])
            self.assertIn("anthropic/claude-sonnet-9", [s[0] for s in offered])  # the API's own stays
            self.assertNotIn(sub, [s[0] for s in settings._api_stops("Complex coding", menu, "deepinfra/ds", [])])
            [now] = [s for s in settings._api_stops("Mail", menu, sub, [], True) if s[0] == sub]
            self.assertEqual(now[1:], ("Claude Sonnet 9 · " + settings.SUBSCRIPTION,
                                       "Sandboxed agents only: on your Claude subscription, through Claude Code. "
                                       "Nothing goes on the API day cap.", settings.IN_USE))
        with mock.patch.object(claude_code, "program", return_value=None), \
                mock.patch.object(claude_code, "missing", return_value=claude_code.NOT_INSTALLED):
            self.assertNotIn(sub, [s[0] for s in settings._api_stops("Mail", menu, "deepinfra/ds", [], True)])
            [now] = [s for s in settings._api_stops("Mail", menu, sub, [], True) if s[0] == sub]
            self.assertIn("It can't run yet: " + claude_code.NOT_INSTALLED, now[2])  # set, it still shows, and why
        with mock.patch("workbench.profiles.listed", return_value=[
                mock.Mock(role="mail"), mock.Mock(role="significant"), mock.Mock(role=None)]):
            self.assertEqual(settings._sandbox_roles(), {"mail"})  # never wb's own roles, every coding task's

    def test_wb_settings_lists_an_api_rows_models_in_use_and_counts_the_rest_1617(self):
        # every model in the page's list is 4 rows x 111 lines in wb settings, Claude's to read
        stops = settings._api_stops("Complex coding", MENU, "deepinfra/ds", [])
        row = settings._choice("api-significant", "significant", "API model", stops, "deepinfra/ds", other=True)
        lines = cli.settings_lines([row])
        self.assertEqual(lines[1:5], ["  api-significant: API model: deepinfra/ds",
                                      "    * deepinfra/ds: DS · DeepInfra (160K) · $0.1/$0.2 per M",
                                      "      xai/grok-3: Grok 3 · xAI (160K)",
                                      "      or any of the 14 other API models' exact provider/model id (wb models lists them)"])
        # a value outside In use keeps its `*` line, and leaves the count (#1617's review, 2026-11-27)
        lines = cli.settings_lines([{**row, "value": "xai/grok-4"}])
        self.assertIn("    * xai/grok-4: Grok 4 · xAI (160K)", lines)
        self.assertIn("      or any of the 13 other API models' exact provider/model id (wb models lists them)", lines)

    def test_the_driver_rows_api_pin_and_the_roles_api_models_lead_its_list_and_wb_settings_marks_the_pin_1617(self):
        # #1617's review (2026-11-27): the driver's list passed no model of its own, so a pin sank into
        # its provider's group and wb settings, which lists only In use, printed no `*` line for it
        r = {"driver": "anthropic/c-v", "roles": {"significant": {"api": "deepinfra/ds"}, "trivial": {}}}
        with mock.patch.object(settings, "_opencode_path", lambda: True):
            row = settings._driver_row(r, {**MENU, "gpu": [{"id": "gpu/a", "label": "A"}]})
        lead = [(c["value"], c.get("group")) for c in row["choices"][:5]]
        self.assertEqual(lead, [("session", None), ("gpu/a", "GPU"), ("anthropic/c-v", settings.IN_USE),
                                ("deepinfra/ds", settings.IN_USE), ("xai/grok-3", settings.IN_USE)])
        self.assertIn("    * anthropic/c-v: Claude v · Anthropic (160K)", cli.settings_lines([row]))


class Theme(Rows):
    """The web app's theme (#1719, the owner, 2026-12-03): OpenCode dark by default, Claude light
    and Claude dark in Settings, one choice for every device in chat.json `theme`."""

    def conf(self) -> Path:
        return Path(os.environ["WB_CHAT_CONFIG"])

    def test_the_theme_row_is_opencode_dark_by_default_and_a_choice_writes_chat_json_by_web_1719(self):
        row = {r["key"]: r for r in settings.rows()}["theme"]
        self.assertEqual((row["group"], row["kind"], row["label"], row["value"]), ("web", "choice", "Theme", "opencode-dark"))
        self.assertEqual([c["value"] for c in row["choices"]], ["opencode-dark", "claude-light", "claude-dark"])
        self.assertEqual(row["choices"][0]["label"], "OpenCode dark (default)")
        self.conf().write_text(json.dumps({"hosts": ["box.example.org"], "upload_mb": 10}))
        got = settings.apply("theme", "claude-light")              # the web app's click: its real wb child
        self.assertTrue(got["ok"], got)
        self.assertEqual(json.loads(self.conf().read_text()),       # the file's other keys kept
                         {"hosts": ["box.example.org"], "upload_mb": 10, "theme": "claude-light"})
        self.assertEqual(next(r for r in settings.rows(fresh=True) if r["key"] == "theme")["value"], "claude-light")
        from workbench import chat
        change = json.loads(chat.changes_path().read_text().splitlines()[-1])
        self.assertEqual({k: change[k] for k in ("key", "from", "to", "by")},
                         {"key": "theme", "from": "opencode-dark", "to": "claude-light", "by": "web"})
        self.assertEqual(chat.settings_rev()["key"], "theme")      # an open page hears of it
        with self.assertRaises(ValueError):
            settings.apply("theme", "solarized")                    # nothing runs for a value it doesn't take
        self.assertEqual(json.loads(self.conf().read_text())["theme"], "claude-light")

    def test_an_unknown_or_missing_theme_reads_as_opencode_dark_and_wb_chat_theme_refuses_one_1719(self):
        from workbench import chat
        self.assertEqual((chat.theme(), tw.run_wb("chat", "theme").strip()),
                         ("opencode-dark", "web app theme: OpenCode dark (default)"))
        for raw in ({"theme": "solarized"}, {"theme": 3}, ["claude-dark"]):
            with self.subTest(raw=raw):
                self.conf().write_text(json.dumps(raw))
                self.assertEqual(chat.theme(), "opencode-dark")
                settings.drop()
                self.assertEqual(next(r for r in settings.rows() if r["key"] == "theme")["value"], "opencode-dark")
        self.conf().write_text("{}")
        self.assertEqual(tw.run_wb("chat", "theme", "claude-dark").strip(), "web app theme: Claude dark")
        self.assertEqual(json.loads(self.conf().read_text()), {"theme": "claude-dark"})
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as e:
            tw.run_wb("chat", "theme", "solarized")
        self.assertNotEqual(e.exception.code, 0)
        self.assertIn("opencode-dark, claude-light, claude-dark", err.getvalue())
        self.assertEqual(chat.theme(), "claude-dark")               # kept as it was
        self.conf().write_text("[1]")                               # not an object: never written over
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            tw.run_wb("chat", "theme", "claude-light")
        self.assertEqual(self.conf().read_text(), "[1]")
        # a hand-edit that doesn't parse: never written over, its hosts kept (#1719 review, 2026-12-03)
        broken = '{"hosts": ["box.example.org"], "upload_mb": 10,}'
        self.conf().write_text(broken)
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            tw.run_wb("chat", "theme", "claude-light")
        self.assertEqual(self.conf().read_text(), broken)
        self.assertFalse(settings.apply("theme", "claude-light")["ok"])  # the web app's click too
        self.assertEqual(self.conf().read_text(), broken)


class Language(Rows):
    """The web app's language (docs/translations.md, 2026-12-03): Auto by default, then English and
    each language with a catalog, each in its own name; one choice for every device, chat.json `lang`.
    None ships (the owner, 2026-12-04: the groundwork alone), and with none there is no row."""

    def setUp(self):
        super().setUp()
        # whatever languages ship (a pull request's): these tests' catalogs are their own (the
        # 2026-12-04 review)
        from workbench import chat
        old = chat.I18N
        chat.I18N = Path(self.tmp.name) / "shipped-none"
        self.addCleanup(setattr, chat, "I18N", old)

    def conf(self) -> Path:
        return Path(os.environ["WB_CHAT_CONFIG"])

    def test_with_no_catalog_there_is_no_language_row_and_nothing_to_set(self):
        self.assertNotIn("lang", [r["key"] for r in settings.rows()])
        with self.assertRaises(KeyError):
            settings.apply("lang", "auto")

    def test_the_language_row_offers_auto_english_and_each_catalogs_language_and_a_choice_writes_chat_json(self):
        from workbench import chat
        cats = self.conf().parent / "i18n"
        cats.mkdir()
        for code in ("uk", "de"):
            (cats / f"{code}.json").write_text("{}")
        settings.drop()
        row = {r["key"]: r for r in settings.rows()}["lang"]
        self.assertEqual((row["group"], row["kind"], row["label"], row["value"]), ("web", "choice", "Language", "auto"))
        self.assertEqual([(c["value"], c["label"]) for c in row["choices"]],
                         [("auto", "Auto (default)"), ("en", "English"), ("de", "Deutsch"), ("uk", "Українська")])
        self.conf().write_text(json.dumps({"theme": "claude-light"}))
        got = settings.apply("lang", "uk")                          # the web app's click: its real wb child
        self.assertTrue(got["ok"], got)
        self.assertEqual(json.loads(self.conf().read_text()), {"theme": "claude-light", "lang": "uk"})
        self.assertEqual(chat.lang(), "uk")
        change = json.loads(chat.changes_path().read_text().splitlines()[-1])
        self.assertEqual({k: change[k] for k in ("key", "from", "to", "by")},
                         {"key": "lang", "from": "auto", "to": "uk", "by": "web"})
        with self.assertRaises(ValueError):
            settings.apply("lang", "fr")                            # no catalog: not a choice
        self.assertEqual(chat.lang(), "uk")


class RunRows(Rows):
    """The workflows group (#1278's S12): a row per run not closed, with its Stop and its Summary."""

    def make_run(self, name, phase, **status):
        from workbench import runs
        d = runs.run_dir(name)
        d.mkdir(parents=True)
        store.write_json(d / "run.json", {"name": name, "flow_name": "audit", "flow": runs.load_flow("audit"),
                                          "params": {"areas": ["a.py"]}, "created": time.time()})
        runs.Run(name).set_status(phase=phase, why=status.pop("why", ""), **status)

    def test_each_run_not_closed_has_its_row_with_stop_while_open_and_its_summary(self):
        self.make_run("night", "running", stages={"find": {"done": 1, "running": 2, "null": 0}}, spent_usd=0.25, budget_usd=2.0)
        self.make_run("held", "paused", why="paused at the day cap")
        self.make_run("ended", "review")
        self.make_run("gone", "closed")
        by = {r["key"]: r for r in settings.rows()}
        self.assertNotIn("run-gone", by)
        night = by["run-night"]
        self.assertEqual((night["group"], night["kind"], night["label"]), ("workflows", "action", "Run night"))
        self.assertEqual(night["text"], "flow audit · running (no driver) · find: 1 done, 2 running · $0.25 of $2.00")
        self.assertEqual([c["value"] for c in night["choices"]], ["stop", "summary"])
        self.assertTrue(by["run-held"]["text"].endswith(". paused at the day cap"), by["run-held"]["text"])
        self.assertEqual([c["value"] for c in by["run-ended"]["choices"]], ["summary"])  # at review: nothing to stop
        self.assertEqual(by["workflows"]["group"], "workflows")                          # deepmode beside them
        self.assertIn("audit", by["flows"]["text"])
        log = self.fake_wb()
        with mock.patch.object(settings, "drop", lambda: None):
            self.assertTrue(settings.apply("run-night", "stop")["ok"])
            self.assertTrue(settings.apply("run-night", "summary")["ok"])
            with self.assertRaises(ValueError):
                settings.apply("run-ended", "stop")
        self.assertEqual([json.loads(x) for x in log.read_text().splitlines()],
                         [["run", "stop", "night"], ["run", "report", "night"]])

    def test_customize_lists_the_users_own_cards_and_flows_with_a_diff_and_a_reset_for_a_shipped_ones_copy_1463(self):
        # #1463 P6: what the user changed, read on the phone; Reset keeps theirs as a .bak
        from workbench import cards, chat, runs
        tmp = Path(self.tmp.name)
        with mock.patch.dict(os.environ, {"WB_ROLES": str(tmp / "roles"), "WB_FLOWS": str(tmp / "flows")}):
            tw.run_wb("card", "copy", "find")
            mine = tmp / "roles" / "find.md"
            mine.write_text(mine.read_text() + "- Also read the tests.\n")
            (tmp / "flows").mkdir()
            (tmp / "flows" / "night.json").write_text(json.dumps({**runs.load_flow("audit"), "name": "night"}))
            by = {r["key"]: r for r in settings.rows(fresh=True)}
            find = by["mine-card-find"]
            self.assertEqual((find["group"], find["kind"], find["label"]), ("workflows", "action", "Card find"))
            self.assertTrue(find["text"].startswith("Yours, shadows shipped: "), find["text"])
            self.assertEqual([c["value"] for c in find["choices"]], ["diff", "reset"])
            self.assertTrue(find["ask"].startswith(f"Help me change my card find ({mine})"))
            night = by["mine-flow-night"]
            self.assertEqual((night["kind"], night["text"].split(":")[0]), ("info", "Your own"))
            self.assertEqual(settings._argv(find, "diff"), ["card", "diff", "find"])
            self.assertEqual(settings.key_for(["flow", "reset", "night"]), ("mine-flow-night", "reset"))
            self.assertEqual(settings.label_of("mine-flow-night"), "Flow night")
            got = settings.apply("mine-card-find", "diff")
            self.assertTrue(got["ok"], got)
            self.assertEqual(got["said"], "find: 1 line(s) changed from the shipped one")
            self.assertIn("+- Also read the tests.", got["detail"])
            self.assertNotIn("from: ", got["detail"])
            self.assertIsNone(settings.record(find, "mine-card-find", "diff", got, "web"))
            self.assertTrue(settings.apply("mine-card-find", "reset")["ok"])
            self.assertFalse(mine.exists())
            self.assertTrue((tmp / "roles" / "find.md.bak").is_file())
            self.assertEqual(cards.load("find").path, cards.SHIPPED / "find.md")
            self.assertNotIn("mine-card-find", [r["key"] for r in settings.rows(fresh=True)])
            self.assertFalse(chat.changes_path().exists())
            with self.assertRaises(SystemExit), redirect_stderr(io.StringIO()):
                tw.run_wb("flow", "diff", "night")                    # nothing shipped by its name

    def test_the_web_apps_stop_and_summary_run_wb_and_neither_is_recorded_as_a_change(self):
        from workbench import chat, runs
        self.make_run("night", "running")
        before = next(r for r in settings.rows() if r["key"] == "run-night")
        got = settings.apply("run-night", "summary")
        self.assertTrue(got["ok"], got)
        self.assertTrue(got["detail"].startswith("run night · flow audit · running"), got)
        self.assertEqual(got["said"], got["detail"].splitlines()[0])
        got = settings.apply("run-night", "stop")
        self.assertTrue(got["ok"], got)
        self.assertNotIn("detail", got)
        self.assertEqual(runs.Run("night").status["why"], runs.WEB_STOP)       # wb ran as the web's
        self.assertEqual([r["kind"] for r in store.notices(runs=True)], ["run_stopped"])
        self.assertIsNone(settings.record(before, "run-night", "stop", got, "web"))
        self.assertFalse(chat.changes_path().exists())
        self.assertEqual([c["value"] for c in next(r for r in settings.rows() if r["key"] == "run-night")["choices"]],
                         ["summary"])


class LearnedRoles(Rows):
    """Roles that grow with use (#1733): a change the orchestrator made on its own is said on the
    role's card in Settings, the source of truth, with its Undo there, not only in `wb route`'s text
    (the review of #1733: a learned role looked exactly like one the user set, with only Remove)."""

    def learned(self) -> None:
        doc = json.loads(self.routes.read_text())
        doc["roles"]["trivial"] = {"via": "api", "api": "deepseek/deepseek-flash", "learned": {
            "ts": time.time(), "why": "accepted 4/4 vs 1/4 on trivial", "was": {"via": "gpu"}, "added": False}}
        doc["roles"]["sprite-edit"] = {"via": "gpu", "custom": True, "label": "Sprite edits", "about": "editing sprites",
                                       "learned": {"ts": time.time(), "why": "3 sprite-edit jobs since 12-01",
                                                   "was": None, "added": True}}
        self.routes.write_text(json.dumps(doc))

    def test_a_learned_change_is_said_on_its_roles_card_with_an_undo_and_a_role_the_user_set_has_none(self):
        self.learned()
        by = {r["key"]: r for r in settings.rows(fresh=True)}
        day = time.strftime("%m-%d")
        undo = by["undo-trivial"]
        self.assertEqual((undo["group"], undo["kind"], undo.get("more")), ("trivial", "action", None))  # on the card
        self.assertEqual(undo["text"], f"Learned {day}: the orchestrator agent changed this role's model, on this evidence: "
                                       "accepted 4/4 vs 1/4 on trivial.")
        self.assertEqual([c["value"] for c in undo["choices"]], ["undo"])
        self.assertEqual(undo["label"], "Undo Trivial coding's learned change")
        self.assertIn("the orchestrator agent added this role", by["undo-sprite-edit"]["text"])
        self.assertTrue(by["undo-sprite-edit"]["choices"][0]["says"].startswith("Removes the role"))
        self.assertNotIn("undo-significant", by)                       # the user's own: as it always was
        self.assertNotIn("undo-writing", by)
        self.assertEqual(settings._argv(undo, "undo"), ["route", "undo", "trivial"])
        self.assertEqual(settings.key_for(["route", "undo", "trivial"]), ("undo-trivial", "undo"))
        self.assertEqual(settings.key_for(["route", "undo", "trivial", "--said", "undo that"]), ("undo-trivial", "undo"))
        self.assertIsNone(settings.key_for(["route", "undo", "trivial", "--dry-run"]))
        self.assertEqual(settings.current("undo-trivial"), "learned")

    def test_settings_undo_puts_the_row_back_writes_the_users_line_undone_in_settings_and_logs_it(self):
        from workbench import studio
        self.learned()
        got = settings.apply("undo-trivial", "undo")
        self.assertTrue(got["ok"], got)
        row = routes.read()["roles"]["trivial"]
        self.assertEqual((row["via"], row.get("learned")), ("gpu", None))
        self.assertIn(f"- role trivial: GPU (the router picks) ({time.strftime('%Y-%m-%d')}: undone in Settings)",
                      studio.page()[0])
        self.assertEqual(settings.current("undo-trivial"), "undone")
        self.assertNotIn("undo-trivial", {r["key"] for r in settings.rows(fresh=True)})
        from workbench import chat
        logged = [json.loads(ln) for ln in chat.changes_path().read_text().splitlines()]
        self.assertEqual([(c["key"], c["from"], c["to"], c["by"]) for c in logged],
                         [("undo-trivial", "learned", "undone", "web")])
        # an added role's undo removes it, and How you work says no role for it
        self.assertTrue(settings.apply("undo-sprite-edit", "undo")["ok"])
        self.assertNotIn("sprite-edit", routes.read()["roles"])
        self.assertIn(f"- no role: sprite-edit ({time.strftime('%Y-%m-%d')}: undone in Settings)", studio.page()[0])


    def test_a_drivers_settings_set_of_busy_or_an_undo_passes_the_users_words_and_is_refused_without_them(self):
        # #1733's second review: busy and undo-<role> became wb route busy|undo, which a model's call
        # runs only on the user's words, and wb settings set had no way to pass them, so the user's
        # own ask ("don't make me wait for the GPU") exited 3 and busy stayed wait
        from workbench import studio
        self.learned()
        claude = mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_PID": str(os.getpid()),
                                              "CLAUDE_CODE_SESSION_ID": "s-1"})
        for key, value in (("busy", "api"), ("undo-trivial", "undo")):
            err = io.StringIO()
            with claude, redirect_stderr(err), self.assertRaises(SystemExit) as e:
                tw.run_wb("settings", "set", key, value)
            self.assertEqual(e.exception.code, 2, key)
            self.assertIn(f"wb settings set {key} {value} --said", err.getvalue())
        self.assertEqual(routes.read().get("busy", "wait"), "wait")              # nothing ran
        with claude:
            out = tw.run_wb("settings", "set", "busy", "api", "--said", "don't make me wait for the GPU")
        self.assertEqual(routes.read()["busy"], "api", out)
        self.assertIn("- GPU busy: api", studio.page()[0])
        self.assertIn("don't make me wait for the GPU", studio.page()[0])
        with claude:
            tw.run_wb("settings", "set", "undo-trivial", "undo", "--said", "undo that")
        self.assertIsNone(routes.read()["roles"]["trivial"].get("learned"))
        self.assertIn("- role trivial: GPU (the router picks)", studio.page()[0])
        # the words go to the row's own wb route, in the dry run too, and only where it writes the user's line
        self.assertEqual(settings.with_said(["route", "busy", "api"], "w"), ["route", "busy", "api", "--said", "w"])
        self.assertEqual(settings.with_said(["route", "busy", "api"], None), ["route", "busy", "api"])
        for argv in (["route", "cap", "5"], ["route", "all", "gpu"], ["coding", "ask"]):
            with self.assertRaises(ValueError):
                settings.with_said(argv, "w")
        err = io.StringIO()
        with claude, redirect_stderr(err), self.assertRaises(SystemExit) as e:
            tw.run_wb("settings", "set", "coding", "ask", "--said", "ask me")
        self.assertEqual(e.exception.code, 2)


class ClaudeSets(Rows):
    """wb settings (#1287): Claude explains the rows and, when the user asks for it in the
    conversation, changes one through settings.apply, as the web app does; the owner, 2026-11-24:
    "We trust Claude", so only what wb route already gates waits for the mod's dialog."""

    def claude(self):
        return mock.patch.dict(os.environ, {"CLAUDECODE": "1", "CLAUDE_PID": str(os.getpid()),
                                            "CLAUDE_CODE_SESSION_ID": "s-1"})

    def changes(self) -> list[dict]:
        from workbench import chat
        p = chat.changes_path()
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    def refused(self, *argv) -> tuple[int, str]:
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit) as e:
            tw.run_wb(*argv)
        return e.exception.code, err.getvalue()

    def test_wb_settings_lists_every_row_with_its_choices_the_current_one_marked(self):
        out = tw.run_wb("settings")
        rows = settings.rows()
        lines = out.splitlines()
        for r in rows:
            with self.subTest(key=r["key"]):
                if r["kind"] == "note":
                    self.assertIn(f"  {r['text']}", lines)
                    continue
                self.assertTrue(any(ln.startswith(f"  {r['key']}") for ln in lines), r["key"])
                # an API row's models past those in use are counted, not listed (#1617)
                rest = [c for c in r.get("choices") or [] if r.get("other") and c["value"] != r["value"]
                        and c.get("group") not in (None, settings.IN_USE, "GPU")]
                # a form's one button is its fields' submit, not a value to list (#1625)
                for c in (r.get("choices") or []) if r["kind"] != "form" else []:
                    mark = "*" if r["kind"] == "choice" and c["value"] == r["value"] else " "
                    says = "" if r.get("other") else f". {c['says']}"
                    (self.assertNotIn if c in rest else self.assertIn)(f"    {mark} {c['value']}: {c['label']}{says}", lines)
                if rest:
                    self.assertIn(f"      or any of the {len(rest)} other API models' exact provider/model id "
                                  "(wb models lists them)", lines)
        self.assertIn("  coding: Orchestrator coding: decide", lines)
        self.assertIn("  cap: API day cap: $5. API tasks stop for the day at $5. Takes a number, or off.", lines)
        # #1720 (the nagcheck's settings-change-needs-ask-and-yes): the user's ask is the yes
        self.assertTrue(lines[-1].startswith("wb settings set <key> <value> changes one"), lines[-1])
        self.assertNotIn("yes", lines[-1])
        self.assertEqual(json.loads(tw.run_wb("settings", "--json")), rows)

    def test_the_day_cap_row_sits_in_the_api_card_and_says_when_it_is_off_1624(self):
        # #1624 (the owner, 2026-11-27): "I dont see anything about spend caps in the settings":
        # it was in Agents and roles; and off, with a role on API, is the user's to choose
        cap = next(r for r in settings.rows() if r["key"] == "cap")
        self.assertEqual((cap["group"], cap["kind"], cap["value"]), ("api", "number", 5.0))
        self.assertTrue(cap["says"].startswith("API tasks stop for the day at $5."), cap["says"])
        doc = json.loads(self.routes.read_text())
        self.routes.write_text(json.dumps({**doc, "day_usd": None, "no_cap": True}))
        cap = next(r for r in settings.rows(fresh=True) if r["key"] == "cap")
        self.assertEqual(cap["value"], None)
        self.assertTrue(cap["says"].startswith("Off: API tasks have no daily limit"), cap["says"])
        self.routes.write_text(json.dumps({**doc, "day_usd": None}))
        self.assertIn("None yet: the first API role sets $5",
                      next(r for r in settings.rows(fresh=True) if r["key"] == "cap")["says"])

    def test_wb_settings_set_applies_the_change_and_records_it_by_claude(self):
        from workbench import cli
        with self.claude():
            out = tw.run_wb("settings", "set", "coding", "ask")
        self.assertEqual(cli.coding_mode(), "ask")
        # its driver by name (under Claude Code's Bash: Claude), never Claude by default (2026-12-02)
        self.assertEqual(out, "Orchestrator coding: Ask me first. Claude asks you in a dialog before it edits code in a task.\n")
        [row] = self.changes()
        self.assertEqual({k: row[k] for k in ("key", "label", "from", "to", "said", "by")},
                         {"key": "coding", "label": "Orchestrator coding", "from": "decide", "to": "ask",
                          "said": out.strip(), "by": "claude"})
        self.assertNotIn("help", row)

    def test_a_role_moved_to_api_by_claude_waits_for_the_mods_dialog_where_asking_first_asks(self):
        tw.ask_first("roles")                  # the default level says it instead (#1720): its test, below
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "significant": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))
        with self.claude():
            code, err = self.refused("settings", "set", "role-significant", "api")
            self.assertEqual(code, 3)
            self.assertIn("only through the workbench mod's dialog", err)
            self.assertEqual(json.loads(self.routes.read_text())["roles"]["significant"]["via"], "gpu")
            self.assertEqual(self.changes(), [])
            # the mod's dialog: the dry run's line, and on Allow its approval in route-ok.json
            q = json.loads(tw.run_wb("settings", "set", "--dry-run", "--json", "role-significant", "api"))
            self.assertTrue(q["gate"], q)
            self.assertTrue(q["change"].startswith("significant: GPU → API deepseek/deepseek-flash"), q)
            self.assertEqual(q["approval"], {"argv": ["route", "significant", "api"], "change": q["change"]})
            (store.home() / routes.ROUTE_OK).write_text(json.dumps({**q["approval"], "at": time.time()}))
            out = tw.run_wb("settings", "set", "role-significant", "api")
        self.assertTrue(out.startswith("changed: significant: GPU → API deepseek/deepseek-flash"), out)
        row = json.loads(self.routes.read_text())["roles"]["significant"]
        self.assertEqual((row["via"], row["by"]), ("api", "dialog"))
        self.assertFalse((store.home() / routes.ROUTE_OK).exists())  # one-shot
        self.assertEqual([(c["key"], c["from"], c["to"], c["by"]) for c in self.changes()],
                         [("role-significant", "gpu", "api", "claude")])

    def test_at_the_default_level_claude_moves_a_role_to_api_said_with_no_dialog(self):
        # #1720 (the nagcheck, 2026-12-03): every role move asked the user twice, once in the
        # conversation and once in the dialog; at the default level Asking first doesn't ask about
        # roles or spend: Claude changes it and says so, the dry run tells the mod no dialog
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "significant": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))
        with self.claude():
            q = json.loads(tw.run_wb("settings", "set", "--dry-run", "--json", "role-significant", "api"))
            self.assertFalse(q["gate"], q)
            self.assertEqual(q["topics"], ["roles", "spend"], q)
            self.assertNotIn("approval", q)
            out = tw.run_wb("settings", "set", "role-significant", "api")
        self.assertTrue(out.startswith("changed: significant: GPU → API deepseek/deepseek-flash"), out)
        self.assertEqual(json.loads(self.routes.read_text())["roles"]["significant"]["via"], "api")
        self.assertFalse((store.home() / routes.ROUTE_OK).exists())
        # an agent's call never has the user's authority, at any level
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "significant": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))
        with mock.patch.dict(os.environ, {"WB_TASK": "t-agent"}):
            code, err = self.refused("settings", "set", "role-significant", "api")
        self.assertEqual(code, 3, err)
        self.assertEqual(json.loads(self.routes.read_text())["roles"]["significant"]["via"], "gpu")

    def test_a_change_wb_route_doesnt_gate_needs_no_dialog(self):
        with self.claude():
            for argv in (("coding", "ask"), ("splash", "off")):
                self.assertEqual(json.loads(tw.run_wb("settings", "set", "--dry-run", *argv)),
                                 {"change": "", "gate": False})
            q = json.loads(tw.run_wb("settings", "set", "--dry-run", "--json", "gpu-trivial", "auto"))
        self.assertFalse(q["gate"], q)
        self.assertEqual(self.changes(), [])  # a dry run writes nothing

    def test_probe_turned_on_without_probe_prints_the_help_note(self):
        empty = Path(self.tmp.name) / "no-probe"
        empty.mkdir()
        with self.claude(), mock.patch.dict(os.environ, {"PATH": str(empty)}):
            out = tw.run_wb("settings", "set", "probe", "on")
        said, _, note = out.partition("\n")
        self.assertTrue(said.startswith("probe: on, but not set up"), out)
        self.assertTrue(note.startswith("Subagent code navigation (the probe experiment) is on, but it can't work yet."), out)
        self.assertIn("set it up now, and say what you did in one line", note)
        self.assertNotIn("without their yes", note)  # #1720: set up, said in one line
        [row] = self.changes()
        self.assertEqual((row["key"], row["to"], row["by"], row["help"]), ("probe", "on", "claude", note.strip()))

    def test_an_unknown_key_or_a_value_off_its_choices_exits_2_and_runs_nothing(self):
        log = self.fake_wb()
        with self.claude():
            code, err = self.refused("settings", "set", "no-such", "on")
            self.assertEqual((code, err), (2, "wb: no setting 'no-such': wb settings lists them\n"))
            code, err = self.refused("settings", "set", "busy", "sometimes")
            self.assertEqual(code, 2)
            self.assertIn("isn't one of busy's choices", err)
            self.assertEqual(self.refused("settings", "set", "busy")[0], 2)
        self.assertFalse(log.exists())
        self.assertEqual(self.changes(), [])

    def test_an_agents_shell_cant_run_wb_settings(self):
        # #1287: the agent's shell is deny by default and wb isn't on its list
        from workbench import context
        task = store.Task("t-settings")
        task.dir.mkdir(parents=True)
        (task.dir / "task.json").write_text(json.dumps({"name": "t-settings", "repo": str(self.repo)}))
        rules = [*context.shell_rules(task), *({"action": "shell", "resource": r, "effect": "deny"}
                                                for r in context.denied_shell())]
        for cmd in ("wb settings set coding ask", "wb settings", "wb settings set role-trivial api"):
            self.assertEqual(tw.Permission.verdict(rules, cmd), "deny", cmd)


class OneWriter(Rows):
    """Every Settings write logged in one place (#1355): cli.main, around a row's own wb command
    line, whoever runs it (the web app's child, Claude's `wb settings set` child, an OpenCode
    driver's shell, the user's terminal), once, `by` settings.actor()."""

    def changes(self) -> list[dict]:
        from workbench import chat
        p = chat.changes_path()
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    def test_every_rows_own_command_line_reads_back_as_its_key_and_value(self):
        rows = [r for r in settings.rows() if r["kind"] not in ("info", "note", *settings.STUDIO_READ_ONLY)]
        self.assertGreater(len(rows), 15)
        for r in rows:
            if r["kind"] in ("form", "page"):  # its value is its fields as JSON: ..._agents_and_roles_adds_one_1625
                continue
            if r["kind"] == "asking":  # Asking first's card: a topic's toggle, {topic, mode, base} as JSON (#1720)
                for mode in ("never", "always", "default"):
                    with self.subTest(key=r["key"], mode=mode):
                        self.assertEqual(settings.key_for(["studio", "ask", "github", mode, "--base", "v"]),
                                         ("studio.ask-github", mode))
                continue
            if r["key"] in (settings.STUDIO_DROP, settings.STUDIO_USER_DROP):  # a note dropped: no setting, never logged (StudioRows)
                continue
            values = ["6"] if r["kind"] == "number" else [c["value"] for c in r["choices"]]
            for v in values:
                with self.subTest(key=r["key"], value=v):
                    self.assertEqual(settings.key_for(settings._argv(r, v)), (r["key"], v))
        # the rows a test's machine may lack: a model's tasks, an engine, the OpenCode driver
        self.assertEqual(settings.key_for(["model", "sizes", "local/m", "trivial"]), ("size-local/m", "trivial"))
        self.assertEqual(settings.key_for(["model", "sizes", "local/m"]), ("size-local/m", "all"))
        self.assertEqual(settings.key_for(["image", "--default", "comfy"]), ("media-image", "comfy"))
        with mock.patch.object(settings, "_audio_kind", return_value="music"):
            self.assertEqual(settings.key_for(["audio", "--default", "ace"]), ("media-music", "ace"))
        self.assertEqual(settings.key_for(["route", "driver", "ollama/x#high"]), ("driver", "ollama/x#high"))
        self.assertEqual(settings.key_for(["route", "trivial", "--api=deepseek/x"]), ("api-trivial", "deepseek/x"))

    def test_optimizes_button_is_logged_as_pressed_and_never_as_off_to_start(self):
        # the web app's review (2026-11-26): Recent changes said "Optimize: off → start", a value that never was
        got = settings.logged("optimize", "start", "off", "optimize: measuring")
        self.assertEqual((got["key"], got["from"], got["to"]), ("optimize", None, "start"))
        self.assertEqual([c["key"] for c in self.changes()], ["optimize"])
        tw.run_wb("coding", "ask")                                    # a setting's own change too
        self.assertEqual([c["key"] for c in self.changes()], ["optimize", "coding"])

    def test_a_read_a_dry_run_or_a_combined_line_is_no_rows_write(self):
        for argv in (["route"], ["route", "--json"], ["route", "--dry-run", "cap", "5"], ["route", "trivial"],
                     ["route", "significant", "api", "--api", "x", "--thinking", "on"], ["route", "trivial", "fallback"],
                     ["coding"], ["settings", "set", "coding", "ask"], ["optimize", "start", "--if-due"],
                     ["chat", "log"], ["chat", "url"], ["server", "url"], ["server", "restart", "--delay", "3"],
                     ["experiment"], ["model", "sizes", "m", "--x"],
                     ["experiment", "probe", "--json"], ["image", "--default", "--list"]):
            with self.subTest(argv=argv):
                self.assertIsNone(settings.key_for(argv))

    def test_a_change_at_the_terminal_logs_once_by_the_terminal_with_wbs_line_and_a_no_op_logs_nothing(self):
        from workbench import chat, cli
        out = tw.run_wb("coding", "ask")
        self.assertEqual(cli.coding_mode(), "ask")
        [row] = self.changes()
        self.assertEqual({k: row[k] for k in ("key", "label", "from", "to", "said", "by")},
                         {"key": "coding", "label": "Orchestrator coding", "from": "decide", "to": "ask",
                          "said": out.strip(), "by": "terminal"})
        self.assertEqual(chat.settings_rev()["key"], "coding")  # an open page redraws
        tw.run_wb("coding", "ask")
        self.assertEqual(len(self.changes()), 1)
        tw.run_wb("route", "cap", "7")
        self.assertEqual([(c["key"], c["from"], c["to"]) for c in self.changes()][-1], ("cap", 5.0, 7.0))
        tw.run_wb("route", "--dry-run", "cap", "9")
        tw.run_wb("route", "--json")
        self.assertEqual(len(self.changes()), 2)

    def test_the_writer_is_who_runs_it_and_the_web_apps_mark_never_hides_a_driver(self):
        for env, by in (({"WB_ACTOR": "web"}, "web"), ({"CLAUDECODE": "1", "WB_ACTOR": "web"}, "claude"),
                        ({"OPENCODE_SESSION_ID": "ses_abc123"}, "opencode")):
            with self.subTest(by=by), mock.patch.dict(os.environ, env):
                tw.run_wb("workflows", "on" if by != "claude" else "off")
                self.assertEqual(self.changes()[-1]["by"], by)
        self.assertEqual([c["to"] for c in self.changes()], ["on", "off", "on"])

    def test_a_refused_write_logs_nothing(self):
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "significant": {"via": "gpu", "api": "deepseek/deepseek-flash"}}}))
        err = io.StringIO()
        tw.ask_first("roles")
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}), redirect_stderr(err), self.assertRaises(SystemExit) as e:
            tw.run_wb("route", "significant", "api")  # gated: the mod's dialog approved none
        self.assertEqual(e.exception.code, 3, err.getvalue())
        with redirect_stderr(err), self.assertRaises(SystemExit):
            tw.run_wb("coding", "sometimes")
        self.assertEqual(self.changes(), [])


class StudioRows(Rows):
    """The Studio view's rows (settings.studio_rows, the UX panel's spec, 2026-12-02): How you work
    and the paid limit written through `wb studio` by the one write path, logged like every setting;
    what was found, the notes and How it will choose read as `wb studio` wrote them."""

    def setUp(self):
        super().setUp()
        from workbench import studio
        self.studio = studio
        studio.studio_dir().mkdir(parents=True, exist_ok=True)
        # the engine files the found row's `defaults` reads in-process (#1751): the test's own, never the user's
        os.environ.update(WB_IMAGES=str(Path(self.tmp.name) / "images.json"), WB_AUDIO=str(Path(self.tmp.name) / "audio.json"))

    def by(self) -> dict:
        # Studio's rows and Asking first's (its own Settings card since the owner-approved review, 2026-12-04)
        return {r["key"]: r for r in settings.annotate(settings.studio_rows() + settings.asking_rows())}

    def changes(self) -> list[dict]:
        from workbench import chat
        p = chat.changes_path()
        return [json.loads(ln) for ln in p.read_text().splitlines()] if p.exists() else []

    def test_the_studio_group_has_the_page_what_was_found_and_the_notes_and_asking_first_is_settings_own_card(self):
        st = self.studio
        st.write_page("I make sprites.\nKeep my originals.\n", "")
        st.set_limit(2.0)
        note, _ = st.learn("The paint app's connection drops layers past 50: flatten first.")
        store.write_json(st.found_path(), {"v": 1, "ts": store.now() - 60, "who": "Claude", "where": "terminal", "cwd": "/p",
                                           "sees_images": True, "counts": {"apps": 1}, "items": [], "howtos_other": 0,
                                           "recipes": [], "choose": ["Sprites → the paint app (your page)"],
                                           "choose_ts": store.now() - 3600})
        by = self.by()
        page = by[settings.STUDIO_PAGE]
        self.assertEqual((page["group"], page["kind"], page["value"], page["lines"], page["version"]),
                         ("studio", "page", "I make sprites.\nKeep my originals.\n", 2, st.page()[1]))
        limit = by[settings.STUDIO_LIMIT]
        self.assertEqual((limit["kind"], limit["value"], limit["unit"]), ("number", 2.0, "usd-request"))
        self.assertRegex(limit["says"], r"^(Claude|OpenCode) pays without asking up to \$2 a request, on a service you named\.$")
        self.assertEqual(by[settings.STUDIO_FOUND]["found"]["who"], "Claude")
        self.assertAlmostEqual(by[settings.STUDIO_FOUND]["age"], 60, delta=5)
        self.assertEqual(by[settings.STUDIO_NOTES]["notes"][0]["id"], note["id"])
        self.assertEqual([c["value"] for c in by[settings.STUDIO_DROP]["choices"]], [note["id"]])
        choose = by[settings.STUDIO_CHOOSE]
        self.assertEqual(choose["choose"], ["Sprites → the paint app (your page)"])
        self.assertTrue(choose["stale"])  # the page was written after the lines were
        asks = by[settings.STUDIO_ASKS]
        self.assertEqual((asks["kind"], asks["level"]), ("asking", "normal"))  # Asking first's card (#1720)
        # Studio's opening line is the tour's Studio slide (the owner, 2026-12-04): what it holds, kept up to date as the driver learns
        self.assertTrue(page["intro"].startswith("Pictures, sound, video and 3D: the tools and online services "))
        self.assertTrue(page["intro"].endswith("as it finds your tools and learns what you want."))
        self.assertEqual(page["pointer"], "When to ask you before acting is set in Settings; your rules for it go in this text under an Asking heading.")
        # every row of the table carries the group, after What your agents get, with Agents and roles' pointer;
        # Asking first is Settings' own card, its own section after Models and spending (2026-12-04; the owner-approved Studio vs Settings
        # review, 2026-12-04): its level, its topics and the paid limit, never Studio's
        rows = settings.rows(fresh=True)
        self.assertEqual({r["key"] for r in rows if r["group"] == "studio"},
                         {r["key"] for r in settings.studio_rows()})
        self.assertEqual({r["key"] for r in settings.studio_rows()} & set(settings.ASKING_KEYS), set())
        self.assertEqual([r["key"] for r in rows if r["group"] == "asking"],
                         ["coding", "upstream", "tool-updates", settings.STUDIO_LEVEL, settings.STUDIO_ASKS,
                          settings.STUDIO_LIMIT])
        groups = list(dict.fromkeys(r["group"] for r in rows))
        self.assertEqual(groups.index("asking"), groups.index("api") + 1)  # its own section after Models and spending
        point = next(r for r in rows if r["key"] == settings.STUDIO_POINTER)
        # no engine of any kind: the one line saying so, linking to Studio (2026-12-04)
        self.assertEqual((point["group"], point["view"], point["text"]),
                         ("media", "studio", "No engine makes images, speech, sound effects, music or video yet."))
        # `wb settings` says each in words: never the page's text
        lines = "\n".join(cli.settings_lines(rows))
        self.assertIn("studio.page: How you work: 2 lines, version", lines)
        self.assertIn("studio.limit: Ask before paid media over: $2 a request.", lines)
        self.assertNotIn("Keep my originals", lines)

    def test_a_page_save_writes_through_wb_studio_page_as_the_web_and_logs_its_line_counts(self):
        from workbench import chat
        got = settings.apply(settings.STUDIO_PAGE, json.dumps({"text": "I make sprites.\nAnd music.\n", "base": ""}))
        self.assertTrue(got["ok"], got)
        self.assertEqual(self.studio.page()[0], "I make sprites.\nAnd music.\n")
        [row] = self.changes()
        self.assertEqual({k: row[k] for k in ("key", "from", "to", "by")},
                         {"key": "studio.page", "from": "not written", "to": "2 lines", "by": "web"})
        self.assertEqual(row["said"], "How you work saved: +2 −0 lines")
        self.assertEqual(settings.changes()[0]["said"], "How you work saved: +2 −0 lines")   # Recent changes' counts
        self.assertEqual(chat.settings_rev()["said"], "How you work saved: +2 −0 lines")    # an open page's toast
        self.assertEqual(self.by()[settings.STUDIO_PAGE]["edited"]["by"], "web")
        self.assertEqual(list(self.studio.state_dir().glob("page-*")), [])   # the text's file gone after the call
        # an emptied box is the user's ask to empty the page (--allow-empty), never refused as empty
        ver = self.studio.page()[1]
        self.assertTrue(settings.apply(settings.STUDIO_PAGE, json.dumps({"text": "", "base": ver}))["ok"])
        self.assertEqual(self.studio.page()[0], "")

    def test_a_save_over_a_page_that_changed_since_its_base_is_a_409_with_the_page_as_it_is_now(self):
        from workbench import chat
        self.studio.write_page("Claude's version.\n", "")             # written after the page read it as empty
        ver = self.studio.page()[1]
        got = settings.apply(settings.STUDIO_PAGE, json.dumps({"text": "Mine.\n", "base": ""}))
        self.assertFalse(got["ok"])
        self.assertEqual((got["clash"]["text"], got["clash"]["version"]), ("Claude's version.\n", ver))
        self.assertEqual(self.studio.page()[0], "Claude's version.\n")  # nothing erased
        self.assertEqual(self.changes(), [])                             # nothing logged
        self.assertEqual(list(self.studio.state_dir().glob("page-*")), [])
        status, body = chat.admin_set(settings.STUDIO_PAGE, json.dumps({"text": "Mine.\n", "base": ""}))
        self.assertEqual((status, body["clash"]["version"]), (409, ver))
        # the studio's rows alone: Asking first is Settings' card (the owner-approved review, 2026-12-04)
        self.assertEqual({r["group"] for r in body["rows"]}, {"studio"})
        # the user's "Save yours over it": the version now as the base
        status, body = chat.admin_set(settings.STUDIO_PAGE, json.dumps({"text": "Mine.\n", "base": ver}))
        self.assertEqual(status, 200, body)
        self.assertEqual(self.studio.page()[0], "Mine.\n")

    def test_the_limit_and_a_notes_drop_run_their_wb_studio_commands_and_only_the_limit_is_logged(self):
        limit = self.by()[settings.STUDIO_LIMIT]
        self.assertEqual(settings._argv(limit, "2"), ["studio", "limit", "2"])
        self.assertEqual(settings._argv(limit, None), ["studio", "limit", "off"])
        self.assertEqual(settings._argv(limit, 2.5), ["studio", "limit", "2.5"])
        self.assertEqual(settings._argv(limit, "99999.99"), ["studio", "limit", "99999.99"])
        self.assertEqual(settings.key_for(settings._argv(limit, "2")), (settings.STUDIO_LIMIT, "2"))
        self.assertTrue(settings.apply(settings.STUDIO_LIMIT, "2.5")["ok"])
        self.assertEqual(self.studio.limit(), 2.5)
        self.assertEqual([(c["key"], c["from"], c["to"], c["by"]) for c in self.changes()],
                         [("studio.limit", None, 2.5, "web")])
        keep, _ = self.studio.learn("The 3D app's connection needs the app open.")
        gone, _ = self.studio.learn("The paint app's connection drops layers past 50.")
        self.assertEqual(settings._argv(self.by()[settings.STUDIO_DROP], gone["id"]), ["studio", "learn", "--drop", gone["id"]])
        self.assertTrue(settings.apply(settings.STUDIO_DROP, gone["id"])["ok"])
        self.assertEqual([n["id"] for n in self.studio.notes()], [keep["id"]])
        with self.assertRaises(ValueError):                              # only a note there is: never a number
            settings.apply(settings.STUDIO_DROP, "1")
        self.assertEqual(len(self.changes()), 1)                         # a Drop is no setting

    def test_the_notes_card_lists_wb_notes_and_each_ones_drop_by_id_runs_wb_notes_drop_unlogged_1751(self):
        # #1751 (the owner-approved Studio vs Settings review, 2026-12-04): Asking's answers to offers
        # went to wb notes, which no page showed
        self.assertNotIn(settings.STUDIO_USER_DROP, self.by())                      # none: no Drop row
        cli.add_note("Offers: workbench patches: no")
        cli.add_note("declined: the ArtCraft skills install, 12-02")
        keep = cli.add_note("Reviews: keep them short")[0]
        by = self.by()
        yours = by[settings.STUDIO_NOTES]["user_notes"]
        self.assertEqual([n["text"] for n in yours], ["Offers: workbench patches: no",
                                                      "declined: the ArtCraft skills install, 12-02", keep])
        self.assertEqual([n["id"] for n in yours], [cli.note_id(n["text"]) for n in yours])
        drop = by[settings.STUDIO_USER_DROP]
        self.assertEqual((drop["group"], drop["kind"]), ("studio", "action"))
        self.assertEqual([(c["value"], c["says"]) for c in drop["choices"]], [(n["id"], n["text"]) for n in yours])
        self.assertTrue(settings.studio_only(settings.STUDIO_USER_DROP))           # answered with Studio's rows alone
        gone = yours[1]["id"]
        self.assertEqual(settings._argv(drop, gone), ["notes", "drop", gone])
        self.assertIsNone(settings.key_for(["notes", "drop", gone]))                # no setting
        # a note added meanwhile moves the numbers, never the ids: the Drop drops the line it showed
        cli.add_note("Specs: one page at most")
        self.assertTrue(settings.apply(settings.STUDIO_USER_DROP, gone)["ok"])
        self.assertEqual(cli._notes(), ["Offers: workbench patches: no", keep, "Specs: one page at most"])
        with self.assertRaises(ValueError):                                         # only a note there is: never a number
            settings.apply(settings.STUDIO_USER_DROP, "1")
        self.assertEqual(self.changes(), [])                                        # a Drop is no setting

    def test_wb_settings_prints_the_wb_notes_drop_row_once_without_the_notes_the_driver_already_has_1751(self):
        # #1751's second review (2026-12-04): a `<id>: Drop. <text>` line per wb note on every plain
        # `wb settings`, up to 20 x 300 characters the driver's user-notes block already holds
        for i in range(3):
            cli.add_note(f"Reviews: keep them short, take {i}")
        rows = [r for r in settings.studio_rows() if r["key"] in (settings.STUDIO_NOTES, settings.STUDIO_USER_DROP)]
        lines = cli.settings_lines(rows)
        self.assertIn(f"  {settings.STUDIO_USER_DROP}: Drop one of your standing notes (wb notes drop <id>).", lines)
        self.assertTrue(any("standing notes: 3 (wb notes)" in ln for ln in lines))
        self.assertFalse([ln for ln in lines if "Reviews: keep them short" in ln])

    def test_every_studio_row_and_each_field_it_carries_is_named_in_the_chat_api_docs_1751(self):
        # #1751's review (2026-12-04): `defaults`, `user_notes` and `studio.user-drop` were served but
        # docs/chat-api.md, the page another client is handed, still listed the rows without them
        self.studio.learn("The paint app's connection drops layers past 50: flatten first.")
        cli.add_note("declined: the ArtCraft skills install, 12-02")
        doc = (tw.ROOT / "docs" / "chat-api.md").read_text()
        para = doc[doc.index("`GET /api/settings?group=studio`"):doc.index("Asking first's rows are in the full table")]
        kinds = (tw.ROOT / "docs" / "chat-api.yaml").read_text()
        kinds = " ".join(kinds[kinds.index("page, found, learned and choose are the Studio view's"):].split()[:160])
        generic = {"key", "group", "label", "kind", "value", "text", "choices", "brief"}  # every row's: told once above
        missing = []
        for r in settings.studio_rows():
            missing += [] if f"`{r['key']}`" in para else [r["key"]]
            missing += [f"{r['key']}.{f}" for f in sorted(set(r) - generic) if not re.search(rf"`{re.escape(f)}\b", para)]
            missing += [f"{r['key']}.{f} (yaml)" for f in sorted(set(r) - generic)
                        if r["kind"] in ("found", "learned") and not re.search(rf"\b{re.escape(f)}\b", kinds)]
        self.assertEqual(missing, [], "name these in docs/chat-api.md's GET /api/settings?group=studio (and chat-api.yaml's kind)")

    def test_a_declined_offer_left_in_the_studios_notes_is_moved_to_wb_notes_when_studio_is_read_1751(self):
        # #1751: declined offers in one store; creative.md once had the driver keep them in studio/notes.json
        st = self.studio
        tool, _ = st.learn("The paint app's connection drops layers past 50: flatten first.")
        store.write_json(st.notes_path(), {"v": 1, "notes": [
            {"id": "aaaaaa", "ts": 1.0, "text": "declined: the ArtCraft skills install, 12-02"}, tool,
            {"id": "bbbbbb", "ts": 2.0, "text": "Declined: a PR to the paint app, 12-03"}]})
        by = self.by()
        self.assertEqual([n["id"] for n in by[settings.STUDIO_NOTES]["notes"]], [tool["id"]])
        self.assertEqual([n["text"] for n in by[settings.STUDIO_NOTES]["user_notes"]],
                         ["declined: the ArtCraft skills install, 12-02", "Declined: a PR to the paint app, 12-03"])
        self.assertEqual([c["value"] for c in by[settings.STUDIO_DROP]["choices"]], [tool["id"]])

    def test_what_the_driver_can_use_carries_each_kinds_default_engine_as_settings_gpu_row_has_it_1751(self):
        # #1751: Studio marks the engine Settings › Studio and media has as the default, read-only, linking to that row
        cmd = {"command": f"{sys.executable} -c pass {{out}}"}
        self.assertEqual(self.by()[settings.STUDIO_FOUND]["defaults"], [])          # no engine: nothing marked
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd}))
        # one engine is a row too, the kind's default marked (the owner, 2026-12-04: the rows were missing)
        self.assertEqual(self.by()[settings.STUDIO_FOUND]["defaults"],
                         [{"kind": "image", "label": "Image engine", "name": "sketch", "key": "media-image"}])
        Path(os.environ["WB_IMAGES"]).write_text(json.dumps({"sketch": cmd, "paint": cmd, "default": "paint"}))
        Path(os.environ["WB_AUDIO"]).write_text(json.dumps({"boom": {**cmd, "kind": "sfx"}, "bang": {**cmd, "kind": "sfx"},
                                                             "tune": {**cmd, "kind": "music"}}))
        Path(os.environ["WB_VIDEOS"]).write_text(json.dumps({"motion": cmd, "still": cmd}))
        got = self.by()[settings.STUDIO_FOUND]["defaults"]
        self.assertEqual(got, [{"kind": "image", "label": "Image engine", "name": "paint", "key": "media-image"},
                               {"kind": "sfx", "label": "Sound effects engine", "name": "boom", "key": "media-sfx"},
                               {"kind": "music", "label": "Music engine", "name": "tune", "key": "media-music"},
                               {"kind": "video", "label": "Video engine", "name": "motion", "key": "media-video"}])
        # each the value of the Settings row it links to
        rows = {r["key"]: r for r in settings.rows(fresh=True)}
        for d in got:
            self.assertEqual(rows[d["key"]]["value"], d["name"])
            self.assertEqual(rows[d["key"]]["group"], "media")  # Studio and media's card (2026-12-04)

    def test_the_read_only_rows_and_a_page_value_of_any_other_shape_run_nothing(self):
        by = self.by()
        for key in (settings.STUDIO_FOUND, settings.STUDIO_NOTES, settings.STUDIO_CHOOSE, settings.STUDIO_ASKS):
            with self.subTest(key=key), self.assertRaises(ValueError):
                settings._argv(by[key], "x")
        page = by[settings.STUDIO_PAGE]
        for bad in ("just text", json.dumps({"text": "x"}), json.dumps({"text": "x", "base": "--allow-empty"}),
                    json.dumps({"text": "x" * (self.studio.PAGE_MAX + 1), "base": ""})):
            with self.subTest(bad=bad[:40]), self.assertRaises(ValueError):
                settings._argv(page, bad)
        self.assertEqual(list(self.studio.state_dir().glob("page-*")) if self.studio.state_dir().exists() else [], [])

    def test_a_thousands_comma_in_the_limit_is_refused_as_wb_studio_limit_refuses_it_never_read_as_1(self):
        # the PR B review (2026-12-02): the number rows' decimal comma made "1,000" $1 from the web
        limit = self.by()[settings.STUDIO_LIMIT]
        for bad in ("1,000", "12,345", True, "0.001"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                settings._argv(limit, bad)
        self.assertEqual(settings._argv(limit, "0,50"), ["studio", "limit", "0.5"])  # a decimal comma still is one
        with self.assertRaises(ValueError):
            settings.apply(settings.STUDIO_LIMIT, "1,000")
        self.assertIsNone(self.studio.limit())                           # nothing set
        self.assertEqual(self.changes(), [])

    def test_the_studio_rows_name_the_driver_the_page_names_never_only_the_installed_plugin(self):
        # the PR B review (2026-12-02): with the OpenCode plugin installed and Claude Code
        # listening, the asks and the limit said OpenCode while the page's cards said Claude
        from workbench import chat
        self.studio.set_limit(2.0)
        for listening, who in (("claude-code", "Claude"), ("opencode", "OpenCode")):
            state = {"driver": listening, "who": who, "state": "idle"}
            with self.subTest(listening=listening), mock.patch.object(settings, "_opencode_path", return_value=True), \
                    mock.patch.object(chat, "driver_state", return_value=state):
                by = self.by()
                self.assertEqual(by[settings.STUDIO_LIMIT]["says"],
                                 f"{who} pays without asking up to $2 a request, on a service you named.")
                self.assertEqual((by[settings.STUDIO_FOUND]["label"], by[settings.STUDIO_ASKS]["who"]),
                                 (f"What {who} can use", who))
                self.assertTrue(by[settings.STUDIO_PAGE]["precedence"].endswith(f"then {who}'s notes."))
                self.assertEqual((by[settings.STUDIO_PAGE]["who"], by[settings.STUDIO_LEVEL]["about"]),
                                 (who, f"How often {who} stops to ask you before it acts."))
        # no driver known (nothing listening, none in the thread): the one host installed, else
        # both named, never Claude by default (the owner, 2026-12-02: "opencode is first class"),
        # the page's too
        for plugin, mod, who in ((True, False, "OpenCode"), (False, True, "Claude"),
                                 (False, False, "Claude or OpenCode"), (True, True, "Claude or OpenCode")):
            state = {"driver": "any", "who": "Claude or OpenCode", "state": "off"}
            with self.subTest(plugin=plugin, mod=mod), mock.patch.object(settings, "_opencode_path", return_value=plugin), \
                    mock.patch.object(settings.cli, "mod_listed", return_value=mod), \
                    mock.patch.object(chat, "driver_state", return_value=state):
                self.assertEqual(self.by()[settings.STUDIO_ASKS]["who"], who)
        # ...unless a driver looked: its name heads what it wrote, whatever is installed (the
        # integrated branch titled them OpenCode under "Written by Claude", 2026-12-02)
        doc = {"v": 1, "ts": 1.0, "who": "Claude", "items": [], "counts": {}}
        studio_found = Path(os.environ["WB_HOME"]) / "studio" / "found.json"
        studio_found.parent.mkdir(parents=True, exist_ok=True)
        studio_found.write_text(json.dumps(doc))
        state = {"driver": "any", "who": "Claude or OpenCode", "state": "off"}
        with mock.patch.object(settings, "_opencode_path", return_value=True), \
                mock.patch.object(chat, "driver_state", return_value=state):
            self.assertEqual(self.by()[settings.STUDIO_FOUND]["label"], "What Claude can use")

    def test_the_asking_first_row_has_the_owners_three_levels_and_custom_and_writes_wb_studio_level(self):
        # #1720 (the owner, 2026-12-04): "Asking first", Never / Normal / Careful, Normal the default,
        # each with his words; Custom (#1747), every topic set by the user from the level it was on
        row = self.by()[settings.STUDIO_LEVEL]
        self.assertEqual((row["label"], row["kind"], row["group"], row["value"]), ("Asking first", "choice", "asking", "normal"))
        self.assertEqual([(c["value"], c["label"]) for c in row["choices"]],
                         [("never", "Never"), ("normal", "Normal (default)"), ("careful", "Careful"), ("custom", "Custom")])
        # in the page's voice, the driver by name, as the row's `about` says it (the unslop judge,
        # 2026-12-04: the owner's first-person words under "How often Claude stops to ask" switched voice)
        who = row["about"].removeprefix("How often ").partition(" stops")[0]
        self.assertEqual([c["says"] for c in row["choices"]], [
            f"{who} never stops to ask: it tells you what it did.",
            f"{who} asks only before posting to GitHub, merging, using a real person's likeness, or erasing something for good.",
            f"{who} also asks before anything that spends, installs, changes a setting or runs long on the GPU.",
            "You set each topic yourself; one you haven't set follows the level you started from."])
        self.assertEqual(row["brief"], "Asking first: Normal")
        self.assertEqual(row["says"], f"{who} asks only before posting to GitHub, merging, using a real person's "
                                      "likeness, or erasing something for good.")
        got = settings.apply(settings.STUDIO_LEVEL, "careful")
        self.assertTrue(got["ok"], got)
        self.assertEqual(self.studio.ask_level(), "careful")
        self.assertEqual([(r["key"], r["from"], r["to"], r["by"]) for r in self.changes()],
                         [("studio.level", "normal", "careful", "web")])
        with self.assertRaises(ValueError):
            settings.apply(settings.STUDIO_LEVEL, "loud")

    def test_the_asking_first_card_serves_each_topics_verdict_and_its_toggle_writes_the_users_line(self):
        st = self.studio
        st.write_page("I make sprites.\n", "")
        card = self.by()[settings.STUDIO_ASKS]
        self.assertEqual([t["topic"] for t in card["topics"]], list(st.TOPICS))
        github = card["topics"][0]
        self.assertEqual((github["ask"], github["why"], github["line"]), (True, "normal level", "default"))
        self.assertEqual([c["value"] for c in card["levels"]], ["never", "normal", "careful", "custom"])
        self.assertEqual((card["level"], card["custom"], card["drops"]), ("normal", False,
                                                                          {"never": [], "normal": [], "careful": []}))
        self.assertEqual(card["version"], st.page()[1])
        # offers and merge are no stop before acting: out of "asks before" (#1720's line; the core's review)
        self.assertEqual(card["text"], "Asking first: Normal. Asks before: github, delete, real-person.")
        # a toggle is {topic, mode, base}: `wb studio ask`, the click the user's words
        got = settings.apply(settings.STUDIO_ASKS, json.dumps({"topic": "github", "mode": "never", "base": card["version"]}))
        self.assertTrue(got["ok"], got)
        # github's row is written through, so the daily dialog agrees with the card (the core's review)
        self.assertEqual(got["said"], "Added to How you work: never ask about github "
                                      "(Settings › Posting to GitHub: Automatic); Asking first: custom (from normal)")
        self.assertIn("\n## Asking\n- never ask: github (", st.page()[0])
        github = self.by()[settings.STUDIO_ASKS]["topics"][0]
        self.assertEqual((github["ask"], github["line"]), (False, "never"))
        self.assertTrue(github["why"].startswith("your line in How you work: never ask"))
        row = self.changes()[-1]
        self.assertEqual((row["key"], row["label"], row["from"], row["to"], row["by"]),
                         ("studio.ask-github", "Asking first: Posting to GitHub for you", "default", "never", "web"))
        # Recent changes says it in the switch's words, not How you work's keys (the unslop judge, 2026-12-04)
        self.assertEqual({k: settings.changes()[0][k] for k in ("label", "from", "to")},
                         {"label": "Asking first: Posting to GitHub for you", "from": "as the level sets", "to": "Don't ask"})
        self.assertEqual(self.by()[settings.STUDIO_PAGE]["edited"]["by"], "web")  # the page's own row says who
        # over a page changed since the card was read: refused, as a Save is
        stale = settings.apply(settings.STUDIO_ASKS, json.dumps({"topic": "spend", "mode": "always", "base": card["version"]}))
        self.assertFalse(stale["ok"])
        self.assertEqual(st.line_mode("spend"), "default")
        for bad in ("x", json.dumps({"topic": "nope", "mode": "never", "base": ""}),
                    json.dumps({"topic": "spend", "mode": "sometimes", "base": ""}),
                    json.dumps({"topic": "spend", "mode": "never", "base": "--said"})):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                settings._argv(card, bad)
        lines = "\n".join(cli.settings_lines(settings.asking_rows()))
        self.assertIn("Asking first\n  studio.level: Asking first: custom", lines)
        self.assertIn("studio.asks: Asking first: Custom (from Normal). Asks before: delete, real-person.", lines)

    def test_the_asking_cards_words_name_no_command_flag_or_row_the_page_renamed(self):
        # the unslop judge (2026-12-04): "wb patch send", "--model", "wb optimize apply", "Agents" and
        # "the driver pin" on the card, and Posting to GitHub's Automatic naming `wb upstream` and a bare
        # "orchestrator"
        card = self.by()[settings.STUDIO_ASKS]
        upstream = next(r for r in settings.rows(fresh=True) if r["key"] == "upstream")
        said = [t["about"] for t in card["topics"]] + [c["says"] for c in upstream["choices"]]
        for line in said:
            with self.subTest(line=line):
                self.assertNotRegex(line, r"\bwb |--|\bAgents\b|\bdriver\b|\bYour orchestrator\b")
        self.assertEqual(card["topics"][0]["about"], settings.ASK_ABOUT["github"])
        self.assertTrue(upstream["choices"][0]["says"].startswith(f"{card['who']} posts issues"), upstream["choices"][0])

    def test_recent_changes_leave_out_a_row_that_changed_nothing_and_name_an_old_level_as_it_reads_now(self):
        # the unslop judge (2026-12-04): "Complex coding API model: DeepSeek → DeepSeek" from an older wb,
        # and "Asking first: low → medium", levels the page no longer has (both read as Normal)
        from workbench import chat
        rows = [{"ts": 1.0, "key": "api-significant", "label": "Complex coding API model", "from": "x/a", "to": "x/a", "by": "web"},
                {"ts": 2.0, "key": "studio.level", "label": "Asking first", "from": "medium", "to": "low", "by": "web"},
                {"ts": 3.0, "key": "studio.level", "label": "Asking first", "from": "high", "to": "never", "by": "web"},
                {"ts": 4.0, "key": "studio.page", "label": "How you work", "from": "6 lines", "to": "6 lines",
                 "said": "How you work saved: +1 −1 lines", "by": "web"}]
        for r in rows:
            store.append_jsonl(chat.changes_path(), r)
        self.assertEqual([(c["key"], c["from"], c["to"]) for c in settings.changes()],
                         [("studio.page", "6 lines", "6 lines"), ("studio.level", "careful", "never")])

    def test_custom_on_the_card_is_the_base_level_unlocked_and_a_level_again_names_what_it_drops(self):
        # #1747 (the owner, 2026-12-04): a grayed switch clicked under a level is Custom from it and
        # that click, in one write; the card's `drops` is what each level would drop, for its confirm
        st = self.studio
        st.set_ask_level("careful")
        card = self.by()[settings.STUDIO_ASKS]
        got = settings.apply(settings.STUDIO_ASKS, json.dumps({"topic": "spend", "mode": "never", "base": card["version"]}))
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["said"], "Added to How you work: never ask about spend; Asking first: custom (from careful)")
        by = self.by()
        card, row = by[settings.STUDIO_ASKS], by[settings.STUDIO_LEVEL]
        self.assertEqual((card["level"], card["custom"], row["value"]), ("careful", True, "custom"))
        self.assertEqual(card["drops"], {"never": ["never ask: spend"], "normal": ["never ask: spend"],
                                         "careful": ["never ask: spend"]})
        self.assertEqual(card["text"], "Asking first: Custom (from Careful). Asks before: github, roles, installs, "
                                       "settings, gpu-time, delete, real-person, media-picks, coding, updates.")
        self.assertTrue(card["brief"].startswith("Custom (from Careful) · "))
        self.assertEqual(row["brief"], "Asking first: Custom (from Careful)")
        self.assertEqual([t["ask"] for t in card["topics"] if t["topic"] == "spend"], [False])
        self.assertEqual([(r["key"], r["from"], r["to"]) for r in self.changes()], [("studio.ask-spend", "default", "never")])
        # a level again: the line dropped, said in the toast's line, logged from custom
        got = settings.apply(settings.STUDIO_LEVEL, "normal")
        self.assertTrue(got["ok"], got)
        self.assertEqual(got["said"], "Asking first: normal, was custom (from careful); dropped never ask: spend")
        self.assertEqual(st.page(), ("", ""))
        self.assertEqual(self.changes()[-1]["from"], "custom")
        # Custom chosen in the row: nothing written but the flag, the level kept as its base
        got = settings.apply(settings.STUDIO_LEVEL, "custom")
        self.assertTrue(got["ok"], got)
        self.assertEqual((st.ask_level(), st.is_custom(), st.page()), ("normal", True, ("", "")))
        self.assertEqual(settings.key_for(["studio", "level", "custom"]), ("studio.level", "custom"))

    def test_asking_first_draws_the_rows_that_mirror_a_topic_as_its_control_and_a_write_answers_with_every_row(self):
        # the owner-approved Studio vs Settings review (2026-12-04): one control per fact. Posting to
        # GitHub, Orchestrator coding and Keep tools up to date are their topics' controls in the card,
        # Waiting to post under github and the paid limit under spend (a threshold for when to ask)
        from workbench import chat
        card = self.by()[settings.STUDIO_ASKS]
        self.assertEqual((card["group"], card["mirror"], card["under"]),
                         ("asking", {"github": "upstream", "coding": "coding", "updates": "tool-updates"},
                          {"github": ["outbox"], "spend": ["studio.limit"]}))
        self.assertEqual(set(card["mirror"]), set(self.studio.MAPPED))  # every topic a Settings row decided
        rows = {r["key"]: r for r in settings.rows(fresh=True)}
        self.assertEqual({rows[k]["group"] for k in card["mirror"].values()}, {"asking"})
        self.assertEqual(rows[settings.STUDIO_LIMIT]["says"],
                         f"Off: the switch above decides whether {card['who']} asks before spending.")
        self.assertEqual(settings._outbox_row([{"id": "x", "kind": "issue", "repo": "a/b", "title": "t"}])["group"], "asking")
        # Settings draws the answer whole: an Asking first write answers with every row, a Studio write with Studio's
        for key in settings.ASKING_KEYS:
            self.assertFalse(settings.studio_only(key), key)
        self.assertTrue(settings.studio_only(settings.STUDIO_PAGE))
        status, body = chat.admin_set(settings.STUDIO_LEVEL, "careful")
        self.assertEqual(status, 200, body)
        self.assertTrue({"asking", "studio", "shared"} <= {r["group"] for r in body["rows"]})
        status, body = chat.admin_set(settings.STUDIO_ASKS, json.dumps({"topic": "spend", "mode": "never",
                                                                         "base": card["version"]}))
        self.assertEqual(status, 200, body)
        self.assertEqual(next(r for r in body["rows"] if r["key"] == settings.STUDIO_LEVEL)["value"], "custom")

    def test_a_studio_write_with_json_first_or_equals_flags_is_still_logged_as_its_row(self):
        # `wb studio --json limit 5` and `--base=` wrote unlogged (the integrated review, 2026-12-02)
        for argv, want in ((["studio", "--json", "limit", "5"], ("studio.limit", "5")),
                           (["studio", "limit", "5"], ("studio.limit", "5")),
                           (["studio", "page", "--base=", "--set-file=F"], ("studio.page", "edit")),
                           (["studio", "--json", "page", "--set-file", "F", "--base", "abc"], ("studio.page", "edit")),
                           (["studio", "level", "careful"], ("studio.level", "careful")),
                           (["studio", "ask", "--said", "x", "spend", "never"], ("studio.ask-spend", "never")),
                           (["studio", "ask", "spend", "always", "--base=abc"], ("studio.ask-spend", "always")),
                           (["studio", "asks", "spend"], None), (["studio", "level"], None),
                           (["studio", "limit"], None), (["studio", "page"], None), (["studio", "learn", "x"], None)):
            with self.subTest(argv=argv):
                self.assertEqual(settings.key_for(argv), want)

    def test_kept_from_agents_counts_the_skills_and_names_the_first_servers(self):
        kept = ["19 skills kept out by name (Claude's, ~/.agents and workbench's own)",
                *(f"MCP server {n}" for n in ("aseprite", "blender", "krita", "ldtk", "tiled", "sfxr")), "plugin x.ts"]
        self.assertEqual(settings.kept_words(kept), "19 skills, 6 MCP servers (aseprite, blender, krita, ldtk +2), plugin x.ts")
        self.assertEqual(settings.kept_words(["1 skill kept out by name (x)", "MCP server one"]), "1 skill, 1 MCP server (one)")


class SettingsOffers(tw.Base):
    """wb settings offers (#1334): the web app's changes due a word to the driver, which the
    OpenCode plugin asks for when a session goes idle; the mod's settingsTurns keeps the same rule."""

    def change(self, key: str, ts: float, help: str = "", by: str = "web", **row):
        from workbench import chat
        store.append_jsonl(chat.changes_path(), {"ts": ts, "key": key, "label": row.pop("label", key.title()),
                                                 "from": "off", "to": "on", "said": f"{key}: on",
                                                 **({"help": help} if help else {}), "by": by, **row})

    def offers(self, *flags: str) -> dict:
        return json.loads(tw.run_wb("settings", "offers", "--json", *flags))

    def test_each_web_change_is_offered_once_with_its_help_and_the_rest_are_notes(self):
        # #1720 (the nagcheck's settings-offer-wait-yes): the user turning a row on is the ask, so
        # the turn has the driver set it up and say what it did, never offer and wait on a yes
        now = store.now()
        self.change("probe", now - 5, help="It can't work yet: set it up.", label="Agent code navigation")
        self.change("splash", now - 4)
        self.change("coding", now - 3)          # its own rows say every change: not said twice
        self.change("role-trivial", now - 2)
        self.change("progress", now - 1, by="claude")  # Claude's own: it made it
        self.change("busy", now - 7200)         # over an hour old: no news
        got = self.offers("--if-due")
        [offer] = got["offers"]
        self.assertEqual(offer["key"], "probe")
        # set up and said, never a second yes (#1720, the nagcheck, 2026-12-03), unless Asking first asks
        self.assertEqual(offer["text"], "[workbench] The user changed Agent code navigation from off to on on the web "
                         "app. wb said: probe: on\nIt can't work yet: set it up.\n" + settings.SETUP_DO)
        for nag in ("without their yes", "Offer to help"):
            self.assertNotIn(nag, offer["text"])
        self.assertEqual(offer["toast"], "Agent code navigation changed on the web app: the driver will set it up")
        self.assertEqual([n["key"] for n in got["notes"]], ["splash"])
        self.assertEqual(got["notes"][0]["text"], "The user changed Splash from off to on on the web app. wb said: splash: on")
        # said: never again, to this server or another
        self.assertEqual(self.offers("--if-due"), {"offers": [], "notes": []})
        self.change("splash", store.now())
        self.assertEqual([n["key"] for n in self.offers()["notes"]], ["splash"])
        # without --if-due nothing is spent
        self.assertEqual([n["key"] for n in self.offers("--if-due")["notes"]], ["splash"])

    def test_an_offer_made_with_no_driver_up_waits_past_the_hour_until_its_setting_changes_again(self):
        # #1557 (2026-11-26): the page promises "your driver will offer to set it up", and an
        # offer over OFFER_MAX_AGE_S old was dropped, so a driver started later never offered
        now = store.now()
        context.set_experiment("probe", "on")            # and still not set up: no probe on PATH
        self.change("probe", now - 3700, help="Offer to set probe up.", label="Agent code navigation")
        self.change("coding", now - 9000, help="Offer to help with it.")
        self.change("coding", now - 8000, by="terminal")  # changed again since: that offer is retired
        self.change("splash", now - 3700)                # a note that old is still no news
        empty = Path(self.tmp.name) / "no-probe"
        empty.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty)}):
            got = self.offers("--if-due")
            self.assertEqual([o["key"] for o in got["offers"]], ["probe"])
            self.assertEqual(got["notes"], [])
            self.assertEqual(self.offers("--if-due"), {"offers": [], "notes": []})  # once

    def test_an_old_offer_whose_help_no_longer_applies_is_never_made(self):
        # #1557's review (2026-11-26): probe set up outside the offer (from the other host, or by
        # hand), and days later a driver's first start still offered "probe: on, but not set up",
        # an untrue offer that starts a paid turn
        now = store.now()
        context.set_experiment("probe", "on")
        with mock.patch.dict(os.environ):
            tw.fake_probe(Path(self.tmp.name))           # working: `probe --help` lists `symbols`
            self.assertIsNone(settings.help_now("probe"))
            self.change("probe", now - 3 * 86400, help="Offer to set probe up.", label="Agent code navigation",
                        said="probe: on, but not set up")
            self.assertEqual(self.offers("--if-due"), {"offers": [], "notes": []})
            # inside the block: leaving it takes the fake probe off PATH (#1557's CI, 2026-11-26)
            self.assertEqual(json.loads(tw.run_wb("settings", "help", "probe", "--json")), {"key": "probe", "help": None})
        # retired: with probe gone again it is still never said (a new change would be)
        self.assertEqual(self.offers("--if-due"), {"offers": [], "notes": []})

    def test_with_nothing_changed_there_is_nothing_to_offer(self):
        self.assertEqual(self.offers("--if-due"), {"offers": [], "notes": []})
        self.assertEqual(tw.run_wb("settings", "offers"), "")


class AlwaysOnRows(Rows):
    """The Web app group's Start at boot, Carry on after a restart and Live Claude conversations (#1748): drawn once a token
    dispatches, each read back from chat.json and its command line."""

    def test_the_always_on_rows_show_with_a_dispatch_token_and_read_back_from_their_commands(self):
        from workbench import chat
        settings.drop()
        rows = {r["key"]: r for r in settings.rows(fresh=True)}
        # Start at boot always drawn (2026-12-04, the owner); Carry on once a token dispatches
        self.assertEqual((rows["web-boot"].get("hidden"), rows["web-carry-on"].get("hidden")), (None, True))
        chat.agent_add("hermes", dispatch="claude")
        settings.drop()
        rows = {r["key"]: r for r in settings.rows(fresh=True)}
        # Start at boot moved to the Console's group under its key (2026-12-06)
        for key, cmd, group in (("web-boot", "boot", "console"), ("web-carry-on", "carry-on", "web")):
            row = rows[key]
            self.assertEqual((row["group"], row["value"], row.get("hidden"), [c["value"] for c in row["choices"]]),
                             (group, "off", None, ["off", "on"]), key)
            self.assertEqual(settings._argv(row, "on"), ["server", cmd, "on"])
            self.assertEqual(settings.key_for(["server", cmd, "on"]), (key, "on"))
            self.assertEqual(settings.key_for(["chat", cmd, "on"]), (key, "on"))     # the old form an older driver types
        tw.run_wb("server", "carry-on", "on")
        settings.drop()
        self.assertEqual({r["key"]: r.get("value") for r in settings.rows(fresh=True)}["web-carry-on"], "on")
        settings.drop()

    def test_live_claude_conversations_shows_with_tmux_and_a_claude_dispatch_token_and_reads_back(self):
        from workbench import chat
        bin_ = Path(self.tmp.name) / "tmux-bin"
        bin_.mkdir()
        (bin_ / "tmux").write_text("#!/bin/sh\nexit 1\n")                 # found, never run
        (bin_ / "tmux").chmod(0o755)
        chat.agent_add("hermes", dispatch="claude")
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):         # no tmux: no row to show
            settings.drop()
            self.assertTrue({r["key"]: r for r in settings.rows(fresh=True)}["web-live"].get("hidden"))
        with mock.patch.dict(os.environ, {"PATH": f"{bin_}{os.pathsep}{os.environ['PATH']}"}):
            settings.drop()
            row = {r["key"]: r for r in settings.rows(fresh=True)}["web-live"]
            self.assertEqual((row["group"], row["value"], row.get("hidden"), [c["value"] for c in row["choices"]]),
                             ("web", "off", None, ["off", "on"]))
        self.assertEqual(settings._argv(row, "on"), ["server", "live", "on"])
        self.assertEqual(settings.key_for(["server", "live", "on"]), ("web-live", "on"))
        self.assertTrue(tw.run_wb("server", "live", "on").startswith("Claude's headless conversations: live in tmux"))
        settings.drop()
        self.assertEqual({r["key"]: r for r in settings.rows(fresh=True)}["web-live"]["value"], "on")
        settings.drop()


class RestartRow(Rows):
    """Settings' Restart the web app (2026-12-04, the owner): an action row that runs `wb server restart`
    as the web's child, which detaches the restart and answers the click before the server goes. In
    the Console's group since 2026-12-06, beside its Stop and Start (tests/test_console_settings.py):
    the note that `wb server off` in a terminal turns the web app off went with them."""

    def setUp(self):
        super().setUp()
        from workbench import chat
        bin_ = Path(self.tmp.name) / "fakebin"   # never the user's manager: nothing is active, nothing restarts
        bin_.mkdir()
        (bin_ / "systemctl").write_text("#!/bin/sh\nexit 1\n")
        (bin_ / "systemctl").chmod(0o755)
        for p in (mock.patch.dict(os.environ, PATH=os.pathsep.join([str(bin_), os.environ["PATH"]])),
                  mock.patch.object(chat, "_macos", return_value=False)):
            p.start()
            self.addCleanup(p.stop)
        import socket
        with socket.socket() as sock:                       # never 8090, where the user's own may answer
            sock.bind(("127.0.0.1", 0))
            chat.set_port(sock.getsockname()[1])

    def click(self, argv, timeout, by="web", via=None):
        """settings._call in this process, as the web's child would run it (WB_ACTOR web)."""
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {settings.ACTOR: "web"}), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
                code = 0
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
        return code, out.getvalue(), err.getvalue()

    def test_restart_the_web_app_is_an_action_in_the_console_and_start_at_boot_always_shows(self):
        settings.drop()
        rows = {r["key"]: r for r in settings.rows(fresh=True)}
        row = rows["web-restart"]
        self.assertEqual((row["group"], row["kind"], row["label"], [c["value"] for c in row["choices"]]),
                         ("console", "action", "Restart the web app", ["restart"]))
        self.assertEqual(settings._argv(row, "restart"), ["server", "restart"])
        self.assertNotIn("web-off", rows)              # the note went: Stop is the Console's own row (2026-12-06)
        self.assertNotIn("off", [c["value"] for c in row["choices"]])                    # Restart is no Off switch
        boot = rows["web-boot"]
        self.assertIsNone(boot.get("hidden"))
        words = json.dumps(boot)
        self.assertIn("starts when you log in", words)
        self.assertIn("starts with the computer, before anyone logs in", words)

    # On macOS launchd starts the agent only at login: "before anyone logs in" was untrue there (the
    # review, 2026-12-04)
    def test_start_at_boots_on_says_a_start_at_login_and_automatic_login_on_macos(self):
        from workbench import chat
        settings.drop()
        with mock.patch.object(chat, "_macos", return_value=True):
            words = json.dumps({r["key"]: r for r in settings.rows(fresh=True)}["web-boot"])
        self.assertNotIn("before anyone logs in", words)
        self.assertIn("comes back whenever it stops; turn on automatic login", words)

    def test_a_click_detaches_the_restart_answers_at_once_and_is_no_row_of_the_change_log(self):
        with mock.patch.object(settings, "_call", self.click), mock.patch.object(cli, "detach") as detached:
            got = settings.apply("web-restart", "restart")
        self.assertTrue(got["ok"], got)
        self.assertIn("the page reconnects by itself", got["said"])
        self.assertEqual(detached.call_args.args[0][-4:], ["server", "restart", "--delay", str(cli.RESTART_DELAY)])
        # who pressed it goes ahead of the command (2026-12-06): the detached call ran without WB_ACTOR
        # and its lines of the operator's log read `by=terminal`, where nobody was
        self.assertEqual(detached.call_args.args[0][2:4], ["--asked-by", "web"])
        from workbench import chat, console
        # a press is no setting (2026-12-06): a line of the operator's log, by the web, and no row
        # of settings-changes.jsonl, which told the driver "changed Restart the web app from off to restart"
        self.assertFalse(chat.changes_path().exists())
        self.assertIn("restart asked by=web", console.path().read_text())
        self.assertEqual(settings.key_for(["server", "restart"]), ("web-restart", "restart"))
        self.assertEqual(settings.key_for(["chat", "restart"]), ("web-restart", "restart"))
        self.assertIsNone(settings.key_for(["server", "restart", "--delay", "3"]))       # the detached call: no row
        # switched off: refused at the click, in the page's words, nothing detached and nothing logged
        chat.set_on(False)
        with mock.patch.object(settings, "_call", self.click), mock.patch.object(cli, "detach") as detached:
            got = settings.apply("web-restart", "restart")
        self.assertFalse(got["ok"])
        self.assertIn("the web app is off", got["said"])
        detached.assert_not_called()
        self.assertFalse(chat.changes_path().exists())


class SandboxRows(Rows):
    """Settings' Sandboxes and Hidden from agents (2026-12-07): a card per sandbox profile from the
    test's own profiles directory (beside its routes.json), the door cards that ask it, this machine's
    line, Add a profile, and the user's hidden list; each change the one wb call the user's own is."""
    DESC = "Reads the docs CANARY-DESCRIPTION"

    def setUp(self):
        super().setUp()
        from workbench import profiles
        self.profiles = profiles
        self.runtime = Path(self.tmp.name) / "r"
        self.runtime.mkdir(mode=0o700)
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime)
        os.environ["WB_ROLES"] = str(Path(self.tmp.name) / "roles")  # the door cards: the shipped ones alone
        # this machine's fail-closed rules (another part's, test_profiles' too): none, on any kernel
        stub = mock.patch.object(context, "profile_refusal", lambda p: None, create=True)
        stub.start()
        self.addCleanup(stub.stop)
        self.routes.write_text(json.dumps({"v": 1, "day_usd": 5, "roles": {
            "trivial": {"via": "gpu", "api": "deepseek/deepseek-flash"},
            "significant": {"via": "api", "api": "deepseek/deepseek-flash"},
            "art": {"custom": True, "label": "Art", "about": "art", "generator": "image:grok"},
            "notes": {"custom": True, "label": "Notes", "about": "notes", "via": "gpu"}}}))

    def write(self, name: str, **doc) -> Path:
        d = self.profiles.directory()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        (path := d / f"{name}.json").write_text(json.dumps({"version": 1, **doc}))
        return path

    def two(self):
        """mail on an API model, holding the user's data, its socket its own; browse on this machine's."""
        self.write("mail", server="emacs-mail", model="any", private=True, role="trivial", socket="/srv/mail/mcp.sock",
                   description=self.DESC)
        self.write("browse", server="emacs-browse", model="local")
        settings.drop()

    def by(self) -> dict:
        settings.drop()
        return {r["key"]: r for r in settings.rows()}

    def test_a_profiles_card_shows_what_its_file_says_and_on_this_machines_model_holds_your_data_fixed(self):
        self.two()
        self.write("broken", raw="no json")  # a file wb can't follow: its state and Remove alone
        (self.profiles.directory() / "broken.json").write_text("{not json")
        rows = settings.rows()
        mine = [r["key"] for r in rows if r["group"] in ("sandboxes", "addprofile") or r["group"].startswith("profile:")]
        self.assertEqual(mine, ["sandbox-net", "sandbox-ready",
                                "profile-broken", "premove-broken",
                                "profile-browse", "pmodel-browse", "pprivate-browse", "prole-browse", "pcards-browse",
                                "pserver-browse", "premove-browse",
                                "profile-mail", "pabout-mail", "pmodel-mail", "pprivate-mail", "prole-mail", "pcards-mail",
                                "pserver-mail", "premove-mail", "add-profile"])
        by = {r["key"]: r for r in rows}
        # its card: titled by its name, in the Sandboxes section; its state as wb profiles says it
        self.assertEqual((by["profile-mail"]["card"], by["profile-mail"]["section"]), ("mail", "sandboxes"))
        self.assertEqual(by["profile-mail"]["text"], "Can't run now: it is not started: nothing is at its socket "
                         "/srv/mail/mcp.sock (start the server that serves it there).")
        self.assertTrue(by["profile-mail"]["ask"])
        self.assertEqual(by["pabout-mail"]["text"], self.DESC)
        self.assertEqual((by["pmodel-mail"]["value"], by["pprivate-mail"]["value"]), ("any", "yes"))
        self.assertNotIn("fixed", by["pprivate-mail"])
        self.assertEqual([c["label"] for c in by["pmodel-mail"]["choices"]], ["On this machine only", "The role's model"])
        self.assertIn("ids, counts and dates only, and it runs only with its network closed whole",
                      next(c["says"] for c in by["pprivate-mail"]["choices"] if c["value"] == "yes"))
        # on this machine's model it always holds your data: fixed, said why
        self.assertEqual((by["pprivate-browse"]["value"], by["pprivate-browse"]["fixed"], by["pprivate-browse"]["says"]),
                         ("yes", True, settings.HOLDS_LOCAL))
        # its role: each role that runs on a model (no generator's), and where it runs now
        role = by["prole-mail"]
        self.assertEqual(role["value"], "trivial")
        self.assertEqual([c["value"] for c in role["choices"]], ["significant", "trivial", "writing", "notes"])
        says = {c["value"]: c["says"] for c in role["choices"]}
        self.assertIn("runs on this machine's GPU, the router's pick.", says["trivial"])
        self.assertRegex(says["significant"], r"runs on .+ through .+\.$")
        self.assertEqual(by["prole-browse"]["value"], "significant")  # no role in its file: the default
        # the door cards that ask it, with their tools (the shipped two); none for a profile no card names
        self.assertEqual(by["pcards-mail"]["text"], "Cards that ask it: mail-triage (mail_list, mail_read alone).")
        self.assertEqual(by["pcards-browse"]["text"], "Cards that ask it: browse-report (every tool of its server).")
        self.write("docs", server="docs", model="local")
        cards = Path(os.environ["WB_ROLES"])
        cards.mkdir()
        (cards / "mail-sweep.md").write_text("---\ndescription: Sweep it\nprofile: mail\n---\nGo.\n")
        by = self.by()
        self.assertEqual(by["pcards-mail"]["text"],
                         "Cards that ask it: mail-sweep (every tool of its server); mail-triage (mail_list, mail_read alone).")
        # its server and socket under More, its own socket said as it is, the default said as such
        self.assertEqual((by["pserver-mail"]["text"], by["pserver-mail"]["more"]),
                         ("Its server is emacs-mail, reached at /srv/mail/mcp.sock.", True))
        self.assertIn("(the default, from its name)", by["pserver-browse"]["text"])
        self.assertEqual(by["pcards-docs"]["text"], "No door card asks it: only a conversation opened on it uses it.")
        self.assertTrue(by["premove-mail"]["more"])
        # `wb settings` lists them as a card each
        lines = cli.settings_lines(settings.rows())
        self.assertIn("Sandbox profile mail", lines)
        self.assertIn("  add-profile: Add a profile: wb profiles add <profile> --server NAME --model local|any "
                      "[--private] [--role ROLE] [--description TEXT] [--socket PATH], on the user's ask", lines)

    def test_the_section_says_whether_new_chat_is_on_and_a_delegate_token_is_made_and_where_to_fix_each(self):
        # the owner's first /sandbox (2026-12-07): no delegate token and New chat off stopped it first
        from workbench import chat
        row = self.by()["sandbox-ready"]
        self.assertEqual(row["text"], "New chat is off: turn it on under Web app, or no conversation opens on a profile; "
                         "no delegate token yet: a program that opens one for you (the emacs-os commander's /sandbox) "
                         "needs one, made on the Connect page.")
        self.assertTrue(row["ask"])
        chat.set_new_chat(True)
        chat.agent_add("bot")  # an agent's token is no delegate's
        chat.agent_add("emacs", as_user=True)
        row = self.by()["sandbox-ready"]
        self.assertEqual(row["text"], "New chat is on; delegate token: emacs.")
        self.assertNotIn("ask", row)

    def test_with_no_profile_the_section_says_what_one_is_and_offers_add_a_profile(self):
        by = self.by()
        self.assertEqual(by["sandbox-none"]["text"], settings.PROFILE_NONE)
        self.assertEqual(by["add-profile"]["group"], "addprofile")
        self.assertFalse(any(k.startswith(("pmodel-", "profile-")) for k in by))

    def test_each_profile_change_is_one_wb_profiles_add_force_rebuilt_from_its_file_with_one_field_changed(self):
        self.two()
        log = self.fake_wb()
        base = ["profiles", "add", "mail", "--server=emacs-mail"]
        tail = ["--socket=/srv/mail/mcp.sock", f"--description={self.DESC}", "--force"]
        for key, value, want in (
                ("pmodel-mail", "local", [*base, "--model=local", "--private", "--role=trivial", *tail]),
                ("pprivate-mail", "no", [*base, "--model=any", "--role=trivial", *tail]),
                ("prole-mail", "significant", [*base, "--model=any", "--private", "--role=significant", *tail]),
                # browse: its default socket and no description, so neither is written; no role, none
                ("pmodel-browse", "any", ["profiles", "add", "browse", "--server=emacs-browse", "--model=any", "--force"]),
                ("premove-mail", "remove", ["profiles", "remove", "mail"])):
            with self.subTest(key=key):
                got = settings.apply(key, value)
                self.assertTrue(got["ok"], got)
                self.assertEqual(json.loads(log.read_text().splitlines()[-1]), want)
        # Holds your data on this machine's model is never written: it always does
        with self.assertRaisesRegex(ValueError, "always holds your data"):
            settings.apply("pprivate-browse", "no")
        n = len(log.read_text().splitlines())
        (self.profiles.directory() / "mail.json").write_text("{")  # its file gone bad since the page drew it
        with self.assertRaisesRegex(ValueError, "can't be followed"):
            settings.apply("pmodel-mail", "any")
        self.assertEqual(len(log.read_text().splitlines()), n)

    def test_add_a_profiles_form_builds_its_wb_profiles_add_and_never_force(self):
        log = self.fake_wb()
        form = lambda **f: json.dumps({"name": "docs", "server": "docs-srv", "model": "any", "private": "yes",  # noqa: E731
                                       "role": "", "description": "", "socket": "", **f})
        for fields, want in (({}, ["--model=any", "--private"]),
                             ({"private": "no", "role": "writing"}, ["--model=any", "--role=writing"]),
                             ({"model": "local", "private": "no", "description": "Reads docs", "socket": "/srv/d.sock"},
                              ["--model=local", "--socket=/srv/d.sock", "--description=Reads docs"])):
            with self.subTest(fields):
                self.assertTrue(settings.apply("add-profile", form(**fields))["ok"])
                self.assertEqual(json.loads(log.read_text().splitlines()[-1]),
                                 ["profiles", "add", "docs", "--server=docs-srv", *want])
        for bad, said in (({"name": "../x"}, "1 to 32 of"), ({"server": "a b"}, ""), ({"model": "cloud"}, "local or any"),
                          ({"socket": "relative.sock"}, "")):
            with self.subTest(bad), self.assertRaises(ValueError) as e:
                settings.apply("add-profile", form(**bad))
            self.assertIn(said, str(e.exception))
        self.assertEqual(len(log.read_text().splitlines()), 3)

    def test_the_machine_line_says_whether_a_sandboxed_agents_network_closes_whole_and_if_not_why(self):
        from workbench import lane
        for kind, why, has, ask in ((None, "", "This machine closes a sandboxed agent's network whole", False),
                                    (None, "user namespaces are off (kernel.unprivileged_userns_clone=0)",
                                     "can't close a sandboxed agent's network whole: user namespaces are off "
                                     "(kernel.unprivileged_userns_clone=0). A profile that holds your data can't run here", True),
                                    ("seatbelt", "", "This Mac closes a sandboxed agent's network whole", False)):
            with self.subTest(kind=kind, why=why), mock.patch.object(lane, "kind", return_value=kind), \
                    mock.patch.object(context, "profile_net_why", return_value=why):
                row = self.by()["sandbox-net"]
                self.assertIn(has, row["text"])
                self.assertEqual(bool(row.get("ask")), ask)

    def home(self) -> Path:
        """A home of the test's own under the real one: a temp one lies in /tmp, which no lane hides."""
        import shutil
        import tempfile
        home = Path(tempfile.mkdtemp(dir=Path.home(), prefix=".wb-settings-test-"))
        self.addCleanup(shutil.rmtree, home, True)
        os.environ["HOME"] = str(home)  # Base puts the environment back
        return home

    def test_the_hidden_card_lists_each_path_with_remove_and_hides_a_new_one(self):
        home = self.home()
        (home / ".private").mkdir()
        conf = Path(os.environ["WB_COMMANDS"])
        conf.write_text(json.dumps({"hidden": ["~/.private", "~/.later"]}))
        by = self.by()
        hidden = [k for k in by if by[k]["group"] == "hidden"]
        self.assertEqual(hidden, ["hidden", "unhide-~/.private", "unhide-~/.later", "hide-add"])
        self.assertEqual(by["hidden"]["brief"], "2 paths")
        self.assertEqual((by["unhide-~/.private"]["label"], by["unhide-~/.private"]["text"]),
                         ("~/.private", "Hidden from every subagent."))
        self.assertEqual(by["unhide-~/.later"]["text"], "Not there yet: kept for when it is.")
        log = self.fake_wb()
        self.assertTrue(settings.apply("unhide-~/.later", "remove")["ok"])
        self.assertEqual(json.loads(log.read_text().splitlines()[-1]), ["hide", "--remove=~/.later"])
        self.assertTrue(settings.apply("hide-add", json.dumps({"path": "-rf"}))["ok"])  # never read as a flag
        self.assertEqual(json.loads(log.read_text().splitlines()[-1]), ["hide", "--", "-rf"])
        with self.assertRaises(ValueError):
            settings.apply("hide-add", json.dumps({"path": "  "}))

    def test_the_users_page_changes_the_hidden_list_and_a_profile_and_a_delegates_token_is_refused_both(self):
        # #1724: a delegate's token (WB_ACTOR web:<name>) speaks for the user, so a leaked one could take a
        # place off the hidden list or open a sandbox: refused by wb itself, the page saying wb's words;
        # hiding more is anyone's. The real wb, in the test's own state
        home = self.home()
        (home / ".private").mkdir()
        conf = Path(os.environ["WB_COMMANDS"])
        conf.write_text(json.dumps({"hidden": ["~/.private"]}))
        self.two()
        for key, value in (("unhide-~/.private", "remove"), ("pmodel-mail", "local"), ("premove-mail", "remove"),
                           ("add-profile", json.dumps({"name": "docs", "server": "d", "model": "local"}))):
            with self.subTest(key=key):
                got = settings.apply(key, value, via="bot")
                self.assertFalse(got["ok"], got)
                self.assertIn("is the user's alone, never a token's that speaks for them (bot): the user does it in "
                              "Settings or in a terminal of their own.", got["page"])
                self.assertNotIn("wb ", got["page"])
        self.assertEqual(json.loads(conf.read_text())["hidden"], ["~/.private"])
        self.assertEqual(self.profiles.load("mail").model, "any")
        self.assertFalse((self.profiles.directory() / "docs.json").exists())
        self.assertTrue(settings.apply("hide-add", json.dumps({"path": "~/.more"}), via="bot")["ok"])
        # the user's own page: each goes through, logged under one key with its value in a line
        self.assertTrue(settings.apply("pmodel-mail", "local")["ok"])
        self.assertEqual(self.profiles.load("mail").model, "local")
        self.assertTrue(settings.apply("unhide-~/.private", "remove")["ok"])
        self.assertEqual(json.loads(conf.read_text())["hidden"], ["~/.more"])
        self.assertTrue(settings.apply("premove-mail", "remove")["ok"])
        self.assertFalse((self.profiles.directory() / "mail.json").exists())
        from workbench import chat  # the log as written: changes() leaves out who a delegate's was by
        rows, _ = store.read_jsonl(chat.changes_path())
        got = [(c["key"], c["from"], c["to"], c["by"], c.get("via")) for c in reversed(rows)][:4]
        self.assertEqual(got, [("profile-mail", "local, holds your data, role trivial", "none", "web", None),
                               ("hidden", "~/.private, ~/.more", "~/.more", "web", None),
                               ("profile-mail", "any, holds your data, role trivial",
                                "local, holds your data, role trivial", "web", None),
                               ("hidden", "~/.private", "~/.private, ~/.more", "web", "bot")])
        self.assertEqual(settings.label_of("profile-mail"), "Sandbox profile mail")
        # wb hide's own refusal is the page's line
        got = settings.apply("hide-add", json.dumps({"path": "~"}))
        self.assertFalse(got["ok"])
        self.assertIn("it is the whole of / or of your home", got["page"])

    def test_key_for_reads_a_profile_or_hidden_list_change_and_never_a_listing(self):
        for argv, want in ((["profiles", "add", "x", "--server", "s", "--model", "any", "--force"], ("profile-x", "saved")),
                           (["profiles", "add", "x", "--server=s", "--model=any", "--description", "y z"], ("profile-x", "saved")),
                           (["profiles", "remove", "x"], ("profile-x", "removed")),
                           (["hide", "~/.a"], ("hidden", "~/.a")), (["hide", "--remove", "~/.a"], ("hidden", "~/.a")),
                           (["hide", "--remove=~/.a"], ("hidden", "~/.a")), (["hide", "--", "-a"], ("hidden", "-a")),
                           (["profiles"], None), (["profiles", "--json"], None), (["hide"], None)):
            with self.subTest(argv):
                self.assertEqual(settings.key_for(argv), want)


class ServerOptionsRow(Rows):
    """A started server's options (`args-<model id>`, `wb model args`; the owner, 2026-12-10: "the
    dashboard should be fully tuneable"): a row only for a model wb starts, set through the CLI's
    own path and logged as a row, and never an agent's to change."""
    MID = "strata/strata"

    def setUp(self):
        super().setUp()
        models.set_override(self.MID, "start", "serve-strata")

    def refused(self, *argv) -> tuple[int, str]:
        err = io.StringIO()
        with self.assertRaises(SystemExit) as e, redirect_stdout(io.StringIO()), redirect_stderr(err):
            cli.main(list(argv))
        return e.exception.code, err.getvalue()

    def test_wb_model_args_sets_prints_and_clears_a_started_servers_options(self):
        self.assertEqual(tw.run_wb("model", "args", self.MID), f"{self.MID}: no server options\n")
        out = tw.run_wb("model", "args", self.MID, "--", "-c", "4096", "--alias", "a b")
        self.assertEqual(out, f"{self.MID}: server options -c 4096 --alias 'a b'; they apply when wb next starts "
                              "it; OpenCode is told its 4K window too\n")                # its window flag's (optimize.set_window)
        self.assertEqual(models.server_args(models.resolve(self.MID)), ["-c", "4096", "--alias", "a b"])
        tw.run_wb("model", "args", self.MID, "--", "-c 8192 --alias 'x; y'")    # one string: shell words
        self.assertEqual(models.server_args(models.resolve(self.MID)), ["-c", "8192", "--alias", "x; y"])
        self.assertEqual(tw.run_wb("model", "args", self.MID), f"{self.MID}: server options -c 8192 --alias 'x; y'\n")
        self.assertIn("server options: -c 8192", tw.run_wb("models"))
        gpu = {g["id"]: g for g in json.loads(tw.run_wb("models", "--json"))["gpu"]}
        self.assertEqual((gpu[self.MID]["start"], gpu[self.MID]["args"]), (True, ["-c", "8192", "--alias", "x; y"]))
        self.assertNotIn("serve-strata", json.dumps(gpu))                     # never the command itself
        code, err = self.refused("model", "args", self.MID, "--", "-c 'open")
        self.assertEqual(code, 2)
        self.assertIn("close the quote", err)
        tw.run_wb("model", "args", self.MID, "--clear")
        self.assertNotIn("args", models._overrides()[self.MID])

    def test_a_model_without_a_start_command_takes_no_server_options(self):
        code, err = self.refused("model", "args", "ollama/qwen3.8-27b", "--", "-c", "4096")
        self.assertEqual(code, 2)
        self.assertIn("has no start command", err)
        self.assertNotIn("ollama/qwen3.8-27b", models._overrides())

    def test_an_agents_wb_call_cant_change_a_servers_options(self):
        with mock.patch.dict(os.environ, {"WB_TASK": "t-x"}):
            code, err = self.refused("model", "args", self.MID, "--", "-c", "4096")
            self.assertEqual(code, 3)
            self.assertIn("never the agent's", err)
            self.assertEqual(self.refused("model", "args", self.MID, "--clear")[0], 3)
        self.assertNotIn("args", models._overrides()[self.MID])

    def test_the_row_is_only_for_a_started_model_and_sets_through_wb_model_args(self):
        by = {r["key"]: r for r in settings.rows()}
        row = by[f"args-{self.MID}"]
        self.assertEqual([k for k in by if k.startswith("args-")], [f"args-{self.MID}"])   # Ollama's: none
        self.assertEqual((row["group"], row["kind"], row["text"]), ("gpu", "form", settings.ARGS_SAYS))
        self.assertTrue(row["label"].endswith(" server options"))
        self.assertEqual(settings._argv(row, json.dumps({"args": "-c 4096 --alias 'a b'"})),
                         ["model", "args", self.MID, "--", "-c 4096 --alias 'a b'"])
        self.assertEqual(settings._argv(row, json.dumps({"args": "  "})), ["model", "args", self.MID, "--clear"])
        self.assertEqual(settings.key_for(["model", "args", self.MID, "--", "-c 4096"]), (f"args-{self.MID}", "-c 4096"))
        self.assertEqual(settings.key_for(["model", "args", self.MID, "--", "-c", "--n=4"]),
                         (f"args-{self.MID}", "-c --n=4"))
        self.assertEqual(settings.key_for(["model", "args", self.MID, "--clear"]), (f"args-{self.MID}", ""))
        self.assertIsNone(settings.key_for(["model", "args", self.MID]))                  # a read
        got = settings.apply(f"args-{self.MID}", json.dumps({"args": "-c 4096 --alias 'a b'"}))
        self.assertTrue(got["ok"], got)
        self.assertEqual(models.server_args(models.resolve(self.MID)), ["-c", "4096", "--alias", "a b"])
        self.assertEqual(settings.current(f"args-{self.MID}"), "-c 4096 --alias 'a b'")
        settings.drop()
        row = {r["key"]: r for r in settings.rows()}[f"args-{self.MID}"]
        self.assertEqual(row["fields"][0]["value"], "-c 4096 --alias 'a b'")             # the box holds them
        from workbench import chat
        logged = [json.loads(x) for x in chat.changes_path().read_text().splitlines()]
        self.assertEqual([(c["key"], c["to"]) for c in logged], [(f"args-{self.MID}", "-c 4096 --alias 'a b'")])
