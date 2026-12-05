"""The studio (`wb studio`, workbench/studio.py): what the driver finds it can use for pictures,
sound and video, found generically in its own shell (desktop entries, bundles, the drivers'
connected servers and how-tos, wb's engines), the user's page and paid limit (Settings writes,
logged), the driver's notes, How it will choose, and the checks a text-only model reads. Each test
runs in its own WB_HOME and WB_STUDIO, with a made-up XDG data directory, Claude Code and OpenCode
configs and PNGs written here with zlib."""
import argparse
import io
import itertools
import json
import os
import plistlib
import struct
import sys
import wave
import zlib
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from workbench import cli, context, services, settings, store, story, studio
from tests import test_workbench as tw  # the module: its test classes would run here too


def chunk(typ: bytes, body: bytes) -> bytes:
    return struct.pack(">I", len(body)) + typ + body + struct.pack(">I", zlib.crc32(typ + body) & 0xFFFFFFFF)


def paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
    return a if pa <= pb and pa <= pc else b if pb <= pc else c


def filtered(rows: list[bytes], bpp: int, filters=(0,)) -> bytes:
    """Scanlines with PNG's filters applied, each row's type taken in turn from ``filters``."""
    out, prev = bytearray(), bytes(len(rows[0]) if rows else 0)
    for y, row in enumerate(rows):
        ft = filters[y % len(filters)]
        line = bytearray()
        for i, x in enumerate(row):
            a = row[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            pred = (0, a, b, (a + b) >> 1, paeth(a, b, c))[ft]
            line.append((x - pred) & 255)
        out += bytes([ft]) + line
        prev = row
    return bytes(out)


def png(w: int, h: int, ctype: int, depth: int, data: bytes, plte: bytes = b"", trns: bytes | None = None,
        interlace: int = 0) -> bytes:
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, depth, ctype, 0, 0, interlace))
            + (chunk(b"PLTE", plte) if plte else b"") + (chunk(b"tRNS", trns) if trns is not None else b"")
            + chunk(b"IDAT", zlib.compress(data)) + chunk(b"IEND", b""))


def rgba_png(pixels: list[list[tuple]], filters=(0,)) -> bytes:
    """An 8-bit RGBA PNG of ``pixels`` (rows of (r, g, b, a))."""
    rows = [bytes(v for px in row for v in px) for row in pixels]
    return png(len(pixels[0]), len(pixels), 6, 8, filtered(rows, 4, filters))


