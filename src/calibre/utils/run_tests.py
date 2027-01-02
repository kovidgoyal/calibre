#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import collections
import functools
import importlib
import importlib.resources
import itertools
import json
import os
import platform
import queue
import sys
import tempfile
import threading
import unittest
from contextlib import suppress
from operator import itemgetter, methodcaller
from typing import TYPE_CHECKING, NoReturn, Protocol, TextIO

from calibre.constants import debug, isbsd, islinux, ismacos, iswindows
from calibre.utils.monotonic import monotonic
from calibre.utils.serialize import msgpack_dumps
from polyglot.binary import as_hex_unicode

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator
    from importlib.resources.abc import Traversable
    from subprocess import Popen

    from _typeshed import OptExcInfo

    class _WritableStream(Protocol):
        write: Callable[..., object]
        writeln: Callable[..., object]

    class _HasStream(Protocol):
        stream: _WritableStream

    class _BoundResultMethod(Protocol):
        __self__: _HasStream

        def __call__(self, *args: object, **kwargs: object) -> object: ...


is_ci = os.environ.get('CI', '').lower() == 'true'
# There is no Windows ARM64 build of the Camoucat browser, the x86_64 build
# runs under emulation and the tests using it are too flaky on CI
skip_camoucat_tests = is_ci and iswindows and platform.machine().lower() == 'arm64'

# Below this many tests, skip worker processes and run in-process instead.
_PARALLEL_MIN = 32
# Seconds a worker process has to exit after it has reported all its results.
_WORKER_EXIT_TIMEOUT = 30

# ANSI colours – only when stdout is a real terminal.
_IS_TTY: bool = sys.stdout.isatty()
_USE_COLOR: bool = _IS_TTY
_R = '\033[0m'  # reset
_BD = '\033[1m'  # bold
_DM = '\033[2m'  # dim
_GR = '\033[32m'  # green
_RD = '\033[31m'  # red
_YL = '\033[33m'  # yellow
_CY = '\033[36m'  # cyan


def _c(code: str, text: str) -> str:
    """Wrap *text* in an ANSI escape sequence if colour output is enabled."""
    return f'{code}{text}{_R}' if _USE_COLOR else text


def no_endl(f: _BoundResultMethod) -> Callable[..., object]:
    @functools.wraps(f)
    def func(*args: object, **kwargs: object) -> object:
        self = f.__self__
        orig = self.stream.writeln
        self.stream.writeln = self.stream.write
        try:
            return f(*args, **kwargs)
        finally:
            self.stream.writeln = orig

    return func


class TestResult(unittest.TextTestResult):
    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(*args, **kwargs)  # ty: ignore[invalid-argument-type]
        self.start_time: dict[unittest.TestCase, float] = {}
        for x in ('Success', 'Error', 'Failure', 'Skip', 'ExpectedFailure', 'UnexpectedSuccess'):
            x = 'add' + x
            setattr(self, x, no_endl(getattr(self, x)))
        self.times: dict[unittest.TestCase, float] = {}

    def startTest(self, test: unittest.TestCase) -> None:
        self.start_time[test] = monotonic()
        return super().startTest(test)

    def stopTest(self, test: unittest.TestCase) -> None:
        orig = self.stream.writeln
        try:
            self.stream.writeln = self.stream.write  # type: ignore
            super().stopTest(test)
            elapsed = monotonic()
            elapsed -= self.start_time.get(test, elapsed)
            self.times[test] = elapsed
        finally:
            self.stream.writeln = orig
            self.stream.writeln(f' [{elapsed:.1f} s]')

    def stopTestRun(self) -> None:
        super().stopTestRun()
        if self.wasSuccessful():
            tests = sorted(self.times, key=self.times.__getitem__, reverse=True)
            slowest = [f'{t.id()} [{self.times[t]:.1f} s]' for t in tests[:3]]
            if len(slowest) > 1:
                self.stream.writeln('\nSlowest tests: {}'.format(' '.join(slowest)))


def find_tests_in_package(package: str, excludes: Iterable[str] = ('main.py',)) -> unittest.TestSuite:
    items = [path.name for path in importlib.resources.files(package).iterdir()]
    suits = []
    excludes = set(excludes) | {x + 'c' for x in excludes}
    seen = set()
    for x in items:
        if (x.endswith(('.py', '.pyc'))) and x not in excludes:
            q = x.rpartition('.')[0]
            if q in seen:
                continue
            seen.add(q)
            m = importlib.import_module(package + '.' + x.partition('.')[0])
            suits.append(unittest.defaultTestLoader.loadTestsFromModule(m))
    return unittest.TestSuite(suits)


def itertests(suite: unittest.TestSuite) -> Iterator[unittest.TestCase]:
    stack = [suite]
    while stack:
        suite = stack.pop()
        for test in suite:
            if isinstance(test, unittest.TestSuite):
                stack.append(test)
                continue
            if test.__class__.__name__ == 'ModuleImportFailure':
                raise Exception(f'Failed to import a test module: {test}')
            yield test


def init_env() -> None:
    from calibre.ebooks.metadata.book.base import reset_field_metadata
    from calibre.utils.config_base import reset_tweaks_to_default

    reset_tweaks_to_default()
    reset_field_metadata()


def filter_tests(suite: unittest.TestSuite, test_ok: Callable[[unittest.TestCase], bool]) -> unittest.TestSuite:
    ans = unittest.TestSuite()
    added = set()
    for test in itertests(suite):
        if test_ok(test) and test not in added:
            ans.addTest(test)
            added.add(test)
    return ans


