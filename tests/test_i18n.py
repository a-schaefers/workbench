"""The web app's translations (docs/translations.md; the owner, 2026-12-03, an idea from a friend's
app, our own code): the catalogs' check that CI runs (scripts/web.py `i18n check`), what the
extraction lists, the language a page is served in, `wb chat lang` and the state's `lang`. English
is the source and has no catalog: with none, the page is served exactly as it was."""
import http.client
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat  # noqa: E402
from tests.test_workbench import ROOT, Base, run_wb  # noqa: E402

sys.path.insert(0, str(ROOT / "scripts"))
import web  # noqa: E402

PAGE = (ROOT / "workbench" / "chat_static" / "index.html").read_bytes()


def no_shipped_catalog(test: Base) -> None:
    """chat.I18N, the shipped catalogs, an empty folder for ``test``: a test of the no-catalog
    default holds whatever languages a pull request ships (the 2026-12-04 review: six tests read
    the real folder, and the first catalog merged would have failed them)."""
    old = chat.I18N
    chat.I18N = Path(test.tmp.name) / "shipped-none"
    test.addCleanup(setattr, chat, "I18N", old)


class Catalogs(Base):
    """CI's check of the catalogs, and the rules it holds them to."""

    def test_every_shipped_catalog_is_well_formed_and_with_none_the_check_reads_no_source(self):
        # the owner, 2026-12-04: the groundwork costs page work nothing. A committed strings.json,
        # checked in CI, failed it on any reworded Settings row, refusal or story line (the review)
        self.assertEqual(web.check_catalogs(), [])
        real = web.strings
        web.strings = lambda *a: self.fail("the sources read with no catalog to hold to them")
        self.addCleanup(setattr, web, "strings", real)
        self.assertEqual(web.check_catalogs(Path(self.tmp.name) / "none"), [])

    def test_web_py_check_compares_the_scripts_alone_and_never_reads_the_pages_strings(self):
        # the review's blocker: `check` (CI's) held a list of settings.py's, chat.py's and the
        # story's sentences, so a Python-only reword failed two CI jobs and needed the TypeScript build
        built = {f.name: f.read_bytes() for f in web.STATIC.glob("*.js")}
        real_compile, real_strings = web.compile_into, web.strings
        web.compile_into = lambda out: built
        web.strings = lambda *a: self.fail("check read the page's strings")
        self.addCleanup(setattr, web, "compile_into", real_compile)
        self.addCleanup(setattr, web, "strings", real_strings)
        self.assertEqual(web.check(), [])

    def test_i18n_strings_prints_every_string_the_page_says_and_names_a_t_call_it_leaves_out(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(web.main(["i18n", "strings"]), 0)
        listed = json.loads(out.getvalue())["strings"]
        self.assertGreater(len(listed), 300)
        for said in ("Send a test", "Language", "Complex coding", "{count} task|{count} tasks"):
            self.assertIn(said, listed)
        self.assertEqual(err.getvalue(), "")
        src = Path(self.tmp.name) / "src"
        src.mkdir()
        (src / "x.ts").write_text("t('Kept')\nt(`Hi ${x}`)\n")
        old = web.SRC
        web.SRC = src
        self.addCleanup(setattr, web, "SRC", old)
        bad: list[str] = []
        found = web.strings(bad)
        self.assertIn("Kept", found)
        self.assertEqual(len(bad), 1, bad)
        self.assertIn("x.ts:2: t() takes a quoted string", bad[0])

    def test_i18n_strings_lists_connect_the_ask_cards_new_chat_and_asking_firsts_words_from_studio_py(self):
        # the rebase onto the threads' and Asking first's pages (2026-12-04): Connect, the ask cards,
        # New chat and the Asking first card came after the t() pass; Asking first's topics and
        # levels are studio.py's, which the card shows and the server-module scan never read
        from workbench import studio
        listed = web.strings()
        for said, where in (("Copy for an AI tool", "src/connect.ts"), ("Allow once", "src/asks.ts"),
                            ("Started in {repo}: {driver} runs it in the background.", "src/app.ts"),
                            ("Switch to {level}", "src/settings.ts"), ("Open Asking first", "src/studio.ts"),
                            (studio.LEVEL_SAYS["normal"], "studio.py"), (studio.TOPICS["github"][0], "studio.py"),
                            (studio._level_why("github", "never"), "studio.py")):
            with self.subTest(said=said):
                self.assertIn(where, listed.get(said, []))

    def test_each_language_offered_has_its_plural_forms_and_each_form_is_one_intl_names(self):
        # chat.LANGS ↔ web.PLURALS (Couplings): a language added to one and not the other could be
        # chosen with no forms to check its plurals by
        self.assertEqual(set(web.PLURALS), set(chat.LANGS) - {"en"})
        cldr = {"zero", "one", "two", "few", "many", "other"}
        for code, forms in web.PLURALS.items():
            with self.subTest(code=code):
                self.assertIn("other", forms)
                self.assertLessEqual(set(forms), cldr)

    def test_a_catalog_entry_with_other_placeholders_or_missing_plural_forms_fails_the_check(self):
        d = Path(self.tmp.name) / "cats"
        d.mkdir()
        (d / "de.json").write_text(json.dumps({
            "Send a test": "Test senden",                                        # right
            "Not sent: {why}": "Nicht gesendet: {grund}",                        # another placeholder
            "{count} task|{count} tasks": {"one": "{count} Aufgabe"},            # no `other`
            "Copy": {"one": "Kopie", "other": "Kopien"},                         # a plural for a t() source
            "Allow once": "",                                                    # blank
            "a string the page never says": "egal"}))                            # stale: counted, not wrong
        (d / "ar.json").write_text(json.dumps({"{count} task|{count} tasks": {"one": "مهمة", "other": "{count} مهام"}}))
        (d / "xx.json").write_text("{}")
        got = "\n".join(web.check_catalogs(d))
        self.assertIn("de.json: 'Not sent: {why}': placeholders ['grund'], the source's ['why']", got)
        self.assertIn("no 'other' form (de needs one, other)", got)
        self.assertIn("'Copy': a plural's forms", got)
        self.assertIn("empty", got)
        self.assertNotIn("Send a test", got)
        self.assertNotIn("never says", got)
        for form in ("zero", "two", "few", "many"):  # Arabic's six
            self.assertIn(f"no {form!r} form (ar needs", got)
        self.assertIn("xx.json: no such language here", got)
        self.assertEqual(len(web.check_catalogs(d)), 9, got)
        cover = web.coverage(d)
        self.assertTrue(any(line.startswith("de: ") and "1 the page no longer says" in line for line in cover), cover)

    def test_a_t_call_takes_one_quoted_literal_and_a_tn_call_its_english_forms(self):
        src = Path(self.tmp.name) / "x.ts"
        src.write_text("t('Plain {who}', { who })\nt(\"It's here\")\ntn('{count} file|{count} files', n)\n"
                       "t(`Hi ${x}`)\nt('a' + b)\ntn('{count} files', n)\nt(row.label)\nfoot(x)\nWB.t('no')\n"
                       "i18nKey('Group title')\n")
        found, bad = web.ts_strings(src)
        self.assertEqual(found, ["Plain {who}", "It's here", "{count} file|{count} files", "Group title"])
        self.assertEqual(len(bad), 3, bad)
        self.assertIn("x.ts:4: t() takes a quoted string, never a template literal", bad[0])
        self.assertIn("x.ts:5: t()'s source is one literal, never joined", bad[1])
        self.assertIn("x.ts:6: tn()'s source is its English forms, `one|other`", bad[2])

    def test_the_pages_html_words_are_found_as_i18n_dom_finds_them(self):
        # web._Page ↔ app.ts's i18nDom (Couplings): what one lists the other must look up
        page = Path(self.tmp.name) / "p.html"
        page.write_text('<html><head><title>No</title></head><body><p>Run <code>wb chat url</code> here.</p>'
                        '<div><span>One</span> two <b>Three</b></div><p data-story="x">Story</p>'
                        '<p translate="no">Name</p><button aria-label="Close it">×</button>'
                        '<input placeholder="Say  something"><script>no()</script></body></html>')
        self.assertCountEqual(web.html_strings(page),
                         ["Run `wb chat url` here.", "One", "two", "Three", "Close it", "Say something"])

    def test_a_server_modules_strings_are_its_prose_and_its_rows_one_word_labels(self):
        mod = Path(self.tmp.name) / "m.py"
        mod.write_text('"""A docstring is never shown."""\nLABEL = "Language"\nKEY = "lang"\n'
                       'ROW = {"Not a key": "A choice: {}"}\nSAID = f"Changed by {who}"\n'
                       'if x == "Compared away": pass\nre.compile("a pattern [^x]")\nPATH = "/a/path here"\n'
                       'FRAG = " · {value}"\n')
        self.assertEqual(sorted(web.py_strings(mod)), ["A choice: {value}", "Changed by {who}", "Language"])
        chat_like = Path(self.tmp.name) / "c.py"
        chat_like.write_text('def f():\n    return {"error": "upload refused: too big", "other": "not shown at all"}\n'
                             'raise UploadError("the file is gone")\n')
        self.assertEqual(sorted(web.py_strings(chat_like, ("error",), ("UploadError",))),
                         ["the file is gone", "upload refused: too big"])


class Served(Base):
    """The language a page is served in, from chat.json `lang` and the browser's Accept-Language."""

    def setUp(self):
        super().setUp()
        no_shipped_catalog(self)

    def catalogs(self) -> Path:
        d = Path(os.environ["WB_CHAT_CONFIG"]).parent / "i18n"  # the user's own: the test's
        d.mkdir(exist_ok=True)
        return d

    def test_with_no_catalog_every_page_is_english_and_served_exactly_as_it_was(self):
        # the default ships no catalog: English must look exactly as before
        self.assertEqual(chat.langs(), ["en"])
        for accept in (None, "de-DE,de;q=0.9", "ar", "*"):
            with self.subTest(accept=accept):
                self.assertEqual(chat.pick_lang(accept), "en")
        self.assertIs(chat.localized(PAGE, "en"), PAGE)
        self.assertIs(chat.localized(PAGE, "de"), PAGE)
        self.assertIsNone(chat.catalog("de"))

    def test_auto_takes_the_browsers_first_language_with_a_catalog_by_q_and_a_region_its_language(self):
        for code in ("de", "ar", "zh-CN"):
            (self.catalogs() / f"{code}.json").write_text("{}")
        self.assertEqual(chat.langs(), ["en", "ar", "de", "zh-CN"])
        cases = {"de-AT,de;q=0.9,en;q=0.8": "de", "fr-FR,fr;q=0.9,de;q=0.5": "de", "fr,en;q=0.5,de;q=0.9": "de",
                 "fr,en-GB;q=0.9,de;q=0.5": "en", "zh-TW,zh-Hant;q=0.9,ar;q=0.2": "ar", "zh-Hans-CN": "zh-CN",
                 "zh": "zh-CN", "AR-eg": "ar", "de;q=0": "en", "": "en", None: "en", "de;q=abc,ar": "de"}
        for accept, want in cases.items():
            with self.subTest(accept=accept):
                self.assertEqual(chat.pick_lang(accept, "auto"), want)
        self.assertEqual(chat.pick_lang("ar", "de"), "de")   # a setting is every device's
        self.assertEqual(chat.pick_lang("ar", "fr"), "en")   # one with no catalog: English

    def test_the_users_catalog_adds_to_and_wins_over_the_shipped_one_and_a_bad_entry_is_left_out(self):
        shipped = Path(self.tmp.name) / "shipped"
        shipped.mkdir()
        (shipped / "de.json").write_text(json.dumps({"Copy": "Kopieren", "Send": "Senden"}))
        (self.catalogs() / "de.json").write_text(json.dumps({"Send": "Abschicken", "Off": 3, "Done": "Fertig",
                                                              "{count} task|{count} tasks": {"one": "{count} Aufgabe", "other": "{count} Aufgaben"}}))
        old = chat.I18N
        chat.I18N = shipped
        self.addCleanup(setattr, chat, "I18N", old)
        self.assertEqual(chat.catalog("de"), {"Copy": "Kopieren", "Send": "Abschicken", "Done": "Fertig",
                                              "{count} task|{count} tasks": {"one": "{count} Aufgabe", "other": "{count} Aufgaben"}})
        (self.catalogs() / "de.json").write_text("{not json")  # a hand-edit that doesn't parse: the shipped one
        self.assertEqual(chat.catalog("de"), {"Copy": "Kopieren", "Send": "Senden"})

    def test_the_served_page_carries_its_language_its_direction_and_its_catalog_as_data(self):
        (self.catalogs() / "ar.json").write_text(json.dumps({"Send": "إرسال", "</script><script>x()": "<!--"}))
        page = chat.localized(PAGE, "ar").decode()
        self.assertEqual(re.findall(r"<html\b[^>]*>", page)[0].count('lang="ar" dir="rtl"'), 1)
        block = re.search(r'<script type="application/json" id="wb-i18n">(.*?)</script>\n</head>', page, re.S)
        self.assertIsNotNone(block)
        self.assertNotIn("<", block[1])                       # escaped: the data can't close its block
        data = json.loads(block[1])
        self.assertEqual(data["catalog"]["</script><script>x()"], "<!--")
        self.assertEqual(data["lang"], "ar")
        self.assertEqual(data["catalog"]["Send"], "إرسال")
        # the page reads it before it draws: i18n.js before story.js and app.js
        scripts = re.findall(r'<script src="/([a-z0-9]+)\.js"', page)
        self.assertEqual(scripts[:3], ["i18n", "story", "app"])
        (self.catalogs() / "de.json").write_text("{}")
        self.assertNotIn("dir=", re.findall(r"<html\b[^>]*>", chat.localized(PAGE, "de").decode())[0])

    def test_the_served_catalog_names_as_server_patterns_only_the_keys_no_page_script_says(self):
        # the 2026-12-04 review: '{n} running', the page's own, took wb's "<task>'s runner is still
        # running"; a page template is filled by the page, never matched
        (self.catalogs() / "de.json").write_text(json.dumps({
            "{n} running": "{n} laufen", "{task}'s runner is still running": "{task} läuft noch",
            "Send": "Senden", "{count} task|{count} tasks": {"one": "{count} Aufgabe", "other": "{count} Aufgaben"}}))
        page = chat.localized(PAGE, "de").decode()
        data = json.loads(re.search(r'id="wb-i18n">(.*?)</script>', page, re.S)[1])
        self.assertEqual(data["server"], ["{task}'s runner is still running"])

    def test_the_build_changes_with_a_language_file_and_never_with_another_file_beside_it(self):
        # the review: strings.json, never served, changed the build, and every open page reloaded
        cats = self.catalogs()
        before = chat.build()
        (cats / "strings.json").write_text("{}")
        (cats / "notes.json").write_text("{}")
        self.assertEqual(chat.build(), before)
        (cats / "de.json").write_text("{}")
        self.assertNotEqual(chat.build(), before)

    def test_in_english_the_server_serves_the_page_and_manifest_exactly_as_the_theme_alone_does(self):
        # the owner, 2026-12-04: English byte for byte as before, whatever the browser asks for, and
        # with a catalog installed too for a browser in English; the page's build meta is the one
        # addition (chat.built, wb server restart's reload, 2026-12-04)
        servers, _ = chat.make_servers(0)
        srv = servers[0]
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.RequestHandlerClass.hub.close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def get(path: str, accept: str | None) -> bytes:
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            c.request("GET", path, headers={"Host": "localhost", **({"Accept-Language": accept} if accept else {})})
            body = c.getresponse().read()
            c.close()
            return body
        manifest = get("/manifest.webmanifest", None)
        self.assertNotIn(b"lang", manifest)
        for accept in (None, "en-US,en;q=0.9", "de-DE,de;q=0.9", "ar", "zh-CN"):
            with self.subTest(accept=accept):
                self.assertEqual(get("/", accept), chat.built(chat.themed(PAGE)))
                self.assertEqual(get("/manifest.webmanifest", accept), manifest)
        (self.catalogs() / "de.json").write_text(json.dumps({"Send": "Senden"}))
        self.assertEqual(get("/", "en-GB,de;q=0.5"), chat.built(chat.themed(PAGE)))
        self.assertNotIn(b"wb-i18n", chat.themed(PAGE))

    def test_the_server_serves_the_page_in_the_setting_or_the_requests_language(self):
        (self.catalogs() / "de.json").write_text(json.dumps({"Send": "Senden"}))
        servers, _ = chat.make_servers(0)
        srv = servers[0]
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        self.addCleanup(srv.RequestHandlerClass.hub.close)
        threading.Thread(target=srv.serve_forever, daemon=True).start()

        def lang_of(accept: str | None) -> str:
            c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=5)
            c.request("GET", "/", headers={"Host": "localhost", **({"Accept-Language": accept} if accept else {})})
            body = c.getresponse().read().decode()
            c.close()
            return re.search(r'<html\b[^>]*\slang="([^"]*)"', body)[1]
        self.assertEqual((lang_of("de-CH,de;q=0.9"), lang_of("fr"), lang_of(None)), ("de", "en", "en"))
        # at auto, the default, the state has no `lang`: as before translations (test_chat_threads' golden)
        self.assertNotIn("lang", chat.snapshot())
        chat.set_lang("de")
        self.assertEqual(lang_of("fr"), "de")
        self.assertEqual(chat.snapshot()["lang"], "de")  # an open page hears of it, and loads again


