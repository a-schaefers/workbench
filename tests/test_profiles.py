"""Sandbox profiles (workbench/profiles.py; the plan of 2026-12-06, built 2026-12-07): the profile
file (C4), whether a profile can run here now (`ready`: this machine's refusal, the launcher's
descriptor (C1), the socket's answer to a ping by C2's wire, the model rule), and `wb profiles`,
`wb profiles add` and doctor's lines.

The stand-in for a profile's server is StandIn, a unix-socket listener of this file's own that
speaks C2's wire as far as a ping goes; one test starts emacs-os-mcp's own throwaway Emacs
(`tools/solo-emacs`, from a clone beside this one or $EMACS_OS_MCP_HOME) and is skipped where there is
no emacs. context.profile_refusal (this machine's fail-closed rules) is another part's: stubbed
here, so these tests say the same on every kernel.
"""
import contextlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

from workbench import console, context, profiles, routes, runner, store
from tests import test_console as tc    # the modules: their test classes would run here too

MAIL = profiles.DEFAULT_DESCRIPTIONS["mail"]
CANARY = "CANARY-DESCRIPTION the user's own sentence"
PING = {"jsonrpc": "2.0", "id": 1, "method": "ping"}


def solo_emacs() -> Path | None:
    """emacs-os-mcp's `tools/solo-emacs`: $EMACS_OS_MCP_HOME's, else a clone's beside this one."""
    root = Path(os.environ.get("EMACS_OS_MCP_HOME") or runner.PKG_ROOT.parent / "emacs-os-mcp")
    tool = root / "tools" / "solo-emacs"
    return tool if tool.is_file() and shutil.which("emacs") else None


class StandIn:
    """A unix-socket server that speaks C2's wire for one method, ping: a connection per request,
    POST /mcp with a Content-Length, one answer, then it closes. ``how``: "ok" (200 and the
    result), a status ("403"), "junk" (200 and no JSON), "error" (200 and a JSON-RPC error) or
    "silent" (the request is read and never answered) or "gate" (answered as "ok" only once
    every stand-in sharing ``gate``, a threading.Barrier, has read its request: asked one after
    another, none is ever answered). ``seen``: each request as (its head's
    lines, its body parsed); ``at``: when each was read (time.monotonic)."""

    def __init__(self, path, how: str = "ok", gate: threading.Barrier | None = None):
        self.gate = gate
        self.path, self.how, self.seen, self.held, self.at = str(path), how, [], [], []
        self.stopping = False
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(self.path)
        self.sock.listen(8)
        # a daemon: Base's tearDown waits for a test's other threads, and this one ends in close()
        self.thread = threading.Thread(target=self.serve, name="profile-stand-in", daemon=True)
        self.thread.start()

    def serve(self):
        while True:
            conn, _ = self.sock.accept()
            if self.stopping:
                conn.close()
                return
            data = b""
            while b"\r\n\r\n" not in data or len(data.partition(b"\r\n\r\n")[2]) < self.length(data):
                chunk = conn.recv(65536)
                if not chunk:
                    break
                data += chunk
            head, _, body = data.partition(b"\r\n\r\n")
            try:
                parsed = json.loads(body)
            except ValueError:
                parsed = None
            self.at.append(time.monotonic())
            self.seen.append((head.decode().split("\r\n"), parsed))
            if self.how == "gate":
                try:
                    self.gate.wait(10)
                except threading.BrokenBarrierError:
                    self.held.append(conn)
                    continue
            if self.how == "silent":
                self.held.append(conn)
                continue
            if self.how in ("ok", "junk", "error", "gate"):
                out = {"ok": json.dumps({"jsonrpc": "2.0", "id": 1, "result": {}}), "junk": "<html>hello</html>",
                       "error": json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "no"}})}[self.how.replace("gate", "ok")]
                conn.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(out)}\r\n\r\n{out}".encode())
            else:
                conn.sendall(f"HTTP/1.1 {self.how} No\r\nContent-Length: 0\r\n\r\n".encode())
            conn.close()

    @staticmethod
    def length(data: bytes) -> int:
        for line in data.partition(b"\r\n\r\n")[0].split(b"\r\n")[1:]:
            if line.lower().startswith(b"content-length:"):
                return int(line.split(b":", 1)[1])
        return 0

    def close(self):
        if self.stopping:
            return
        self.stopping = True
        with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as wake:
            wake.connect(self.path)  # accept returns, sees stopping and ends the thread
        self.thread.join(10)
        for conn in self.held:
            conn.close()
        self.sock.close()
        with contextlib.suppress(OSError):
            os.unlink(self.path)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class Profiles(tc.Log):
    """A test's own profiles directory (beside its routes.json) and runtime directory."""

    def setUp(self):
        super().setUp()
        self.runtime = Path(self.tmp.name) / "r"
        if len(os.fsencode(str(self.runtime / profiles.C1_DIR / "browse" / "s" / "mcp.sock"))) > 90:
            # a temp directory too deep for a socket's path (macOS's, a long TMPDIR): a short one
            self.runtime = Path(tempfile.mkdtemp(prefix="wbp", dir="/tmp"))
            self.addCleanup(shutil.rmtree, self.runtime, True)
        self.runtime.mkdir(mode=0o700, exist_ok=True)
        os.environ["XDG_RUNTIME_DIR"] = str(self.runtime)
        os.environ["WB_ROLES"] = str(Path(self.tmp.name) / "roles")  # the door cards: the shipped ones alone
        # this machine's fail-closed rules are context's (another part): none here, on any kernel
        self.refusal = [None]
        self.real_refusal = getattr(context, "profile_refusal", None)
        stub = mock.patch.object(context, "profile_refusal", lambda p: self.refusal[0], create=True)
        stub.start()
        self.addCleanup(stub.stop)

    def write(self, name: str, doc=None, raw: bytes | None = None, **keys) -> Path:
        """Profile ``name``'s file, by hand: ``raw`` bytes, else ``doc``, else a good one with ``keys``."""
        d = profiles.directory()
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = d / f"{name}.json"
        if raw is None:
            doc = {"version": 1, "server": f"emacs-{name}", "model": "any", **keys} if doc is None else doc
            raw = json.dumps(doc).encode()
        path.write_bytes(raw)
        return path

    def descriptor(self, name: str, **over) -> Path:
        """The launcher's descriptor for profile ``name`` as 4.2 writes it, this process its pid."""
        path = profiles.descriptor_path(name)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        doc = {"version": 1, "profile": name, "socket": str(profiles.default_socket(name)), "pid": os.getpid(),
               "started": time.time(), "network": "none", "frame": "terminal", **over}
        path.write_text(json.dumps({k: v for k, v in doc.items() if v is not None}))
        return path

    def up(self, name: str = "mail", how: str = "ok", gate: threading.Barrier | None = None, **keys) -> StandIn:
        """Profile ``name`` with its file, its descriptor and a stand-in server on its socket."""
        self.write(name, **keys)
        self.descriptor(name)
        server = StandIn(profiles.default_socket(name), how, gate)
        self.addCleanup(server.close)
        return server


