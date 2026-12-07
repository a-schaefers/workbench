#!/usr/bin/env python3
"""What macOS's sandbox-exec makes of lane.sealed, the profile of a sandboxed conversation's lane
(Phase 3m, 2026-12-07), told in one run of the macos-sandbox workflow: the sealed profile for a
temp directory as context.profile_lane would draw it, tried on /usr/bin/true and on this Python,
then the same with ONE more kind of rule each, so a failure names what it lacked. Its first run
on a Mac died by SIGABRT with nothing said (run 47925040773): this bisects it. The second
(47932207028) found the one denial, "/" opened (lane.SEATBELT_ROOT): rows without it, then with
one candidate place read each, say whether it alone is the lack; rows with sysctl-read narrowed
to names say whether the sealed profile's broad rule could be.

    python3 tests/seatbelt_probe.py

Prints one line a variant (`ok` or how it ended, and what it said), the profile's text, the
system's cryptex paths, and the newest crash report of either program. Exits 0 whatever it
finds: the tests that follow it are the verdict. Only the standard library and lane.py's own
constants; never run on Linux (it says so)."""
from __future__ import annotations

import glob
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from workbench import context, lane  # noqa: E402

# Each variant adds one kind of rule after the sealed profile (the last match wins); the
# mach-lookup names are the ones every Apple process starts with (libSystem's notify, logging,
# preferences, user lookups), as Apple's own system.sb grants them
BASIC_MACH = ("com.apple.system.notification_center", "com.apple.system.logger", "com.apple.logd",
              "com.apple.diagnosticd", "com.apple.system.opendirectoryd.libinfo",
              "com.apple.cfprefsd.daemon", "com.apple.cfprefsd.agent", "com.apple.trustd")
# the places dyld and libSystem may open as a program starts: each one's own row says whether
# reading it is what a start lacks (the second run, 47932207028: `deny(1) file-read-data /`)
CANDIDATES = ("/", "/usr/lib", "/System/Library", "/System/Cryptexes", "/private/var/db/dyld",
              "/private/var/db/timezone", "/Library/Preferences/Logging", "/dev", "/private/etc")
# the sealed profile reads every sysctl; these rows narrow that to names, to learn whether it
# could be: the two an Emacs under emacs-os-mcp's (deny default) aborted without (its launcher's
# Mac run, 2026-12-07), then those with the rest of that launcher's named list
STARTUP_SYSCTLS = ("kern.bootargs", "security.mac.lockdown_mode_state")
NAMED_SYSCTLS = ('(sysctl-name-prefix "hw.") (sysctl-name-prefix "machdep.cpu.") '
                 + " ".join(f'(sysctl-name "{n}")' for n in (
                     "kern.osrelease", "kern.ostype", "kern.osversion", "kern.osproductversion",
                     "kern.version", "kern.hostname", "kern.boottime", "kern.argmax",
                     "kern.maxfilesperproc", "kern.usrstack64", "kern.secure_kernel",
                     "sysctl.proc_translated", "vm.footprint_suspend", *STARTUP_SYSCTLS)))
VARIANTS = {
    "sealed": "",
    "sysctls: none": "=sysctl ",
    "sysctls: the two by name": "=sysctl (allow sysctl-read "
                                + " ".join(f'(sysctl-name "{n}")' for n in STARTUP_SYSCTLS) + ")",
    "sysctls: emacs-os-mcp's names": f"=sysctl (allow sysctl-read {NAMED_SYSCTLS})",
    "sealed without the root": "-root",  # lane.SEATBELT_ROOT taken out: the start it is for
    "-root +file-read-metadata": "-root (allow file-read-metadata)",
    "-root +file-read-data / alone": '-root (allow file-read-data (literal "/"))',
    **{f"-root +read-data {c}": f'-root (allow file-read-metadata) (allow file-read-data (subpath "{c}"))'
       for c in CANDIDATES},
    "+file-read* all": "(allow file-read*)",
    "+file-map-executable all": "(allow file-map-executable)",
    "+mach-lookup basic": "(allow mach-lookup " + " ".join(f'(global-name "{n}")' for n in BASIC_MACH) + ")",
    "+mach-lookup all": "(allow mach-lookup)",
    "+ipc-posix*": "(allow ipc-posix*)",
    "+system*": "(allow system*)",
    "+iokit-open": "(allow iokit-open)",
    "+process*": "(allow process*)",
    "+user-preference-read": "(allow user-preference-read)",
    "+dynamic-code-generation": "(allow dynamic-code-generation)",
    "+all of those": "(allow file-read*) (allow file-map-executable) (allow mach-lookup) (allow ipc-posix*) "
                     "(allow system*) (allow iokit-open) (allow process*)",
    "+import bsd.sb": '(import "bsd.sb")',
    "+import system.sb": '(import "system.sb")',
    "(allow default) instead": None,  # the sanity line: the profile's network part alone
}