def filter_tests_by_name(suite: unittest.TestSuite, *names: str) -> unittest.TestSuite:
    wanted = {x if x.startswith('test_') else 'test_' + x for x in names}

    def q(test: unittest.TestCase) -> bool:
        return test._testMethodName in wanted

    return filter_tests(suite, q)


def remove_tests_by_name(suite: unittest.TestSuite, *names: str) -> unittest.TestSuite:
    unwanted = {x if x.startswith('test_') else 'test_' + x for x in names}

    def q(test: unittest.TestCase) -> bool:
        return test._testMethodName not in unwanted

    return filter_tests(suite, q)


def filter_tests_by_module(suite: unittest.TestSuite, *names: str) -> unittest.TestSuite:
    modules = frozenset(names)

    def q(test: unittest.TestCase) -> bool:
        m = test.__class__.__module__.rpartition('.')[-1]
        return m in modules

    return filter_tests(suite, q)


# ─── Parallel runner ──────────────────────────────────────────────────────────


class PipeTestResult(unittest.TestResult):
    """
    Writes test events as newline-delimited JSON to a text stream.
    Used inside worker processes; the master reads and aggregates the events.

    Event schema (field 'e'):
      's'    – test started (no elapsed)
      'ok'   – addSuccess
      'fail' – addFailure   (+ 'msg')
      'err'  – addError     (+ 'msg')
      'skip' – addSkip      (+ 'msg')
      'xf'   – addExpectedFailure (+ 'msg')
      'xp'   – addUnexpectedSuccess
      'u'    – the unit of tests the worker was sent is done (no id)
    Failing subtests are emitted as 'fail' or 'err' events, once per failing
    subtest, with the id of their parent test.
    All events except 's' carry 't' (elapsed seconds as float).
    """

    def __init__(self, write_fd: int) -> None:
        super().__init__()
        self._out = open(write_fd, 'w', buffering=1, closefd=True)  # ruff: ignore[open-file-without-context-manager]
        self._start: dict[str, float] = {}
        self._qapplication_reported = False

    def _emit(self, record: dict) -> None:
        try:
            self._out.write(json.dumps(record, ensure_ascii=False) + '\n')
            self._out.flush()
        except OSError:
            pass

    def startTest(self, test: unittest.TestCase) -> None:
        super().startTest(test)
        self._start[test.id()] = monotonic()
        self._emit({'e': 's', 'id': test.id()})

    def _elapsed(self, test: unittest.TestCase) -> float:
        return monotonic() - self._start.pop(test.id(), monotonic())

    def _qapplication_created(self) -> bool:
        # Tests must not create a QApplication, as it outlives the test that
        # created it and can deadlock the worker process at exit. Only the
        # first test after which one exists is failed, as it exists for all
        # later tests as well.
        if self._qapplication_reported:
            return False
        qt = sys.modules.get('qt.core')
        if qt is None or qt.QCoreApplication.instance() is None:
            return False
        self._qapplication_reported = True
        return True

    def addSuccess(self, test: unittest.TestCase) -> None:
        if self._qapplication_created():
            try:
                raise AssertionError(
                    'This test created a QApplication, which tests must not do as it can hang the test process at exit.'
                    ' Run the code that needs Qt in a worker process instead, for example, with'
                    ' calibre.utils.ipc.simple_worker.fork_job()'
                )
            except AssertionError:
                self.addFailure(test, sys.exc_info())
            return
        super().addSuccess(test)
        self._emit({'e': 'ok', 'id': test.id(), 't': self._elapsed(test)})

    def addFailure(self, test: unittest.TestCase, err: OptExcInfo) -> None:
        super().addFailure(test, err)
        self._emit({'e': 'fail', 'id': test.id(), 't': self._elapsed(test), 'msg': self._exc_info_to_string(err, test)})  # type: ignore

    def addError(self, test: unittest.TestCase, err: OptExcInfo) -> None:
        super().addError(test, err)
        self._emit({'e': 'err', 'id': test.id(), 't': self._elapsed(test), 'msg': self._exc_info_to_string(err, test)})  # type: ignore

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err: OptExcInfo | None) -> None:
        # unittest reports failing subtests only via this method, not via
        # addFailure()/addError(), so they must be emitted here, otherwise the
        # test is never reported back to the master
        super().addSubTest(test, subtest, err)
        if err is not None:
            e = 'fail' if issubclass(err[0], test.failureException) else 'err'  # ty: ignore[invalid-argument-type]
            elapsed = monotonic() - self._start.get(test.id(), monotonic())
            self._emit({'e': e, 'id': test.id(), 't': elapsed, 'msg': f'{subtest.id()}\n{self._exc_info_to_string(err, test)}'})  # type: ignore

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._emit({'e': 'skip', 'id': test.id(), 't': self._elapsed(test), 'msg': reason})

    def addExpectedFailure(self, test: unittest.TestCase, err: OptExcInfo) -> None:
        super().addExpectedFailure(test, err)
        self._emit({'e': 'xf', 'id': test.id(), 't': self._elapsed(test), 'msg': self._exc_info_to_string(err, test)})  # type: ignore

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._emit({'e': 'xp', 'id': test.id(), 't': self._elapsed(test)})

    def unit_done(self) -> None:
        self._emit({'e': 'u'})

    def close(self) -> None:
        self._out.close()


