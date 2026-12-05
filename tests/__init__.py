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
fixtures). Naming test modules, classes or tests on the command line runs exactly those."""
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