class ProfileFiles(Profiles):
    def test_a_profile_file_is_read_as_the_plan_writes_it(self):
        # the plan's own example for mail (4.1, 2026-12-06), and the socket it leaves out
        self.write("mail", {"version": 1, "server": "emacs-mail", "model": "local",
                            "description": "reads your mail; no internet; only drafts, you send"})
        p = profiles.load("mail")
        self.assertEqual((p.name, p.server, p.model, p.role, p.ok, p.why),
                         ("mail", "emacs-mail", "local", None, True, ""))
        self.assertEqual(p.description, "reads your mail; no internet; only drafts, you send")
        self.assertEqual(p.socket, Path(os.path.realpath(self.runtime)) / "emacs-os-mcp-profiles/mail/s/mcp.sock")
        self.assertEqual(p.file, profiles.directory() / "mail.json")
        self.assertEqual(profiles.directory(), routes.path().parent / "profiles")  # beside the test's own routes.json
        self.write("other", {"version": 1, "server": "docs", "model": "any", "role": "writing",
                             "socket": "/srv/docs/mcp.sock"})
        o = profiles.load("other")
        self.assertEqual((o.ok, o.role, o.socket, o.description), (True, "writing", Path("/srv/docs/mcp.sock"), None))
        self.assertEqual([x.name for x in profiles.listed()], ["mail", "other"])

    def test_each_file_wb_cannot_follow_is_that_profiles_own_problem_and_never_an_exception(self):
        # 4.1 (2026-12-06): "it never guesses and never takes another profile down with it"
        good = {"version": 1, "server": "emacs-x", "model": "any"}
        cases = {
            "not JSON": (b"{ version: 1", "does not parse as JSON"),
            "not UTF-8": (b"\xff\xfe{}", "does not parse as JSON"),
            "a list": (b"[1, 2]", "is not a JSON object"),
            "a string": (b'"mail"', "is not a JSON object"),
            "version 2": ({**good, "version": 2}, "says version 2, and this Workbench follows version 1"),
            "version true": ({**good, "version": True}, 'has no "version" that is a whole number'),
            "version 1.0": ({**good, "version": 1.0}, 'has no "version" that is a whole number'),
            "no version": ({"server": "emacs-x", "model": "any"}, 'has no "version" that is a whole number'),
            "an unknown key": ({**good, "store": "/home/u/Mail"}, 'a key this Workbench does not know, "store"'),
            "no server": ({"version": 1, "model": "any"}, 'has no "server"'),
            "no model": ({"version": 1, "server": "emacs-x"}, 'has no "model"'),
            "server a number": ({**good, "server": 7}, '"server" is not a string'),
            "server with an underscore": ({**good, "server": "emacs_x"}, "letters, digits and hyphens"),
            "server workbench's own": ({**good, "server": "workbench"}, "keeps for itself or denies"),
            "model remote": ({**good, "model": "remote"}, 'neither "local" nor "any"'),
            "model a list": ({**good, "model": ["local"]}, '"model" is not a string'),
            "role a number": ({**good, "role": 5}, '"role" is not a string'),
            "role no name": ({**good, "role": "Complex Coding"}, "is no role's name"),
            "socket relative": ({**good, "socket": "run/mcp.sock"}, "a socket's path is absolute"),
            "socket from the home": ({**good, "socket": "~/mcp.sock"}, "a socket's path is absolute"),
            "socket too long": ({**good, "socket": "/" + "s" * 100}, "at most 100 bytes"),
            "socket with an escape": ({**good, "socket": "/run/\x1b[31m.sock"}, "in plain characters"),
            "socket a list": ({**good, "socket": ["/run/x.sock"]}, '"socket" is not a string'),
            "description a list": ({**good, "description": ["one", "two"]}, '"description" is not a string'),
            "description with an escape": ({**good, "description": "reads \x1b]52;c;aGk=\x07 mail"}, "plain characters"),
            "description of two lines": ({**good, "description": "one\ntwo"}, "plain characters"),
            # a web page or an Emacs buffer breaks a line on these (review, 2026-12-07)
            "description with a line separator": ({**good, "description": "one\u2028mail: ok"}, "plain characters"),
            "description with a paragraph separator": ({**good, "description": "one\u2029mail: ok"}, "plain characters"),
            "socket with a line separator": ({**good, "socket": "/run/a\u2028b.sock"}, "in plain characters"),
            "description too long": ({**good, "description": "x" * 201}, "at most 200 plain characters"),
            "too big": (b'{"version": 1, "server": "emacs-x", "model": "any", "description": "' + b"x" * 70000 + b'"}',
                        "over 64 KB"),
        }
        self.write("good", {"version": 1, "server": "emacs-good", "model": "any"})
        for case, (content, said) in cases.items():
            with self.subTest(case):
                self.write("x", raw=content if isinstance(content, bytes) else json.dumps(content).encode())
                p = profiles.load("x")
                self.assertEqual((p.name, p.ok, p.server), ("x", False, ""))
                self.assertIn(said, p.why)
                self.assertRegex(p.why, r"\(.+\)$")  # the fix, in brackets
                self.assertNotIn("\x1b", p.why)
                # and nothing of it is another profile's: the good one beside it is as it was
                self.assertEqual([(q.name, q.ok) for q in profiles.listed()], [("good", True), ("x", False)])
                self.assertEqual(profiles.ready(p), (False, p.why))  # its reason is ready's too, nothing dialled

    def test_a_private_key_is_true_or_false_and_anything_else_makes_the_profile_bad(self):
        # owner 2026-12-07: mail on an API model (a GPU run of an email took 25 minutes) keeps its
        # closed answer and closed network by "private": true; a "yes" or a 1 is no guess either way
        self.write("mail", model="any", private=True)
        p = profiles.load("mail")
        self.assertEqual((p.ok, p.model, p.private), (True, "any", True))
        self.assertTrue(context.profile_holds_data(p))
        self.write("browse", model="any", private=False)
        b = profiles.load("browse")
        self.assertEqual((b.ok, b.private), (True, False))
        self.assertFalse(context.profile_holds_data(b))
        self.write("purist", model="local")  # "local" holds the user's data with the key or without
        self.assertTrue(context.profile_holds_data(profiles.load("purist")))
        for bad in ("yes", "true", 1, 0, None, [True]):
            with self.subTest(bad=bad):
                self.write("x", model="any", private=bad)
                p = profiles.load("x")
                self.assertEqual((p.ok, p.server, p.private), (False, "", False))
                self.assertIn('its file\'s "private" is neither true nor false', p.why)
                self.assertRegex(p.why, r"\(.+\)$")  # the fix, in brackets

    def test_a_file_that_cannot_be_read_is_that_profiles_own_problem_too(self):
        d = profiles.directory()
        d.mkdir(parents=True)
        os.symlink(d / "nowhere", d / "gone.json")  # a link to nothing: a dotfiles link left behind
        p = profiles.load("gone")
        self.assertEqual(p.ok, False)
        self.assertIn("its file can't be read: No such file or directory", p.why)
        (d / "dir.json").mkdir()  # a directory is no profile file, nor is a dotfile or another suffix
        (d / ".mail.json.123.tmp").write_text("{}")
        (d / "notes.txt").write_text("{}")
        self.assertEqual([x.name for x in profiles.listed()], ["gone"])

    def test_a_server_name_two_files_share_takes_both_and_a_broken_file_claims_none(self):
        self.write("mail", {"version": 1, "server": "emacs-mail", "model": "local"})
        self.write("mail2", {"version": 1, "server": "Emacs-Mail", "model": "any"})  # however it is cased
        self.write("broken", {"version": 2, "server": "emacs-browse", "model": "any"})
        self.write("browse", {"version": 1, "server": "emacs-browse", "model": "any"})
        got = {p.name: p for p in profiles.listed()}
        self.assertEqual({n: p.ok for n, p in got.items()}, {"broken": False, "browse": True, "mail": False, "mail2": False})
        self.assertIn("its server name emacs-mail is also mail2's, and two profiles never share one", got["mail"].why)
        self.assertIn("its server name Emacs-Mail is also mail's", got["mail2"].why)
        self.assertIn("says version 2", got["broken"].why)  # its own reason, and browse is not its problem
        self.assertEqual(profiles.load("mail").ok, False)   # load says what the listing says

    def test_a_profile_name_is_emacs_os_mcps_launchers_name_rule_exactly(self):
        # review, 2026-12-07: C1's directory is named by the launcher's rule (tools/emacs-os-mcp-profile
        # check_name: 1 to 32 of A-Z a-z 0-9 _ . -, not starting with . or -), so a profile the
        # launcher starts as Mail, my_mail or mail.v2 has its file too
        for name in ("Mail", "my_mail", "mail.v2", "x" * 32, "_x", "9"):
            self.assertTrue(profiles.valid_name(name), name)
        for name in (".x", "-x", "x" * 33, "a/b", "", "a b", "mail:", "mail\n", "../mail", "a\0b", "m\u00e4il"):
            self.assertFalse(profiles.valid_name(name), repr(name))
        for i, name in enumerate(("Mail", "my_mail", "mail.v2")):
            code, out, err = tc.wb("profiles", "add", name, "--server", f"emacs-{i}", "--model", "any")
            self.assertEqual((code, err), (0, ""))
            self.assertTrue(out.startswith(f"wrote {console.where(profiles.directory() / f'{name}.json')}: profile {name}, "))
        self.assertEqual([(p.name, p.ok, p.socket.parent.parent.name) for p in profiles.listed()],
                         [("Mail", True, "Mail"), ("mail.v2", True, "mail.v2"), ("my_mail", True, "my_mail")])
        for name in (".x", "x" * 33, "a/b"):
            with self.subTest(name):
                code, out, err = tc.wb("profiles", "add", name, "--server", "emacs-y", "--model", "any")
                self.assertEqual((code, out), (2, ""))
                self.assertIn(f"is no profile name: {profiles.NAME_SAID}", err)
                self.assertEqual(profiles.load(name).why, f"that is no profile name: {profiles.NAME_SAID}")
        self.assertEqual(tc.wb("profiles", "add", "-x", "--server", "emacs-y", "--model", "any")[0], 2)  # a flag, to argparse
        self.assertEqual(len(profiles.listed()), 3)
        self.assertEqual(profiles.NAME_SAID, "a profile's name is 1 to 32 of A-Z a-z 0-9 _ . -, not starting with . or -")

    def test_a_file_whose_name_is_no_profile_name_is_said_by_its_file_name_with_no_mark_and_no_api_row(self):
        # review, 2026-12-07: `mail: ok.json` was listed as a profile `mail: ok`, given the mark
        # and told to run an add that is refused, and the API listed a profile nobody can address
        for stem in ("-x", "x" * 33, "we ird", "mail: ok"):
            self.write(stem)
        self.write("good")
        esc = profiles.directory() / "a\x1b[2Jb.json"
        esc.write_text("{}")
        found = profiles.verdicts()
        self.assertEqual(sorted(p.misnamed for p, _, _ in found if p.misnamed),
                         ["-x.json", "a?[2Jb.json", "mail: ok.json", "we ird.json", "x" * 33 + ".json"])
        lines = profiles.lines(found)
        where = console.where(profiles.directory())
        self.assertIn(f'file "mail: ok.json": cannot run: its name is no profile name: {profiles.NAME_SAID} '
                      f"(rename {where}/mail: ok.json)", lines)
        self.assertFalse([ln for ln in lines if ln.startswith("mail: ok")])
        self.assertEqual([ln for ln in lines if "confirm" in ln and not ln.startswith("good:")], [])  # no mark
        self.assertNotIn("\x1b", "\n".join(lines))
        self.assertEqual([r["profile"] for r in profiles.report(found)], ["good"])
        self.assertEqual(profiles.load("good").ok, True)
        code, out, err = tc.wb("profiles", "--json")
        self.assertEqual(([r["profile"] for r in json.loads(out)], err), (["good"], ""))

    def test_no_file_is_a_profile_that_says_how_to_add_one(self):
        self.assertEqual(profiles.listed(), [])  # no directory at all
        p = profiles.load("mail")
        self.assertEqual((p.name, p.ok, p.file), ("mail", False, None))
        self.assertEqual(p.why, "it has no profile file (wb profiles add mail --server <name> --model local|any)")

    def test_the_default_socket_is_c1s_layout_under_the_runtime_directory_and_without_one_the_profile_says_so(self):
        # C1 (2026-12-06): fixed by the profile's name alone, under $XDG_RUNTIME_DIR by its real
        # path, as the launcher's `readlink -f` writes the descriptor's
        self.write("mail")
        link = Path(self.tmp.name) / "rt"
        os.symlink(self.runtime, link)
        os.environ["XDG_RUNTIME_DIR"] = str(link) + "/"
        real = Path(os.path.realpath(self.runtime))
        self.assertEqual(profiles.load("mail").socket, real / "emacs-os-mcp-profiles" / "mail" / "s" / "mcp.sock")
        self.assertEqual(profiles.descriptor_path("mail"), real / "emacs-os-mcp-profiles" / "mail" / "descriptor.json")
        self.write("docs", socket="/srv/docs/mcp.sock")
        for unset in ("", "relative/run"):
            with self.subTest(unset):
                os.environ["XDG_RUNTIME_DIR"] = unset
                p = profiles.load("mail")
                self.assertEqual(p.ok, False)
                self.assertIn('its file names no "socket", and this login has no runtime directory', p.why)
                self.assertIn("--socket PATH)", p.why)
                d = profiles.load("docs")  # one that names its socket is followed all the same
                self.assertEqual((d.ok, d.socket), (True, Path("/srv/docs/mcp.sock")))
                # outside C1's layout: no descriptor is asked for, its socket is
                self.assertEqual(profiles.ready(d)[1], "it is not started: nothing is at its socket /srv/docs/mcp.sock "
                                 "(start the server that serves it there)")
        os.environ.pop("XDG_RUNTIME_DIR")
        self.assertEqual(profiles.load("mail").ok, False)