def _worker_entry(write_fd_or_handle: int) -> None:
    """
    Entry point run inside subprocess workers.
    On POSIX, write_fd_or_handle is the write-end file descriptor number.
    On Windows, it is the underlying Windows HANDLE value (since POSIX fd
    numbers are per-process and are not inherited by number in child processes).
    """
    if iswindows:
        import msvcrt

        write_fd = msvcrt.open_osfhandle(write_fd_or_handle, os.O_WRONLY)
    else:
        write_fd = write_fd_or_handle
        import faulthandler
        import signal

        # Allow the master to get tracebacks from workers that hang, see _reap_worker()
        faulthandler.register(signal.SIGUSR1, all_threads=True)
    os.set_inheritable(write_fd, False)
    debug(False)
    init_env()
    tests: dict[str, unittest.TestCase] | None = None
    result = PipeTestResult(write_fd)
    # The master sends units of tests to run, one per line, each after the
    # previous one is done, and closes stdin when there are no more
    for line in sys.stdin:
        if not (line := line.strip()):
            continue
        if tests is None:
            tests = {t.id(): t for t in itertests(find_tests())}
        unittest.TestSuite([tests[tid] for tid in json.loads(line)]).run(result)
        # TestSuite.run() tears down the class of the last test it ran, but does
        # not forget it, which would make the next unit tear it down again or,
        # if it is of the same class, not set it up again
        result._previousTestClass = None  # ty: ignore[missing-attribute]
        result.unit_done()
    result.close()


# Estimated seconds a test takes when how long it took is not known, see
# _make_units(). Tests of classes setting max_parallel_workers do so because
# they are expensive, so they are assumed to be slower.
_DEFAULT_TEST_TIME = 0.1
_DEFAULT_CAPPED_TEST_TIME = 2.0


def _timings_path() -> str:
    from calibre.constants import cache_dir

    return os.path.join(cache_dir(), 'test-timings.json')


def _load_timings() -> dict[str, float]:
    """How long each test took the last time it was run by the parallel runner"""
    try:
        with open(_timings_path(), 'rb') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f'Ignoring the timings of earlier test runs, as they could not be read: {e}', file=sys.stderr)
        return {}
    if not isinstance(data, dict):
        return {}
    return {k: float(v) for k, v in data.items() if isinstance(k, str) and isinstance(v, int | float)}


def _save_timings(timings: dict[str, float]) -> None:
    path = _timings_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with tempfile.NamedTemporaryFile('w', dir=os.path.dirname(path), suffix='.tmp', delete=False) as f:
            json.dump(timings, f, sort_keys=True)
        os.replace(f.name, path)
    except OSError as e:
        print(f'Failed to save the timings of the tests, used to schedule them in later runs: {e}', file=sys.stderr)


def _make_units(tests: list[unittest.TestCase], num_workers: int, timings: dict[str, float] | None = None) -> list[list[unittest.TestCase]]:
    """Group tests into the units of work handed to workers, in the order they should be started.

    The tests of a class form a single unit, so that what the class sets up
    once is shared by all its tests. A class that is expensive to run in many
    processes at once caps how many workers its tests are spread over by
    setting *max_parallel_workers* on itself. Its tests are dealt out into
    that many units, so no more than that many workers run them at once, the
    slowest first, each to the unit with the least to do, so that the units
    take about as long as each other.

    Units are started longest first, so that no long unit is left to run on
    its own at the end. How long tests take is estimated from *timings*, how
    long they took in earlier runs.
    """
    timings = timings or {}
    units: list[tuple[float, list[unittest.TestCase]]] = []
    # The tests arrive sorted by id, so the ones from a single class are already together
    for cls, group in itertools.groupby(tests, key=type):
        members = list(group)
        if width := getattr(cls, 'max_parallel_workers', 0):
            width = max(1, min(width, num_workers, len(members)))
            slices: list[list[unittest.TestCase]] = [[] for _ in range(width)]
            totals = [0.0] * width
            for estimate, t in sorted(((timings.get(t.id(), _DEFAULT_CAPPED_TEST_TIME), t) for t in members), key=itemgetter(0), reverse=True):
                i = totals.index(min(totals))
                slices[i].append(t)
                totals[i] += estimate
            units.extend((total, sorted(tests_in_slice, key=methodcaller('id'))) for total, tests_in_slice in zip(totals, slices))
        else:
            units.append((sum(timings.get(t.id(), _DEFAULT_TEST_TIME) for t in members), members))
    units.sort(key=lambda u: u[0], reverse=True)
    return [members for total, members in units]


def _reap_worker(proc: Popen[bytes], deadline: float) -> tuple[int, bool]:
    """
    Wait for a worker process to exit, until *deadline*. A worker that is
    still running at the deadline is hung, typically in some library's cleanup
    code at exit, so it is asked to dump the tracebacks of its threads into its
    output and then killed. Returns (exit code, whether the worker hung).
    """
    import subprocess

    try:
        return proc.wait(max(0, deadline - monotonic())), False
    except subprocess.TimeoutExpired:
        pass
    if not iswindows:
        import signal

        proc.send_signal(signal.SIGUSR1)
        try:
            proc.wait(1)
        except subprocess.TimeoutExpired:
            pass
    proc.kill()
    return proc.wait(), True


