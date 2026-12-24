#!/usr/bin/env python

import queue
import sys
import unittest
from threading import Event, Thread
from types import SimpleNamespace
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

if TYPE_CHECKING:
    from calibre.gui2.device import DeviceManager


class TestDeviceShutdown(unittest.TestCase):
    def setUp(self) -> None:
        from calibre.gui2 import FunctionDispatcher, ensure_app

        ensure_app()
        self.addCleanup(setattr, FunctionDispatcher, 'dispatching_stopped', FunctionDispatcher.dispatching_stopped)

    def device_manager(self) -> DeviceManager:
        from calibre.gui2 import FunctionDispatcher
        from calibre.gui2.device import DeviceManager

        def ignore(*a: object) -> None:
            pass

        job_manager = SimpleNamespace(changed_queue=queue.Queue(), add_job=ignore)
        with patch('calibre.gui2.device.device_plugins', return_value=()), patch('calibre.gui2.device.disabled_device_plugins', return_value=()):
            return DeviceManager(FunctionDispatcher(ignore), job_manager, ignore, ignore, FunctionDispatcher(ignore), ignore, sleep_time=0.01)

    def test_job_finishing_during_shutdown(self) -> None:
        from qt.core import QCoreApplication

        from calibre.gui2 import FunctionDispatcher

        for finish_before_stop in (True, False):
            with self.subTest(finish_before_stop=finish_before_stop):
                FunctionDispatcher.dispatching_stopped = False
                started, finish, called = Event(), Event(), []

                def job(started: Event = started, finish: Event = finish) -> None:
                    started.set()
                    finish.wait(10)

                dm = self.device_manager()
                dm.create_job(job, called.append, 'test job')
                dm.start()
                self.assertTrue(started.wait(10))
                dm.shutdown_event.set()
                if finish_before_stop:
                    finish.set()
                    # Wait for the device thread to block
                    for _ in range(1000):
                        if FunctionDispatcher.waiting_queues:
                            break
                        dm.join(0.01)
                    self.assertTrue(FunctionDispatcher.waiting_queues)
                FunctionDispatcher.stop_dispatching()
                finish.set()
                dm.join(10)
                self.assertFalse(dm.is_alive(), 'The device thread did not exit')
                # Queued callbacks must not run
                QCoreApplication.processEvents()
                self.assertFalse(called)
                self.assertFalse(FunctionDispatcher.waiting_queues)

    def test_main_window_shutdown(self) -> None:
        from calibre.gui2.library.models import BooksModel
        from calibre.gui2.ui import Main

        dm = self.device_manager()
        started = Event()

        def job() -> None:
            started.set()
            dm.shutdown_event.wait(10)

        dm.create_job(job, lambda job: None, 'test job')
        dm.start()
        self.assertTrue(started.wait(10))
        # Fail instead of hanging on deadlock
        dm.join = lambda: Thread.join(dm, 5)
        model = MagicMock(spec=BooksModel)
        model.db = MagicMock()
        model.metadata_backup = None
        gui = MagicMock(device_manager=dm)
        gui.library_view.model.return_value = model
        with (
            patch.object(sys, 'excepthook', sys.excepthook),
            patch('calibre.utils.mdns.stop_server_with_joinable'),
            patch('calibre.customize.ui.has_library_closed_plugins', return_value=False),
            patch('calibre.scraper.simple.cleanup_overseers'),
            patch('calibre.live.async_stop_worker'),
        ):
            self.assertTrue(Main.shutdown(gui))
        self.assertFalse(dm.is_alive(), 'The device thread did not exit')
        gui.shutdown_completed.emit.assert_called_once_with()

    def test_unanswered_connect_question_is_not_remembered(self) -> None:
        dm = self.device_manager()
        ignored: list[str] = []
        dev = SimpleNamespace(
            ASK_TO_ALLOW_CONNECT=True, icon=None, get_device_uid=lambda: 'uid', get_gui_name=lambda: 'test', ignore_connected_device=ignored.append
        )
        dm.shutdown_event.set()
        with patch('calibre.gui2.device.gprefs') as gprefs:
            gprefs.get.return_value = []
            dm.allow_connect_slot = lambda *a: None
            dm.after_device_connect(dev, 'device')
            gprefs.set.assert_not_called()
        self.assertFalse(ignored)
        self.assertIsNone(dm.connected_device)

    def test_dispatch_still_works(self) -> None:
        from qt.core import QCoreApplication

        from calibre.gui2 import FunctionDispatcher

        FunctionDispatcher.dispatching_stopped = False
        f = FunctionDispatcher(lambda x: 2 * x)
        results: list[int | None] = []
        t = Thread(target=lambda: results.append(f(21)), daemon=True)
        t.start()
        for _ in range(1000):
            QCoreApplication.processEvents()
            t.join(0.01)
            if not t.is_alive():
                break
        self.assertEqual(results, [42])


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestDeviceShutdown)