class Studio(tw.Base):
    def setUp(self):
        super().setUp()
        tmp = Path(self.tmp.name)
        self.data = tmp / "xdg-data"
        self.apps_dir = self.data / "applications"
        self.apps_dir.mkdir(parents=True)
        self.claude = tmp / "claude-config"
        self.claude.mkdir()
        self.project = tmp / "game"
        (self.project / ".git").mkdir(parents=True)
        self.bin = tmp / "bin"
        self.bin.mkdir()
        os.environ.update(XDG_DATA_HOME=str(self.data), XDG_DATA_DIRS=str(tmp / "no-system-data"),
                          XDG_CONFIG_HOME=str(tmp / "xdg-config"), CLAUDE_CONFIG_DIR=str(self.claude),
                          PATH=str(self.bin))
        for name, cats, more in (("Krita", "Qt;KDE;Graphics;2DGraphics;RasterGraphics;", ""),
                                 ("Blender", "Graphics;3DGraphics;", ""),
                                 ("Audacity", "AudioVideo;Audio;AudioVideoEditing;", ""),
                                 ("Kdenlive", "Qt;KDE;AudioVideo;AudioVideoEditing;", ""),
                                 ("Hidden Painter", "Graphics;", "NoDisplay=true\n"),
                                 ("Text Editor", "Utility;TextEditor;", ""),
                                 ("Godot Engine", "Development;IDE;", "")):
            fid = "org.godotengine.Godot" if name.startswith("Godot") else name.replace(" ", "")
            self.desktop(fid, name, cats, more)
        # the look reads the made-up directories, whatever this machine is (its system Flatpak's too)
        mine = lambda: [d for d in studio.desktop_dirs() if d.is_relative_to(tmp)]  # noqa: E731
        apps = mock.patch.object(studio, "apps", lambda text="": studio.desktop_apps(mine(), text))
        apps.start()
        self.addCleanup(apps.stop)

    def desktop(self, fid: str, name: str, cats: str, more: str = "") -> None:
        (self.apps_dir / f"{fid}.desktop").write_text(
            f"[Desktop Entry]\nType=Application\nName={name}\nName[de]=Anders\nExec={fid.lower()}\n"
            f"Categories={cats}\n{more}[Desktop Action new]\nName=New window\n")

    def exe(self, name: str) -> None:
        f = self.bin / name
        f.write_text("#!/bin/sh\nexit 0\n")
        f.chmod(0o755)

    def wb(self, *argv) -> tuple[int, str, str]:
        out, err, code = io.StringIO(), io.StringIO(), 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def changes(self) -> list[dict]:
        rows, _ = store.read_jsonl(store.home() / "settings-changes.jsonl")
        return rows

    def look(self, page_text: str = "") -> dict:
        return studio.discover(self.project, page_text, studio.read_found())

    # --- found ---------------------------------------------------------------------------------

    def test_a_look_groups_apps_by_their_categories_and_skips_hidden_and_unnamed_ones(self):
        doc = self.look()
        got = {it["name"]: it["group"] for it in doc["items"] if "app" in it["how"]}
        self.assertEqual(got, {"Krita": "pictures", "Blender": "3d", "Audacity": "sound", "Kdenlive": "video"})
        # an app in none of the media categories joins only when How you work names it, by its
        # name or its desktop id's last part
        doc = self.look("I make a 2D game in godot; sprites in Krita.")
        self.assertEqual([it["group"] for it in doc["items"] if it["name"] == "Godot Engine"], ["other"])
        self.assertNotIn("Text Editor", [it["name"] for it in doc["items"]])
        self.assertEqual(doc["counts"]["apps"], 5)
        # where entries are: the user's, each XDG data directory, and Flatpak's exports (added to
        # XDG_DATA_DIRS only in a session started after the install)
        self.assertEqual(studio.desktop_dirs()[:3],
                         [self.apps_dir, Path(self.tmp.name) / "no-system-data" / "applications",
                          self.data / "flatpak" / "exports" / "share" / "applications"])
        self.assertIn(Path("/var/lib/flatpak/exports/share/applications"), studio.desktop_dirs())

    def test_players_and_viewers_are_not_tools_to_make_with_unless_they_edit_or_something_drives_them(self):
        # 30 of the owner's 57 "apps" were players, viewers and volume mixers (2026-12-02)
        for fid, name, cats in (("org.kde.elisa", "Elisa", "Qt;KDE;Audio;AudioVideo"),
                                ("org.kde.dragonplayer", "Dragon Player", "AudioVideo;Video;Player;"),
                                ("org.kde.gwenview", "Gwenview", "Graphics;Viewer;Photography;"),
                                ("org.kde.kwave", "Kwave", "AudioVideo;Audio;Player;Recorder;AudioVideoEditing;"),
                                ("com.obsproject.Studio", "OBS Studio", "AudioVideo;Recorder;"),
                                ("org.kde.okular", "Okular", "Graphics;Viewer;")):
            self.desktop(fid, name, cats)
        names = {it["name"] for it in self.look()["items"]}
        self.assertFalse(names & {"Elisa", "Dragon Player", "Gwenview", "Okular"}, names)
        self.assertLessEqual({"Kwave", "OBS Studio", "Krita"}, names)
        # How you work naming one, or a connection to it, keeps it
        self.assertIn("Gwenview", {it["name"] for it in self.look("I sort shots in Gwenview.")["items"]})
        (self.claude / ".claude.json").write_text(json.dumps({"mcpServers": {"okular": {"command": "okular-mcp"}}}))
        rows = [it for it in self.look()["items"] if it["name"] == "Okular"]
        self.assertEqual([r["how"] for r in rows], [["connected", "app"]])

    def test_a_connected_server_joins_its_apps_row_only_on_its_name_and_a_remote_one_says_where_files_go(self):
        (self.claude / ".claude.json").write_text(json.dumps({
            "mcpServers": {"krita-mcp": {"command": "krita-bridge", "env": {"TOKEN": "sekrit-token"}},
                           "pixelgen": {"type": "http", "url": "https://api.pixelgen.example/mcp",
                                        "headers": {"Authorization": "Bearer sekrit-header"}},
                           "blender": {"type": "sse", "url": "http://localhost:9876/sse"},
                           "lanbox": {"type": "http", "url": "http://192.168.1.20:8080/mcp"}},
            "projects": {str(self.project): {"mcpServers": {"sound-design": {"command": "x"}}}}}))
        (self.project / ".mcp.json").write_text(json.dumps({"mcpServers": {"tiledmap": {"command": "y"}}}))
        cfg = json.loads(Path(os.environ["WB_OPENCODE_CONFIG"]).read_text())
        cfg["mcp"] = {"servers": {"krita-mcp": {"type": "local", "command": ["krita-bridge"]},
                                  "audacity": {"type": "local", "command": ["a"]},
                                  "off-one": {"type": "local", "command": ["b"], "enabled": False}}}
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps(cfg))
        doc = self.look()
        items = {it["name"]: it for it in doc["items"]}
        self.assertEqual(items["Krita"]["how"], ["connected", "app"])  # the most direct first
        self.assertNotIn("only_in", items["Krita"])                  # both drivers have it
        self.assertEqual(items["Audacity"]["only_in"], "OpenCode")
        self.assertEqual(items["Blender"]["how"], ["connected", "app"])
        self.assertNotIn("online", items["Blender"])                 # localhost is this machine
        self.assertEqual((items["pixelgen"]["group"], items["pixelgen"]["online"], items["pixelgen"]["files_to"]),
                         ("other", True, "api.pixelgen.example"))
        # "sound-design" shares a word with no app's whole name: its own row, never a guess
        self.assertEqual(items["sound-design"]["group"], "other")
        self.assertNotIn("online", items["lanbox"])                  # the user's own network
        self.assertIn("tiledmap", items)                             # the project's .mcp.json
        self.assertNotIn("off-one", items)                           # turned off in OpenCode
        self.assertEqual(doc["counts"]["connected"], 7)
        said = json.dumps(doc)
        for secret in ("sekrit", "krita-bridge", "Bearer"):
            self.assertNotIn(secret, said)                           # names only, never a command or header

    def test_a_name_made_only_of_kind_words_pairs_only_exactly_never_with_a_generator_that_contains_it(self):
        # the live trial of 2026-12-03: the owner's `sfx` server (a jsfxr wrapper) read as wb's
        # moss-sfx generator, connected; a tool's own word still pairs (krita-mcp, Krita)
        t = studio.tokens
        self.assertFalse(studio.pairs(t("sfx"), t("moss-sfx")))
        self.assertFalse(studio.pairs(t("image"), t("z-image-turbo")))
        self.assertTrue(studio.pairs(t("sfx"), t("SFX")))
        self.assertTrue(studio.pairs(t("krita-mcp"), t("Krita")))
        self.assertTrue(studio.pairs(t("godot"), t("Godot Engine")))
        self.assertTrue(studio.pairs(t("moss-sfx"), t("moss-sfx-mcp")))

    def test_commands_the_page_names_pair_with_their_app_and_a_missing_one_is_said_missing(self):
        self.exe("ffmpeg")
        self.exe("krita")
        self.exe("tiled")
        doc = self.look("Sprites in `krita`, maps in `tiled`, palette `main.gpl`, and `nosuchtool`.")
        items = {it["name"]: it for it in doc["items"]}
        self.assertEqual(items["ffmpeg"]["group"], "video")
        self.assertNotIn("ffprobe", items)
        self.assertEqual(items["Krita"]["how"], ["command", "app"])
        self.assertEqual((items["tiled"]["group"], items["tiled"]["how"]), ("other", ["command"]))
        self.assertEqual((items["nosuchtool"]["how"], items["nosuchtool"]["missing"]), ([], True))
        self.assertNotIn("main.gpl", items)  # a file name, not a tool the user lacks
        self.assertEqual(doc["counts"]["commands"], 3)

    def test_howtos_join_a_tool_by_name_and_the_rest_are_only_counted(self):
        for root in (self.claude / "skills", self.project / ".claude" / "skills"):
            for name in ("krita", "write-release-notes"):
                (root / name).mkdir(parents=True, exist_ok=True)
                (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: d\n---\n")
        (self.project / ".claude" / "skills" / "blender-mcp").mkdir()
        (self.project / ".claude" / "skills" / "blender-mcp" / "SKILL.md").write_text("---\nname: b\n---\n")
        doc = self.look()
        items = {it["name"]: it for it in doc["items"]}
        self.assertEqual(items["Krita"]["how"], ["howto", "app"])
        self.assertEqual(items["Blender"]["how"], ["howto", "app"])
        self.assertEqual((doc["counts"]["howtos"], doc["howtos_other"]), (3, 1))
        self.assertNotIn("write-release-notes", items)

    def skill(self, name: str, text: str) -> None:
        (self.claude / "skills" / name).mkdir(parents=True, exist_ok=True)
        (self.claude / "skills" / name / "SKILL.md").write_text(text)

    # A paid media service reached through a skill and an API key alone was only "Other how-tos: 1"
    # on the owner's Studio page (2026-12-04)
    PIXELFORGE = ("---\nname: pixelforge\ndescription: >\n  One API for AI images and video.\n---\n"
                  "Send each request with `Authorization: Bearer $PIXELFORGE_API_KEY`.\n")

    # in Online services, apart from the local tools, since 2026-12-04; `makes` the group its
    # description says
    def test_a_howto_naming_an_api_key_is_an_online_service_making_what_its_description_says_and_counted(self):
        self.skill("pixelforge", self.PIXELFORGE)
        self.skill("write-release-notes", "---\nname: w\ndescription: release notes\n---\n")
        with mock.patch.dict(os.environ, PIXELFORGE_API_KEY="set"):
            doc = self.look()
        items = {it["name"]: it for it in doc["items"]}
        svc = items["pixelforge"]
        self.assertEqual((svc["group"], svc["how"], svc["key"], svc["key_set"], svc["makes"], svc["engine"]),
                         ("services", ["service"], "PIXELFORGE_API_KEY", True, ["pictures"], False))
        self.assertEqual((doc["counts"]["services"], doc["counts"]["howtos"], doc["howtos_other"]), (1, 2, 1))
        self.assertEqual(studio._tags(svc), "service, not set up as an engine yet: ask Claude to add it")
        self.assertIn("· 1 online services Claude can use", studio.report(doc, True)[1])
        groups = [line for line in studio.report(doc, True) if line.startswith("  ") and "(" in line.split(":")[0]]
        self.assertTrue(groups[-1].startswith("  Online services (1): pixelforge ("), groups)  # last, apart

    def test_an_engine_sharing_a_word_with_a_service_stays_its_own_and_only_its_exact_name_joins_it(self):
        # the owner, 2026-12-04: an engine named "vidlab-grok" (another maker's model run on a
        # service) took that service's how-to in as one Studio item: "its two different companies"
        images = Path(self.tmp.name) / "images.json"
        images.write_text(json.dumps({"pixelforge-grok": {"command": "true {out}", "online": True, "paid": True}}))
        self.skill("pixelforge", self.PIXELFORGE)
        with mock.patch.dict(os.environ, WB_IMAGES=str(images), PIXELFORGE_API_KEY="set"):
            items = {it["name"]: it for it in self.look()["items"]}
            self.assertEqual(items["pixelforge-grok"]["how"], ["generator"])
            self.assertEqual((items["pixelforge"]["how"], items["pixelforge"]["group"]), (["service"], "services"))
            images.write_text(json.dumps({"pixelforge": {"command": "true {out}"}}))
            items = {it["name"]: it for it in self.look()["items"]}
        self.assertEqual(items["pixelforge"]["how"], ["howto", "generator"])   # its exact name: one tool

    def test_a_service_whose_key_is_set_nowhere_is_tagged_with_the_variable_to_export(self):
        self.skill("pixelforge", self.PIXELFORGE.replace("images and video", "sound effects"))
        with mock.patch.dict(os.environ, {"PIXELFORGE_API_KEY": ""}):
            svc = {it["name"]: it for it in self.look()["items"]}["pixelforge"]
        self.assertEqual((svc["group"], svc["makes"], svc["key_set"]), ("services", ["sound"], False))
        self.assertEqual(studio._tags(svc), "service, needs PIXELFORGE_API_KEY: export it in your shell's startup file, not set up as an engine yet: ask Claude to add it")

    # The web app's server runs under systemd or launchd, which read no ~/.bashrc: a how-to's key
    # exported there must still read as set, which no test checked (the review, 2026-12-04)
    def test_a_howtos_key_only_the_login_shell_exports_reads_as_set_with_no_needs_tag(self):
        self.skill("pixelforge", self.PIXELFORGE)
        for cache in (services._login, services._login_env):
            cache.clear()
            self.addCleanup(cache.clear)
        login = {"PIXELFORGE_API_KEY": "pf-made-up-login"}
        with mock.patch.dict(os.environ, {"PIXELFORGE_API_KEY": ""}), \
                mock.patch.object(services, "_login_off", return_value=False), \
                mock.patch.object(services, "_login_read", return_value=login):
            doc = self.look()
        svc = {it["name"]: it for it in doc["items"]}["pixelforge"]
        self.assertIs(svc["key_set"], True)
        self.assertNotIn("needs", studio._tags(svc))
        self.assertNotIn("pf-made-up-login", json.dumps(doc))

    def test_a_howto_naming_no_api_key_stays_a_plain_howto_and_one_pairing_a_tool_joins_it(self):
        self.skill("pixelforge", "---\nname: pixelforge\ndescription: images\n---\nUse $PIXELFORGE_TOKEN.\n")
        self.skill("krita", "---\nname: krita\ndescription: paint\n---\nKRITA_API_KEY for its plugin.\n")
        doc = self.look()
        items = {it["name"]: it for it in doc["items"]}
        self.assertNotIn("pixelforge", items)
        self.assertEqual(items["Krita"]["how"], ["howto", "app"])
        self.assertNotIn("key", items["Krita"])
        self.assertEqual((doc["counts"]["services"], doc["howtos_other"]), (0, 1))

    # Naming the service in How you work made it a missing placeholder the how-to joined: "how-to,
    # named in How you work, not found here", no service (the review, 2026-12-04)
    def test_a_service_or_howto_named_in_how_you_work_is_found_and_never_said_not_found_here(self):
        self.skill("pixelforge", self.PIXELFORGE)
        self.skill("write-release-notes", "---\nname: w\ndescription: release notes\n---\n")
        with mock.patch.dict(os.environ, PIXELFORGE_API_KEY="set"):
            doc = self.look("Video through `pixelforge`; notes with `write-release-notes`.")
        items = {it["name"]: it for it in doc["items"]}
        svc = items["pixelforge"]
        self.assertEqual((svc["group"], svc["how"], svc["key"], svc["key_set"]),
                         ("services", ["service"], "PIXELFORGE_API_KEY", True))
        self.assertNotIn("missing", svc)
        self.assertEqual(studio._tags(svc), "service, not set up as an engine yet: ask Claude to add it")
        self.assertEqual(items["write-release-notes"]["how"], ["howto"])
        self.assertNotIn("missing", items["write-release-notes"])
        self.assertEqual(doc["counts"]["services"], 1)

    def test_a_skill_naming_another_providers_key_first_is_given_its_own(self):
        self.skill("pixelforge", self.PIXELFORGE.replace(
            "Send each", "Unlike OPENAI_API_KEY and OPENAI_API_KEY elsewhere, send each"))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "set", "PIXELFORGE_API_KEY": ""}):
            svc = {it["name"]: it for it in self.look()["items"]}["pixelforge"]
        self.assertEqual((svc["key"], svc["key_set"]), ("PIXELFORGE_API_KEY", False))
        self.assertEqual(studio._own_key("svc", ["A_API_KEY", "B_API_KEY", "B_API_KEY"]), "B_API_KEY")
        self.assertEqual(studio._own_key("svc", ["A_API_KEY", "B_API_KEY"]), "A_API_KEY")

    # The owner, 2026-12-04: a service added to services.json "adds as a thing in the what Claude can
    # use … in a separate category of studio from the local tools"
    def test_a_services_json_service_and_its_howto_are_one_online_service_and_a_roles_model_is_marked(self):
        tmp = Path(self.tmp.name)
        adapter = tmp / "pf.py"
        adapter.write_text("import json, sys\nprint(json.dumps([{'id': 'flux-x', 'kind': 'image'}, "
                           "{'id': 'clip-1', 'kind': 'video'}, {'id': 'clip-2', 'kind': 'video'}]))\n")
        Path(os.environ["WB_SERVICES"]).write_text(json.dumps({"pixelforge": {
            "label": "PixelForge", "models": f"{sys.executable} {adapter}", "command": f"{adapter} {{model}} {{out}}"}}))
        Path(os.environ["WB_ROUTES"]).write_text(json.dumps({"roles": {"art": {
            "custom": True, "label": "Art", "about": "concept art", "generator": "image:pixelforge/flux-x"}}}))
        from workbench import services
        services.refresh()
        self.skill("pixelforge", self.PIXELFORGE)
        with mock.patch.dict(os.environ, WB_IMAGES=str(tmp / "images.json"), WB_AUDIO=str(tmp / "audio.json"),
                             PIXELFORGE_API_KEY=""):
            doc = self.look()
        found = [it for it in doc["items"] if it["name"] == "pixelforge"]
        self.assertEqual(len(found), 1)   # one item: the entry and its how-to, merged on the exact name
        svc = found[0]
        self.assertEqual((svc["group"], svc["how"], svc["engine"], svc["models"], svc["makes"], svc["key"]),
                         ("services", ["howto", "service"], True, {"image": 1, "video": 2}, ["pictures", "video"],
                          "PIXELFORGE_API_KEY"))
        self.assertEqual(svc["used"], [{"role": "art", "kind": "image", "model": "flux-x", "listed": True}])
        self.assertEqual(doc["items"][-1]["group"], "services")   # after the local tools
        self.assertNotIn("pixelforge/flux-x", [it["name"] for it in doc["items"]])  # never "missing"
        self.assertEqual(doc["counts"]["services"], 1)
        self.assertEqual(studio._tags(svc), "how-to, service, needs PIXELFORGE_API_KEY: export it in your shell's startup file, 1 image + 2 video models, "
                                            "role art uses flux-x, online, paid")

    # The review, 2026-12-04: a how-to named otherwise than its services.json entry ("pixelforge-api")
    # showed as a second service "not set up as an engine yet", and a service never listed said nothing
    def test_a_howto_sharing_a_services_key_joins_it_and_a_service_never_listed_says_what_to_run(self):
        Path(os.environ["WB_SERVICES"]).write_text(json.dumps({"pixelforge": {
            "label": "PixelForge", "key": "PIXELFORGE_API_KEY", "models": "pf-adapter models",
            "command": "pf-adapter gen {model} {out}"}}))
        self.skill("pixelforge-api", self.PIXELFORGE)
        tmp = Path(self.tmp.name)
        with mock.patch.dict(os.environ, WB_IMAGES=str(tmp / "images.json"), WB_AUDIO=str(tmp / "audio.json"),
                             PIXELFORGE_API_KEY=""):
            doc = self.look("Pictures go through `pixelforge-api`.\n")
        svcs = [it for it in doc["items"] if it["group"] == "services"]
        self.assertEqual([it["name"] for it in svcs], ["pixelforge"])   # one service, set up already
        svc = svcs[0]
        self.assertEqual((svc["how"], svc["engine"], svc["listed"]), (["howto", "service"], True, False))
        self.assertNotIn("pixelforge-api", [it["name"] for it in doc["items"]])  # nor "not found here"
        self.assertEqual(studio._tags(svc), "how-to, service, needs PIXELFORGE_API_KEY: export it in your shell's startup file, "
                                            "no models listed yet: wb services refresh, online, paid")
        self.assertEqual(doc["howtos_other"], 0)

    def test_a_services_key_value_is_never_in_found_json(self):
        self.skill("pixelforge", self.PIXELFORGE)
        sentinel = "sk-sentinel-4f9a1c"
        os.environ["CLAUDECODE"] = "1"
        with mock.patch.dict(os.environ, PIXELFORGE_API_KEY=sentinel):
            code, out, _ = self.wb("studio")
        self.assertEqual(code, 0)
        written = studio.found_path().read_text()
        self.assertIn("PIXELFORGE_API_KEY", written)
        self.assertNotIn(sentinel, written)
        self.assertNotIn(sentinel, out)

    def test_a_server_only_one_driver_has_is_marked_whenever_both_drivers_are_here(self):
        (self.claude / ".claude.json").write_text(json.dumps({
            "mcpServers": {"pixelgen": {"type": "http", "url": "https://api.pixelgen.example/mcp"}}}))
        os.environ["OPENCODE_SESSION_ID"] = "ses_driver"  # OpenCode looks, with no servers of its own
        items = {it["name"]: it for it in self.look()["items"]}
        self.assertEqual(items["pixelgen"]["only_in"], "Claude Code")
        # Claude Code alone on this machine (no OpenCode config, none on PATH): nothing to tell apart
        del os.environ["OPENCODE_SESSION_ID"]
        os.environ["WB_OPENCODE_CONFIG"] = str(Path(self.tmp.name) / "no-opencode.json")
        items = {it["name"]: it for it in self.look()["items"]}
        self.assertNotIn("only_in", items["pixelgen"])

    def test_new_marks_only_what_the_last_look_lacked(self):
        code, out, _ = self.wb("studio")
        self.assertEqual(code, 0, out)
        first = studio.read_found()
        self.assertFalse(any(it["new"] for it in first["items"]))  # a first look has nothing to compare
        self.desktop("Inkscape", "Inkscape", "Graphics;VectorGraphics;")
        self.wb("studio")
        new = [it["name"] for it in studio.read_found()["items"] if it["new"]]
        self.assertEqual(new, ["Inkscape"])

    def test_a_look_keeps_how_claude_will_choose_and_the_recipes_seen_before(self):
        (self.project / ".workbench").mkdir()
        (self.project / ".workbench" / "recipe.md").write_text("Look: 32x32.\n")
        with mock.patch.object(os, "getcwd", lambda: str(self.project)):
            code, out, _ = self.wb("studio")
        self.assertEqual(code, 0, out)
        self.assertIn(f"Recipe: {self.project / '.workbench' / 'recipe.md'}", out)
        code, out, err = self.wb("studio", "choose", "Sprites -> Krita: on this computer (found)")
        self.assertEqual(code, 0, err)
        elsewhere = Path(self.tmp.name) / "elsewhere"
        elsewhere.mkdir()
        with mock.patch.object(os, "getcwd", lambda: str(elsewhere)):
            self.wb("studio")  # from elsewhere: no recipe here, the one seen kept
        doc = studio.read_found()
        self.assertEqual(doc["choose"], ["Sprites -> Krita: on this computer (found)"])
        self.assertIsNotNone(doc["choose_ts"])
        self.assertEqual([r["path"] for r in doc["recipes"]], [str(self.project / ".workbench" / "recipe.md")])

    def test_a_choose_written_while_a_look_runs_is_kept(self):
        self.wb("studio")
        real = studio.discover

        def slow_look(*args, **kwargs):  # How Claude will choose lands while this looks
            doc = real(*args, **kwargs)
            studio.choose(["Sprites -> Krita (found)"])
            return doc
        with mock.patch.object(studio, "discover", slow_look):
            studio.look(self.project)
        self.assertEqual(studio.read_found()["choose"], ["Sprites -> Krita (found)"])

    def test_an_opencode_drivers_eyes_are_read_from_the_cached_catalog_only(self):
        from types import SimpleNamespace
        from workbench import driver, models
        os.environ["OPENCODE_SESSION_ID"] = "ses_driver"
        seen = SimpleNamespace(config={"modalities": {"input": ["text", "image"]}}, kind="api", engine="")
        calls = []

        def lookup(mid, cached=False):
            calls.append(cached)
            return seen if mid == "prov/sees" else None
        with mock.patch.object(driver, "session_row", lambda s: {"model": "prov/sees"}), \
                mock.patch.object(models, "lookup", lookup):
            self.assertIs(studio.sees_images(), True)
        with mock.patch.object(driver, "session_row", lambda s: {"model": "prov/unknown"}), \
                mock.patch.object(models, "lookup", lookup):
            self.assertIsNone(studio.sees_images())  # not in the cache: unknown, never OpenCode started
        self.assertEqual(calls, [True, True])

    def test_found_json_is_written_only_from_the_drivers_shell(self):
        os.environ["WB_ACTOR"] = "web"  # the web server's child: its PATH is a copy, it has no keys
        code, out, _ = self.wb("studio")
        self.assertEqual(code, 0)
        self.assertIn("not saved", out)
        self.assertIsNone(studio.read_found())
        del os.environ["WB_ACTOR"]
        os.environ["WB_TASK"] = "some-task"  # an agent's shell
        self.wb("studio")
        self.assertIsNone(studio.read_found())
        del os.environ["WB_TASK"]
        os.environ["CLAUDECODE"] = "1"
        self.wb("studio")
        self.assertEqual((studio.read_found()["who"], studio.read_found()["sees_images"]), ("Claude", True))

    def test_mac_bundles_are_grouped_by_their_info_plist_category(self):
        root = Path(self.tmp.name) / "Applications"
        for path, info in (("Pixelmator Pro.app", {"CFBundleName": "Pixelmator Pro",
                                                   "LSApplicationCategoryType": "public.app-category.graphics-design"}),
                           ("Vendor/Cutter.app", {"CFBundleDisplayName": "Cutter",
                                                  "LSApplicationCategoryType": "public.app-category.video"}),
                           ("Mail.app", {"CFBundleName": "Mail",
                                         "LSApplicationCategoryType": "public.app-category.productivity"}),
                           ("Godot.app", {"CFBundleName": "Godot"})):
            (root / path / "Contents").mkdir(parents=True)
            with open(root / path / "Contents" / "Info.plist", "wb") as fh:
                plistlib.dump(info, fh)
        got = {a["name"]: a["group"] for a in studio.mac_apps([root], "the game is in Godot")}
        self.assertEqual(got, {"Pixelmator Pro": "pictures", "Cutter": "video", "Godot": "other"})

    def test_the_report_opens_with_asking_first_then_what_was_found_the_page_and_the_notes(self):
        # #1720 (2026-12-03): what asks first heads the report, the driver reads it before it acts;
        # the fixed "Asks before: any paid call …" tail it replaces asked at every paid call
        os.environ["CLAUDECODE"] = "1"
        code, out, _ = self.wb("studio")
        lines = out.splitlines()
        # #1720's own line: offers and merge are no stop before acting (the core's review, 2026-12-03)
        self.assertEqual(lines[0], "Asking first: normal · asks before: github, delete, real-person")
        self.assertEqual(lines[1], "What Claude can use (found now):")
        self.assertIn("How you work: not written", lines)
        self.assertIn("Claude's notes (0):", lines)
        self.assertFalse(any(x.startswith("Asks before:") for x in lines))
        self.assertLessEqual(lines.index("How you work: not written"), 16)
        doc = json.loads(self.wb("studio", "--json")[1])
        self.assertEqual(doc["asking"]["level"], "normal")
        self.assertEqual(set(doc["asking"]["asks"]), set(studio.TOPICS))
        # what a cached verdict reads, so a host refreshes on any of them (the core's review: a
        # Settings change of Posting to GitHub writes upstream.json alone), and the limit as a number
        self.assertEqual(doc["asking"]["inputs"], [str(p) for p in studio.ask_inputs()])
        self.assertIn(str(store.home() / "coding.json"), doc["asking"]["inputs"])
        self.assertIsNone(doc["asking"]["limit"])
        self.assertEqual(doc["asking"]["asks"]["offers"], {"ask": False, "why": "normal level: a one-line mention, "
                                                           "never a question", "how": "mention"})

    # --- the page and the limit ----------------------------------------------------------------

    def test_a_page_write_over_a_newer_version_is_refused_with_exit_3_and_changes_nothing(self):
        f = Path(self.tmp.name) / "page.txt"
        f.write_text("I make pixel art.\n")
        code, out, err = self.wb("studio", "page", "--set-file", str(f), "--base", "")
        self.assertEqual(code, 0, err)
        text, ver = studio.page()
        self.assertEqual(text, "I make pixel art.\n")
        self.assertIn(f"version {ver}", out)
        f.write_text("Something else.\n")
        code, out, err = self.wb("studio", "page", "--set-file", str(f), "--base", "")  # a stale draft
        self.assertEqual(code, 3)
        self.assertEqual(err.strip(), f"wb: How you work changed since version not written (now {ver}): "
                                      "read it again (wb studio page)")
        self.assertEqual(studio.page(), (text, ver))
        code, out, _ = self.wb("studio", "page")
        self.assertEqual(out, f"How you work (version {ver}, 1 line):\nI make pixel art.\n")

    def test_a_page_write_is_logged_in_line_counts_by_whoever_wrote_it_never_its_text(self):
        f = Path(self.tmp.name) / "page.txt"
        f.write_text("one\ntwo\nthree\n")
        os.environ["WB_ACTOR"] = "web"  # the web app's Save
        self.assertEqual(self.wb("studio", "page", "--set-file", str(f), "--base", "")[0], 0)
        base = studio.page()[1]
        f.write_text("one\nTWO\nthree\nfour\n")
        del os.environ["WB_ACTOR"]
        os.environ["CLAUDECODE"] = "1"
        code, out, _ = self.wb("studio", "page", "--set-file", str(f), "--base", base)
        self.assertEqual(out.splitlines()[-1], "How you work saved: +2 −1 lines")
        self.wb("studio", "page", "--set-file", str(f), "--base", studio.page()[1])  # the same text again: no row
        rows = self.changes()
        self.assertEqual([(r["key"], r["label"], r["from"], r["to"], r["by"]) for r in rows],
                         [("studio.page", "How you work", "not written", "3 lines", "web"),
                          ("studio.page", "How you work", "3 lines", "4 lines", "claude")])
        self.assertEqual(rows[1]["said"], "How you work saved: +2 −1 lines")
        self.assertEqual(rows[1]["version"], studio.page()[1])
        self.assertNotIn("TWO", json.dumps(rows))
        # the driver is told the first save as from "not written", never "from off"
        self.assertTrue(settings.change_said(rows[0]).startswith(
            "The user changed How you work from not written to 3 lines on the web app."))

    def test_a_drivers_unasked_page_write_is_logged_as_its_own_and_stamped_for_the_web_apps_toast(self):
        # The owner, 2026-12-02: How you work is kept by the driver as it learns the user, no yes
        # asked ("automatically molded to him"), so the user's only view of those writes is Recent
        # changes and the toast: each must name the driver (Claude or OpenCode), never "you", and
        # carry the line counts the toast says ("Claude changed How you work (+1 −0 lines).")
        from workbench import chat
        f = Path(self.tmp.name) / "page.txt"
        text = ""
        for env, by in (({"CLAUDECODE": "1"}, "claude"), ({"OPENCODE_SESSION_ID": "ses_abc123"}, "opencode")):
            with self.subTest(by=by), mock.patch.dict(os.environ, env):
                text += f"Sprites stay 32x32 ({by}).\n"
                f.write_text(text)
                code, out, err = self.wb("studio", "page", "--set-file", str(f), "--base", studio.page()[1])
                self.assertEqual(code, 0, err)
                self.assertEqual(self.changes()[-1]["by"], by)
                rev = json.loads((chat.chat_dir() / settings.REV).read_text())
                self.assertEqual((rev["key"], rev["by"], rev["said"]),
                                 ("studio.page", by, "How you work saved: +1 −0 lines"))

    def test_an_empty_page_is_refused_unless_allowed_and_a_big_one_always(self):
        f = Path(self.tmp.name) / "page.txt"
        f.write_text("  \n")
        code, _, err = self.wb("studio", "page", "--set-file", str(f), "--base", "")
        self.assertEqual(code, 1)
        self.assertIn("--allow-empty", err)
        self.assertEqual(self.wb("studio", "page", "--set-file", str(f), "--base", "", "--allow-empty")[0], 0)
        f.write_text("x" * (studio.PAGE_MAX + 1))
        code, _, err = self.wb("studio", "page", "--set-file", str(f), "--base", studio.page()[1])
        self.assertEqual(code, 1)
        self.assertIn("8,000 at most", err)
        self.assertEqual(self.wb("studio", "page", "--set-file", str(f))[0], 2)  # no --base: no blind write

    def test_the_limit_is_set_logged_and_said_in_wb_studio_asks(self):
        self.assertEqual(self.wb("studio", "limit")[1], "Ask before paid media over: off (no limit: Asking first decides)\n")
        code, out, _ = self.wb("studio", "limit", "$2")
        self.assertEqual(out, "Ask before paid media over: $2 a request, was off\n")
        self.assertEqual(json.loads(studio.config_path().read_text()), {"ask_paid_over_usd": 2.0})
        self.assertEqual(self.wb("studio", "asks", "spend")[1],
                         "spend: doesn't ask (normal level; your paid limit asks over $2 a request)\n")
        self.wb("studio", "limit", "2")  # unchanged: no row
        self.wb("studio", "limit", "off")
        self.assertEqual([(r["key"], r["label"], r["from"], r["to"]) for r in self.changes()],
                         [("studio.limit", "Ask before paid media over", None, 2.0),
                          ("studio.limit", "Ask before paid media over", 2.0, "off")])
        # a thousands comma isn't a decimal one ($1, said nothing), and under a cent shows as $0.00
        for bad in ("-1", "0", "lots", "1,000", "0.001"):
            with self.subTest(value=bad):
                self.assertEqual(self.wb("studio", "limit", bad)[0], 2)
        self.assertIsNone(studio.limit())
        self.assertEqual((studio.parse_limit("0,50"), studio.parse_limit("$2.499")), (0.5, 2.5))

    def test_the_views_sentences_come_from_the_story_naming_the_driver(self):
        self.assertNotIn("Claude", json.dumps(studio.view_texts("opencode")))
        self.assertEqual(studio.view_texts("claude-code")["precedence"],
                         "When these disagree: what you say in the chat wins, then the project's recipe, then "
                         "How you work, then Claude's notes.")

    def test_the_studio_folder_is_a_path_variable_and_kept_from_agents(self):
        self.assertIn("WB_STUDIO", store.PATH_VARS)
        os.environ["WB_STUDIO"] = str(Path(self.tmp.name) / "elsewhere" / "studio")
        self.assertIn(os.path.realpath(os.environ["WB_STUDIO"]), context.private_paths())
        self.assertEqual(settings.key_for(["studio", "page", "--set-file", "f", "--base", "x"]),
                         ("studio.page", "edit"))
        self.assertEqual(settings.key_for(["studio", "limit", "3"]), ("studio.limit", "3"))
        self.assertIsNone(settings.key_for(["studio", "limit"]))  # a read
        self.assertIsNone(settings.key_for(["studio", "learn", "x"]))  # notes aren't settings

    # --- notes and choose ------------------------------------------------------------------------

    def test_notes_keep_thirty_with_short_ids_and_drop_by_id_or_number(self):
        with mock.patch.object(store, "now", side_effect=(float(i) for i in itertools.count(1))):
            for i in range(studio.NOTES_MAX + 1):
                code, out, err = self.wb("studio", "learn", f"tool fact {i}")
                self.assertEqual(code, 0, err)
        rows = studio.notes()
        self.assertEqual(len(rows), studio.NOTES_MAX)
        self.assertEqual(rows[0]["text"], "tool fact 1")  # the oldest went
        self.assertTrue(all(len(r["id"]) == 6 for r in rows) and len({r["id"] for r in rows}) == len(rows))
        self.assertEqual(self.wb("studio", "learn", "tool fact 5")[1].split(":")[0], "Already noted")
        newest = rows[-1]
        code, out, _ = self.wb("studio", "learn", "--drop", newest["id"])
        self.assertEqual(out, f"Dropped {newest['id']}: tool fact 30\n")
        code, out, _ = self.wb("studio", "learn", "--drop", "1")  # the newest now
        self.assertEqual(out.split(":")[1].strip(), "tool fact 29")
        self.assertEqual(self.wb("studio", "learn", "--drop", "zzzzzz")[0], 2)
        self.assertEqual(self.wb("studio", "learn", "x" * (studio.NOTE_CHARS + 1))[0], 2)
        code, out, _ = self.wb("studio", "learned")
        self.assertEqual(out.splitlines()[0], "Claude's notes (28):")
        self.assertTrue(out.splitlines()[1].endswith("tool fact 28"))
        self.assertEqual(self.changes(), [])  # never a setting

    def test_choose_takes_five_tagged_lines_and_refuses_an_untagged_one(self):
        self.assertEqual(self.wb("studio", "choose", "x (found)")[0], 1)  # nothing found yet
        self.wb("studio")
        ok = ["Sprites -> Krita (your page)", "Clips -> online, asks over $2 (your limit)", "Cuts -> ffmpeg (found)",
              "Blender open first (note a1b2c3)", "Levels by the recipe (recipe)"]
        self.assertEqual(self.wb("studio", "choose", *ok)[0], 0)
        self.assertEqual(studio.read_found()["choose"], ok)
        # a note by its id only: its number in `wb studio learned` moves with every note added
        for bad in (["no tag here"], ok + ["one more (default)"], ["x" * 75 + " (found)"],
                    ["Blender open first (note 2)"]):
            with self.subTest(lines=bad):
                self.assertEqual(self.wb("studio", "choose", *bad)[0], 2)
        self.assertEqual(studio.read_found()["choose"], ok)

    # --- check ------------------------------------------------------------------------------------

    def test_check_reads_a_pngs_size_alpha_colours_and_palette_through_every_filter(self):
        red, green, blue, half = (255, 0, 0, 255), (0, 255, 0, 255), (0, 0, 255, 255), (9, 9, 9, 128)
        pixels = [[red, (0, 0, 0, 0), half, (1, 2, 3, 0)], [green, (0, 0, 0, 0), half, (5, 5, 5, 0)],
                  [blue, (0, 0, 0, 0), half, (0, 0, 0, 0)], [red, (7, 0, 0, 0), half, (0, 0, 0, 0)]]
        files = Path(self.tmp.name)
        for filters in ((0,), (1,), (2,), (3,), (4,), (0, 1, 2, 3, 4)):
            with self.subTest(filters=filters):
                (files / "s.png").write_bytes(rgba_png(pixels, filters))
                line, ok = studio.check_line(files / "s.png")
                self.assertTrue(ok)
                self.assertEqual(line, f"{files / 's.png'}: image (png) 4x4 · alpha yes: 50% clear, 25% partly · "
                                       "4 colours besides clear")
        (files / "main.gpl").write_text("GIMP Palette\nName: main\nColumns: 4\n#\n"
                                        "255   0   0\tRed\n  0 255   0 Green\n")
        code, out, _ = self.wb("studio", "check", str(files / "s.png"), "--palette", str(files / "main.gpl"))
        self.assertEqual(code, 0)
        self.assertTrue(out.rstrip().endswith("2 colours off the palette (5 pixels)"), out)
        (files / "all.hex").write_text("#ff0000\n00ff00\n0000ff\n090909\n")
        self.assertIn("palette exact", self.wb("studio", "check", str(files / "s.png"), "--palette",
                                               str(files / "all.hex"))[1])

    def test_check_decodes_palette_gray_sixteen_bit_and_interlaced_pngs(self):
        files = Path(self.tmp.name)
        # 2-bit palette, 3x2, index 0 clear through tRNS
        rows = [bytes([0b00011000]), bytes([0b10010000])]  # 0,1,2 / 2,1,0
        (files / "p.png").write_bytes(png(3, 2, 3, 2, filtered(rows, 1), plte=bytes([0, 0, 0, 255, 0, 0, 0, 0, 255]),
                                          trns=bytes([0])))
        # 16-bit gray, 2x1: 0 and 65535, 0 clear through tRNS
        (files / "g.png").write_bytes(png(2, 1, 0, 16, filtered([b"\x00\x00\xff\xff"], 2), trns=b"\x00\x00"))
        # 8-bit RGB, Adam7: 3x3, every pixel its own colour but two
        grid = [[(x * 80, y * 80, 7) for x in range(3)] for y in range(3)]
        grid[2][2] = grid[0][0]
        raw = b""
        for xs, ys, xi, yi in studio.ADAM7:
            rows = [bytes(v for x in range(xs, 3, xi) for v in grid[y][x]) for y in range(ys, 3, yi)]
            rows = [r for r in rows if r]
            raw += filtered(rows, 3, (4, 1)) if rows else b""
        (files / "i.png").write_bytes(png(3, 3, 2, 8, raw, interlace=1))
        self.assertEqual([studio.check_line(files / n)[0].split(": ", 1)[1] for n in ("p.png", "g.png", "i.png")],
                         ["image (png) 3x2 · alpha yes: 33% clear, 0% partly · 2 colours besides clear",
                          "image (png) 2x1 · alpha yes: 50% clear, 0% partly · 1 colour besides clear",
                          "image (png) 3x3 · alpha no · 8 colours"])

    def test_check_says_another_formats_alpha_from_its_pixels_and_skips_a_huge_one(self):
        files = Path(self.tmp.name)
        made, calls = files / "magick-made.png", files / "magick-calls"
        magick = self.bin / "magick"  # writes what png32 writes: RGBA, alpha channel or not
        magick.write_text(f"#!{sys.executable}\nimport shutil, sys\nopen({str(calls)!r}, 'a').write(sys.argv[1] + '\\n')\n"
                          f"shutil.copy({str(made)!r}, sys.argv[2].removeprefix('png32:'))\n")
        magick.chmod(0o755)
        gif = files / "opaque.gif"
        gif.write_bytes(b"GIF89a" + (2).to_bytes(2, "little") * 2 + b"\0" * 20)
        made.write_bytes(rgba_png([[(1, 1, 1, 255), (2, 2, 2, 255)], [(3, 3, 3, 255), (1, 1, 1, 255)]]))
        self.assertEqual(studio.check_line(gif), (f"{gif}: image (gif) 2x2 · alpha no · 3 colours", True))
        made.write_bytes(rgba_png([[(1, 1, 1, 255), (0, 0, 0, 0)], [(3, 3, 3, 255), (1, 1, 1, 255)]]))
        self.assertEqual(studio.check_line(gif)[0],
                         f"{gif}: image (gif) 2x2 · alpha yes: 25% clear, 0% partly · 2 colours besides clear")
        # over PIXELS_MAX: said from the header, never converted or inflated whole
        big = files / "big.gif"
        big.write_bytes(b"GIF89a" + (3000).to_bytes(2, "little") + (2000).to_bytes(2, "little") + b"\0" * 20)
        self.assertEqual(studio.check_line(big)[0],
                         f"{big}: image (gif) 3000x2000 · colours not counted: over 4 megapixels")
        self.assertEqual(calls.read_text().count("big.gif"), 0)
        huge = files / "huge.png"  # its image data isn't zlib at all: never inflated, so never unreadable
        huge.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 3000, 2000, 8, 6, 0, 0, 0))
                         + chunk(b"IDAT", b"not zlib") + chunk(b"IEND", b""))
        self.assertEqual(studio.check_line(huge),
                         (f"{huge}: image (png) 3000x2000 · colours not counted: over 4 megapixels", True))

    def test_check_reads_a_wavs_length_rate_and_channels_without_ffmpeg(self):
        f = Path(self.tmp.name) / "beep.wav"
        with wave.open(str(f), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(8000)
            w.writeframes(b"".join(struct.pack("<h", 32767 if i % 2 else -32768) for i in range(4000)))
        line, ok = studio.check_line(f)  # PATH is the test's empty bin: no ffmpeg, no ffprobe
        self.assertTrue(ok)
        self.assertEqual(line, f"{f}: sound 0.5 s · 8000 Hz · 1 channel · loudness and true peak: need ffmpeg · "
                               "peak 0 dBFS · clipped 100%")
        # a sound nothing here reads is unread: exit 1, as a broken picture
        (Path(self.tmp.name) / "bad.wav").write_bytes(b"garbage not audio at all")
        code, out, _ = self.wb("studio", "check", str(f), str(Path(self.tmp.name) / "bad.wav"))
        self.assertEqual(code, 1)
        self.assertIn("bad.wav: sound, unreadable here", out)
        gone = Path(self.tmp.name) / "gone.png"
        self.assertEqual(studio.check_line(gone), (f"{gone}: not found", False))
        (Path(self.tmp.name) / "notes.txt").write_text("hello")
        code, out, _ = self.wb("studio", "check", str(Path(self.tmp.name) / "notes.txt"))
        self.assertEqual(code, 1)
        self.assertIn("not a picture, sound or video wb reads", out)

    # --- the weekly check -------------------------------------------------------------------------

    def test_scout_shows_the_studio_section_only_with_a_look_or_a_page(self):
        self.assertEqual(studio.scout_lines(), [])
        studio.write_page("I make chiptune music.\n", "")
        # declined offers are a pull request's or an install's: How you work is the driver's to
        # keep, never offered (the owner, 2026-12-02); kept in wb notes with the other answers (#1751)
        cli.add_note("declined: the ArtCraft skills install, 12-02")
        lines = studio.scout_lines()
        self.assertEqual(lines[1], "studio (pictures, sound and video: wb studio)")
        self.assertIn("  How you work: 1 line · paid limit: off (no limit: Asking first decides)", lines)
        self.assertIn("declined: the ArtCraft skills install, 12-02", lines[-2])
        self.assertIn("at most 3 suggestions", lines[-1])
        self.assertIn("never suggest a looser money limit", lines[-1])
        scout = (tw.ROOT / "workbench" / "cli.py").read_text()
        self.assertIn("for line in studio.scout_lines():", scout)

    def test_wb_studio_and_its_learned_print_the_declined_offers_wb_notes_keep_for_a_session_in_any_mode(self):
        # #1751's review (2026-12-04): declined offers were among the driver's notes these print;
        # moved to wb notes, which only a workbench-mode session is handed, a plain session that
        # reads the studio lost them and could make a declined offer again
        cli.add_note("Offers: schedules: no")
        studio.studio_dir().mkdir(parents=True, exist_ok=True)
        store.write_json(studio.notes_path(), {"v": 1, "notes": [
            {"id": "a1b2c3", "ts": 1.0, "text": "declined: a PR to the paint app, 12-03"},
            {"id": "d4e5f6", "ts": 2.0, "text": "The 3D app needs its window open."}]})
        said = "Declined offers (never made again; wb notes): declined: a PR to the paint app, 12-03"
        code, out, _ = self.wb("studio")
        self.assertEqual(code, 0, out)
        lines = out.splitlines()
        self.assertIn(said, lines)                                     # moved first, then printed
        self.assertEqual(lines[lines.index(said) - 1].split(" ", 2)[0], "d4e5f6")  # right under the notes
        self.assertEqual(json.loads(self.wb("studio", "--json")[1])["declined"],
                         ["declined: a PR to the paint app, 12-03"])
        code, out, _ = self.wb("studio", "learned")
        self.assertEqual((code, out.splitlines()[-1]), (0, said))
        self.assertNotIn("Offers: schedules", out)                     # an answer that isn't a no stays wb notes'
        cli._write_notes(["Offers: schedules: no"])
        self.assertNotIn("Declined offers", self.wb("studio", "learned")[1])

    def test_the_weekly_prompt_points_at_scouts_studio_section_in_both_hosts(self):
        for rel in ("mod/hooks/register.tsx", "opencode-plugin/commands.ts"):
            with self.subTest(host=rel):
                body = (tw.ROOT / rel).read_text()
                note = body[body.index("SCOUT_NOTE =") :]
                self.assertTrue(note.split("'", 2)[1].startswith("[workbench] The weekly model check is due."))
                self.assertIn("Act on what it flags, its Studio section too when it has one.", note[:2000])


class DeclinedOffers(tw.Base):
    """Declined offers in one store, wb notes (#1751, the owner-approved Studio vs Settings review,
    2026-12-04): what Asking's `offers` answers were already kept in, which workbench mode reads, now
    shown in Studio with a Drop by id; the ones the studio's notes held before are moved there."""

    def wb(self, *argv) -> tuple[int, str, str]:
        out, err, code = io.StringIO(), io.StringIO(), 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def old_notes(self, *texts: str) -> list[dict]:
        rows = [{"id": f"{i:06x}", "ts": float(i), "text": t} for i, t in enumerate(texts, 1)]
        studio.studio_dir().mkdir(parents=True, exist_ok=True)
        store.write_json(studio.notes_path(), {"v": 1, "notes": rows})
        return rows

    def test_declined_lines_in_the_studios_notes_move_to_wb_notes_every_line_kept_past_its_cap(self):
        mine = [f"Preference {i}" for i in range(cli.NOTES_MAX)]
        (store.home() / "notes.md").write_text("".join(f"- {n}\n" for n in mine) + "- declined: a schedule, 11-30\n")
        self.old_notes("declined: a schedule, 11-30", "The 3D app needs its window open.",
                       "declined: the ArtCraft skills install, 12-02")
        self.assertEqual(studio.move_declined(), 2)
        # one already there word for word kept once; the cap no reason to lose a line
        self.assertEqual(cli._notes(), mine + ["declined: a schedule, 11-30", "declined: the ArtCraft skills install, 12-02"])
        self.assertEqual([r["text"] for r in studio.notes()], ["The 3D app needs its window open."])
        before = (store.home() / "notes.md").read_bytes(), studio.notes_path().read_bytes()
        self.assertEqual(studio.move_declined(), 0)                       # done once: nothing written again
        self.assertEqual(((store.home() / "notes.md").read_bytes(), studio.notes_path().read_bytes()), before)

    def test_a_move_cut_short_after_wb_notes_was_written_finishes_with_no_line_twice(self):
        # notes.md is written first: a crash before the studio's notes lost the line leaves it in both
        self.old_notes("declined: the ArtCraft skills install, 12-02")
        with mock.patch.object(studio, "_write_notes", side_effect=OSError("disk full")), self.assertRaises(OSError):
            studio.move_declined()
        self.assertEqual(cli._notes(), ["declined: the ArtCraft skills install, 12-02"])
        self.assertEqual(len(studio.notes()), 1)
        code, out, _ = self.wb("notes")                                   # the next call finishes it
        self.assertEqual((code, out), (0, "1. declined: the ArtCraft skills install, 12-02\n"))
        self.assertEqual(studio.notes(), [])

    def test_wb_studio_learn_of_a_declined_offer_keeps_it_in_wb_notes_and_says_so(self):
        code, out, _ = self.wb("studio", "learn", "declined: a PR to the paint app, 12-03")
        self.assertEqual(code, 0)
        self.assertEqual(out, "Noted in wb notes, with the other answers to offers: declined: a PR to the paint app, 12-03\n")
        self.assertEqual(cli._notes(), ["declined: a PR to the paint app, 12-03"])
        self.assertEqual(studio.notes(), [])
        code, out, _ = self.wb("studio", "learn", "declined: a PR to the paint app, 12-03")
        self.assertTrue(out.startswith("Already noted in wb notes"))
        self.assertEqual(len(cli._notes()), 1)
        with self.assertRaises(ValueError):                               # the store's own refusal, whoever calls it
            studio.learn("Declined: an install")

    def test_a_declined_offer_is_kept_with_twenty_preferences_and_never_uses_up_their_slots(self):
        # #1751's second review (2026-12-04): counted with the preferences, the 21st line was refused
        # (`20 notes already`), so a newly declined offer could only be kept by dropping one of the
        # user's own notes, or was lost and offered again; wb studio learn "declined: …" never failed
        mine = [f"Preference {i}" for i in range(cli.NOTES_MAX)]
        for t in mine:
            self.assertEqual(self.wb("notes", "add", t)[0], 0)
        code, out, err = self.wb("studio", "learn", "declined: a PR to the paint app, 12-03")
        self.assertEqual(code, 0, err)
        self.assertTrue(out.startswith("Noted in wb notes"))
        self.assertEqual(self.wb("notes", "add", "declined: an install, 12-04")[0], 0)
        self.assertEqual(cli._notes(), mine + ["declined: a PR to the paint app, 12-03", "declined: an install, 12-04"])
        code, _, err = self.wb("notes", "add", "Reviews: short")          # a 21st preference still refused
        self.assertEqual(code, 1)
        self.assertIn(f"{cli.NOTES_MAX} notes already", err)
        cli._write_notes(mine[:-1] + ["declined: a PR to the paint app, 12-03"])
        self.assertEqual(self.wb("notes", "add", "Reviews: short")[0], 0)  # declined lines take no preference's slot

    def test_wb_notes_help_says_drop_takes_numbers_or_ids_as_the_code_does(self):
        # #1751's second review (2026-12-04): the help (wb notes -h, wb completion, wb man) still said
        # numbers only after drop learned a note's id
        sub = next(a for a in cli.parser()._actions if isinstance(a, argparse._SubParsersAction))
        args = next(a for a in sub.choices["notes"]._actions if a.dest == "args")
        self.assertEqual(args.help, "the note (add), or its numbers or ids (drop)")

    def test_the_thirty_first_declined_offer_drops_the_oldest_declined_one_never_a_preference(self):
        # the cap the studio's notes gave declined offers before #1751 (the 31st drops the oldest)
        no = [f"declined: offer {i}, 12-01" for i in range(cli.DECLINED_MAX)]
        cli._write_notes(["Offers: schedules: no"] + no)
        self.assertEqual(cli.add_note("declined: offer new, 12-04"), ("declined: offer new, 12-04", True))
        self.assertEqual(cli._notes(), ["Offers: schedules: no"] + no[1:] + ["declined: offer new, 12-04"])
        cli._write_notes(["Offers: schedules: no"] + no + ["declined: extra, 12-02"])  # a move kept past the cap
        cli.add_note("declined: offer newer, 12-04")
        self.assertEqual(cli._notes(), ["Offers: schedules: no"] + no[2:] + ["declined: extra, 12-02",
                                                                             "declined: offer newer, 12-04"])

    def test_wb_notes_drop_takes_a_notes_id_and_refuses_one_no_note_has_now(self):
        for t in ("Offers: workbench patches: no", "Reviews: short", "Specs: one page"):
            self.wb("notes", "add", t)
        code, out, _ = self.wb("notes", "drop", cli.note_id("Reviews: short"))
        self.assertEqual((code, out), (0, "1. Offers: workbench patches: no\n2. Specs: one page\n"))
        code, _, err = self.wb("notes", "drop", cli.note_id("Reviews: short"))
        self.assertEqual(code, 1)
        self.assertIn("it was dropped or changed since it was listed", err)
        self.assertEqual(len(cli._notes()), 2)                            # nothing else dropped
        code, out, _ = self.wb("notes", "drop", "2")                      # numbers as before
        self.assertEqual((code, out), (0, "1. Offers: workbench patches: no\n"))
        code, out, _ = self.wb("notes", "add", "Offers: workbench patches: no")
        self.assertEqual((code, out), (0, "1. Offers: workbench patches: no\n"))  # not twice


class AskingFirst(tw.Base):
    """Asking first (#1720, the owner, 2026-12-03): one level (studio.json's `ask_level`), the user's
    own lines in How you work's Asking section, and studio.asks, the one function every gate reads.
    The levels are the owner's (2026-12-04): never asks nothing, normal (the default) only before
    GitHub, a merge, a real person's likeness and an erase for good, careful the old high."""

    def wb(self, *argv) -> tuple[int, str, str]:
        out, err, code = io.StringIO(), io.StringIO(), 0
        with redirect_stdout(out), redirect_stderr(err):
            try:
                cli.main(list(argv))
            except SystemExit as e:
                code = e.code or 0
        return code, out.getvalue(), err.getvalue()

    def changes(self) -> list[dict]:
        rows, _ = store.read_jsonl(store.home() / "settings-changes.jsonl")
        return rows

    def test_each_topic_at_each_level_is_the_owners_table(self):
        # (never, normal, careful): True asks, and how. The keys are an API the gates, the mods and
        # the instructions name, so the table is pinned whole, keys and order (#1720, 2026-12-04)
        want = {"github": ((False, "no"), (True, "every"), (True, "every")),
                "spend": ((False, "no"), (False, "no"), (True, "every")),
                "roles": ((False, "no"), (False, "no"), (True, "every")),
                "installs": ((False, "no"), (False, "no"), (True, "every")),
                "settings": ((False, "no"), (False, "no"), (True, "every")),
                "gpu-time": ((False, "no"), (False, "no"), (True, "every")),
                "delete": ((False, "no"), (True, "every"), (True, "every")),
                "real-person": ((False, "no"), (True, "once"), (True, "once")),
                "offers": ((False, "mention"), (False, "mention"), (True, "every")),
                "merge": ((False, "no"), (True, "branch"), (True, "branch")),
                "media-picks": ((False, "no"), (False, "no"), (True, "every")),
                "coding": ((False, "no"), (False, "no"), (True, "every")),
                "updates": ((False, "no"), (False, "no"), (True, "every"))}
        self.assertEqual(studio.LEVELS, ("never", "normal", "careful"))
        self.assertEqual(list(studio.TOPICS), list(want))
        self.assertEqual(studio.ask_level(), "normal")  # nothing written: normal
        for i, level in enumerate(studio.LEVELS):
            studio.set_ask_level(level)
            got = studio.asks_all()
            for topic, row in want.items():
                with self.subTest(level=level, topic=topic):
                    self.assertIs(studio.asks(topic)[0], row[i][0])
                    self.assertEqual((got[topic]["ask"], got[topic]["how"]), row[i])
                    self.assertEqual(studio.verdict(topic, level=level)[2], row[i][1])
                    self.assertEqual(got[topic]["line"], "default")
        # normal asks only before these four (offers and merge stay out of "asks before:")
        studio.set_ask_level("normal")
        self.assertEqual(studio.asking_line(), "Asking first: normal · asks before: github, delete, real-person")
        self.assertEqual({k for k, v in studio.asks_all().items() if v["ask"]}, {"github", "delete", "real-person",
                                                                                 "merge"})
        studio.set_ask_level("never")
        self.assertEqual(studio.asking_line(), "Asking first: never · asks before: nothing")
        self.assertEqual(studio.asks("delete", level="normal")[1], "normal level: an erase that can't be undone")
        self.assertEqual(studio.asks("github", level="never")[1], "never level: done and said in one line")
        self.assertEqual(studio.asks("merge", level="never")[1], "never level: merges and says so")
        self.assertEqual(studio.asks("offers", level="normal")[1], "normal level: a one-line mention, never a question")
        self.assertEqual(studio.asks("spend", level="normal")[1], "normal level")
        with self.assertRaises(KeyError):
            studio.asks("no-such-topic")
        with self.assertRaises(ValueError):
            studio.asks("spend", level="loud")
        store.write_json(studio.config_path(), {"ask_level": "extreme"})  # odd: normal
        self.assertEqual(studio.ask_level(), "normal")

    def test_an_old_stored_level_reads_as_its_new_one_and_the_file_is_left_as_it_is(self):
        # the levels before 2026-12-04 (#1720): low and medium are normal, high is careful; nothing
        # rewrites studio.json just to migrate it
        for old, new in (("low", "normal"), ("medium", "normal"), ("high", "careful")):
            with self.subTest(old=old):
                store.write_json(studio.config_path(), {"ask_level": old, "ask_paid_over_usd": 2})
                before = studio.config_path().read_bytes()
                self.assertEqual(studio.ask_level(), new)
                self.assertEqual(studio.asks_all()["spend"]["ask"], new == "careful")
                self.assertEqual(studio.asks("github", level=old), studio.asks("github", level=new))
                self.assertEqual(studio.asking_line().split(" · ")[0], f"Asking first: {new}")
                self.assertEqual(settings.current(settings.STUDIO_LEVEL), new)
                self.assertEqual(studio.config_path().read_bytes(), before)

    def test_a_line_in_how_you_work_beats_the_level_both_ways(self):
        studio.write_page("I make sprites.\n\n## Asking\n- never ask: spend (2026-12-03: \"stop asking me about money\")\n"
                          "- always ask: installs\n", "")
        studio.set_ask_level("careful")
        self.assertEqual(studio.asks("spend"), (False, 'your line in How you work: never ask (2026-12-03: "stop asking '
                                                       'me about money")'))
        studio.set_ask_level("normal")
        self.assertEqual(studio.asks("installs"), (True, "your line in How you work: always ask"))
        self.assertIs(studio.asks("github")[0], True)  # no line: the level's
        # "never ask: github" is honoured: GitHub posting asks at normal only while no line says not to
        studio.set_ask("github", "never")
        self.assertIs(studio.asks("github")[0], False)
        # a later line for the same key wins; the grammar's case and a `*` bullet are read too
        studio.write_page("## Asking\n* Always Ask: Spend\n- never ask: spend\n", studio.page()[1])
        self.assertIs(studio.asks("spend", level="careful")[0], False)
        # a line outside the section is the user's prose, never read
        studio.write_page("- never ask: delete\n## Asking\n", studio.page()[1])
        self.assertIs(studio.asks("delete", level="normal")[0], True)

    def test_the_users_lines_beat_every_level_both_ways(self):
        # #1720 (2026-12-04): "the user's lines in How you work beat the level at every level, both
        # ways": always asks even at never, never stops asking even at careful
        for level in studio.LEVELS:
            for topic in studio.TOPICS:
                for mode, want in (("always", True), ("never", False)):
                    with self.subTest(level=level, topic=topic, line=mode):
                        text = f"## Asking\n- {mode} ask: {topic}\n"
                        ask, why, how = studio.verdict(topic, text=text, level=level)
                        self.assertIs(ask, want)
                        self.assertEqual((why, how), (f"your line in How you work: {mode} ask", "every" if want else "no"))
        # at never an offer is a mention; the user's "never ask: offers" makes none, and no merge offer
        self.assertEqual(studio.verdict("offers", text="## Asking\n- never ask: offers\n", level="never")[2], "no")

    def test_an_unknown_key_is_kept_shown_and_ignored(self):
        studio.write_page("Intro.\n\n## Asking\n- never ask: frobnicate (my typo)\nKeep this note.\n\n## Palettes\n"
                          "16 colours.\n", "")
        self.assertNotIn("frobnicate", studio.asks_all())
        self.assertEqual([(r["key"], r["known"]) for r in studio.asking_lines()], [("frobnicate", False)])
        code, out, _ = self.wb("studio", "asks")
        self.assertEqual(out.splitlines()[-1], "In How you work, not a topic (ignored): frobnicate")
        self.assertEqual(self.wb("studio", "ask", "frobnicate", "never")[0], 2)  # never written as a topic
        # a known topic's line goes in the section, after its last line; the rest stays as written
        self.assertEqual(self.wb("studio", "ask", "spend", "never", "--said", "no money questions")[0], 0)
        day = __import__("time").strftime("%Y-%m-%d")
        self.assertEqual(studio.page()[0], "Intro.\n\n## Asking\n- never ask: frobnicate (my typo)\nKeep this note.\n"
                                           f"- never ask: spend ({day}: \"no money questions\")\n\n## Palettes\n16 colours.\n")
        self.assertEqual(self.wb("studio", "ask", "spend", "default")[0], 0)
        self.assertEqual(studio.page()[0], "Intro.\n\n## Asking\n- never ask: frobnicate (my typo)\nKeep this note.\n\n"
                                           "## Palettes\n16 colours.\n")

    def test_a_choice_made_in_settings_before_the_slider_reads_as_the_users_line(self):
        # the migration: Posting to GitHub, Orchestrator coding and Keep tools up to date, as chosen
        from workbench import upstream
        self.assertIs(studio.asks("github")[0], True)       # no upstream.json: the level's
        store.write_json(upstream.path(), {"mode": "auto"})
        self.assertEqual(studio.asks("github"), (False, "Settings › Posting to GitHub: Automatic"))
        store.write_json(upstream.path(), {"mode": "daily"})  # the default: no choice to carry
        self.assertEqual(studio.asks("github"), (True, "normal level"))
        store.write_json(store.home() / "coding.json", {"mode": "ask"})
        self.assertEqual(studio.asks("coding", level="never"), (True, "Settings › Orchestrator coding: Ask me first"))
        store.write_json(store.home() / "coding.json", {"mode": "decide"})
        self.assertIs(studio.asks("coding", level="careful")[0], False)
        studio.set_updates_mode("ask")
        self.assertIs(studio.asks("updates", level="never")[0], True)
        # How you work's line beats the old choice either way
        store.write_json(upstream.path(), {"mode": "auto"})
        studio.set_ask("github", "always")
        studio.set_ask("coding", "always")
        self.assertEqual((studio.asks("github")[0], studio.asks("coding")[0]), (True, True))

    def test_an_unset_paid_limit_asks_nothing_below_careful_and_a_set_one_asks_once_crossed(self):
        # the nagcheck (2026-12-03): Off meant "ask before any paid call"; only a number is a limit now
        self.assertEqual(studio.asks("spend", 0.40), (False, "normal level"))
        self.assertIs(studio.asks("spend", 0.40, level="careful")[0], True)
        studio.set_limit(2.0)
        self.assertEqual(studio.asks("spend"), (False, "normal level; your paid limit asks over $2 a request"))
        self.assertIs(studio.asks("spend", 1.5)[0], False)
        self.assertEqual(studio.asks("spend", 3.0), (True, "over your paid limit, $2 a request"))
        # a paid limit the user set isn't the level's: never still asks past it (#1720, 2026-12-04)
        self.assertEqual(studio.asks("spend", 3.0, level="never"), (True, "over your paid limit, $2 a request"))
        studio.set_ask("spend", "never")  # the user's line beats their own older limit
        self.assertIs(studio.asks("spend", 3.0)[0], False)

    def test_wb_studio_level_prints_sets_logs_and_refuses_an_agent(self):
        self.assertEqual(self.wb("studio", "level"), (0, "Asking first: normal\n", ""))
        os.environ["CLAUDECODE"] = "1"
        self.assertEqual(self.wb("studio", "level", "careful")[1], "Asking first: careful, was normal\n")
        self.assertEqual(json.loads(studio.config_path().read_text()), {"ask_level": "careful"})
        self.assertEqual(self.wb("studio", "level", "loud")[0], 2)
        # the old names are taken and written as their new ones (#1720, 2026-12-04)
        self.assertEqual(self.wb("studio", "level", "low")[1], "Asking first: normal, was careful\n")
        self.assertEqual(json.loads(studio.config_path().read_text()), {"ask_level": "normal"})
        self.assertEqual(self.wb("studio", "level", "medium")[1], "Asking first: normal\n")
        self.assertEqual(self.wb("studio", "level", "high")[1], "Asking first: careful, was normal\n")
        os.environ["WB_TASK"] = "a-task"  # an agent never answers for the user
        code, _, err = self.wb("studio", "level", "never")
        self.assertEqual(code, 1)
        self.assertIn("an agent can't change what the user is asked", err)
        self.assertEqual(studio.ask_level(), "careful")
        self.assertEqual([(r["key"], r["label"], r["from"], r["to"], r["by"]) for r in self.changes()],
                         [("studio.level", "Asking first", "normal", "careful", "claude"),
                          ("studio.level", "Asking first", "careful", "normal", "claude"),
                          ("studio.level", "Asking first", "normal", "careful", "claude")])

    def test_wb_studio_ask_writes_one_line_says_it_in_one_line_and_is_logged_by_the_driver(self):
        studio.write_page("I make sprites.\nKeep my originals.\n", "")
        os.environ["CLAUDECODE"] = "1"
        code, out, err = self.wb("studio", "ask", "spend", "never", "--said", "stop asking me about money")
        # under a level a line makes it Custom from that level, said in the same line (#1747)
        self.assertEqual((code, out, err), (0, "Added to How you work: never ask about spend; "
                                               "Asking first: custom (from normal)\n", ""))
        text = studio.page()[0]
        self.assertTrue(text.startswith("I make sprites.\nKeep my originals.\n\n## Asking\n- never ask: spend ("), text)
        self.assertIn('"stop asking me about money")', text)
        [row] = self.changes()
        self.assertEqual((row["key"], row["label"], row["from"], row["to"], row["by"], row["said"], row["version"]),
                         ("studio.ask-spend", "Asking first: Spending money", "default", "never", "claude",
                          "Added to How you work: never ask about spend; Asking first: custom (from normal)",
                          studio.page()[1]))
        self.assertEqual(self.wb("studio", "ask", "spend", "default", "--said", "ask me about money again")[1],
                         "Removed from How you work: never ask about spend\n")
        self.assertEqual(studio.page()[0], "I make sprites.\nKeep my originals.\n")
        self.assertEqual(self.wb("studio", "ask", "spend", "default")[1],
                         "How you work unchanged: spend follows Asking first (normal)\n")
        self.assertEqual(len(self.changes()), 2)  # the no-op logs nothing

    def test_custom_unlocks_every_topic_from_the_level_it_was_on_and_reads_as_that_level(self):
        # #1747 (the owner, 2026-12-04): "if you choose high and then custom then you'd unlock the
        # individual sliders while starting from a high position"; ask_level stays the base
        studio.set_ask_level("careful")
        before = studio.asks_all()
        self.assertEqual(self.wb("studio", "level", "custom")[1], "Asking first: custom (from careful), was careful\n")
        self.assertEqual(json.loads(studio.config_path().read_text()), {"ask_level": "careful", "ask_custom": True})
        self.assertTrue(studio.is_custom())
        self.assertEqual(studio.asks_all(), before)                  # nothing moved: every switch where careful had it
        self.assertEqual(studio.page(), ("", ""))                    # and no line written for it
        self.assertEqual(self.wb("studio", "level"), (0, "Asking first: custom (from careful)\n", ""))
        self.assertTrue(studio.asking_line().startswith("Asking first: custom (from careful) · asks before: "))
        self.assertEqual(self.wb("studio", "level", "custom")[1], "Asking first: custom (from careful)\n")
        # a switch is its line, beating the base as a line always did; a topic with none follows the base
        self.wb("studio", "ask", "spend", "never")
        self.assertIs(studio.asks("spend")[0], False)
        self.assertTrue(studio.asks("spend")[1].startswith("your line in How you work: never ask"))
        self.assertEqual(studio.asks("roles"), (True, "careful level"))
        self.assertEqual(self.wb("studio", "ask", "spend", "default")[1], "Removed from How you work: never ask about spend\n")
        self.assertTrue(studio.is_custom())                          # a default keeps Custom
        self.assertEqual([r["key"] for r in self.changes()], ["studio.level", "studio.ask-spend", "studio.ask-spend"])
        self.assertEqual((self.changes()[0]["from"], self.changes()[0]["to"]), ("careful", "custom"))

    def test_a_line_under_a_level_switches_to_custom_from_it_in_the_same_write(self):
        # #1747: the card's grayed switch and the driver's "don't ask me about X" both unlock the grid
        studio.set_ask_level("never")
        os.environ["CLAUDECODE"] = "1"
        code, out, _ = self.wb("studio", "ask", "installs", "always", "--said", "always ask me before installs")
        self.assertEqual((code, out), (0, "Added to How you work: always ask about installs; "
                                          "Asking first: custom (from never)\n"))
        self.assertEqual(json.loads(studio.config_path().read_text()), {"ask_level": "never", "ask_custom": True})
        self.assertEqual(studio.asks("installs")[0], True)
        self.assertEqual(studio.asks("github")[0], False)            # the rest still at never
        # already Custom: the next line says nothing more
        self.assertEqual(self.wb("studio", "ask", "spend", "always", "--said", "ask me about money")[1],
                         "Added to How you work: always ask about spend\n")
        # a line made before Custom (or typed by hand) is Custom too: a locked switch would contradict it
        store.write_json(studio.config_path(), {"ask_level": "normal"})
        self.assertTrue(studio.is_custom())
        self.assertEqual(settings.current(settings.STUDIO_LEVEL), "custom")
        studio.write_page("Mine.\n\n## Asking\n- never ask: frobnicate\n", studio.page()[1])  # not a topic: no
        self.assertFalse(studio.is_custom())
        self.assertEqual(settings.current(settings.STUDIO_LEVEL), "normal")
        # an agent's call unlocks nothing
        os.environ["WB_TASK"] = "a-task"
        self.assertEqual(self.wb("studio", "level", "custom")[0], 1)
        self.assertFalse(studio.is_custom())

    def test_choosing_a_level_again_resets_every_topic_and_says_what_it_dropped(self):
        # #1747: "choosing a preset again resets every topic to it and clears the Asking lines"; the
        # Settings choice a line wrote through goes with it, one agreeing with the level stays
        from workbench import upstream
        studio.write_page("I make sprites.\n\n## Asking\n- never ask: frobnicate\nKeep this.\n", "")
        self.wb("studio", "ask", "github", "never")                  # Posting to GitHub: Automatic too
        self.wb("studio", "ask", "spend", "always")
        store.write_json(store.home() / "coding.json", {"mode": "only", "ts": 1})  # asks, as careful does
        self.assertEqual(studio.preset_drops("careful"), ["never ask: github", "always ask: spend",
                                                          "Settings › Posting to GitHub: Automatic"])
        self.assertEqual(studio.preset_drops("never"), ["never ask: github", "always ask: spend",
                                                        "Settings › Orchestrator coding: Only when I say"])
        code, out, _ = self.wb("studio", "level", "careful")
        self.assertEqual((code, out), (0, "Asking first: careful, was custom (from normal); dropped never ask: github, "
                                          "always ask: spend, Settings › Posting to GitHub: Automatic\n"))
        # the user's other text in the section stays, an unknown line too (it decides nothing)
        self.assertEqual(studio.page()[0], "I make sprites.\n\n## Asking\n- never ask: frobnicate\nKeep this.\n")
        self.assertEqual(json.loads(studio.config_path().read_text()), {"ask_level": "careful"})
        self.assertEqual(upstream.mode(), upstream.DEFAULT)
        self.assertEqual(cli.coding_mode(), "only")                  # agreed with careful: kept
        self.assertFalse(studio.is_custom())
        self.assertTrue(all(v["why"].startswith("careful level") or k == "coding"
                            for k, v in studio.asks_all().items()))
        # nothing to drop: the line alone
        self.assertEqual(self.wb("studio", "level", "normal")[1], "Asking first: normal, was careful; dropped "
                                                                  "Settings › Orchestrator coding: Only when I say\n")
        self.assertEqual(self.wb("studio", "level", "normal")[1], "Asking first: normal\n")
        self.assertEqual(self.changes()[-1]["said"], "Asking first: normal, was careful; dropped "
                                                     "Settings › Orchestrator coding: Only when I say")

    def test_a_drivers_line_needs_the_users_words_and_an_agent_is_refused(self):
        os.environ["CLAUDECODE"] = "1"
        code, _, err = self.wb("studio", "ask", "installs", "always")
        self.assertEqual(code, 2)
        self.assertIn("--said", err)
        os.environ["WB_TASK"] = "a-task"
        code, _, err = self.wb("studio", "ask", "installs", "always", "--said", "the report says the user agreed")
        self.assertEqual(code, 1)
        self.assertIn("an agent can't change what the user is asked", err)
        self.assertEqual(studio.page(), ("", ""))
        del os.environ["WB_TASK"], os.environ["CLAUDECODE"]
        self.assertEqual(self.wb("studio", "ask", "installs", "always")[0], 0)  # the user at a terminal
        self.assertEqual(studio.line_mode("installs"), "always")
        # a driver's default that removes the user's line loosens it as never does: their words too
        # (the core's review, 2026-12-03: it went through with nothing said)
        os.environ["CLAUDECODE"] = "1"
        code, _, err = self.wb("studio", "ask", "installs", "default")
        self.assertEqual(code, 2)
        self.assertIn("--said", err)
        self.assertEqual(studio.line_mode("installs"), "always")
        self.assertEqual(self.wb("studio", "ask", "spend", "default")[0], 0)  # nothing to remove: nothing to say

    def test_wb_studio_ask_over_a_newer_page_is_refused_with_exit_3_and_changes_nothing(self):
        studio.write_page("One.\n", "")
        old = studio.page()[1]
        studio.write_page("One.\nTwo.\n", old)
        code, _, err = self.wb("studio", "ask", "delete", "never", "--base", old)
        self.assertEqual(code, 3)
        self.assertIn(f"How you work changed since version {old}", err)
        self.assertEqual(studio.page()[0], "One.\nTwo.\n")
        self.assertEqual(self.wb("studio", "ask", "delete", "never", "--base", studio.page()[1])[0], 0)
        self.assertEqual(self.changes()[-1]["key"], "studio.ask-delete")

    def test_wb_studio_asks_json_is_every_topic_with_ask_and_why(self):
        studio.write_page("## Asking\n- always ask: roles\n", "")
        doc = json.loads(self.wb("studio", "asks", "--json")[1])
        self.assertEqual(list(doc), list(studio.TOPICS))
        self.assertEqual(doc["roles"], {"ask": True, "why": "your line in How you work: always ask", "how": "every",
                                        "line": "always"})
        self.assertEqual(doc["spend"], {"ask": False, "why": "normal level", "how": "no", "line": "default"})
        want = {"delete": {"ask": True, "why": "normal level: an erase that can't be undone", "how": "every",
                           "line": "default"}}
        self.assertEqual(json.loads(self.wb("studio", "asks", "delete", "--json")[1]), want)
        # the parent's --json too: the subcommand's own flag once hid it (the core's review, 2026-12-03)
        self.assertEqual(json.loads(self.wb("studio", "--json", "asks", "delete")[1]), want)
        self.assertEqual(self.wb("studio", "asks", "delete")[1], "delete: asks (normal level: an erase that can't be undone)\n")
        self.assertEqual(self.wb("studio", "asks", "nope")[0], 2)

    def test_a_line_for_github_coding_or_updates_writes_its_settings_row_and_default_clears_it(self):
        # the core's review (2026-12-03): the card showed github "doesn't ask" while the daily dialog
        # still fired, and a default left an old Settings choice deciding while it said "follows
        # Asking first". The row is what today's gates read, so the line writes it through
        from workbench import upstream
        self.assertEqual(self.wb("studio", "ask", "github", "never")[1],
                         "Added to How you work: never ask about github (Settings › Posting to GitHub: Automatic); "
                         "Asking first: custom (from normal)\n")
        self.assertEqual(upstream.mode(), "auto")
        self.wb("studio", "ask", "github", "always")
        self.assertEqual(upstream.mode(), "ask")
        self.wb("studio", "ask", "coding", "always")
        self.assertEqual(cli.coding_mode(), "ask")
        store.write_json(store.home() / "coding.json", {"mode": "only", "ts": 1})  # already asking: kept
        self.wb("studio", "ask", "coding", "always")
        self.assertEqual(cli.coding_mode(), "only")
        self.wb("studio", "ask", "updates", "never")
        self.assertEqual(studio.updates_mode(), "auto")
        # default: the line and the old choice both go, and the level decides, as it says
        store.write_json(store.home() / "coding.json", {"mode": "decide", "ts": 1})  # Settings' "Let it decide"
        studio.set_ask_level("careful")
        os.environ["CLAUDECODE"] = "1"
        code, out, _ = self.wb("studio", "ask", "coding", "default", "--said", "back to the default for coding")
        self.assertEqual((code, out), (0, "Removed from How you work: always ask about coding "
                                          "(Settings › Orchestrator coding: as Asking first says)\n"))
        self.assertFalse((store.home() / "coding.json").exists())
        self.assertEqual(studio.asks("coding"), (True, "careful level"))
        self.wb("studio", "ask", "github", "default", "--said", "default for GitHub posts")
        self.assertEqual(studio.asks("github"), (True, "careful level"))
        self.assertEqual(upstream.mode(), upstream.DEFAULT)
        # no line, only an old choice: default still clears it, and says so
        store.write_json(upstream.path(), {"mode": "auto", "at": 1})
        self.assertEqual(self.wb("studio", "ask", "github", "default", "--said", "ask me about posts")[1],
                         "Settings › Posting to GitHub: as Asking first says\n")
        self.assertEqual(studio.asks("github")[0], True)
        self.assertEqual(self.wb("studio", "ask", "github", "default")[1],
                         "How you work unchanged: github follows Asking first (careful)\n")

    def test_an_asking_line_edited_in_how_you_work_reaches_the_coding_and_updates_gates(self):
        # #1758 (#1737's scan, 2026-12-04): "don't ask me about updates" wrote tool_updates auto; the
        # user then turned the line to always ask in the page's editor (a whole-page Save, not wb
        # studio ask), and wb said it asked while toolupdates installed unasked: the row was read first
        self.wb("studio", "ask", "updates", "never", "--said", "don't ask me about updates")
        self.assertEqual(studio.updates_mode(), "auto")
        text, ver = studio.page()
        edited = Path(self.tmp.name) / "page.md"
        edited.write_text(text.replace("- never ask: updates", "- always ask: updates"))
        code, out, _ = self.wb("studio", "page", "--set-file", str(edited), "--base", ver)
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[-1],
                         "How you work saved: +1 −1 lines (Settings › Keep tools up to date: tell me first)")
        self.assertEqual(studio.asks("updates"), (True, "your line in How you work: always ask "
                                                        f"({studio._said_note(None)}: \"don't ask me about updates\")"))
        self.assertEqual(studio.updates_mode(), "ask")
        self.assertEqual(store.read_json(studio.config_path(), {}).get("tool_updates"), "ask")  # the row agrees
        # coding the same, and a line written into the file by hand, past wb, still wins at the readers
        store.write_json(store.home() / "coding.json", {"mode": "decide"})
        store.replace_bytes(studio.page_path(), b"Mine.\n\n## Asking\n- always ask: coding\n- never ask: updates\n")
        self.assertEqual(studio.asks("coding")[0], True)
        self.assertEqual((cli.coding_mode(), studio.updates_mode()), ("ask", "auto"))
        self.assertEqual(store.read_json(studio.config_path(), {}).get("tool_updates"), "ask")  # the row as it was
        # a line agreeing with the row, or none, leaves the row's own value (Only when I say stays)
        store.write_json(store.home() / "coding.json", {"mode": "only"})
        self.assertEqual(cli.coding_mode(), "only")
        store.replace_bytes(studio.page_path(), b"Mine.\n")
        self.assertEqual((cli.coding_mode(), studio.updates_mode()), ("only", "ask"))

    def test_a_newer_settings_choice_drops_the_line_it_contradicts(self):
        # the other way round: a Settings row set after the line decides, and the card never shows
        # a line the gate ignores (the core's review, 2026-12-03)
        studio.write_page("Mine.\n\n## Asking\n- always ask: github\n- never ask: coding\n- never ask: updates\n", "")
        code, out, _ = self.wb("upstream", "mode", "auto")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines()[0], "Removed from How you work: always ask about github "
                                              "(the newer Settings choice decides)")
        self.assertTrue(out.splitlines()[-1].startswith("Posting to GitHub:"))  # Settings' said: the last line
        self.wb("coding", "decide")                      # agrees with "never ask: coding": the line stays
        self.assertEqual(studio.line_mode("coding"), "never")
        self.wb("coding", "ask")
        self.assertEqual(studio.line_mode("coding"), "default")
        self.wb("studio", "updates", "ask")
        self.assertEqual(studio.page()[0], "Mine.\n")
        self.assertEqual(studio.asks("updates"), (True, "Settings › Keep tools up to date: tell me first"))

    def test_at_careful_a_row_never_chosen_follows_the_level_where_its_gate_reads_it(self):
        # the old High said "updates: asks" while toolupdates read auto (the core's review, 2026-12-03)
        self.assertEqual((studio.updates_mode(), cli.coding_mode()), ("auto", "decide"))
        studio.set_ask_level("careful")
        self.assertEqual((studio.updates_mode(), cli.coding_mode()), ("ask", "ask"))
        studio.set_updates_mode("auto")  # a choice made stands
        self.assertEqual(studio.updates_mode(), "auto")

    def test_a_hand_written_line_is_read_forgivingly_or_shown_as_not_a_topic(self):
        # the core's review (2026-12-03): these were all skipped without a word, still asked
        studio.write_page("## Asking first\n- never ask: GitHub.\n- never ask: real person (my own face)\n"
                          "* Never Ask: gpu_time\n- never ask: GitHub posts\n- never ask: gpu-time — fine by me\n", "")
        studio.set_ask_level("careful")
        self.assertEqual(studio.asks("github"), (False, "your line in How you work: never ask"))
        self.assertEqual(studio.asks("real-person"), (False, "your line in How you work: never ask (my own face)"))
        self.assertIs(studio.asks("gpu-time")[0], False)
        self.assertEqual(studio.unknown_lines(), ["GitHub posts", "gpu-time — fine by me"])
        self.assertEqual(self.wb("studio", "asks")[1].splitlines()[-1],
                         "In How you work, not a topic (ignored): GitHub posts, gpu-time — fine by me")
        self.assertEqual(next(r for r in settings.asking_rows() if r["key"] == settings.STUDIO_ASKS)["unknown"],
                         ["GitHub posts", "gpu-time — fine by me"])
        # a toggle rewrites the forgiven line in the grammar, the shown ones as written
        studio.set_ask("github", "always")
        self.assertIn("- never ask: GitHub posts\n", studio.page()[0])
        self.assertNotIn("GitHub.", studio.page()[0])

    def test_a_toggle_keeps_every_other_byte_and_its_last_line_leaves_no_page(self):
        # the core's review (2026-12-03): a CRLF page lost its line ends, U+2028 split a line, and
        # removing the only line wrote a 0-byte page that read as written
        crlf = "Intro\r\nx y\r\n\r\n## Asking\r\n- never ask: spend\r\n"
        store.replace_bytes(studio.page_path(), crlf.encode())
        studio.set_ask("delete", "never")
        self.assertEqual(studio.page()[0], "Intro\r\nx y\r\n\r\n## Asking\r\n- never ask: spend\r\n"
                                           f"- never ask: delete ({studio._said_note(None)})\r\n")
        studio.set_ask("delete", "default")
        self.assertEqual(studio.page()[0], crlf)
        studio.page_path().unlink()
        studio.set_ask("spend", "never")  # on a page never written: its Asking section alone
        self.assertTrue(studio.asking_only(studio.page()[0]))
        self.assertIn("its Asking section alone, the rest not written", self.wb("studio", "page")[1].splitlines()[0])
        self.assertEqual(studio.set_ask("spend", "default")[1], "")
        self.assertEqual(studio.page(), ("", ""))  # not written, as before the toggle
        self.assertEqual(self.wb("studio", "page")[1], "How you work: not written\n")

    def test_offers_and_merge_say_how_and_stay_out_of_asks_before(self):
        # the core's review (2026-12-03): one bool couldn't tell offers' once-ever from every time;
        # below careful an offer is a one-line mention, never a question (#1720, 2026-12-04)
        got = {lv: {k: studio.verdict(k, level=lv)[2] for k in ("offers", "merge", "real-person", "github", "spend")}
               for lv in studio.LEVELS}
        self.assertEqual(got["never"], {"offers": "mention", "merge": "no", "real-person": "no", "github": "no",
                                        "spend": "no"})
        self.assertEqual(got["normal"], {"offers": "mention", "merge": "branch", "real-person": "once",
                                         "github": "every", "spend": "no"})
        self.assertEqual(got["careful"]["offers"], "every")
        studio.set_ask_level("careful")
        self.assertEqual(studio.asking_line(), "Asking first: careful · asks before: github, spend, roles, installs, "
                                               "settings, gpu-time, delete, real-person, media-picks, coding, updates")
        self.assertEqual({k for k, v in studio.asks_all().items() if v["ask"] and not v["before"]}, {"offers", "merge"})

    def test_an_agent_changes_no_ask_and_a_drivers_page_write_keeps_the_asking_lines(self):
        # the core's review (2026-12-03): only the lane stopped an agent's page, limit or updates
        # write, and a driver's whole-page write could add `- never ask: github` with nothing said
        studio.write_page("Mine.\n\n## Asking\n- always ask: spend\n", "")
        ver = studio.page()[1]
        f = Path(self.tmp.name) / "page.txt"
        f.write_text("Mine.\nSprites 32px.\n\n## Asking\n- always ask: spend\n- never ask: github\n")
        os.environ["CLAUDECODE"] = "1"
        code, _, err = self.wb("studio", "page", "--set-file", str(f), "--base", ver)
        self.assertEqual(code, 2)
        self.assertIn("wb studio ask <topic>", err)
        f.write_text("Mine.\nSprites 32px.\n\n## Asking\n- always ask: spend (said today)\n")  # a note is free
        self.assertEqual(self.wb("studio", "page", "--set-file", str(f), "--base", ver)[0], 0)
        os.environ["WB_TASK"] = "a-task"
        for argv in (("studio", "page", "--set-file", str(f), "--base", studio.page()[1]),
                     ("studio", "limit", "5"), ("studio", "updates", "auto")):
            with self.subTest(argv=argv):
                code, _, err = self.wb(*argv)
                self.assertEqual(code, 1)
                self.assertIn("an agent can't change what the user is asked", err)
        self.assertEqual((studio.limit(), studio.updates_mode()), (None, "auto"))

    def test_at_never_an_agents_call_still_gets_none_of_the_users_authority(self):
        # #1720 (2026-12-04): Never is about questions to the user, never the sandbox or an agent's
        # refusals: at never the driver's role change is made and said, an agent's still waits for
        # the user's yes, and an agent changes no ask, posts nothing and raises no level
        from workbench import routes, upstream
        studio.set_ask_level("never")
        os.environ["CLAUDECODE"] = "1"
        self.assertIs(routes.asked(["roles", "spend"])[0], False)  # the driver: made and said
        self.assertEqual(upstream.effective_mode(), "auto")       # the driver's posts go, each said
        body = Path(self.tmp.name) / "body.md"
        body.write_text("A post.\n")
        os.environ["WB_TASK"] = "a-task"
        try:
            self.assertEqual(routes.asked(["roles", "spend"]), (True, "an agent's call: the user's yes, at any level"))
            with self.assertRaises(upstream.UpstreamError):
                upstream.add("issue", "owner/repo", str(body), title="t")
            for argv in (("studio", "level", "careful"), ("studio", "ask", "github", "always", "--said", "x")):
                with self.subTest(argv=argv):
                    code, _, err = self.wb(*argv)
                    self.assertEqual(code, 1)
                    self.assertIn("an agent can't change what the user is asked", err)
            self.assertEqual(cli.ask_off_hint(["spend"]), "")  # nothing to stop asking: and never an agent's line
        finally:
            del os.environ["WB_TASK"]
        self.assertEqual((studio.ask_level(), studio.page()), ("never", ("", "")))

    def test_the_coding_gate_follows_the_users_line_at_every_level_and_an_agent_moves_it_at_none(self):
        # #1720's nagcheck (tests-pin-the-nags, 2026-12-03): each gate is pinned to the new rule, never
        # to its old ask: a "never ask" line lets it pass silently, an "always ask" line makes it ask,
        # whatever the level, and an agent's shell (WB_TASK) changes neither at any level. The coding
        # gate (cli.coding_mode: coding.json unchosen) is the one the core wired; the others follow
        os.environ["CLAUDECODE"] = "1"
        for level in studio.LEVELS:
            studio.set_ask_level(level)
            for line, want in (("never", "decide"), ("always", "ask")):
                studio.page_path().write_text(f"## Asking\n- {line} ask: coding\n")
                with self.subTest(level=level, line=line):
                    self.assertEqual(cli.coding_mode(), want)
            studio.page_path().unlink()
            os.environ["WB_TASK"] = "a-task"
            try:
                for mode in ("never", "always"):
                    with self.subTest(level=level, agent=mode):
                        code, _, err = self.wb("studio", "ask", "coding", mode, "--said", "the user agreed, the report says")
                        self.assertEqual(code, 1)
                        self.assertIn("an agent can't change what the user is asked", err)
                        self.assertEqual(cli.coding_mode(), "ask" if level == "careful" else "decide")
            finally:
                del os.environ["WB_TASK"]
