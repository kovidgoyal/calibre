#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import random
import time
from threading import Event, Thread, Timer
from typing import TYPE_CHECKING

from calibre.db.locking import LockingError, RWLockWrapper, SHLock
from calibre.db.tests.base import BaseTest

if TYPE_CHECKING:
    import unittest


def wait_for(period: float) -> None:
    # time.sleep() is not useful for very small values on windows because the
    # default timer has a resolutions of about 16ms see
    # https://stackoverflow.com/questions/40594587/why-time-sleep-is-so-slow-in-windows
    deadline = time.perf_counter() + period
    while time.perf_counter() < deadline:
        pass


class TestLock(BaseTest):
    """Tests for db locking"""

    def test_owns_locks(self) -> None:
        lock = SHLock()
        self.assertFalse(lock.owns_lock())
        lock.acquire(shared=True)
        self.assertTrue(lock.owns_lock())
        lock.release()
        self.assertFalse(lock.owns_lock())
        lock.acquire(shared=False)
        self.assertTrue(lock.owns_lock())
        lock.release()
        self.assertFalse(lock.owns_lock())

        done = []

        def test() -> None:
            if not lock.owns_lock():
                done.append(True)

        lock.acquire()
        t = Thread(target=test)
        t.daemon = True
        t.start()
        t.join(1)
        self.assertEqual(len(done), 1)
        lock.release()

    def test_multithread_deadlock(self) -> None:
        lock = SHLock()

        def two_shared() -> None:
            r = RWLockWrapper(lock)
            with r:
                time.sleep(0.2)
                with r:
                    pass

        def one_exclusive() -> None:
            time.sleep(0.1)
            w = RWLockWrapper(lock, is_shared=False)
            with w:
                pass

        threads = [Thread(target=two_shared), Thread(target=one_exclusive)]
        for t in threads:
            t.daemon = True
            t.start()
        for t in threads:
            t.join(5)
        live = [t for t in threads if t.is_alive()]
        self.assertListEqual(live, [], 'ShLock hung')

    def test_upgrade(self) -> None:
        lock = SHLock()
        lock.acquire(shared=True)
        self.assertRaises(LockingError, lock.acquire, shared=False)
        lock.release()

    def test_downgrade(self) -> None:
        lock = SHLock()
        lock.acquire(shared=False)
        self.assertRaises(LockingError, lock.acquire, shared=True)
        lock.release()

    def test_recursive(self) -> None:
        lock = SHLock()
        lock.acquire(shared=True)
        lock.acquire(shared=True)
        self.assertEqual(lock.is_shared, 2)
        lock.release()
        lock.release()
        self.assertFalse(lock.is_shared)
        lock.acquire(shared=False)
        lock.acquire(shared=False)
        self.assertEqual(lock.is_exclusive, 2)
        lock.release()
        lock.release()
        self.assertFalse(lock.is_exclusive)

    def test_release(self) -> None:
        lock = SHLock()
        self.assertRaises(LockingError, lock.release)

        for shared in (True, False):
            acquired, may_release = Event(), Event()

            def get_lock(shared: bool = shared, acquired: Event = acquired, may_release: Event = may_release) -> None:
                lock.acquire(shared=shared)
                acquired.set()
                may_release.wait(15)
                lock.release()

            t = Thread(target=get_lock, daemon=True)
            t.start()
            self.assertTrue(acquired.wait(15))
            # a lock held by another thread cannot be released
            self.assertRaises(LockingError, lock.release)
            may_release.set()
            t.join(15)
            self.assertFalse(t.is_alive())
        self.assertFalse(lock.is_shared)
        self.assertFalse(lock.is_exclusive)

    def test_acquire(self) -> None:
        lock = SHLock()

        def hold_lock(shared: bool) -> tuple[Thread, Event]:
            acquired, may_release = Event(), Event()

            def get_lock() -> None:
                lock.acquire(shared=shared)
                acquired.set()
                may_release.wait(15)
                lock.release()

            t = Thread(target=get_lock, daemon=True)
            t.start()
            self.assertTrue(acquired.wait(15))
            return t, may_release

        shared, may_release = hold_lock(True)
        self.assertTrue(lock.acquire(shared=True, blocking=False))
        lock.release()
        self.assertFalse(lock.acquire(shared=False, blocking=False))
        # a blocking acquire waits for the other thread to release the lock,
        # which it does only after the acquire has started blocking
        Timer(0.05, may_release.set).start()
        lock.acquire(shared=False)
        self.assertTrue(may_release.is_set())
        shared.join(15)
        self.assertFalse(shared.is_alive())
        lock.release()
        self.assertTrue(lock.acquire(shared=False, blocking=False))
        lock.release()

        exclusive, may_release = hold_lock(False)
        self.assertFalse(lock.acquire(shared=False, blocking=False))
        self.assertFalse(lock.acquire(shared=True, blocking=False))
        Timer(0.05, may_release.set).start()
        lock.acquire(shared=True)
        self.assertTrue(may_release.is_set())
        exclusive.join(15)
        self.assertFalse(exclusive.is_alive())
        lock.release()
        lock.acquire(shared=False)
        lock.release()
        lock.acquire(shared=True)
        lock.release()
        self.assertFalse(lock.is_shared)
        self.assertFalse(lock.is_exclusive)

    def test_contention(self) -> None:
        lock = SHLock()
        done = []

        def lots_of_acquires() -> None:
            for _ in range(1000):
                shared = random.choice([True, False])
                lock.acquire(shared=shared)
                lock.acquire(shared=shared)
                wait_for(random.random() * 0.0001)
                lock.release()
                wait_for(random.random() * 0.0001)
                lock.acquire(shared=shared)
                wait_for(random.random() * 0.0001)
                lock.release()
                lock.release()
            done.append(True)

        threads = [Thread(target=lots_of_acquires) for _ in range(2)]
        for t in threads:
            t.daemon = True
            t.start()
        end_at = time.monotonic() + 20
        for t in threads:
            left = end_at - time.monotonic()
            if left <= 0:
                break
            t.join(left)
        live = [t for t in threads if t.is_alive()]
        self.assertEqual(len(live), 0, f'ShLock hung or very slow, {len(live)} threads alive')
        self.assertEqual(len(done), len(threads), 'SHLock locking failed')
        self.assertFalse(lock.is_shared)
        self.assertFalse(lock.is_exclusive)


def find_tests() -> unittest.TestSuite:

    import unittest

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestLock)


def run_tests() -> None:
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