def _start_worker(idx: int, worker_cmd: list[str] | None = None) -> tuple:
    """
    Start a subprocess worker, the tests it is to run are written to its stdin, see _worker_entry().
    Returns (Popen, read_pipe_file, output_file_path).

    When *worker_cmd* is provided it must be a list whose last element is the
    placeholder to which the Python code string will be appended, e.g.
    ``[sys.executable, 'setup.py', 'test', '--worker']``.  The code string is
    appended as a new argument so the worker runs via setup.py instead of
    calibre-debug.  When *worker_cmd* is None (the default) the traditional
    ``calibre-debug -c <code>`` invocation is used.

    On POSIX, the write-end file descriptor number is passed directly to the
    worker (close_fds=False lets it be inherited).  On Windows, POSIX fd
    numbers are per-process and cannot be inherited by number; instead we pass
    the underlying Windows HANDLE value and the worker reconstructs a file
    descriptor from it via msvcrt.open_osfhandle.  Workers are always spawned
    one at a time in a loop and the parent closes its copy of the write-end
    before creating the next pipe, so no worker accidentally inherits another
    worker's write-end.
    """
    import subprocess

    r, w = os.pipe()
    os.set_inheritable(r, False)
    os.set_inheritable(w, True)

    if iswindows:
        import msvcrt

        w_arg = msvcrt.get_osfhandle(w)
        code = f'from calibre.utils.run_tests import _worker_entry; _worker_entry({w_arg})'
    else:
        code = f'from calibre.utils.run_tests import _worker_entry; _worker_entry({w})'

    if worker_cmd is not None:
        cmd = worker_cmd + [code]
    else:
        from calibre.startup import get_debug_executable

        cmd = get_debug_executable() + ['-c', code]

    with tempfile.NamedTemporaryFile(delete=False) as output_tf:
        env = os.environ.copy()
        from calibre.ptempfile import base_dir

        tdir = os.path.join(base_dir(), f'w{idx}')
        os.mkdir(tdir)
        env['CALIBRE_WORKER_TEMP_DIR'] = as_hex_unicode(msgpack_dumps(tdir))
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=output_tf,
            stderr=output_tf,
            close_fds=False,
            env=env,
        )
    os.close(w)
    return proc, os.fdopen(r, 'r', errors='replace'), output_tf.name


_STATUS_INTERVAL = 1.0  # seconds between status lines when stdout is not a TTY
_last_status_print: list[float] = [0.0]


def _print_status(completed: int, total: int, start: float, n_bad: int = 0) -> None:
    elapsed = monotonic() - start
    if _IS_TTY:
        time_part = _c(_DM, f'[{elapsed:6.1f}s]')
        count_part = _c(_RD if n_bad else _BD, f'{completed}/{total}')
        sys.stdout.write(f'\r{time_part} {count_part} tests completed   ')
        sys.stdout.flush()
    else:
        now = monotonic()
        if now - _last_status_print[0] >= _STATUS_INTERVAL:
            _last_status_print[0] = now
            print(f'[{elapsed:6.1f}s] {completed}/{total} tests completed', flush=True)


def _print_summary(
    failures: list[tuple[str, str]],
    errors: list[tuple[str, str]],
    skips: list[tuple[str, str]],
    ok_count: int,
    xfail_count: int,
    unexpected_successes: list[tuple[str, str]],
    times: dict[str, float],
    total: int,
    elapsed: float,
    lost_ids: list[str],
) -> None:
    """Print the failure details, one-line stats, and five slowest tests."""
    for label, colour, items in (
        ('FAIL', _RD, failures),
        ('ERROR', _BD + _RD, errors),
        ('UNEXPECTED SUCCESS', _RD, unexpected_successes),
    ):
        for tid, msg in items:
            print(f'\n{_c(_BD, "=" * 70)}\n{_c(colour, label + ": " + tid)}\n{_c(_DM, "-" * 70)}')
            print(msg)

    def _stat(label: str, count: int, colour: str) -> str:
        s = f'{label}: {count}'
        return _c(colour, s) if count else s

    lost = len(lost_ids)
    print(f'\n{_c(_BD, f"Ran {total} tests")} in {elapsed:.1f}s')
    parts = [
        _c(_GR, f'OK: {ok_count}'),
        _stat('FAIL', len(failures), _RD),
        _stat('ERROR', len(errors), _RD),
        _stat('SKIP', len(skips), _YL),
    ]
    if xfail_count:
        parts.append(_c(_DM, f'XFAIL: {xfail_count}'))
    if unexpected_successes:
        parts.append(_c(_RD, f'XPASS: {len(unexpected_successes)}'))
    if lost:
        parts.append(_c(_RD, f'LOST (worker crash?): {lost}'))
    print('  '.join(parts))
    if lost_ids:
        print(_c(_RD, '\nLost tests (never reported back):'))
        for tid in lost_ids:
            print(f'  {_c(_RD, tid)}')

    slowest = sorted(times.items(), key=lambda kv: kv[1], reverse=True)[:5]
    if slowest:
        print(_c(_DM, '\nSlowest tests:'))
        for tid, t in slowest:
            print(f'  {_c(_DM, f"{t:6.1f}s")}  {tid}')


class TooFewTests(Exception):
    pass


