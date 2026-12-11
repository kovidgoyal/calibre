#!/usr/bin/env python
# License: GPLv3 Copyright: 2024, Kovid Goyal <kovid at kovidgoyal.net>

import atexit
import json
import os
import shutil
import time
import weakref
from contextlib import suppress
from io import BytesIO
from queue import Queue
from threading import RLock, Thread
from typing import TYPE_CHECKING, BinaryIO, Self
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request

from calibre.ptempfile import PersistentTemporaryDirectory

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from email.message import EmailMessage
    from typing import Required, TypedDict

    from _typeshed import ReadableBuffer, SupportsRead

    from calibre.utils.ipc.simple_worker import PipeWorker

    # The types accepted by urllib.request.Request plus str and dict which are encoded
    type RequestData = ReadableBuffer | str | dict[str, str] | SupportsRead[bytes] | Iterable[bytes] | None

    class WorkerResponse(TypedDict, total=False):
        # A response sent by the worker process, see qt_backend.py
        action: Required[str]
        id: int
        url: str
        output: str
        final_url: str
        headers: list[tuple[str, str]]
        http_code: int
        http_status_message: str
        error: str
        worth_retry: bool


class FakeResponse:
    def __init__(self) -> None:
        self.queue: Queue[WorkerResponse] = Queue()
        self.done = False
        self.final_url = ''
        self._reason: str | None = ''
        self._status: int | None = None
        self._headers: list[tuple[str, str]] = []
        self._data: BinaryIO = BytesIO()

    def _wait(self) -> None:
        if self.done:
            return
        self.done = True
        res = self.queue.get()
        del self.queue
        if res['action'] == 'input_error':
            raise Exception(res['error'])
        self.final_url = res['final_url']
        self._status = res.get('http_code')
        self._reason = res.get('http_status_message')
        if not self._reason:
            from http.client import responses

            if self._status is not None:
                with suppress(KeyError):
                    self._reason = responses[self._status]
        self._headers = res['headers']
        if 'error' in res:
            ex = URLError(res['error'])
            setattr(ex, 'worth_retry', bool(res.get('worth_retry')))
            raise ex
        with suppress(FileNotFoundError):
            self._data = open(res['output'], 'rb')  # ruff: ignore[open-file-without-context-manager]

    def read(self, *a: int, **kw: int) -> bytes:
        self._wait()
        ans = self._data.read(*a, **kw)
        return ans

    def seek(self, *a: int, **kw: int) -> int:
        self._wait()
        return self._data.seek(*a, **kw)

    def tell(self, *a: int, **kw: int) -> int:
        return self._data.tell(*a, **kw)

    @property
    def url(self) -> str:
        self._wait()
        return self.final_url

    @property
    def status(self) -> int | None:
        self._wait()
        return self._status

    code = status

    @property
    def headers(self) -> EmailMessage:
        self._wait()
        from email.message import EmailMessage

        ans = EmailMessage()
        for k, v in self._headers:
            ans[k] = v
        return ans

    @property
    def reason(self) -> str:
        self._wait()
        return self._reason or ''

    def getcode(self) -> int | None:
        return self.status

    def geturl(self) -> str:
        return self.url

    def getinfo(self) -> EmailMessage:
        return self.headers

    def close(self) -> None:
        self._data.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *a: object) -> None:
        self._data.close()


def shutdown_browser(bref: weakref.ref[Browser]) -> None:
    br = bref()
    if br is not None:
        br.shutdown()


