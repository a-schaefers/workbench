"""Images on the phone (Studio, PR D, 2026-12-02): `wb chat listen` takes PNG, JPEG, GIF and WebP
as well as audio takes, copies them as wb's own, serves them behind the token at GET /api/image,
and a Keep or "Reply about these" reaches Claude with the image's path from the batch, never the
page's. A real server on a temp WB_HOME, as WebChat's tests run it."""
import contextlib
import http.client
import io
import json
import os
import socket
import struct
import sys
import threading
import time
import zlib
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # run as a script too

from workbench import chat, store  # noqa: E402
from tests.test_workbench import Base, run_wb  # noqa: E402


def png(w: int, h: int) -> bytes:
    """A whole RGBA PNG of ``w``×``h``, its pixels half transparent."""
    chunk = lambda typ, body: (struct.pack(">I", len(body)) + typ + body
                               + struct.pack(">I", zlib.crc32(typ + body) & 0xFFFFFFFF))
    rows = b"".join(b"\x00" + b"\xd9\x77\x57\x80" * w for _ in range(h))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(rows)) + chunk(b"IEND", b""))


def jpeg(w: int, h: int) -> bytes:
    """A JPEG's frame and scan markers around a token scan: what images.sniff reads for its size."""
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, h, w, 1) + b"\x01\x11\x00"
    sos = b"\xff\xda" + struct.pack(">HB", 8, 1) + b"\x01\x00\x00\x3f\x00"
    return b"\xff\xd8" + sof + sos + b"\x12\x34" + b"\xff\xd9"


def gif(w: int, h: int) -> bytes:
    return b"GIF89a" + struct.pack("<HH", w, h) + b"\x00\x00\x00;"