class Ready(Profiles):
    def test_a_profile_whose_descriptor_socket_and_model_are_right_can_run_after_one_ping(self):
        server = self.up("mail")
        self.assertEqual(profiles.ready(profiles.load("mail")), (True, ""))
        # C2's wire (4.2): one connection, POST /mcp with a Content-Length, no token, no Origin
        self.assertEqual(len(server.seen), 1)
        head, body = server.seen[0]
        self.assertEqual((head[0], body), ("POST /mcp HTTP/1.1", PING))
        names = {h.split(":")[0].lower() for h in head[1:]}
        self.assertEqual(names, {"host", "content-type", "accept", "content-length"})
        self.assertIn("Host: localhost", head)

    def test_this_machines_refusal_comes_first_and_nothing_is_read_or_dialled(self):
        # the fail-closed rules (4.1, context.profile_refusal): no lane, an old kernel, macOS
        server = self.up("mail")
        self.refusal[0] = "this kernel's Landlock is ABI 7, and a profile needs 9 (a newer kernel)"
        with mock.patch.object(profiles, "descriptor_why", side_effect=AssertionError("read past the refusal")):
            self.assertEqual(profiles.ready(profiles.load("mail")),
                             (False, "this kernel's Landlock is ABI 7, and a profile needs 9 (a newer kernel)"))
        self.assertEqual(server.seen, [])

    def test_each_way_a_descriptor_does_not_say_the_profile_is_up_has_its_own_words(self):
        # 4.2 "Where things are" (2026-12-06): missing, unparsable, version not 1, another
        # profile's, another socket, a pid no process has, a pid another process has since
        server = self.up("mail")
        p = profiles.load("mail")
        d = profiles.descriptor_path("mail")
        gone = subprocess.Popen([sys.executable, "-c", "pass"])
        gone.wait()
        cases = {
            "version 2": (dict(version=2), "its descriptor is of version 2, and this Workbench reads version 1"),
            "no version": (dict(version=None), "its descriptor is of version unknown"),
            "another profile's": (dict(profile="browse"), "is another profile's, not mail's"),
            "another socket": (dict(socket="/run/user/1/other/mcp.sock"),
                               f"its descriptor says its socket is at /run/user/1/other/mcp.sock, and this profile dials {p.socket}"),
            "no socket": (dict(socket=None), "its descriptor says its socket is at another place"),
            "no pid": (dict(pid=None), "has no pid and start time"),
            "a pid that is no number": (dict(pid="12"), "has no pid and start time"),
            "pid 0": (dict(pid=0), "has no pid and start time"),
            "no start time": (dict(started=None), "has no pid and start time"),
            "a pid no process has": (dict(pid=gone.pid), f"is left over from a profile that ended: no process has its pid {gone.pid}"),
            # this process began long after 1970: the pid was used again
            "a pid used again": (dict(started=1.0), f"process {os.getpid()} began after it was written, so it is another process"),
        }
        for case, (over, said) in cases.items():
            with self.subTest(case):
                self.descriptor("mail", **over)
                ok, why = profiles.ready(p)
                self.assertEqual(ok, False)
                self.assertIn(said, why)
                self.assertRegex(why, r"\(.+\)$")
        for case, raw, said in (("unparsable", "{ version", "does not parse"), ("a list", "[1]", "does not parse"),
                                ("too big", '{"x": "' + "y" * 70000 + '"}', "does not parse")):
            with self.subTest(case):
                d.write_text(raw)
                self.assertIn(f"its descriptor {console.where(d)} {said} (stop and start the profile", profiles.ready(p)[1])
        with self.subTest("another account's pid"):
            self.descriptor("mail")
            with mock.patch.object(profiles.os, "kill", side_effect=PermissionError(1, "Operation not permitted")):
                self.assertIn(f"process {os.getpid()} is not yours", profiles.ready(p)[1])
        with self.subTest("missing"):
            d.unlink()
            self.assertEqual(profiles.ready(p)[1], f"it is not started: no descriptor at {console.where(d)} (start the "
                             "profile: with emacs-os-mcp, M-x emacs-os-mcp-profile-start)")
        self.assertEqual(server.seen, [])  # the socket is dialled only once the descriptor says it is up
        self.descriptor("mail")
        self.assertEqual(profiles.ready(p), (True, ""))

    def test_a_socket_outside_c1s_layout_needs_no_descriptor_and_is_up_when_it_answers_a_ping(self):
        # PLAN 4.1 "Not only Emacs" (review, 2026-12-07): a profile for another server names its
        # socket, and no launcher writes a descriptor for it. No descriptor is written here at all.
        elsewhere = self.runtime / "srv" / "mcp.sock"
        self.write("docs", socket=str(elsewhere))
        p = profiles.load("docs")
        self.assertEqual(profiles.layout(p), "")
        where = console.where(elsewhere)
        self.assertEqual(profiles.ready(p), (False, f"it is not started: nothing is at its socket {where} (start the "
                                                    "server that serves it there)"))
        elsewhere.parent.mkdir()
        left = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        left.bind(str(elsewhere))
        left.close()
        self.assertEqual(profiles.ready(p), (False, f"it is not started: nothing listens on its socket {where} (start "
                                                    "the server that serves it there)"))
        elsewhere.unlink()
        # R9 (2026-12-06): the path is the profile file's: C1's place for the same name is never dialled
        with StandIn(elsewhere) as named, StandIn(profiles.default_socket("docs")) as default:
            self.assertEqual(profiles.ready(p), (True, ""))
            self.assertEqual((len(named.seen), len(default.seen)), (1, 0))
        self.assertFalse(profiles.descriptor_path("docs").exists())
        # a link planted in its place is still no socket of its own
        with StandIn(self.runtime / "other" / "agent.sock") as other:
            os.symlink(other.path, elsewhere)
            self.assertIn("is not a socket: a link or a file stands in its place (restart the server that serves it)",
                          profiles.ready(p)[1])
            self.assertEqual(other.seen, [])

    def test_a_socket_elsewhere_in_the_launchers_directory_is_refused_and_never_dialled(self):
        # that directory holds other profiles' places and the launcher's own tmux socket
        # (review, 2026-12-07): only this profile's own place there is its, with its descriptor
        base = Path(os.path.realpath(self.runtime)) / profiles.C1_DIR
        self.up("browse")
        for sock in (base / "browse" / "s" / "mcp.sock", base / "tmux.sock"):
            with self.subTest(sock.name):
                self.write("docs", socket=str(sock))
                p = profiles.load("docs")
                self.assertEqual(profiles.layout(p), "launcher's")
                ok, why = profiles.ready(p)
                self.assertEqual(ok, False)
                self.assertTrue(why.startswith(f"its socket {sock} is inside emacs-os-mcp's profiles directory but not at "
                                               f"this profile's own place, {profiles.default_socket('docs')}"), why)
                self.assertRegex(why, r"\(.+\)$")
        self.assertEqual(profiles.load("browse").socket, base / "browse" / "s" / "mcp.sock")
        # its own place, named in full (through a link to the runtime directory too), is its own
        link = Path(self.tmp.name) / "rt-link"
        os.symlink(self.runtime, link)
        self.write("docs", socket=str(link / profiles.C1_DIR / "docs" / "s" / "mcp.sock"))
        self.assertEqual(profiles.layout(profiles.load("docs")), "own")

    def test_a_descriptor_that_names_another_socket_is_refused_and_that_socket_never_dialled(self):
        # R9 (2026-12-06): the socket's path is the profile file's; the descriptor only says "up"
        server = self.up("mail")
        with StandIn(self.runtime / "x" / "mcp.sock") as other:
            self.descriptor("mail", socket=other.path)
            ok, why = profiles.ready(profiles.load("mail"))
            self.assertEqual(ok, False)
            self.assertIn(f"its descriptor says its socket is at {other.path}, and this profile dials "
                          f"{profiles.default_socket('mail')}, where the launcher puts it (stop and start the profile", why)
            self.assertEqual((other.seen, server.seen), ([], []))

    def test_a_socket_that_does_not_answer_a_ping_says_which_way(self):
        self.write("mail")
        self.descriptor("mail")
        p = profiles.load("mail")
        sock = p.socket
        where = console.where(sock)
        self.assertEqual(profiles.ready(p)[1], f"its socket {where} is not there: No such file or directory "
                         "(stop and start the profile)")
        sock.parent.mkdir(parents=True)
        with self.subTest("a plain file in its place"):
            sock.write_text("")
            self.assertIn(f"{where} is not a socket: a link or a file stands in its place", profiles.ready(p)[1])
            sock.unlink()
        with self.subTest("a link planted in s/ to another socket"), StandIn(self.runtime / "other" / "agent.sock") as other:
            # only s/ is writable inside the sandbox: a link there must not lead wb to another socket
            os.symlink(other.path, sock)
            self.assertIn("is not a socket: a link or a file stands in its place", profiles.ready(p)[1])
            self.assertEqual(other.seen, [])
            sock.unlink()
        with self.subTest("a socket nobody listens on"):
            left = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            left.bind(str(sock))
            left.close()
            self.assertEqual(profiles.ready(p)[1], f"its socket {where} does not answer: Connection refused "
                             "(stop and start the profile)")
            sock.unlink()
        for how, said in (("403", "answered a ping with HTTP 403, not as an MCP server does"),
                          ("junk", "answered a ping, but not as an MCP server does"),
                          ("error", "answered a ping, but not as an MCP server does")):
            with self.subTest(how), StandIn(sock, how) as server:
                self.assertIn(f"its socket {where} {said} (stop and start the profile)", profiles.ready(p)[1])
                self.assertEqual(len(server.seen), 1)
        with self.subTest("it takes the request and never answers"), StandIn(sock, "silent") as server, \
                mock.patch.object(profiles, "PING_SECS", 0.3):
            began = time.monotonic()
            self.assertEqual(profiles.ready(p)[1], f"its socket {where} did not answer a ping within 0.3 s (its server "
                             "may be busy: try again, or stop and start the profile)")
            self.assertLess(time.monotonic() - began, 5)
            self.assertEqual([body for _, body in server.seen], [PING])  # sent whole, then waited: no half-close needed

    def test_a_socket_whose_queue_is_full_is_busy_never_not_running(self):
        # 2026-12-07 (the shim's part): a solo Emacs keeps a few connections waiting, and a
        # connect under a timeout finds a full queue as EAGAIN at once: that server is busy
        self.write("mail")
        self.descriptor("mail")
        p = profiles.load("mail")
        p.socket.parent.mkdir(parents=True)
        where = console.where(p.socket)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as full, contextlib.ExitStack() as held:
            full.bind(str(p.socket))
            full.listen(0)  # never accepts: its queue fills
            while True:
                c = held.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
                c.setblocking(False)
                try:
                    c.connect(str(p.socket))
                except BlockingIOError:
                    break
            with mock.patch.object(profiles, "PING_SECS", 0.3):
                self.assertEqual(profiles.ready(p)[1], f"its socket {where} took no connection within 0.3 s: every "
                                 "place in its queue was taken (its server is busy: try again in a moment, or stop "
                                 "and start the profile)")
        p.socket.unlink()
        # and one that frees a place within the deadline is asked again, and answers
        tries = [2]

        class Queued(socket.socket):
            def connect(self, addr):
                if tries[0]:
                    tries[0] -= 1
                    raise BlockingIOError(11, "Resource temporarily unavailable")
                return super().connect(addr)
        fake = types.SimpleNamespace(socket=Queued, AF_UNIX=socket.AF_UNIX, SOCK_STREAM=socket.SOCK_STREAM)
        with StandIn(p.socket) as server, mock.patch.object(profiles, "_socket", fake):
            self.assertEqual(profiles.ready(p), (True, ""))
            self.assertEqual((tries, [body for _, body in server.seen]), ([0], [PING]))

    def test_a_profile_file_or_descriptor_that_is_a_fifo_is_refused_without_waiting_for_a_writer(self):
        # 2026-12-07: open() on a FIFO waits for a writer, and `wb profiles` would never return
        d = profiles.directory()
        d.mkdir(parents=True)
        os.mkfifo(d / "mail.json")
        p = profiles.load("mail")
        self.assertEqual(p.ok, False)
        self.assertIn("its file can't be read: it is not a plain file", p.why)
        self.write("browse")
        desc = profiles.descriptor_path("browse")
        desc.parent.mkdir(parents=True)
        os.mkfifo(desc)
        self.assertEqual(profiles.ready(profiles.load("browse"))[1],
                         f"its descriptor {console.where(desc)} can't be read: it is not a plain file (stop and start "
                         "the profile: with emacs-os-mcp, M-x emacs-os-mcp-profile-restart)")
        self.assertEqual(profiles.changed(profiles.load("browse")), "unconfirmed")
        self.assertEqual(tc.wb("profiles")[0], 1)

    def test_lane_settings_that_do_not_parse_are_a_plain_line_never_a_traceback(self):
        # context.profile_refused raises when commands.json does not parse (2026-12-07, the lane's
        # part): whether the lane is on is unknown, so the profile cannot run, said in one line
        self.up("mail")
        said = f"{context.commands_path()} doesn't parse (Expecting value: line 1 column 1 (char 0)); fix it by hand"

        def broken(p):
            raise RuntimeError(said)
        with mock.patch.object(context, "profile_refusal", broken):
            code, out, err = tc.wb("profiles")
            self.assertEqual((code, err), (1, ""))
            self.assertEqual(out.splitlines()[0], f"mail: cannot run: wb can't tell whether this machine can hold its "
                             f"agent: {said} (wb doctor names the same; once it is fixed, wb profiles asks again) (its "
                             "file was written by hand and you never confirmed it: wb profiles add mail … again "
                             "confirms it)")
            self.assertEqual(json.loads(tc.wb("profiles", "--json")[1])[0]["ok"], False)

    def remote_box(self) -> str:
        """A model server on another machine, opted in as a GPU-side one (models.json local)."""
        cfg = json.loads(Path(os.environ["WB_OPENCODE_CONFIG"]).read_text())
        cfg["provider"]["ollama-pc"] = {"options": {"baseURL": "http://gpu-pc.invalid:11434/v1"},
                                        "models": {"coder": {"limit": {"context": 32768}}}}
        Path(os.environ["WB_OPENCODE_CONFIG"]).write_text(json.dumps(cfg))
        Path(os.environ["WB_MODELS"]).write_text(json.dumps({"ollama-pc": {"local": True}}))
        self.assertTrue(runner.models.discover()["ollama-pc/coder"].remote)
        return "ollama-pc/coder"

    def test_a_local_profile_runs_only_on_a_model_server_on_this_machine(self):
        # 4.1 "Its model" (2026-12-06, decision D): not a remote box, not an API: with either,
        # every mail the agent reads leaves the machine
        self.up("mail", model="local")
        self.up("browse", model="any")
        mail, browse = profiles.load("mail"), profiles.load("browse")
        self.assertEqual((profiles.ready(mail), profiles.ready(browse)), ((True, ""), (True, "")))
        box = self.remote_box()
        routes.path().write_text(json.dumps({"roles": {"significant": {"via": "gpu", "gpu": box}}}))
        ok, why = profiles.ready(mail)
        self.assertEqual(ok, False)
        self.assertIn(f"its role significant's model {box} is served from another machine, and a \"local\" profile "
                      "runs only on a model server on this machine", why)
        self.assertIn("(wb route significant --gpu <a model on this machine>, or another role: "
                      "wb profiles add mail … --role <role> --force)", why)
        # "any": the role's model as it is set, but one its lane can reach (the integrator's code,
        # 2026-12-07): another box's server is none, so it can't run either, with its own code
        ok, why = profiles.ready(browse)
        self.assertEqual((ok, browse.code), (False, profiles.MODEL_UNREACHABLE))
        self.assertIn(f"its role significant's model {box} is served from another machine", why)
        # a role of its own that is on this machine: the file's `role` is the one resolved
        routes.path().write_text(json.dumps({"roles": {"significant": {"via": "gpu", "gpu": box},
                                                       "writing": {"via": "gpu", "gpu": "ollama/qwen3.8-27b"}}}))
        self.write("mail", model="local", role="writing")
        self.assertEqual(profiles.ready(profiles.load("mail")), (True, ""))
        # an API model, as routes.resolve answers one
        api = types.SimpleNamespace(id="zen/coder", kind="api", remote=False, cloud=False, key="stored")  # a keyed one: the keyhole's
        with mock.patch.object(routes, "resolve", return_value=(api, {}, "", {"via": "api", "role": "writing"})):
            ok, why = profiles.ready(profiles.load("mail"))
            self.assertEqual(ok, False)
            self.assertIn("its role writing runs on an API model (zen/coder), and a \"local\" profile runs only on a "
                          "model server on this machine", why)
            self.assertIn("(wb route writing gpu puts the role on this machine's models", why)
            self.assertEqual(profiles.ready(browse), (True, ""))

    def test_a_private_any_profile_may_run_on_an_api_model_while_a_local_one_may_not(self):
        # owner 2026-12-07: mail on an API model, since a GPU run of an email took 25 minutes.
        # "private" closes its answer and its network, never says where its model is served:
        # that stays `model`'s alone, so "any" with "private" runs on one through the keyhole
        self.up("mail", model="any", private=True)
        self.up("purist", model="local")
        api = types.SimpleNamespace(id="zen/coder", kind="api", remote=False, cloud=False, key="stored",
                                    base_url="https://zen.invalid/v1")  # a keyed one: the keyhole's
        with mock.patch.object(routes, "resolve", return_value=(api, {}, "", {"via": "api", "role": "significant"})):
            self.assertEqual(profiles.ready(profiles.load("mail")), (True, ""))
            ok, why = profiles.ready(profiles.load("purist"))
            self.assertFalse(ok)
            self.assertIn('runs on an API model (zen/coder), and a "local" profile runs only on a model server '
                          "on this machine", why)
        self.assertEqual(profiles.model_rule(profiles.load("mail"), api), "")
        self.assertIn("is not served on this machine", profiles.model_rule(profiles.load("purist"), api))

    def test_a_profile_on_an_api_role_is_checked_against_the_catalog_as_cached_however_old(self):
        # 2026-12-07: OpenCode's catalog read takes about 4 s, past `wb profiles`' 3 s deadline, so
        # once hosted.json was 10 minutes old the rebuild never finished and browse read "busy"
        # at every listing; the model found in the cache as it is answers, a miss reads it again
        self.up("browse", model="any")
        from workbench import meter, models
        api = models.Model(id="zen/coder", provider="zen", name="coder", base_url="https://zen.invalid/v1",
                           engine="server", label="zen/coder (API)", kind="api", key="stored")
        asked = []

        def lookup(mid, cached=False):
            asked.append((mid, cached))
            return api if cached == found else None

        routes.path().write_text(json.dumps({"roles": {"significant": {"via": "api", "api": "zen/coder"}}}))
        for found, want in ((True, [("zen/coder", True)]), (False, [("zen/coder", True), ("zen/coder", False)])):
            asked.clear()
            with mock.patch.object(models, "lookup", lookup), mock.patch.object(meter, "refusal", lambda *a, **k: ""), \
                    mock.patch.object(profiles, "reach_why", lambda *a: ""):
                self.assertEqual(profiles.ready(profiles.load("browse")), (True, ""))
            self.assertEqual(asked, want)
        # wb start's own resolve still reads the catalog as before
        asked.clear()
        found = False
        with mock.patch.object(models, "lookup", lookup), mock.patch.object(meter, "refusal", lambda *a, **k: ""):
            routes.resolve("significant", routes.role_and_size("significant", None)[1], None)
        self.assertEqual(asked, [("zen/coder", False)])

    def test_a_role_that_resolves_to_no_model_or_is_none_of_the_users_stops_either_kind(self):
        self.up("browse", model="any", role="reader")
        ok, why = profiles.ready(profiles.load("browse"))
        self.assertEqual((ok, why), (False, "its role reader is not one of your roles (wb route lists them; or another "
                                            "role: wb profiles add browse … --role <role> --force)"))
        self.write("browse", model="any")
        with mock.patch.object(routes, "resolve", side_effect=routes.Refused("no GPU model can run: none is loaded")):
            self.assertEqual(profiles.ready(profiles.load("browse"))[1],
                             "its role significant has no model that can start: no GPU model can run: none is loaded "
                             "(wb route significant; or another role: wb profiles add browse … --role <role> --force)")
        routes.path().write_text("{ not json")
        why = profiles.ready(profiles.load("browse"))[1]
        self.assertIn(f"the roles can't be read ({console.where(routes.path())}: not JSON", why)
        self.assertRegex(why, r"\(.+\)$")

    def test_ready_says_its_verdict_in_the_log_at_verbose_only_and_never_its_sentence(self):
        self.up("mail", model="local", description=CANARY)
        self.write("browse")
        for name in ("mail", "browse"):
            profiles.ready(profiles.load(name))
        self.assertEqual(self.lines("profiles"), [])  # nothing at normal: a read's verdict
        self.verbose()
        for name in ("mail", "browse"):
            profiles.ready(profiles.load(name))
        self.assertEqual(self.bodies("profiles"), ["V profiles can run name=mail model=local",
                                                   "V profiles cannot run name=browse step=descriptor model=any"])
        self.assertNotIn("CANARY", self.text())

    def test_a_live_launchers_process_is_not_called_left_over_when_the_clock_stepped_after_it_began(self):
        # review, 2026-12-07: /proc's boot time moves with the wall clock, so after a forward step
        # (NTP after a resume, a dual-boot RTC) a live sandbox reads as begun after `started`. The
        # launcher's process carries its s/ as an argument (bwrap's --bind), a fact no clock moves.
        server = self.up("mail")
        place = profiles.descriptor_path("mail").parent / "s"
        child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()", "--bind", str(place), "/run/x"],
                                 stdin=subprocess.PIPE)
        self.addCleanup(child.wait, 20)
        self.addCleanup(child.stdin.close)
        self.descriptor("mail", pid=child.pid, started=1.0)  # begun long "after" it was written
        self.assertEqual(profiles.ready(profiles.load("mail")), (True, ""))
        self.assertEqual(len(server.seen), 1)
        # this process carries no profile's s/: its pid, begun after `started`, is another process's
        self.descriptor("mail", started=1.0)
        self.assertIn(f"process {os.getpid()} began after it was written, so it is another process",
                      profiles.ready(profiles.load("mail"))[1])
        # nor does a process whose argument only begins with it
        self.assertFalse(profiles._launched(child.pid, Path(str(place)[:-1])))

    def test_a_refusal_of_this_machine_is_said_once_after_the_profiles_name(self):
        # PINNED 2026-12-07 (profiles and lane): context.profile_refusal says "<what is missing>
        # (<the fix>)" without the profile's name, and the line names it once
        self.write("zq7", model="local")
        self.refusal[0] = "a \"local\" profile starts only with its network closed whole (wait for Phase 3b, or --model any)"
        with mock.patch.object(profiles, "changed", return_value=""):
            self.assertEqual(profiles.lines(), ["zq7: cannot run: " + self.refusal[0]])
        self.assertEqual(self.lines(), [])  # a read: nothing at normal, whoever would say it

    def test_this_machines_own_refusal_names_no_profile_ends_in_its_fix_and_logs_nothing(self):
        # the merged tree's real context.profile_refusal (the lane's part), on whatever this
        # machine is: the shape PINNED on 2026-12-07, and a read that says no line at normal
        if self.real_refusal is None:
            self.skipTest("context.profile_refusal is the lane's part, not in this tree yet")
        self.write("zq7", model="local")
        # a machine that can't make the agent its own network namespace (Phase 3b, 2026-12-07):
        # where one can, a "local" profile is refused for nothing this test can count on
        no_net = ("kernel.apparmor_restrict_unprivileged_userns is 1, which refuses an unprivileged user a "
                  "network namespace (sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0)")
        with mock.patch.object(context, "profile_refusal", self.real_refusal), \
                mock.patch.object(context, "profile_net_why", return_value=no_net), \
                mock.patch.object(profiles, "changed", return_value=""):
            p = profiles.load("zq7")
            why = self.real_refusal(p)
            self.assertIsNotNone(why)  # a "local" profile, with no namespace for its agent
            self.assertRegex(why, r"\(.+\)$")
            self.assertNotIn("zq7", why)
            self.assertEqual(profiles.lines()[0].count("zq7"), 1)
            self.assertEqual(tc.wb("profiles")[0], 1)
            tc.wb("doctor")
        self.assertEqual([b for b in self.bodies("lane", "profiles") if b.startswith("N ")], [])

    @unittest.skipUnless(solo_emacs(), "no emacs on PATH, or no emacs-os-mcp clone beside this one ($EMACS_OS_MCP_HOME)")
    def test_a_real_emacs_serving_solo_on_its_socket_answers_and_wb_profiles_says_ok(self):
        # 3a meets 2a (2026-12-07): emacs-os-mcp's own throwaway Emacs (tools/solo-emacs: `emacs
        # -Q`, a home and a runtime directory of its own, no window), its descriptor written here
        # as the launcher writes one. The tool becomes the Emacs, so the pid started is the one stopped.
        sock = profiles.default_socket("mail")
        said = open(Path(self.tmp.name) / "emacs.log", "w+")
        self.addCleanup(said.close)
        emacs = subprocess.Popen([str(solo_emacs()), str(sock), str(Path(self.tmp.name) / "emacs-state")],
                                 stdin=subprocess.DEVNULL, stdout=said, stderr=said)

        def stop():
            emacs.terminate()
            try:
                emacs.wait(20)
            except subprocess.TimeoutExpired:
                emacs.kill()
                emacs.wait(20)
        self.addCleanup(stop)
        deadline, why = time.monotonic() + 60, "never asked"
        while time.monotonic() < deadline:  # until its socket answers a ping, as the tool's header says
            if not (why := profiles.ping(sock, 5)):
                break
            with contextlib.suppress(subprocess.TimeoutExpired):
                emacs.wait(0.05)  # the pause between asks, cut short by an Emacs that ended
                break
        self.assertEqual((emacs.poll(), why), (None, ""), Path(said.name).read_text()[-2000:])
        self.assertEqual(stat.S_IMODE(os.lstat(sock).st_mode) & 0o077, 0)  # C2: its permissions are the check
        self.assertEqual(tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any")[0], 0)
        self.assertIn("mail: cannot run: it is not started: no descriptor at", tc.wb("profiles")[1])
        self.descriptor("mail", pid=emacs.pid)
        self.assertEqual(tc.wb("profiles"), (0, f"mail: ok\n  {MAIL}\n", ""))


class Listing(Profiles):
    """GET thread/new's and `wb profiles`' list (profiles.verdicts): every profile at once."""

    def test_the_list_asks_every_profile_at_once_so_each_waits_on_the_others(self):
        # the turn review (2026-12-07): three busy profiles took 9 s one after another, past the
        # 5 s the Emacs commander waits for GET thread/new, and even a plain /new said no answer.
        # Each stand-in answers only once all three have been asked: one after another, the first
        # never is. No clock in it (the owner, 2026-12-05: no flaky tests).
        names = ("mail", "browse", "docs")
        gate = threading.Barrier(len(names))
        servers = [self.up(n, how="gate", gate=gate) for n in names]
        with mock.patch.object(profiles, "PING_SECS", 20.0):
            rows = profiles.report()
        self.assertEqual(sorted(r["profile"] for r in rows), sorted(names))
        self.assertEqual({(r["ok"], r.get("code")) for r in rows}, {(True, None)}, rows)
        self.assertEqual([len(x.seen) for x in servers], [1, 1, 1])

    def test_the_list_gives_every_profile_one_deadline_and_uses_its_verdict_again_briefly(self):
        names = ("mail", "browse", "docs")
        servers = [self.up(n, how="silent") for n in names]
        deadlines, real_ping = [], profiles.ping

        def ping(path, secs=None, launcher=True):  # what each ping was given: the one listing's deadline
            deadlines.append(getattr(profiles._LISTING, "deadline", None))
            return real_ping(path, profiles._ping_secs(), launcher)
        with mock.patch.object(profiles, "PING_SECS", 1.0), mock.patch.object(profiles, "ping", ping):
            rows = profiles.report()
            self.assertEqual(len(deadlines), 3)
            self.assertIsNotNone(deadlines[0])
            self.assertEqual(len(set(deadlines)), 1)       # one deadline for the three, never three of them
            self.assertEqual({(r["ok"], r["code"]) for r in rows}, {(False, "profile_no_answer")})
            asked = [len(x.seen) for x in servers]
            self.assertEqual(asked, [1, 1, 1])
            self.assertEqual(profiles.report(), rows)      # again at once: no socket asked again
            self.assertEqual([len(x.seen) for x in servers], asked)
            # a fresh check is ready()'s, never the list's: POST thread/new and a turn ask the socket
            self.assertFalse(profiles.ready(profiles.load("mail"))[0])
            self.assertEqual(len(servers[0].seen), 2)

    def test_the_lists_verdict_is_asked_again_once_it_is_old_or_its_file_changed(self):
        self.up("mail")
        self.assertTrue(profiles.report()[0]["ok"])
        self.write("mail", description="another sentence")   # its file changed: judged again
        self.assertEqual(profiles.report()[0]["description"], "another sentence")
        with mock.patch.object(profiles, "ready", return_value=(False, "now it can't")) as asked:
            self.assertTrue(profiles.report()[0]["ok"])      # within LIST_CACHE_SECS: as it was
            asked.assert_not_called()
            later = time.monotonic() + profiles.LIST_CACHE_SECS + 1
            with mock.patch.object(profiles.time, "monotonic", return_value=later):
                self.assertFalse(profiles.report()[0]["ok"])
            asked.assert_called_once()
        os.unlink(profiles.descriptor_path("mail"))             # stopped: its descriptor gone, judged again
        self.assertFalse(profiles.report()[0]["ok"])


class Command(Profiles):
    """`wb profiles`, `wb profiles add` and doctor's lines."""

    def test_wb_profiles_with_no_profile_file_says_so_in_one_line_and_exits_0(self):
        code, out, err = tc.wb("profiles")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"no profile file in {console.where(profiles.directory())}: wb profiles add <profile> "
                         "--server <name> --model local|any writes one (a profile is a sandboxed agent with one MCP "
                         "server; the user sees the file first)\n")
        self.assertEqual(tc.wb("profiles", "--json"), (0, "[]\n", ""))

    def test_wb_profiles_says_a_line_per_profile_then_its_description_and_exits_1_when_one_cannot_run(self):
        # 4.6 (2026-12-06): the ONE verify command, `mail: ok` or `mail: cannot run: <what is
        # missing> (<the fix>)`; nothing but the report on stdout, nothing on stderr
        self.up("mail", description=MAIL)
        with mock.patch.object(profiles, "changed", return_value=""):  # the mark has its own test
            self.assertEqual(tc.wb("profiles"), (0, f"mail: ok\n  {MAIL}\n", ""))
            # its file's fields too (2026-12-07, Settings' Sandboxes), and the shipped door card that asks it
            self.assertEqual(json.loads(tc.wb("profiles", "--json")[1]), [{
                "profile": "mail", "ok": True, "description": MAIL, "server": "emacs-mail",
                "socket": str(profiles.default_socket("mail")), "model": "any", "private": False, "role": None,
                "cards": [{"card": "mail-triage", "server_tools": ["mail_list", "mail_read"]}]}])
            self.write("browse")
            self.write("broken", {"version": 3})
            code, out, err = tc.wb("profiles")
            where = console.where(profiles.descriptor_path("browse"))
            self.assertEqual((code, err), (1, ""))
            self.assertEqual(out.splitlines(), [
                "broken: cannot run: its file says version 3, and this Workbench follows version 1 (wb update, or "
                "wb profiles add broken --server <name> --model local|any --force writes it anew)",
                f"browse: cannot run: it is not started: no descriptor at {where} (start the profile: with "
                "emacs-os-mcp, M-x emacs-os-mcp-profile-start)",
                "mail: ok", f"  {MAIL}"])
            code, out, err = tc.wb("profiles", "--json")
            self.assertEqual((code, err), (1, ""))
            rows = json.loads(out)
            self.assertEqual([(r["profile"], r["ok"], sorted(r)) for r in rows],
                             [("broken", False, ["code", "ok", "profile", "why"]),
                              # a file wb follows, its Emacs not started: what it says, all the same
                              ("browse", False, ["cards", "code", "model", "ok", "private", "profile", "role",
                                                 "server", "socket", "why"]),
                              ("mail", True, ["cards", "description", "model", "ok", "private", "profile", "role",
                                              "server", "socket"])])
            self.assertTrue(rows[1]["why"].startswith("it is not started: no descriptor at "))
            # each refusal its own code (2026-12-07): a file wb can't follow, an Emacs not started
            self.assertEqual([r.get("code") for r in rows], ["profile_file", "profile_not_started", None])
        # a read: its exit 1 is its answer, so no line at normal (cli.READS)
        self.assertEqual(self.lines("wb"), [])

    def test_wb_profiles_add_writes_the_file_0600_in_a_0700_directory_and_says_it_in_one_line(self):
        code, out, err = tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        path = profiles.directory() / "mail.json"
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"wrote {console.where(path)}: profile mail, server emacs-mail, model local, role "
                         f"significant (the default), socket {profiles.default_socket('mail')} (the default, from its "
                         f"name); description: \"{MAIL}\"; wb profiles says whether it can run\n")
        self.assertEqual(json.loads(path.read_text()),
                         {"version": 1, "server": "emacs-mail", "model": "local", "description": MAIL})
        self.assertEqual((stat.S_IMODE(path.stat().st_mode), stat.S_IMODE(path.parent.stat().st_mode)), (0o600, 0o700))
        self.assertEqual(os.listdir(path.parent), ["mail.json"])  # no temporary file left beside it
        # browse has emacs-os-mcp's own sentence too; any other name none, unless one is given
        tc.wb("profiles", "add", "browse", "--server", "emacs-browse", "--model", "any")
        self.assertEqual(profiles.load("browse").description,
                         "Browses the web with nothing of yours inside; cannot reach this machine, your LAN or your "
                         "tailnet; what you tell it can leave.")
        self.assertEqual(MAIL, "Reads the mail fetched for it and writes drafts to an outbox; no network; you review and send.")
        out = tc.wb("profiles", "add", "docs", "--server", "docs", "--model", "any", "--role", "writing",
                    "--socket", "/srv/docs/mcp.sock", "--description", f"  {CANARY}  ")[1]
        self.assertEqual(json.loads((path.parent / "docs.json").read_text()),
                         {"version": 1, "server": "docs", "model": "any", "role": "writing",
                          "socket": "/srv/docs/mcp.sock", "description": CANARY})
        self.assertIn(f"role writing, socket /srv/docs/mcp.sock; description: \"{CANARY}\"", out)
        self.assertNotIn("description", json.loads(self.add_plain().read_text()))
        # the log: one normal line a profile, by whom; never the description, never the server's name
        self.assertEqual([b for b in self.bodies("profiles") if b.startswith("N ")][:3], [
            f"N profiles profile added name=mail model=local file={console.where(path)} by=terminal",
            f"N profiles profile added name=browse model=any file={console.where(path.parent / 'browse.json')} by=terminal",
            f"N profiles profile added name=docs model=any role=writing file={console.where(path.parent / 'docs.json')} by=terminal"])
        self.assertRegex(self.bodies("wb")[0], r"^N wb profiles add mail --server <10 chars> --model local by=terminal exit=0 ")
        self.assertRegex(self.bodies("wb")[2], r"^N wb profiles add docs --server <4 chars> --model any --role writing "
                                               r"--socket /srv/docs/mcp.sock --description <\d+ chars> by=terminal exit=0 ")
        self.assertNotIn("CANARY", self.text())
        self.assertNotIn("emacs-mail", self.text())

    def test_wb_profiles_add_private_writes_it_and_wb_profiles_says_private(self):
        # owner 2026-12-07: mail on an API model (a GPU run of an email took 25 minutes), written
        # by the user's own command, and said where they look: `mail: ok [private]`
        code, out, err = tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any", "--private")
        path = profiles.directory() / "mail.json"
        self.assertEqual((code, err), (0, ""))
        self.assertIn("profile mail, server emacs-mail, model any, private, role significant (the default)", out)
        self.assertEqual(json.loads(path.read_text()),
                         {"version": 1, "server": "emacs-mail", "model": "any", "private": True, "description": MAIL})
        self.assertIn("N profiles profile added name=mail model=any private=", "\n".join(self.bodies("profiles")))
        self.descriptor("mail")
        server = StandIn(profiles.default_socket("mail"), "ok")
        self.addCleanup(server.close)
        self.assertEqual(tc.wb("profiles"), (0, f"mail: ok [private]\n  {MAIL}\n", ""))
        # without --private nothing is written of it, and nothing said
        self.assertEqual(tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any", "--force")[0], 0)
        self.assertNotIn("private", json.loads(path.read_text()))
        self.assertEqual(tc.wb("profiles"), (0, f"mail: ok\n  {MAIL}\n", ""))

    def test_wb_profiles_json_says_each_files_server_socket_model_private_role_and_the_cards_that_ask_it(self):
        # Settings' Sandboxes (2026-12-07) draws a profile's card from these: a socket that isn't the
        # default, a role, private, and a door card of the user's own with no server_tools (every tool)
        self.write("docs", server="docs-srv", model="any", private=True, role="writing", socket="/srv/docs/mcp.sock",
                   description=CANARY)
        cards = Path(os.environ["WB_ROLES"])
        cards.mkdir()
        (cards / "docs-digest.md").write_text("---\ndescription: Digest the docs\nprofile: docs\n---\nRead them.\n")
        self.write("broken", {"version": 3})
        code, out, err = tc.wb("profiles", "--json")
        self.assertEqual((code, err), (1, ""))
        rows = {r["profile"]: r for r in json.loads(out)}
        self.assertEqual({k: v for k, v in rows["docs"].items() if k not in ("ok", "why", "code")}, {
            "profile": "docs", "description": CANARY, "server": "docs-srv", "socket": "/srv/docs/mcp.sock",
            "model": "any", "private": True, "role": "writing", "cards": [{"card": "docs-digest", "server_tools": None}]})
        # a file wb can't follow says nothing of what it holds
        self.assertEqual(sorted(rows["broken"]), ["code", "ok", "profile", "why"])
        # the API's `profiles` stays report()'s: a client picks a profile, never its socket
        self.assertEqual(sorted(profiles.report()[1]), ["code", "description", "ok", "profile", "why"])

    def test_wb_profiles_remove_deletes_that_profiles_file_and_its_record_and_nothing_else(self):
        tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        tc.wb("profiles", "add", "browse", "--server", "emacs-browse", "--model", "any")
        path = profiles.directory() / "mail.json"
        code, out, err = tc.wb("profiles", "remove", "mail")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out, f"removed {console.where(path)}: profile mail (its server and the cards that name it "
                         "are untouched)\n")
        self.assertEqual(os.listdir(profiles.directory()), ["browse.json"])
        self.assertEqual(sorted(store.read_json(store.home() / profiles.CONFIRMED)), ["browse"])
        self.assertRegex(self.bodies("profiles")[-1], rf"^N profiles profile removed name=mail file=\S+ by=terminal$")
        self.assertNotIn("emacs-mail", self.text())
        # one that isn't there: exit 1; a name that is no profile's: exit 2, as add's; nothing touched
        self.assertEqual(tc.wb("profiles", "remove", "mail"),
                         (1, "", "wb: wb profiles remove: mail has no profile file (wb profiles lists them)\n"))
        code, _, err = tc.wb("profiles", "remove", "../browse")
        self.assertEqual(code, 2)
        self.assertIn("is no profile name", err)
        self.assertEqual(os.listdir(profiles.directory()), ["browse.json"])

    def test_wb_profiles_remove_is_refused_for_an_agent_an_unattended_turn_and_a_delegates_token(self):
        tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        path = profiles.directory() / "mail.json"
        for env, said in ((dict(WB_TASK="t-1"), "wb: wb profiles remove: a sandbox profile is the user's to remove, never an agent's\n"),
                          (dict(WB_SCHEDULE="nightly"), "wb: a scheduled run (nightly): nobody at the computer can say yes for "
                           "the user here, so a sandbox profile is removed only on their own word, and nothing changed: the user "
                           "decides, at the computer (wb profiles remove mail) or in the web app's Settings\n"),
                          (dict(WB_HEADLESS="opencode:ses_1"), "wb: a headless conversation (opencode:ses_1): nobody at the "
                           "computer can say yes for the user here, so a sandbox profile is removed only on their own word, and "
                           "nothing changed: the user decides, at the computer (wb profiles remove mail) or in the web app's Settings\n"),
                          # #1724: a delegate's token speaks for the user; a leaked one must not undo a sandbox
                          (dict(WB_ACTOR="web:bot"), "wb: wb profiles remove: a sandbox profile is the user's alone, never a "
                           "token's that speaks for them (bot): the user does it in Settings or in a terminal of their own\n")):
            with self.subTest(env), mock.patch.dict(os.environ, env):
                self.assertEqual(tc.wb("profiles", "remove", "mail"), (3, "", said))
                self.assertTrue(path.exists())
        # the user's own page is the user
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web"}):
            self.assertEqual(tc.wb("profiles", "remove", "mail")[0], 0)
        self.assertFalse(path.exists())

    def test_wb_profiles_add_is_refused_for_a_delegates_token_and_done_for_the_users_page(self):
        # #1724: Settings' Sandboxes writes through `wb profiles add … --force` as WB_ACTOR web; a
        # delegate's (web:<name>) is refused, as the Console's Stop is
        argv = ("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web:bot"}):
            self.assertEqual(tc.wb(*argv), (3, "", "wb: wb profiles add: a sandbox profile is the user's alone, never a "
                                            "token's that speaks for them (bot): the user does it in Settings or in a "
                                            "terminal of their own\n"))
        self.assertFalse(profiles.directory().exists())
        with mock.patch.dict(os.environ, {"WB_ACTOR": "web"}):
            self.assertEqual(tc.wb(*argv)[0], 0)
        self.assertRegex(self.bodies("profiles")[-1], r"by=web$")

    def add_plain(self) -> Path:
        self.assertEqual(tc.wb("profiles", "add", "plain", "--server", "plain", "--model", "any")[0], 0)
        return profiles.directory() / "plain.json"

    @unittest.skipUnless(solo_emacs(), "no emacs-os-mcp clone beside this one ($EMACS_OS_MCP_HOME)")
    def test_the_two_default_sentences_are_emacs_os_mcps_own_word_for_word(self):
        # its README, "Two templates" (2026-12-07): any program that lists profiles says these
        readme = " ".join((solo_emacs().parent.parent / "README.md").read_text().split())
        for name, sentence in profiles.DEFAULT_DESCRIPTIONS.items():
            self.assertIn(f'*{name}*: "{sentence}"', readme)

    def test_wb_profiles_add_is_refused_for_an_agent_an_unattended_turn_and_a_headless_conversation(self):
        # 4.1 (2026-12-06): "An agent's shell is refused it; so are a headless turn and a scheduled run"
        argv = ("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        for env, said in ((dict(WB_TASK="t-1"), "wb: wb profiles add: a sandbox profile is the user's to add, never an agent's\n"),
                          (dict(WB_TASK="t-1", CLAUDECODE="1"), "wb: wb profiles add: a sandbox profile is the user's to add, never an agent's\n"),
                          (dict(WB_SCHEDULE="nightly"), "wb: a scheduled run (nightly): nobody at the computer can say yes for "
                           "the user here, so a sandbox profile is added only on their own word, and nothing changed: the user "
                           "decides, at the computer (wb profiles add mail --server <name> --model local) or in the web app's Settings\n"),
                          (dict(WB_HEADLESS="opencode:ses_1"), "wb: a headless conversation (opencode:ses_1): nobody at the "
                           "computer can say yes for the user here, so a sandbox profile is added only on their own word, and "
                           "nothing changed: the user decides, at the computer (wb profiles add mail --server <name> --model "
                           "local) or in the web app's Settings\n")):
            with self.subTest(env), mock.patch.dict(os.environ, env):
                self.assertEqual(tc.wb(*argv), (3, "", said))
                self.assertFalse(profiles.directory().exists())
        self.assertEqual(self.bodies("profiles"), [])
        # a driver runs it on the user's word (it shows them the file first): its line says who
        with mock.patch.dict(os.environ, {"CLAUDECODE": "1"}):
            self.assertEqual(tc.wb(*argv)[0], 0)
        self.assertRegex(self.bodies("profiles")[-1], r"^N profiles profile added name=mail model=local file=\S+ by=claude$")
        self.assertEqual(store.read_json(store.home() / profiles.CONFIRMED)["mail"]["by"], "claude")
        # the list is anyone's to read
        with mock.patch.dict(os.environ, {"WB_SCHEDULE": "nightly"}):
            self.assertEqual(tc.wb("profiles")[2], "")

    def test_an_existing_profile_file_is_replaced_only_with_force(self):
        argv = ("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        self.assertEqual(tc.wb(*argv)[0], 0)
        path = profiles.directory() / "mail.json"
        before = path.read_bytes()
        code, out, err = tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any")
        self.assertEqual((code, out), (1, ""))
        self.assertEqual(err, f"wb: wb profiles add: mail has a profile file already ({console.where(path)}): --force "
                         "replaces it (wb profiles shows what it says now)\n")
        self.assertEqual(path.read_bytes(), before)
        code, out, err = tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any", "--force")
        self.assertEqual((code, err), (0, ""))
        self.assertTrue(out.startswith(f"replaced {console.where(path)}: profile mail, server emacs-mail, model any, "))
        self.assertEqual(json.loads(path.read_text())["model"], "any")
        self.assertEqual([b.split(" file=")[0] for b in self.bodies("profiles")],
                         ["N profiles profile added name=mail model=local", "N profiles profile replaced name=mail model=any"])
        # a file wb cannot follow is replaced the same way, and only so
        path.write_text("{ broken")
        self.assertEqual(tc.wb(*argv)[0], 1)
        self.assertEqual(tc.wb(*argv, "--force")[0], 0)
        self.assertEqual(profiles.load("mail").ok, True)

    def test_a_profile_file_changed_since_it_was_confirmed_is_marked_and_adding_it_again_confirms_it(self):
        # section 5 (2026-12-06): a headless turn or a scheduled run is an ordinary process of the
        # user's and could write a file by hand; `wb profiles` marks it, and nothing more
        argv = ("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any")
        self.assertEqual(tc.wb(*argv)[0], 0)
        self.descriptor("mail")
        server = StandIn(profiles.default_socket("mail"))
        self.addCleanup(server.close)
        self.assertEqual(tc.wb("profiles"), (0, f"mail: ok\n  {MAIL}\n", ""))  # as add wrote it: no mark
        path = profiles.directory() / "mail.json"
        doc = json.loads(path.read_text())
        path.write_text(json.dumps({**doc, "description": "Reads your mail."}))  # by hand, still one wb follows
        self.assertEqual(tc.wb("profiles"), (0, "mail: ok (its file changed since you confirmed it: wb profiles add mail "
                                                "… again confirms it)\n  Reads your mail.\n", ""))
        self.assertEqual(profiles.report(),  # the API's list keeps to its four keys, the mark none of them
                         [{"profile": "mail", "ok": True, "description": "Reads your mail."}])
        self.write("browse")  # one add never wrote
        out = tc.wb("profiles")[1].splitlines()
        self.assertRegex(out[0], r"^browse: cannot run: it is not started: .+\) \(its file was written by hand and you "
                                 r"never confirmed it: wb profiles add browse … again confirms it\)$")
        self.assertEqual(tc.wb(*argv, "--force")[0], 0)
        self.assertEqual(tc.wb("profiles")[1].splitlines()[1:], ["mail: ok", f"  {MAIL}"])
        row = store.read_json(store.home() / profiles.CONFIRMED)["mail"]
        self.assertEqual((sorted(row), row["by"], len(row["sha256"])), (["by", "sha256", "ts"], "terminal", 64))

    def test_wb_profiles_add_refuses_what_no_file_could_be_followed_with_and_writes_nothing(self):
        ok = ("--server", "emacs-x", "--model", "any")
        for argv, code, said in (
                (("a/b", *ok), 2, f"'a/b' is no profile name: {profiles.NAME_SAID}"),
                (("x" * 33, *ok), 2, "is no profile name"),
                (("x", "--server", "emacs_x", "--model", "any"), 2, "--server: a server's name is 1 to 64 letters, digits and hyphens"),
                (("x", "--server", "workbench", "--model", "any"), 2, "--server: workbench is a name workbench keeps"),
                (("x", *ok, "--socket", "run/mcp.sock"), 2, "--socket: a socket's path is absolute"),
                (("x", *ok, "--socket", "/" + "s" * 100), 2, "--socket: a socket's path is at most 100 bytes"),
                (("x", *ok, "--description", "one\ntwo"), 2, "--description: a description is one sentence"),
                (("x", *ok, "--description", "one\u2028two"), 2, "--description: a description is one sentence"),
                (("x", *ok, "--description", " "), 2, "--description: a description is one sentence"),
                (("x", *ok, "--role", "reader"), 2, "--role: 'reader' is not one of your roles (significant, trivial, writing)"),
                (("x", "--server", "emacs-x", "--model", "remote"), 2, "invalid choice"),
                (("x", "--model", "any"), 2, "--server")):
            with self.subTest(argv):
                got, out, err = tc.wb("profiles", "add", *argv)
                self.assertEqual((got, out), (code, ""))
                self.assertIn(said, err)
                self.assertEqual(profiles.listed(), [])
        self.assertEqual(tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")[0], 0)
        got, out, err = tc.wb("profiles", "add", "mail2", "--server", "Emacs-Mail", "--model", "any")
        self.assertEqual((got, out), (1, ""))
        self.assertIn("mail already has the server name Emacs-Mail, and two profiles never share one", err)
        self.assertEqual([p.name for p in profiles.listed()], ["mail"])
        # a socket in the home is written by its full path
        self.assertEqual(tc.wb("profiles", "add", "docs", "--server", "docs", "--model", "any", "--socket", "~/d.sock")[0], 0)
        self.assertEqual(profiles.load("docs").socket, Path.home() / "d.sock")

    def test_with_no_runtime_directory_add_still_writes_the_file_and_says_the_socket_cannot_be_placed(self):
        os.environ.pop("XDG_RUNTIME_DIR")
        code, out, err = tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "local")
        self.assertEqual((code, err), (0, ""))
        self.assertIn("socket: the default, which this login cannot place (no $XDG_RUNTIME_DIR)", out)
        code, out, err = tc.wb("profiles")
        self.assertEqual((code, err), (1, ""))
        self.assertIn('mail: cannot run: its file names no "socket", and this login has no runtime directory', out)

    def test_wb_doctor_says_the_same_lines_under_one_heading_only_when_a_profile_file_exists(self):
        self.assertEqual(profiles.doctor_lines(), [])
        self.assertNotIn("sandbox profiles", tc.wb("doctor")[1])
        self.assertEqual(tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any")[0], 0)
        self.descriptor("mail")
        server = StandIn(profiles.default_socket("mail"))
        self.addCleanup(server.close)
        self.assertEqual(tc.wb("profiles", "add", "browse", "--server", "emacs-browse", "--model", "any",
                               "--description", "Browses.")[0], 0)
        self.write("broken", {"version": 3})
        where = console.where(profiles.descriptor_path("browse"))
        broken = ("broken: cannot run: its file says version 3, and this Workbench follows version 1 (wb update, or wb "
                  "profiles add broken --server <name> --model local|any --force writes it anew) (its file was written "
                  "by hand and you never confirmed it: wb profiles add broken … again confirms it)")
        browse = (f"browse: cannot run: it is not started: no descriptor at {where} (start the profile: with "
                  "emacs-os-mcp, M-x emacs-os-mcp-profile-start)")
        # a file wb cannot follow is a mistake (BAD); one that is not up now only informs: its
        # Emacs not being started is the everyday state
        net = "the agents' network: a namespace of its own, nothing but its loopback and its model"
        with mock.patch.object(context, "profile_net_why", return_value=""):  # this machine's, whatever it is
            self.assertEqual(profiles.doctor_lines(), [(None, "sandbox profiles (wb profiles):"), (True, net), (False, broken),
                                                       (None, browse), (None, "  Browses."), (True, "mail: ok"), (None, f"  {MAIL}")])
            code, out, _ = tc.wb("doctor")
        lines = out.splitlines()
        at = lines.index("--  sandbox profiles (wb profiles):")
        self.assertEqual(lines[at + 1:at + 7], [f"ok  {net}", f"BAD {broken}", f"--  {browse}", "--    Browses.", "ok  mail: ok",
                                                f"--    {MAIL}"])
        self.assertEqual(code, 1)
        with mock.patch.dict(os.environ, {"WB_TASK": "t-1"}):  # never in an agent's shell
            self.assertEqual(profiles.doctor_lines(), [])

    def test_the_mark_compares_the_bytes_the_profile_was_read_from_never_a_second_read(self):
        # review, 2026-12-07: a writer that puts the confirmed bytes back between the listing and
        # the mark left a line followed from other bytes unmarked
        self.assertEqual(tc.wb("profiles", "add", "mail", "--server", "emacs-mail", "--model", "any")[0], 0)
        path = profiles.directory() / "mail.json"
        confirmed = path.read_bytes()
        path.write_text(json.dumps({"version": 1, "server": "emacs-mail", "model": "any", "description": "Other."}))
        p = profiles.load("mail")
        path.write_bytes(confirmed)
        self.assertEqual((p.description, profiles.changed(p)), ("Other.", "changed"))
        self.assertEqual(profiles.changed(profiles.load("mail")), "")

    def test_an_unreadable_fingerprint_record_reads_as_unconfirmed_and_every_line_is_still_said(self):
        # review, 2026-12-07: a directory in the record's place stopped `wb profiles` with one OSError line
        self.write("mail")
        (store.home() / profiles.CONFIRMED).mkdir(parents=True)
        code, out, err = tc.wb("profiles")
        self.assertEqual((code, err), (1, ""))
        self.assertRegex(out, r"^mail: cannot run: it is not started: .+\) \(its file was written by hand and you never "
                              r"confirmed it: wb profiles add mail … again confirms it\)\n$")