class Browser:
    def __init__(
        self,
        user_agent: str = '',
        headers: tuple[tuple[str, str], ...] = (),
        verify_ssl_certificates: bool = True,
        start_worker: bool = False,
    ) -> None:
        self.tdir = ''
        self.worker: PipeWorker | None = None
        self.dispatcher: Thread | None = None
        self.dispatch_map: dict[int, Queue[WorkerResponse]] = {}
        self.verify_ssl_certificates = verify_ssl_certificates
        self.id_counter = 0
        self.addheaders: list[tuple[str, str]] = list(headers)
        self.user_agent = user_agent
        self.lock = RLock()
        self.shutting_down = False
        atexit.register(shutdown_browser, weakref.ref(self))
        if start_worker:
            self._ensure_state()

    def _open(self, url_or_request: Request | str, data: RequestData = None, timeout: float | None = None, visit: bool = True) -> FakeResponse:
        method = 'POST' if data else 'GET'
        headers = []
        if hasattr(url_or_request, 'get_method'):
            assert isinstance(url_or_request, Request)
            r = url_or_request
            method = r.get_method()
            data = data or r.data
            headers = r.header_items()
            url = r.full_url
        else:
            url = url_or_request

        def has_header(x: str) -> bool:
            x = x.lower()
            return any(h.lower() == x for h, v in headers)

        if isinstance(data, dict):
            headers.append(('Content-Type', 'application/x-www-form-urlencoded'))
            data = urlencode(data)
        if isinstance(data, str):
            data = data.encode('utf-8')
            if not has_header('Content-Type'):
                headers.append(('Content-Type', 'text/plain'))

        if not self.is_method_ok(method):
            raise KeyError(f'The HTTP {method} request method is not supported')

        with self.lock:
            self._ensure_state()
            self.id_counter += 1
            cmd = {
                'action': 'download',
                'id': self.id_counter,
                'url': url,
                'method': method,
                'timeout': timeout,
                'headers': self.addheaders + headers,
                'visit': visit,
            }
            if data:
                with open(os.path.join(self.tdir, f'i{self.id_counter}'), 'wb') as f:
                    if hasattr(data, 'read'):
                        shutil.copyfileobj(data, f)  # type: ignore
                    else:
                        f.write(data)  # type: ignore
                cmd['data_path'] = f.name
                for k, v in cmd['headers']:
                    if k.lower() == 'content-type':
                        break
                else:
                    cmd['headers'].append(('Content-Type', 'application/x-www-form-urlencoded'))
            res = FakeResponse()
            self.dispatch_map[self.id_counter] = res.queue
            self._send_command(cmd)
        return res

    def open(self, url_or_request: Request | str, data: RequestData = None, timeout: float | None = None) -> FakeResponse:
        return self._open(url_or_request, data, timeout)

    def open_novisit(self, url_or_request: Request | str, data: RequestData = None, timeout: float | None = None) -> FakeResponse:
        return self._open(url_or_request, data, timeout, visit=False)

    def is_method_ok(self, method: str) -> bool:
        return True

    def set_simple_cookie(self, name: str, value: str, domain: str | None = None, path: str | None = '/') -> None:
        """
        Set a simple cookie using a name and value. If domain is specified, the cookie is only sent with requests
        to matching domains, otherwise it is sent with all requests. The leading dot in domain is optional.
        Similarly, by default all paths match, to restrict to certain path use the path parameter.
        """
        c = {'name': name, 'value': value, 'domain': domain, 'path': path}
        self._send_command({'action': 'set_cookies', 'cookies': [c]})

    set_cookie = set_simple_cookie

    def set_user_agent(self, val: str = '') -> None:
        self.user_agent = val
        self._send_command({'action': 'set_user_agent', 'user_agent': val})

    def clone_browser(self) -> Self:
        return self

    def _send_command(self, cmd: Mapping[str, object]) -> None:
        with self.lock:
            self._ensure_state()
            _worker = self.worker
            assert _worker is not None
            _w_stdin = _worker.stdin
            assert _w_stdin is not None
            _w_stdin.write(json.dumps(cmd).encode())
            _w_stdin.write(b'\n')
            _w_stdin.flush()

    def _ensure_state(self) -> None:
        with self.lock:
            if not self.tdir:
                self.tdir = PersistentTemporaryDirectory()
                self.worker = self.run_worker()
                self.dispatcher = Thread(target=self._dispatch, daemon=True)
                self.dispatcher.start()

    def run_worker(self) -> PipeWorker:
        return run_worker(self.tdir, self.user_agent, self.verify_ssl_certificates)

    def _dispatch(self) -> None:
        try:
            _dispatch_worker = self.worker
            assert _dispatch_worker is not None
            _dispatch_stdout = _dispatch_worker.stdout
            assert _dispatch_stdout is not None
            for line in _dispatch_stdout:
                cmd = json.loads(line)
                if cmd.get('action') == 'finished':
                    with self.lock:
                        q = self.dispatch_map.pop(cmd['id'])
                    q.put(cmd)
                else:
                    raise Exception(f'Unexpected response from backend fetch worker process: {cmd}')
        except Exception:
            if not self.shutting_down:
                import traceback

                traceback.print_exc()

    def shutdown(self) -> None:
        self.shutting_down = True
        if self.worker:
            w, self.worker = self.worker, None
            with suppress(OSError):
                _w_stdin_s = w.stdin
                assert _w_stdin_s is not None
                _w_stdin_s.close()
            with suppress(OSError):
                _w_stdout_s = w.stdout
                assert _w_stdout_s is not None
                _w_stdout_s.close()
            give_up_at = time.monotonic() + 1.5
            while time.monotonic() < give_up_at and w.poll() is None:
                time.sleep(0.01)
            if w.poll() is None:
                w.kill()
        if self.tdir:
            with suppress(OSError):
                shutil.rmtree(self.tdir)
            self.tdir = ''
        if self.dispatcher:
            self.dispatcher.join()
            self.dispatcher = None

    def __del__(self) -> None:
        self.shutdown()


class WebEngineBrowser(Browser):
    def run_worker(self) -> PipeWorker:
        return run_worker(self.tdir, self.user_agent, self.verify_ssl_certificates, function='webengine_worker')


def run_worker(tdir: str, user_agent: str, verify_ssl_certificates: bool, function: str = 'worker') -> PipeWorker:
    from calibre.utils.ipc.simple_worker import start_pipe_worker

    return start_pipe_worker(f'from calibre.scraper.qt import {function}; {function}({tdir!r}, {user_agent!r}, {verify_ssl_certificates!r})')


def worker(tdir: str, user_agent: str, verify_ssl_certificates: bool) -> None:
    from calibre.gui2 import must_use_qt

    must_use_qt()
    from .qt_backend import worker

    worker(tdir, user_agent, verify_ssl_certificates)


def webengine_worker(tdir: str, user_agent: str, verify_ssl_certificates: bool) -> None:
    from calibre.gui2 import must_use_qt

    must_use_qt()
    from .webengine_backend import worker

    worker(tdir, user_agent, verify_ssl_certificates)


def develop() -> None:
    import sys

    br = Browser()
    try:
        for url in sys.argv[1:]:
            res = br.open(url)
            print(url, len(res.read()))
    finally:
        del br


if __name__ == '__main__':
    develop()
