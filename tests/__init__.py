"""The suite's CI hooks, both off unless their variable is set (#950: the nightly's macOS job ran
past its 60 minutes and was cancelled on every run, and unittest prints failures only at the end,
so about 40 failures and an 18-minute hang were never reported).

WB_TEST_HANG_SECS=N: a test still running after N seconds gets every thread's stack on stderr
and fails with Hung naming it, its tearDown runs, and the suite goes on, instead of a hang
eating the job's budget unnamed. Hung is a BaseException: the TimeoutError it was, an OSError,
was swallowed by the `except OSError` the hang sat in (socket.getfqdn's own, on the macOS
nightly, 2026-11-22), and the test passed after 600 s. The alarm is armed once more for what
runs after a Hung (the test's unwinding, tearDown, cleanups: a `p.wait()` on a process the hang
left), which raises Hung again, named so.

With it, SUITE_DEADLINE=S stops the whole process past S seconds, every thread's stack first
(faulthandler.dump_traceback_later): a hang no test's alarm sees (an import, a tearDownModule,
interpreter exit joining a thread) where no scripts/suite.sh holds the deadline: the macOS and
WSL nightlies' `python3 -m unittest` of the platform tests. suite.sh keeps the deadline to itself (its children run without
it): it dumps every process's stack and the process tree at S, then prints every log.

WB_TEST_SHARD=K/N: discovery (`python3 -m unittest`, no names) runs only the K-th of N shards,
every N-th test of the discovered order, so a suite splits across a matrix (check.yml's six, the
Linux nightly's three), as does naming the package (`python3 -m unittest tests`). Tests, not
classes: dealt whole by size, one class of slow end-to-end tests (Lifecycle, 147) weighed on one
shard; dealt one by one, each shard gets a slice of every class (no test has class or module
fixtures). Naming test modules, classes or tests on the command line runs exactly those.

Always on: the operator's log (workbench/console.py) is each test's own. A console line said while
the state directory is the one the suite started with (no WB_HOME of a test's in force: on a
developer's machine their own ~/.local/state/workbench) is kept out of that log and fails the
test, by name, after its last cleanup; one said between two tests fails the next, naming the one
before (`_own_log_only`, `_no_stray_line`). 516 lines `models[1] API slot released task=t-1
model=zen/coder …` stood in the developer's real logs/wb.log (2026-12-07): a test let its leases
go in a cleanup, cleanups run after tearDown, and the tests' Base had put the user's environment
back by then. Base now puts it back after every cleanup; this guard is for whatever else says a
line too late or too early: a thread that outlives its test, a test with no state of its own.
This process's lines only: a child a test starts writes where the environment it was given says."""
import faulthandler
import os
import signal
import sys

# The suite never reaches the network on wb's own account: the update check's `git fetch` of the
# clone the tests run from, started by the OpenCode plugin's weekly check in a real-OpenCode test,
# outlived the test (`index-pack` of 16,508 objects) where the workflow didn't set this
# (opencode.yml; check.yml did: 2026-11-28). wb's tests of the check unset it themselves.
os.environ.setdefault("CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC", "1")
import threading
import unittest

HANG_SECS = int(os.environ.get("WB_TEST_HANG_SECS") or 0)
# The whole process's backstop (the docstring): a hang past every test's alarm was named only by
# suite.sh's deadline, and the macOS and WSL nightlies run unittest without it (2026-12-04)
_deadline = os.environ.get("SUITE_DEADLINE") or ""
if HANG_SECS and _deadline.isdigit() and int(_deadline) > 0:
    faulthandler.dump_traceback_later(int(_deadline), exit=True)
# scripts/suite.sh's SUITE_DEADLINE sends SIGUSR1 before it stops a process: every thread's stack
# goes to its log, so a hang past the per-test alarm (a teardown, a thread, an import) is named
# (fixes-r1's shard 4 ran 35 minutes, cancelled with nothing said, 2026-12-04)
if hasattr(signal, "SIGUSR1"):
    faulthandler.register(signal.SIGUSR1, all_threads=True)


class Hung(BaseException):
    """A test past WB_TEST_HANG_SECS: past every `except OSError` or `except Exception` it is in;
    unittest records it as the test's error."""

if HANG_SECS and hasattr(signal, "SIGALRM"):
    _run = unittest.TestCase.run

    def _run_watched(self, result=None):
        if threading.current_thread() is not threading.main_thread():  # signals are the main thread's
            return _run(self, result)

        again = []

        def hung(signum, frame):
            faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
            if again:
                raise Hung(f"{self.id()} hung past WB_TEST_HANG_SECS ({HANG_SECS} s) again, after "
                           f"its Hung: in its unwinding, tearDown or cleanups")
            # once more, for what runs after it: unarmed, a tearDown or a cleanup blocked on what
            # the hang left sat unnamed until the job's timeout (check.yml run 47345542145's
            # diagnosis, 2026-12-04)
            again.append(1)
            signal.alarm(HANG_SECS)
            raise Hung(f"{self.id()} hung past WB_TEST_HANG_SECS ({HANG_SECS} s)")
        before = signal.signal(signal.SIGALRM, hung)
        signal.alarm(HANG_SECS)
        try:
            return _run(self, result)
        finally:
            signal.alarm(0)
            signal.signal(signal.SIGALRM, before)

    unittest.TestCase.run = _run_watched