class Command(Base):
    """`wb chat lang`: chat.json `lang`, set as the theme is."""

    def setUp(self):
        super().setUp()
        no_shipped_catalog(self)

    def conf(self) -> Path:
        return Path(os.environ["WB_CHAT_CONFIG"])

    def test_with_no_catalog_wb_chat_lang_says_none_is_installed_and_where_to_read_how_to_add_one(self):
        none = "no translations installed: docs/translations.md says how to add one"
        self.assertEqual(run_wb("chat", "lang").strip(), none)
        self.assertEqual(run_wb("chat", "lang", "auto").strip(), none)
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            run_wb("chat", "lang", "de")
        self.assertIn(f"wb server lang de: {none}", err.getvalue())
        self.assertFalse(self.conf().exists())                         # nothing written

    def test_wb_chat_lang_says_auto_by_default_and_sets_only_a_language_with_a_catalog(self):
        cats = self.conf().parent / "i18n"
        cats.mkdir()
        (cats / "uk.json").write_text("{}")
        self.assertEqual(run_wb("chat", "lang").strip(), "web app language: auto, the browser's own (default)")
        self.conf().write_text(json.dumps({"hosts": ["box.example.org"]}))
        err = io.StringIO()
        with redirect_stderr(err), self.assertRaises(SystemExit):
            run_wb("chat", "lang", "de")                                 # no catalog for it
        self.assertIn("de has no catalog yet (docs/translations.md", err.getvalue())
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_wb("chat", "lang", "klingon")
        (cats / "de.json").write_text("{}")
        self.assertEqual(run_wb("chat", "lang", "de").strip(), "web app language: Deutsch (de)")
        self.assertEqual(json.loads(self.conf().read_text()), {"hosts": ["box.example.org"], "lang": "de"})
        self.assertEqual(run_wb("chat", "lang", "auto").strip(), "web app language: auto, the browser's own (default)")
        for raw in ({"lang": "xx"}, {"lang": 3}, ["de"]):
            with self.subTest(raw=raw):
                self.conf().write_text(json.dumps(raw))
                self.assertEqual(chat.lang(), "auto")
        self.conf().write_text("[1]")                                    # not an object: never written over
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run_wb("chat", "lang", "de")
        self.assertEqual(self.conf().read_text(), "[1]")