def run_parallel(suite: unittest.TestSuite, num_workers: int = 0, worker_cmd: list[str] | None = None) -> int:
    """
    Run *suite* spread across independent worker processes.
    The tests are grouped into units, see _make_units(), and each worker is
    sent the next unit as soon as it is done with its previous one, so that
    all workers stay busy until there are no more. Workers stream results
    back over a pipe as newline-delimited JSON.  The master prints a live status
    line and, once all workers finish, prints failures/errors and a summary.

    When the suite is smaller than *_PARALLEL_MIN* tests the overhead of
    spawning workers outweighs the benefit; in that case the suite is run
    in the current process instead.

    Returns 0 if all tests passed and 1 otherwise. As with
    unittest.TestResult.wasSuccessful(), unexpected successes count as
    failures. Workers that crash after reporting all their tests do not cause
    a failure, but workers that hang do.
    """

    all_tests = sorted(itertests(suite), key=lambda t: t.id())
    total = len(all_tests)
    if not total:
        print('No tests found.', file=sys.stderr)
        return 0

    if num_workers <= 0:
        num_workers = max(1, min(total, os.cpu_count() or 4))
    num_workers = min(num_workers, total)

    if total < _PARALLEL_MIN or num_workers < 2:
        raise TooFewTests()
    timings = _load_timings()
    units = collections.deque(_make_units(all_tests, num_workers, timings))
    num_workers = min(num_workers, len(units))

    pipes: list = []
    workers: list[tuple] = []  # (proc, output_file)
    for i in range(num_workers):
        proc, pipe, output_file = _start_worker(i, worker_cmd=worker_cmd)
        workers.append((proc, output_file))
        pipes.append(pipe)

    def send_next_unit(widx: int) -> None:
        # Sends the next unit to the worker, or tells it there are no more by
        # closing its stdin. A worker that has died cannot be sent anything,
        # its unfinished tests are reported as lost.
        stdin = workers[widx][0].stdin
        assert stdin is not None
        try:
            if units:
                stdin.write((json.dumps([t.id() for t in units.popleft()]) + '\n').encode())
                stdin.flush()
            else:
                stdin.close()
        except OSError:
            pass

    ev_queue: queue.Queue[tuple[int, dict | None]] = queue.Queue()

    def _reader(widx: int, pipe: TextIO) -> None:
        try:
            for line in pipe:
                line = line.strip()
                if line:
                    try:
                        ev_queue.put((widx, json.loads(line)))
                    except json.JSONDecodeError:
                        pass
        finally:
            pipe.close()
        ev_queue.put((widx, None))  # sentinel: this worker's pipe is exhausted

    for i, pipe in enumerate(pipes):
        threading.Thread(target=_reader, args=(i, pipe), daemon=True).start()
        send_next_unit(i)

    failures: list[tuple[str, str]] = []
    errors: list[tuple[str, str]] = []
    skips: list[tuple[str, str]] = []
    times: dict[str, float] = {}
    ok_count = 0
    xfail_count = 0
    unexpected_successes: list[tuple[str, str]] = []
    completed = 0
    done_workers = 0
    start_time = monotonic()

    while done_workers < len(pipes):
        try:
            widx, event = ev_queue.get(timeout=0.25)
        except queue.Empty:
            _print_status(completed, total, start_time, len(failures) + len(errors) + len(unexpected_successes))
            continue

        if event is None:
            # The worker has exited, any tests of the unit it was running are
            # reported as lost below, the remaining units go to other workers
            done_workers += 1
            with suppress(OSError):
                workers[widx][0].stdin.close()
        else:
            e = event.get('e')
            tid = event.get('id', '')
            t = float(event.get('t', 0.0))
            if e == 'u':
                send_next_unit(widx)
            elif e != 's':  # skip start events, they carry no result
                if tid not in times:  # a test with failing subtests reports once per failure
                    completed += 1
                times[tid] = t
                if e == 'ok':
                    ok_count += 1
                elif e == 'fail':
                    failures.append((tid, event.get('msg', '')))
                elif e == 'err':
                    errors.append((tid, event.get('msg', '')))
                elif e == 'skip':
                    skips.append((tid, event.get('msg', '')))
                elif e == 'xf':
                    xfail_count += 1
                elif e == 'xp':
                    unexpected_successes.append((
                        tid,
                        'Test is marked as an expected failure but passed. If it is fixed, remove the @expectedFailure decorator.',
                    ))

        _print_status(completed, total, start_time, len(failures) + len(errors) + len(unexpected_successes))

    # Reap worker processes; report crashes and hangs.
    hung_workers = 0
    try:
        exit_deadline = monotonic() + _WORKER_EXIT_TIMEOUT
        for proc, output_path in workers:
            rc, hung = _reap_worker(proc, exit_deadline)
            if rc != 0:
                with open(output_path, 'rb') as f:
                    output = f.read().decode(errors='replace')
                if hung:
                    hung_workers += 1
                    msg = f'Worker process (pid {proc.pid}) failed to exit within {_WORKER_EXIT_TIMEOUT} seconds of completing its tests and was killed'
                else:
                    msg = f'Worker process crashed (exit code {rc})'
                print(f'\n{_c(_RD, msg)}', flush=True)
                if output.strip():
                    print(output, flush=True)
    finally:
        for _, output_path in workers:
            try:
                os.unlink(output_path)
            except OSError:
                pass

    if _IS_TTY:
        print()

    elapsed = monotonic() - start_time
    _save_timings(timings | times)
    lost_ids = [t.id() for t in all_tests if t.id() not in times]
    _print_summary(failures, errors, skips, ok_count, xfail_count, unexpected_successes, times, total, elapsed, lost_ids)
    return 1 if len(failures) + len(errors) + len(unexpected_successes) + len(lost_ids) + hung_workers else 0


# ─── Test discovery ───────────────────────────────────────────────────────────