# ---- the operator's log is each test's own (the docstring's last paragraph) ---------------------
try:
    from workbench import console as _console
    from workbench import store as _store
except ImportError:  # this file alone, beside no package (test_workflows' scratch suites): no log to keep
    _console = _store = None

OUTSIDE = str(_store.home()) if _store else ""  # the state directory the suite started with: no test's
STRAY: list[tuple[str, str]] = []  # (a line said into OUTSIDE, when): each kept out of its log
STRAY_MAX = 200  # a thread left saying a line a second names itself in the first few
_when = ["before the first test"]


def _own_log_only(mark, src, text, fields) -> None:
    """console._write for the suite: a line whose state directory is a test's is written there, as
    ever; one whose state directory is OUTSIDE is recorded for _no_stray_line and written nowhere.
    Asked of the environment at each line, as console._where asks it, never of whether the
    directory is there: CI's runner has none, and a line lost there is a line written here."""
    try:
        stray = str(_store.home()) == OUTSIDE
    except Exception:  # an environment a test broke on purpose: the log's own business
        stray = False
    if not stray:
        return _write_line(mark, src, text, fields)
    try:
        said = _console._line(mark, src, text, fields).split(" ", 1)[1]  # scrubbed, without its time
    except Exception:
        said = f"{mark} {src}"
    if len(STRAY) < STRAY_MAX:
        STRAY.append((said, _when[0]))


def _no_stray_line(test) -> None:
    """The last cleanup of every test (_run_own_log): fails it when a line was said into OUTSIDE
    during it, or since the test before it ended."""
    if not STRAY:
        return
    said = STRAY[:]
    del STRAY[:len(said)]
    here = f"during {test.id()}"  # said of a line of another moment only: after the test before
    shown = "; ".join(f"`{line}`" + ("" if when == here else f" ({when})") for line, when in said[:6])
    raise test.failureException(
        f"{len(said)} console line{'' if len(said) == 1 else 's'} said with no test's state directory in force "
        f"(WB_HOME was the suite's own, {OUTSIDE}: on a developer's machine their real logs/wb.log), kept out "
        f"of it: {shown}{'; …' if len(said) > 6 else ''}. What says a line (a lease let go, a server stopped, "
        f"a thread still running) ends while the test's WB_HOME is set: in the test, its tearDown or a cleanup.")


if _console is not None:
    _write_line = _console._write
    _run_any = unittest.TestCase.run  # the watched one, with WB_TEST_HANG_SECS

    def _run_own_log(self, result=None):
        # registered before setUp, so the last cleanup to run: after every one of the test's own,
        # and inside the test's own outcome, so the failure is this test's by name
        self.addCleanup(_no_stray_line, self)
        _when[0] = f"during {self.id()}"
        try:
            return _run_any(self, result)
        finally:
            _when[0] = f"after {self.id()}"

    _console._write = _own_log_only
    unittest.TestCase.run = _run_own_log


def _cases(suite):
    for t in suite:
        if isinstance(t, unittest.TestSuite):
            yield from _cases(t)
        else:
            yield t


_loading = False  # load_tests is under way: a nested call returns its modules unsharded


def load_tests(loader, standard_tests, pattern):
    """Discovery of the package: every test module, or with WB_TEST_SHARD only one shard's tests."""
    global _loading
    here = os.path.dirname(os.path.abspath(__file__))
    nested, _loading = _loading, True
    try:
        # named (`python3 -m unittest tests`), discover() loads this package again and calls
        # this once more: both sharded, a shard ran about a third of its tests, 784 of 1196
        # never ran, unsaid (the review of #950). Only the outermost call deals the shards
        found = loader.discover(here, pattern=pattern or "test*.py", top_level_dir=os.path.dirname(here))
    finally:
        _loading = nested
    shard = os.environ.get("WB_TEST_SHARD")
    if not shard or nested:
        standard_tests.addTests(found)
        return standard_tests
    k, n = (int(x) for x in shard.split("/"))
    if not 1 <= k <= n:
        raise ValueError(f"WB_TEST_SHARD={shard}: K/N with 1 <= K <= N")
    # discovery's order is sorted (modules, classes, methods), so every shard deals the same list
    standard_tests.addTests(t for i, t in enumerate(_cases(found)) if i % n == k - 1)
    return standard_tests
