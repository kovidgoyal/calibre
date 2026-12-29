#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import atexit
import gc
import http.client
import os
import shutil
import tempfile
import time
import unittest
from functools import partial, wraps
from io import BytesIO
from threading import Thread
from typing import TYPE_CHECKING, Self, Unpack

from calibre.constants import iswindows
from calibre.srv.utils import ServerLog
from calibre.utils.resources import get_image_path as I
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from calibre.srv.handler import NotifyChanges
    from calibre.srv.http_response import RequestData
    from calibre.srv.opts import OptionsKwargs
    from calibre.srv.pool import ServerPlugin

    class LibraryServerKwargs(OptionsKwargs, total=False):
        libraries: Iterable[str]
        plugins: Iterable[ServerPlugin]
        notify_changes: NotifyChanges | None


rmtree = partial(shutil.rmtree, ignore_errors=True)
is_ci = os.environ.get('CI', '').lower() == 'true'


def retry[**Params, R](max_attempts: int = 3, delay: float = 0) -> Callable[[Callable[Params, R]], Callable[Params, R | None]]:
    def decorator(test_func: Callable[Params, R]) -> Callable[Params, R | None]:
        @wraps(test_func)
        def wrapper(*args: Params.args, **kwargs: Params.kwargs) -> R | None:
            for attempt in range(max_attempts):
                try:
                    return test_func(*args, **kwargs)
                except AssertionError as e:
                    if attempt < max_attempts - 1:
                        print(f'Retry ({attempt + 1}/{max_attempts - 1}) on {test_func} failure with error: {e}')
                        time.sleep(delay)
                    else:
                        raise

        return wrapper

    return decorator


class SimpleTest(unittest.TestCase):
    longMessage = True
    maxDiff = None

    ae = unittest.TestCase.assertEqual


class BaseTest(SimpleTest):
    def run(self, result: unittest.TestResult | None = None) -> unittest.TestResult | None:
        # we retry failing server tests since they are flaky on CI
        if result is None:
            result = self.defaultTestResult()
        max_retries = 1
        for i in range(max_retries + 1):
            failures_before = len(result.failures)
            errors_before = len(result.errors)
            ret = super().run(result=result)
            if len(result.failures) == failures_before and len(result.errors) == errors_before:
                return ret
            print(f'Retrying test {self._testMethodName} after failure/error')
            if i < max_retries:
                q = result.failures if len(result.failures) > failures_before else result.errors
                q.pop(-1)
                time.sleep(1)


class LibraryBaseTest(BaseTest):
    def setUp(self) -> None:
        from calibre.db.cache import Cache
        from calibre.utils.recycle_bin import nuke_recycle

        # The server tests do not use page counts, and counting them needs a
        # worker process, which is slow to start and stop
        self.orig_maintain_page_counts = Cache.maintain_page_counts_in_background
        Cache.maintain_page_counts_in_background = False
        nuke_recycle()
        self.library_path = self.mkdtemp()
        self.objects_to_close = []
        self.create_db(self.library_path)

    def tearDown(self) -> None:
        from calibre.db.cache import Cache
        from calibre.utils.recycle_bin import restore_recyle

        restore_recyle()
        for x in self.objects_to_close:
            x.close()
        self.objects_to_close = []
        Cache.maintain_page_counts_in_background = self.orig_maintain_page_counts
        if iswindows:
            # Release file handles held by unreachable objects, so that the
            # library can be deleted. This is slow, so it is only done where needed.
            gc.collect(), gc.collect()
        try:
            shutil.rmtree(self.library_path)
        except OSError:
            # Try again in case something transient has a file lock on windows
            gc.collect(), gc.collect()
            time.sleep(2)
            shutil.rmtree(self.library_path)

    def mkdtemp(self) -> str:
        ans = tempfile.mkdtemp(prefix='db_test_')
        atexit.register(rmtree, ans)
        return ans

    def create_db(self, library_path: str) -> str:
        from calibre.db.cache import Cache
        from calibre.db.legacy import create_backend

        src = P('test-data/metadata.db')
        dest = os.path.join(library_path, 'metadata.db')
        shutil.copy2(src, dest)
        db = Cache(create_backend(library_path))
        db.init()
        db.set_cover({1: I('lt.png', data=True), 2: I('polish.png', data=True)})
        db.add_format(1, 'FMT1', BytesIO(b'book1fmt1'), run_hooks=False)
        with open(P('quick_start/eng.epub'), 'rb') as src:
            db.add_format(1, 'EPUB', src, run_hooks=False)
        db.add_format(1, 'FMT2', BytesIO(b'book1fmt2'), run_hooks=False)
        db.add_format(2, 'FMT1', BytesIO(b'book2fmt1'), run_hooks=False)
        db.close()
        return dest

    def create_server(self, *args: object, **kwargs: Unpack[LibraryServerKwargs]) -> LibraryServer:
        args = (self.library_path,) + args
        return LibraryServer(*args, **kwargs)