class TestImports(unittest.TestCase):
    def base_check(self, package: str, exclude_packages: set[str], exclude_modules: set[str]) -> int:
        # Use importlib.resources rather than os.walk so that this works in
        # frozen builds as well, where modules are stored as .pyc files in
        # an archive rather than as .py files on the filesystem.
        module_exts = ('py', 'pyc')
        count = 0

        def is_package(node: Traversable) -> bool:
            return any(node.joinpath(f'__init__.{e}').is_file() for e in module_exts)

        def walk(node: Traversable, package: str) -> None:
            nonlocal count
            modules, subpackages = set(), []
            for child in sorted(node.iterdir(), key=lambda x: x.name):
                if child.is_dir():
                    if is_package(child):
                        subpackages.append((child, f'{package}.{child.name}'))
                    continue
                module_name, sep, ext = child.name.rpartition('.')
                if sep and ext in module_exts:
                    modules.add(package if module_name == '__init__' else f'{package}.{module_name}')
            for full_module_name in sorted(modules):
                if full_module_name in exclude_modules or ('.' in full_module_name and full_module_name.rpartition('.')[0] in exclude_packages):
                    continue
                importlib.import_module(full_module_name)
                count += 1
            for child, name in subpackages:
                walk(child, name)

        walk(importlib.resources.files(package), package)
        return count

    def test_import_of_all_python_modules(self) -> None:

        exclude_packages = {'calibre.devices.mtp.unix.upstream'}
        exclude_modules: set[str] = set()
        if not iswindows:
            exclude_modules |= {'calibre.utils.iphlpapi', 'calibre.utils.open_with.windows', 'calibre.devices.winusb'}
            exclude_packages |= {'calibre.utils.winreg', 'calibre.utils.windows'}
        if not ismacos:
            exclude_modules.add('calibre.utils.open_with.osx')
        if not islinux:
            exclude_modules |= {
                'calibre.linux',
                'calibre.gui2.tts.speechd',
                'calibre.utils.linux_trash',
                'calibre.utils.open_with.linux',
                'calibre.gui2.linux_file_dialogs',
            }
        if 'SKIP_SPEECH_TESTS' in os.environ:
            exclude_packages.add('calibre.gui2.tts')
        if not isbsd:
            exclude_modules.add('calibre.devices.usbms.hal')
        self.assertGreater(self.base_check('odf', exclude_packages, exclude_modules), 10)
        self.assertGreater(self.base_check('calibre', exclude_packages, exclude_modules), 1000)

        # Virtual imports for legacy compatibility
        import calibre.web.feeds.feedparser as f  # type: ignore

        del f
        from calibre.ebooks.markdown import Markdown  # type: ignore

        del Markdown