def lists(tmp: str) -> tuple[list[str], list[str], list[str]]:
    """(writes, reads, unix) as context.profile_lane draws them, near enough: the system and its
    macOS parts, the device nodes, this Python's install, a temp home and a socket directory."""
    reads = [p for p in (*context.PROFILE_SYSTEM, *context.PROFILE_SYSTEM_MACOS, *context.PROFILE_DEVICES)
             if os.path.exists(p)]
    reads += sorted({os.path.realpath(p) for p in (sys.executable, sys.prefix, sys.base_prefix, sys.exec_prefix)})
    home, sock = os.path.join(tmp, "home"), os.path.join(tmp, "s")
    os.makedirs(home)
    os.makedirs(sock)
    return [home, "/dev/null"], reads, [sock]


def run(text: str, params: list[str], argv: list[str]) -> str:
    try:
        done = subprocess.run([lane.SANDBOX_EXEC, "-p", text, *params, *argv], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        return f"could not run: {e}"
    return "ok" if done.returncode == 0 else lane.trial_said(done.returncode, done.stdout, done.stderr)


def main() -> int:
    if not os.access(lane.SANDBOX_EXEC, os.X_OK):
        print(f"no {lane.SANDBOX_EXEC} here: nothing to probe")
        return 0
    tmp = tempfile.mkdtemp(prefix="sbprobe")
    writes, reads, unix = lists(tmp)
    text, params = lane.sealed(writes, reads, unix, [4567])
    programs = {"true": ["/usr/bin/true"], "python": [sys.executable, "-I", "-S", "-c", "pass"]}
    for name, extra in VARIANTS.items():
        if extra is None:
            body = text.replace("(deny default)", "(allow default)", 1)
        elif extra.startswith("=sysctl "):  # the broad sysctl rule replaced by this one
            body = text.replace("(allow sysctl-read)\n", extra[len("=sysctl "):] + "\n", 1)
        elif extra.startswith("-root"):
            body = text.replace(lane.SEATBELT_ROOT + "\n", "", 1) + extra[len("-root"):] + "\n"
        else:
            body = text + extra + "\n"
        said = "; ".join(f"{p}: {run(body, params, argv)}" for p, argv in programs.items())
        print(f"{name:28} {said}")
    print("\n--- the sealed profile\n" + text + "--- its parameters\n" + "\n".join(params))
    print("\n--- where the system is")
    for p in ("/System/Cryptexes", "/System/Cryptexes/OS", "/System/Volumes/Preboot/Cryptexes",
              "/private/preboot", "/private/preboot/Cryptexes", "/System/Library/dyld", "/private/var/db/dyld",
              "/usr/lib/dyld", sys.executable):
        print(f"{p}: {'there' if os.path.lexists(p) else 'absent'}, real {os.path.realpath(p)}")
    for pattern in ("/System/Volumes/Preboot/Cryptexes/OS/System/Library/dyld/*",
                    "/System/Library/dyld/*", "/private/var/db/dyld/*"):
        print(pattern, glob.glob(pattern)[:4])
    reports = sorted(glob.glob(os.path.expanduser("~/Library/Logs/DiagnosticReports/*")), key=os.path.getmtime)
    fresh = [r for r in reports if os.path.basename(r).startswith(("true", "python", "Python"))]
    if fresh:
        print(f"\n--- the newest crash report, {fresh[-1]}")
        with open(fresh[-1], errors="replace") as f:
            print(f.read()[:6000])
    return 0


if __name__ == "__main__":
    sys.exit(main())