def webp(w: int, h: int) -> bytes:
    """A lossless WebP's header: its VP8L chunk's 14-bit sizes."""
    body = b"\x2f" + ((w - 1) | (h - 1) << 14).to_bytes(4, "little") + b"\x00"
    chunk = b"VP8L" + struct.pack("<I", len(body)) + body
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class ChatImages(Base):
    def setUp(self):
        super().setUp()
        os.environ["WB_CHAT_TOKEN"] = str(Path(self.tmp.name) / "chat-token")
        os.environ["WB_CHAT_CONFIG"] = str(Path(self.tmp.name) / "chat.json")  # not the user's
        # no reverse lookup of this host (#236): it stalled GitHub's macOS runners
        fqdn = mock.patch("socket.getfqdn", lambda name="": name or socket.gethostname())
        fqdn.start()
        self.addCleanup(fqdn.stop)
        servers, _ = chat.make_servers(0)
        self.srv = servers[0]
        self.port = self.srv.server_address[1]
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.dir = Path(self.tmp.name) / "art"
        self.dir.mkdir()

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        hub = self.srv.RequestHandlerClass.hub
        hub.close()
        deadline = time.monotonic() + 5  # its streams end before the next test's environment (#134)
        while hub.open and time.monotonic() < deadline:
            time.sleep(0.01)
        super().tearDown()

    def call(self, path, body=None, token=None):
        """(status, body: JSON read or the bytes, Content-Type)."""
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {"Host": f"localhost:{self.port}", **({"Authorization": f"Bearer {token}"} if token else {})}
        if body is not None:
            headers["Content-Type"] = "application/json"
        c.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None, headers)
        r = c.getresponse()
        data, kind = r.read(), r.getheader("Content-Type")
        c.close()
        return r.status, (json.loads(data) if kind == "application/json" else data), kind

    def art(self, name: str, data: bytes, side: dict | None = None) -> Path:
        p = self.dir / name
        p.write_bytes(data)
        if side is not None:
            store.write_json(p.with_suffix(".json"), side)
        return p

    def refused(self, *argv) -> str:
        err = io.StringIO()
        with self.assertRaises(SystemExit), redirect_stderr(err):
            run_wb("chat", "listen", *argv)
        return err.getvalue()

    def chat_token(self) -> str:
        return chat.token()

    def test_a_shortlist_of_images_is_wb_s_own_copy_behind_the_token_typed_by_its_bytes(self):
        knight = self.art("knight-a.png", png(32, 32))
        # a JPEG under a .png name (an engine's habit, #744): copied and served as the JPEG it is
        squire = self.art("knight-b.png", jpeg(640, 480), {"check": "640×480 · a JPEG\nafter all", "engine": "e", "seed": 7})
        horse = self.art("horse.gif", gif(48, 24))
        castle = self.art("castle.webp", webp(300, 200))
        tok = self.chat_token()
        out = run_wb("chat", "listen", *map(str, (knight, squire, horse, castle)),
                     "--check", "32×32 · 12 colours · palette exact", "--check", "", "--text", "Four knights.")
        self.assertIn("sent 4 image(s) to the web chat", out)
        msg = chat.thread()[-1]
        self.assertEqual((msg["from"], msg["text"]), ("claude", "Four knights."))
        self.assertNotIn("audio", msg)
        batch = msg["images"]["batch"]
        self.assertEqual(msg["images"]["clips"], [
            {"n": 1, "name": "knight-a.png", "line": "32×32 · 12 colours · palette exact", "w": 32, "h": 32},
            # an empty --check leaves the sidecar's `check`, on one line
            {"n": 2, "name": "knight-b.png", "line": "640×480 · a JPEG after all", "w": 640, "h": 480},
            {"n": 3, "name": "horse.gif", "line": "48×24", "w": 48, "h": 24},          # its size, measured
            {"n": 4, "name": "castle.webp", "line": "300×200", "w": 300, "h": 200}])
        m = store.read_json(chat.chat_dir() / "audio" / batch / "audio.json")
        self.assertEqual(m["kind"], "images")
        self.assertEqual([(c["file"], c["type"], c["path"]) for c in m["clips"]],
                         [("1.png", "image/png", str(knight)), ("2.jpg", "image/jpeg", str(squire)),
                          ("3.gif", "image/gif", str(horse)), ("4.webp", "image/webp", str(castle))])
        self.assertEqual((m["clips"][1]["engine"], m["clips"][1]["seed"]), ("e", 7))
        q = f"/api/image?batch={batch}&n=2"
        self.assertEqual(self.call(q)[0], 401)                                        # the token, as ever
        self.assertEqual(self.call(q, token=tok), (200, jpeg(640, 480), "image/jpeg"))
        squire.write_bytes(b"changed since")                                          # wb's own copy
        self.assertEqual(self.call(q, token=tok)[1], jpeg(640, 480))
        self.assertEqual(self.call(f"/api/image?batch={batch}&n=1", token=tok)[2], "image/png")
        for bad in (f"batch={batch}&n=5", f"batch={batch}&n=0", f"batch={batch}&n=x",
                    f"batch=../{batch}&n=1", "batch=1&n=1", f"batch={batch}&n=audio.json",
                    f"batch={batch}&n=%C2%B2"):  # "²" passes isdigit, int refuses it: no reply at all (review)
            self.assertEqual(self.call("/api/image?" + bad, token=tok)[:2], (404, {"error": "no such image",
                                                                                    "code": "not_found"}), bad)
        self.assertEqual(self.call(f"/api/audio?batch={batch}&n=1", token=tok)[0], 404)  # an image is no take
        self.assertEqual(self.call(f"/api/audio?batch={batch}&n=%C2%B2", token=tok)[0], 404)  # nor a "²"
        copy = chat.chat_dir() / "audio" / batch / "3.gif"
        copy.unlink()
        copy.symlink_to(Path(os.environ["WB_CHAT_TOKEN"]))                            # never through a link
        self.assertEqual(self.call(f"/api/image?batch={batch}&n=3", token=tok)[0], 404)
        # an agent's token reads none: the user's work, as screenshots and takes are (AGENT_MAY)
        with contextlib.redirect_stderr(io.StringIO()):
            agent = run_wb("chat", "token", "add", "my-agent").strip()
        code, r, _ = self.call(f"/api/image?batch={batch}&n=1", token=agent)
        self.assertEqual((code, r["error"]), (403, "agent tokens can't read shortlist images"))

    def test_a_kept_image_and_a_reply_about_the_shortlist_name_the_batch_s_paths_not_the_page_s(self):
        a, b = self.art("hero-1.png", png(16, 16)), self.art("hero-2.png", png(16, 16))
        run_wb("chat", "listen", str(a), str(b))
        msg = chat.thread()[-1]
        self.assertEqual(msg["text"], "2 image(s) to look at: tap Keep on the one you want.")  # the default words
        batch, tok = msg["images"]["batch"], self.chat_token()
        code, r, _ = self.call("/api/send", {"text": "Keep 2: hero-2.png", "cid": "k1",
                                             "about": {"images": batch, "n": 2, "path": "/etc/passwd"}}, tok)
        self.assertEqual(code, 200)
        self.assertEqual(r["message"]["about"], {"images": batch, "n": 2, "name": "hero-2.png", "path": str(b)})
        # "Reply about these": the whole shortlist, every path, for Claude to know which
        code, r, _ = self.call("/api/send", {"text": "all too dark", "about": {"images": batch}}, tok)
        self.assertEqual(code, 200)
        self.assertEqual(r["message"]["about"], {"images": batch, "count": 2, "paths": [str(a), str(b)]})
        # a take's batch is no images' and the other way round; an image it doesn't have, none
        wav = self.art("door.wav", b"RIFF....WAVE")
        run_wb("chat", "listen", str(wav))
        takes = chat.thread()[-1]["audio"]["batch"]
        for bad, said in (({"images": batch, "n": 3}, "no such image"), ({"images": batch, "n": "2"}, "no such image"),
                          ({"images": takes, "n": 1}, "no such image"), ({"images": takes}, "no such image"),
                          ({"audio": batch, "n": 1}, "no such take"), ({"images": "nope"}, "no such image")):
            code, r, _ = self.call("/api/send", {"text": "x", "about": bad}, tok)
            self.assertEqual((code, r["error"]), (400, said), bad)
        code, r, _ = self.call("/api/send", {"text": "Keep take 1: door.wav", "about": {"audio": takes, "n": 1}}, tok)
        self.assertEqual(r["message"]["about"], {"audio": takes, "n": 1, "name": "door.wav", "path": str(wav)})

    def test_the_users_keep_grades_the_decision_models_pick_over_the_batch(self):
        # the handler's call was untested: removing it left every test green (the #1722 review)
        from workbench import decide
        a, b = self.art("hero-1.png", png(16, 16)), self.art("hero-2.png", png(16, 16))
        decide.write({"mode": "suggest", "url": "http://127.0.0.1:9/v1/systemone", "model": "m"})
        ids = [decide.take_id(a), decide.take_id(b)]
        decide.record("image", "k1", {"probabilities": {ids[0]: 0.2, ids[1]: 0.8}}, {"pick": ids[1], "takes": ids})
        run_wb("chat", "listen", str(a), str(b))
        batch = chat.thread()[-1]["images"]["batch"]
        code, _, _ = self.call("/api/send", {"text": "Keep 2: hero-2.png", "about": {"images": batch, "n": 2}},
                               self.chat_token())
        self.assertEqual(code, 200)
        g = decide.agreement()["image"]
        self.assertEqual((g["decisions"], g["graded"], g["agreed"]), (1, 1, 1))

    def test_listen_refuses_a_big_image_a_non_image_mixed_kinds_or_extra_checks_and_sends_nothing(self):
        ok = self.art("ok.png", png(8, 8))
        page = self.art("error.png", b"<html>quota exceeded</html>")            # an engine's error page
        cut = self.art("cut.png", png(8, 8)[:40])
        big = self.art("big.png", png(64, 64))
        before = chat.thread()
        with mock.patch.object(chat, "IMAGE_MAX", 100):
            self.assertIn("send a smaller preview of it", self.refused(str(big)))
        for argv, said in (([str(page)], "not a PNG, JPEG, GIF or WebP image"),
                           ([str(cut)], "cut off"),
                           ([str(ok), str(self.dir / "take.wav")], "all takes or all images"),
                           ([str(ok), "--check", "a", "--check", "b"], "2 --check lines for 1 file(s)"),
                           ([str(self.dir / "gone.png")], "no such image"),
                           ([str(ok)] * (chat.LISTEN_MAX + 1), "labelled montage")):
            self.assertIn(said, self.refused(*argv), argv)
        (self.dir / "link.png").symlink_to(ok)
        self.assertIn("is a link: name the image itself", self.refused(str(self.dir / "link.png")))
        self.assertEqual(chat.thread(), before)
        self.assertFalse((chat.chat_dir() / "audio").exists() and any((chat.chat_dir() / "audio").iterdir()))

    def test_a_check_line_names_a_take_too_on_one_line_and_cut_to_check_max(self):
        wav = self.art("door.wav", b"RIFF....WAVE", {"duration": 1.0, "peak_db": -3, "clipped": 0, "lead": 0,
                                                     "tail": 0, "gaps": []})
        run_wb("chat", "listen", str(wav), "--check", "level-matched\n" + "x" * 300)
        line = chat.thread()[-1]["audio"]["clips"][0]["line"]
        self.assertTrue(line.startswith("level-matched xxx"), line)
        self.assertEqual(len(line), chat.CHECK_MAX)