def find_tests(which_tests: Collection[str] | None = None, exclude_tests: Collection[str] | None = None) -> unittest.TestSuite:
    ans = []
    a = ans.append

    def ok(x: str) -> bool:
        return (not which_tests or x in which_tests) and (not exclude_tests or x not in exclude_tests)

    if ok('fork'):
        from calibre.utils.forked_map import find_tests

        a(find_tests())
    if ok('build'):
        from calibre.test_build import find_tests

        a(find_tests(only_build=True))
    if ok('misc'):
        from calibre.test_changelog import find_tests

        a(find_tests())
        from calibre.test_security_updates import find_tests

        a(find_tests())
    if ok('srv'):
        from calibre.srv.tests.main import find_tests

        a(find_tests())
    if ok('db'):
        from calibre.db.tests.main import find_tests

        a(find_tests())
    if ok('polish'):
        from calibre.ebooks.oeb.polish.tests.main import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.polish.tests.structure import find_tests

        a(find_tests())
    if ok('opf'):
        from calibre.ebooks.metadata.opf2 import suite

        a(suite())
        from calibre.ebooks.metadata.opf3_test import suite

        a(suite())
    if ok('css'):
        from calibre.ebooks.oeb.stylizer import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.css_test import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.normalize_css import test_normalization

        a(test_normalization(return_tests=True))
        from calibre.ebooks.css_transform_rules import test

        a(test(return_tests=True))
        from calibre.ebooks.html_transform_rules import test

        a(test(return_tests=True))
        from calibre.ebooks.css_selectors_test import find_tests

        a(find_tests())
    if ok('docx'):
        from calibre.ebooks.docx.fields import test_parse_fields

        a(test_parse_fields(return_tests=True))
        from calibre.ebooks.docx.writer.utils import test_convert_color

        a(test_convert_color(return_tests=True))
        from calibre.ebooks.docx.images import test_linked_images

        a(test_linked_images(return_tests=True))
        from calibre.ebooks.docx.writer.tests import find_tests

        a(find_tests())
    if ok('cfi'):
        from calibre.ebooks.epub.cfi.tests import find_tests

        a(find_tests())
    if ok('matcher'):
        from calibre.utils.matcher import test

        a(test(return_tests=True))
    if ok('scraper'):
        from calibre.scraper.test_fetch_backend import find_tests

        a(find_tests())
        from calibre.gui2.store.test_amazon import find_tests

        a(find_tests())
        from calibre.web.automate.test_worker import find_tests

        a(find_tests())
        from calibre.web.automate.test_download_deps import find_tests

        a(find_tests())
        if not skip_camoucat_tests:
            from calibre.web.automate.test_camoucat import find_tests

            a(find_tests())
            from calibre.web.automate.test_recipes import find_tests

            a(find_tests())
        from calibre.web.automate.test_metadata import find_tests

        a(find_tests())
    if ok('icu'):
        from calibre.utils.icu_test import find_tests

        a(find_tests())
    if ok('smartypants'):
        from calibre.utils.smartypants import run_tests

        a(run_tests(return_tests=True))
    if ok('ebooks'):
        from calibre.ebooks.mobi.writer2.resources import find_tests

        a(find_tests())
        from calibre.ebooks.chm.tests import find_tests

        a(find_tests())
        from calibre.ebooks.mobi.utils import find_tests

        a(find_tests())
        from calibre.ebooks.mobi.writer8.skeleton import find_tests

        a(find_tests())
        from calibre.ebooks.mobi.reader.markup import find_tests

        a(find_tests())
        from calibre.ebooks.mobi.reader.mobi6 import find_tests

        a(find_tests())
        from calibre.ebooks.mobi.langcodes import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.archive_input import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.comic_input import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.epub_input import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.txt_input import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.fb2_input import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.lit_input import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.html_output import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.epub_output import find_tests

        a(find_tests())
        from calibre.ebooks.htmlz.oeb2html import find_tests

        a(find_tests())
        from calibre.ebooks.txt.txtml import find_tests

        a(find_tests())
        from calibre.ebooks.fb2.fb2ml import find_tests

        a(find_tests())
        from calibre.ebooks.rb.rbml import find_tests

        a(find_tests())
        from calibre.ebooks.chm.metadata import find_tests

        a(find_tests())
        from calibre.ebooks.lrf.lrfparser import find_tests

        a(find_tests())
        from calibre.ebooks.lrf.input import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.transforms.structure import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.transforms.rescale import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.transforms.metadata import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.transforms.jacket import find_tests

        a(find_tests())
        from calibre.ebooks.oeb.transforms.data_url import find_tests

        a(find_tests())
        from calibre.ebooks.pdb.ereader.writer import find_tests

        a(find_tests())
        from calibre.ebooks.pdb.haodoo.reader import find_tests

        a(find_tests())
        from calibre.ebooks.pml.pmlconverter import find_tests

        a(find_tests())
        from calibre.ebooks.rb.writer import find_tests

        a(find_tests())
        from calibre.ebooks.rtf.rtfml import find_tests

        a(find_tests())
        from calibre.ebooks.snb.snbml import find_tests

        a(find_tests())
        from calibre.ebooks.conversion.plugins.rtf_input import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.rtf import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.mobi import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.extz import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.snb import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.pml import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.txt import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.html import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.meta import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.fb2 import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.epub import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.topaz import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.docx import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.odt import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.xmp import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.pdf import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.plucker import find_tests

        a(find_tests())
        from calibre.ebooks.pdb.plucker.reader import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.imp import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.lrx import find_tests

        a(find_tests())
        from calibre.utils.localunzip import find_tests

        a(find_tests())
        from calibre.utils.xml_parse import find_tests

        a(find_tests())
        from calibre.utils.themed_icons import find_tests

        a(find_tests())
        from calibre.gui2.viewer.annotations import find_tests

        a(find_tests())
        from calibre.gui2.viewer.book_storage import find_tests

        a(find_tests())
        from calibre.gui2.viewer.search import find_tests

        a(find_tests())
        from calibre.gui2.viewer.page_flip import find_tests

        a(find_tests())
        from calibre.gui2.library.test_annotations import find_tests

        a(find_tests())
        from calibre.gui2.library.book_look import find_tests

        a(find_tests())
        from calibre.gui2.library.alternate_views import find_tests

        a(find_tests())
        from calibre.gui2.wizard.test_devices import find_tests

        a(find_tests())
        from calibre.gui2.tweak_book.test_undo import find_tests

        a(find_tests())
        from calibre.gui2.tweak_book.text_search import find_tests

        a(find_tests())
        from calibre.gui2.tweak_book.diff.whitespace import find_tests

        a(find_tests())
        from calibre.gui2.tweak_book.editor.syntax.css import find_tests

        a(find_tests())
        from calibre.gui2.tweak_book.live_css import find_tests

        a(find_tests())
        from calibre.gui2.tag_mapper import find_tests

        a(find_tests())
        from calibre.gui2.auto_add import find_tests

        a(find_tests())
        from calibre.gui2.add import find_tests

        a(find_tests())
        from calibre.gui2.save import find_tests

        a(find_tests())
        from calibre.gui2.ui import find_tests

        a(find_tests())
        from calibre.ebooks.html_entities import find_tests

        a(find_tests())
        from calibre.ebooks.pdf.bidi_test import find_tests

        a(find_tests())
        from calibre.ebooks.pdf.reflow_test import find_tests

        a(find_tests())
        from calibre.ebooks.pdf.pdftohtml_test import find_tests

        a(find_tests())
        from calibre.ebooks.pdf.page_images_test import find_tests

        a(find_tests())
        from calibre.ebooks.pdf.html_writer_test import find_tests

        a(find_tests())
        from calibre.ebooks.covers_test import find_tests

        a(find_tests())
        from calibre.ebooks.djvu.render_test import find_tests

        a(find_tests())
        from calibre.ebooks.djvu.djvu_test import find_tests

        a(find_tests())
        from calibre.spell.dictionary import find_tests

        a(find_tests())
        from calibre.utils.tts.kokoro import find_tests

        a(find_tests())
        from calibre.utils.grammar.tests import find_tests

        a(find_tests())
    if ok('ai'):
        from calibre.ai.utils import find_tests

        a(find_tests())
        from calibre.ai.anthropic.backend import find_tests

        a(find_tests())
        from calibre.ai.structured import find_tests

        a(find_tests())
        from calibre.ai.cyoa import find_tests

        a(find_tests())
        from calibre.ai.prefs import find_tests

        a(find_tests())
        from calibre.ai.rs256 import find_tests

        a(find_tests())
        from calibre.ai.oauth import find_tests

        a(find_tests())
        from calibre.gui2.cyoa.data import find_tests

        a(find_tests())
        from calibre.gui2.cyoa.epub import find_tests

        a(find_tests())
    if ok('podofo'):
        from calibre.utils.podofo import find_tests

        a(find_tests())
    if ok('misc'):
        from calibre.gui2.tts.test_download import find_tests

        a(find_tests())
        from calibre.ebooks.html.input import find_tests

        a(find_tests())
        from calibre.utils.avif_test import find_tests

        a(find_tests())
        from calibre.utils.jxl_test import find_tests

        a(find_tests())
        from calibre.utils.imghdr_test import find_tests

        a(find_tests())
        from calibre.utils.fonts.sfnt.kern_test import find_tests

        a(find_tests())
        from calibre.utils.filenames_test import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.test_author_sort import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.test_issn import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.sources.cli_test import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.tag_mapper import find_tests

        a(find_tests())
        from calibre.ebooks.metadata.author_mapper import find_tests

        a(find_tests())
        from calibre.utils.shared_file import find_tests

        a(find_tests())
        from calibre.utils.test_lock import find_tests

        a(find_tests())
        from calibre.utils.search_query_parser_test import find_tests

        a(find_tests())
        from calibre.utils.localization_test import find_tests

        a(find_tests())
        from calibre.utils.formatter_functions_test import find_tests

        a(find_tests())
        from calibre.web.feeds.test_news import find_tests

        a(find_tests())
        from calibre.web.fetch.test_simple import find_tests

        a(find_tests())
        from calibre.utils.html2text import find_tests

        a(find_tests())
        from calibre.utils.shm import find_tests

        a(find_tests())
        from calibre.library.comments import find_tests

        a(find_tests())
        from calibre.library.coloring import find_tests

        a(find_tests())
        from calibre.ebooks.compression.palmdoc import find_tests

        a(find_tests())
        from calibre.ebooks.compression.tcr import find_tests

        a(find_tests())
        from calibre.gui2.viewer.convert_book import find_tests

        a(find_tests())
        from calibre.utils.hyphenation.test_hyphenation import find_tests

        a(find_tests())
        from calibre.live import find_tests

        a(find_tests())
        from calibre.utils.copy_files_test import find_tests

        a(find_tests())
        from calibre.devices.kobo.test_driver import find_tests

        a(find_tests())
        from calibre.devices.usbms.test_driver import find_tests

        a(find_tests())
        from calibre.devices.mtp.test_driver import find_tests

        a(find_tests())
        from calibre.utils.safe_atexit import find_tests

        a(find_tests())
        from calibre.gui2.listener import find_tests

        a(find_tests())
        from calibre.gui2.geometry import find_tests

        a(find_tests())
        from calibre.gui2.dialogs.disabled_confirmations import find_tests

        a(find_tests())
        from calibre.gui2.book_details import find_tests

        a(find_tests())
        from calibre.gui2.plugin_action_names import find_tests

        a(find_tests())
        from calibre.gui2.dialogs.bulk_search_replace import find_tests

        a(find_tests())
        from calibre.gui2.dialogs.tag_list_editor import find_tests

        a(find_tests())
        if iswindows:
            from calibre.utils.windows.wintest import find_tests

            a(find_tests())
        a(unittest.defaultTestLoader.loadTestsFromTestCase(TestImports))
        from calibre.utils.translator.test_translator import find_tests

        a(find_tests())
        from calibre.utils.config_base import find_tests

        a(find_tests())
        from calibre.utils.zipfile import find_tests

        a(find_tests())
        from calibre.utils.stop_gc import find_tests

        a(find_tests())
    if ok('dbcli'):
        from calibre.db.cli.tests import find_tests

        a(find_tests())

    tests = unittest.TestSuite(ans)
    return tests