class TestServer(Thread):
    daemon = True

    def __init__(self, handler: Callable[[RequestData], object] | None, plugins: Iterable[ServerPlugin] = (), **kwargs: Unpack[OptionsKwargs]) -> None:
        Thread.__init__(self, name='ServerMain')
        from calibre.srv.http_response import create_http_handler
        from calibre.srv.loop import ServerLoop
        from calibre.srv.opts import Options

        self.setup_defaults(kwargs)
        self.loop = ServerLoop(
            create_http_handler(handler),
            opts=Options(**kwargs),
            plugins=plugins,
            log=ServerLog(level=ServerLog.DEBUG),
        )
        self.log = self.loop.log

    def setup_defaults(self, kwargs: OptionsKwargs) -> None:
        kwargs['shutdown_timeout'] = kwargs.get('shutdown_timeout', 0.1)
        kwargs['listen_on'] = kwargs.get('listen_on', 'localhost')
        kwargs['port'] = kwargs.get('port', 0)
        kwargs['userdb'] = kwargs.get('userdb', ':memory:')

    def run(self) -> None:
        try:
            self.loop.serve_forever()
        except KeyboardInterrupt:
            pass

    def __enter__(self) -> Self:
        self.start()
        while not self.loop.ready and self.is_alive():
            time.sleep(0.01)
        self.address = self.loop.bound_address[:2]
        return self

    def __exit__(self, *args: object) -> None:
        try:
            self.loop.stop()
        except Exception as e:
            self.log.error('Failed to stop server with error:', e)
        self.join(self.loop.opts.shutdown_timeout)
        self.loop.close_control_connection()
        self.log.close()

    def connect(self, timeout: float | None = None, interface: str | None = None) -> http.client.HTTPConnection:
        if timeout is None:
            timeout = self.loop.opts.timeout
        if interface is None:
            interface = self.address[0]
        ans = http.client.HTTPConnection(interface, self.address[1], timeout=timeout)
        ans.connect()
        return ans

    def change_handler(self, handler: Callable[[RequestData], object]) -> None:
        from calibre.srv.http_response import create_http_handler

        self.loop.handler = create_http_handler(handler)


class LibraryServer(TestServer):
    def __init__(
        self,
        library_path: str,
        libraries: Iterable[str] = (),
        plugins: Iterable[ServerPlugin] = (),
        notify_changes: NotifyChanges | None = None,
        **kwargs: Unpack[OptionsKwargs],
    ) -> None:
        Thread.__init__(self, name='ServerMain')
        from calibre.srv.handler import Handler
        from calibre.srv.http_response import create_http_handler
        from calibre.srv.loop import ServerLoop
        from calibre.srv.opts import Options

        self.setup_defaults(kwargs)
        opts = Options(**kwargs)
        self.libraries = libraries or (library_path,)
        self.handler = Handler(self.libraries, opts, testing=True, notify_changes=notify_changes)
        self.loop = ServerLoop(
            create_http_handler(self.handler.dispatch, body_filter=self.handler.accepts_body),
            opts=opts,
            plugins=plugins,
            log=ServerLog(level=ServerLog.DEBUG),
        )
        self.log = self.loop.log
        self.handler.set_log(self.log)

    def __exit__(self, *args: object) -> None:
        try:
            self.loop.stop()
        except Exception as e:
            self.log.error('Failed to stop server with error:', e)
        self.handler.close()
        self.join(self.loop.opts.shutdown_timeout)
        self.loop.close_control_connection()