class ErrorRow(unittest.TestCase):
    """A turn that failed on its host, as the page draws it (the batch's fifth review, 2026-12-05)."""

    APP = ROOT / "workbench" / "chat_static" / "app.js"

    def test_an_error_rows_host_error_class_is_drawn_with_its_other_classes_so_no_draw_wipes_it(self):
        # makeRow's classList.add was wiped by draw()'s className on the first draw: the
        # `.row.host-error .bubble` border never showed
        js = self.APP.read_text()
        line = next(x for x in js.splitlines() if "el.className = `row " in x)
        self.assertIn("${w.m.kind === 'error' ? ' host-error' : ''}", line)
        self.assertIn(".row.host-error .bubble", (self.APP.parent / "app.css").read_text())

    def test_an_error_rows_reset_on_another_day_says_its_day_and_one_today_its_time_alone(self):
        # a seven-day limit four days out read "the limit resets at 3:10 PM", today's to the user
        node = shutil.which("node")
        if not node:
            self.skipTest("no node")
        js = self.APP.read_text()
        clock = re.search(r"^\s*const clock = .*$", js, re.M).group(0)
        when = re.search(r"^(\s*)function resetWhen\(ts\) \{\n.*?^\1\}$", js, re.M | re.S).group(0)
        prog = ("const i18nLocales = () => ['en-US'];" + clock + "\n" + when + "\n"
                "const now = Math.floor(Date.now() / 1000), later = now + 4 * 86400;"
                "console.log(JSON.stringify({today: resetWhen(now), clockToday: clock(now), later: resetWhen(later),"
                " clockLater: clock(later), day: new Date(later * 1000).toLocaleDateString('en-US', {weekday: 'short', day: 'numeric'})}))")
        got = json.loads(subprocess.run([node, "-e", prog], capture_output=True, text=True, check=True,
                                        env={**os.environ, "TZ": "UTC"}).stdout)
        self.assertEqual(got["today"], got["clockToday"])
        self.assertNotEqual(got["later"], got["clockLater"])
        self.assertTrue(got["later"].endswith(got["clockLater"]), got)
        for part in got["day"].split():                                  # its weekday and its date
            self.assertIn(part, got["later"])