# ─── Public entry points ──────────────────────────────────────────────────────


def run_tests(find_tests_fn: Callable[[], unittest.TestSuite], verbosity: int = 4) -> NoReturn:
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument(
        'name',
        nargs='?',
        default=None,
        help='The name of the test to run, for example: writing.WritingTest.many_many_basic or .many_many_basic for a shortcut',
    )
    args = parser.parse_args()
    tests = find_tests_fn()
    if args.name:
        if args.name.startswith('.'):
            tests = filter_tests_by_name(tests, args.name[1:])
        else:
            tests = filter_tests_by_module(tests, args.name)
        if not tests._tests:
            raise SystemExit(f'No test named {args.name} found')
    run_cli(tests, verbosity, buffer=not args.name)


def run_test(test_name: str, verbosity: int = 4) -> NoReturn:
    # calibre-debug -t test_name
    which_tests = None
    if test_name.startswith('@'):
        which_tests = (test_name[1:],)
    tests = find_tests(which_tests)
    buffer = True
    if test_name != 'all':
        buffer = False
        if test_name.startswith('.'):
            tests = filter_tests_by_module(tests, test_name[1:])
        elif test_name.startswith('@'):
            pass
        else:
            tests = filter_tests_by_name(tests, test_name)
    if not tests._tests:
        raise SystemExit(f'No test named {test_name} found')
    run_cli(tests, verbosity, buffer=buffer)


def run_cli(suite: unittest.TestSuite, verbosity: int = 4, buffer: bool = True, worker_cmd: list[str] | None = None) -> NoReturn:
    """
    Run *suite* and exit.
    When *buffer* is True (the default, used for full-suite runs) tests are
    distributed across worker processes via run_parallel().
    When *buffer* is False (used for single named-test runs) the suite runs
    single-threaded with verbose TextTestRunner output.
    *worker_cmd*, when provided, is forwarded to run_parallel() / _start_worker()
    as the command prefix used to spawn worker processes.
    """
    init_env()
    if buffer:
        try:
            raise SystemExit(run_parallel(suite, worker_cmd=worker_cmd))
        except TooFewTests:
            pass
    r = unittest.TextTestRunner
    r.resultclass = unittest.TextTestResult if verbosity < 2 else TestResult
    result = r(verbosity=verbosity, buffer=False).run(suite)
    rc = 0 if result.wasSuccessful() else 1
    raise SystemExit(rc)
