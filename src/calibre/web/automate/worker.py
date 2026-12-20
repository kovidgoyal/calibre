#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import asyncio
import errno
import json
import os
import secrets
import socket
import struct
import sys
import time
from collections.abc import Awaitable, Callable
from functools import partial
from threading import Thread
from typing import IO, TYPE_CHECKING, Any, NamedTuple, TypedDict, cast

from calibre.constants import islinux, ismacos, iswindows
from calibre.ptempfile import base_dir
from calibre.utils.ipc import is_peer_same_user
from calibre.utils.serialize import msgpack_dumps, msgpack_loads

if iswindows:
    import msvcrt
    from asyncio.windows_events import PipeServer

    from calibre_extensions import winutil
else:
    PipeServer = asyncio.Server

if TYPE_CHECKING:
    from asyncio.windows_events import ProactorEventLoop

    class StderrKwargs(TypedDict, total=False):
        stderr: int


Handler = Callable[[Any], Awaitable[Any]]


def get_random_socket_path(name: str, random_suffix: str = '') -> str:
    # Bloody primitive macOS has a 104 character limit on socket paths and uses
    # insanely long paths for user private tmp dirs. Sigh.
    random_suffix = random_suffix or secrets.token_hex(8 if ismacos else 32)
    name = f'{name}-{random_suffix}'

    if iswindows:
        # Named Pipe for Windows
        return rf'\\.\pipe\{name}'
    if islinux:
        # Abstract Unix Socket for Linux (starts with null byte)
        return f'\x00{name}'
    # Standard Unix Domain Socket for macOS/BSD
    return os.path.join(base_dir(), f'{name}.sock')


def debug(*a: object, **kw: Any) -> None:  # ruff: ignore[any-type]
    kw['file'] = sys.stderr
    kw['flush'] = True
    print(*a, **kw)


class SingleObjectProtocol(asyncio.Protocol):
    def __init__(self, handler_callback: Handler) -> None:
        self.handler = handler_callback
        self.transport: asyncio.Transport | None = None
        self.expected_length: int | None = None
        self.task: asyncio.Task[None] | None = None
        self._buffer = bytearray()
        self.rejected = False

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        # asyncio.Protocol is always used with a bi-directional transport
        self.transport = cast('asyncio.Transport', transport)
        # On Windows the transport is a named pipe with no socket
        sock = transport.get_extra_info('socket')
        if sock is not None and not is_peer_same_user(sock.fileno()):
            # Abstract unix sockets have no filesystem permissions, so any
            # local user can connect to them. Reject connections from other users.
            self.rejected = True
            self.transport.abort()

    def data_received(self, data: bytes) -> None:
        if self.rejected:
            return
        self._buffer.extend(data)
        if self.expected_length is None and len(self._buffer) > 3:
            header = self._buffer[:4]
            del self._buffer[:4]
            self.expected_length = struct.unpack('!I', header)[0]
        if self.expected_length is not None and len(self._buffer) >= self.expected_length:
            complete_data = self._buffer[: self.expected_length]
            del self._buffer[: self.expected_length]
            self.expected_length = None
            self.task = asyncio.create_task(self._process_and_respond(complete_data))

    def eof_received(self) -> bool:
        if self.rejected:
            return False
        if self.task is None:
            payload = {'exception': 'Complete message not received from client'}
            assert self.transport is not None
            self.transport.write(msgpack_dumps(payload))
            return False  # Returning False closes the transport
        # The client half closes its end of the socket as soon as it has
        # finished writing its request, which is long before a slow handler has
        # an answer, so the transport must be left open for
        # _process_and_respond() to close once it has written the reply
        return True

    async def _process_and_respond(self, data: bytearray) -> None:
        payload: dict[str, Any] = {'exception': 'The request was abandoned before it could be answered'}
        try:
            data = msgpack_loads(data)
            self._buffer.clear()
            response = await self.handler(data)
            payload = {'response': response}
        except Exception as e:
            import traceback

            # Exceptions whose message says all there is to say set
            # omit_traceback, so that the client does not show their traceback
            tb = '' if getattr(e, 'omit_traceback', False) else traceback.format_exc()
            payload = {'exception': str(e), 'traceback': tb}
        finally:
            # payload is bound before the try so that cancellation, which is
            # not an Exception, still leaves the client with something to read
            assert self.transport is not None
            self.transport.write(msgpack_dumps(payload))
            self.transport.close()


async def echo(x: Any) -> Any:  # ruff: ignore[any-type]
    return x


class Server:
    def __init__(self, platform_implementation: asyncio.Server | list[asyncio.Transport]) -> None:
        self.platform_implementation = platform_implementation

    def close(self) -> None:
        if isinstance(self.platform_implementation, asyncio.Server):
            self.platform_implementation.close()
        else:
            for x in self.platform_implementation:
                x.close()

    async def serve_till_stdin_is_closed(self) -> None:
        if isinstance(self.platform_implementation, asyncio.Server):
            reader = asyncio.StreamReader()
            await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
            abort_task = asyncio.create_task(reader.read())
            serving = asyncio.create_task(self.platform_implementation.serve_forever())
            await asyncio.wait((serving, abort_task), return_when=asyncio.FIRST_COMPLETED)
        else:
            loop = asyncio.get_running_loop()
            abort_task = loop.run_in_executor(None, sys.stdin.read)
            await abort_task
        self.close()
        await self.wait_closed()

    async def wait_closed(self) -> None:
        if isinstance(self.platform_implementation, asyncio.Server):
            await self.platform_implementation.wait_closed()


async def start_server(
    handle_client: Handler = echo,
    name: str = 'aweb' if ismacos else 'calibre-aweb',
    random_suffix: str = '',
    num_attempts: int = 10,
) -> tuple[str, Server]:
    """Tries to start the server, retrying on name collisions."""
    loop = asyncio.get_running_loop()
    protocol_factory = partial(SingleObjectProtocol, handle_client)
    for attempt in range(num_attempts):
        path = get_random_socket_path(name, random_suffix)
        try:
            if iswindows:
                from asyncio import Transport

                wserver = await cast('ProactorEventLoop', loop).start_serving_pipe(protocol_factory, path)
                server = cast('list[Transport]', wserver)
            else:
                sock = None
                if path.startswith('/'):
                    # Python's stdlib deletes the socket file
                    # if it exists with no way to prevent that. Sigh.
                    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    try:
                        sock.bind(path)
                        server = await loop.create_unix_server(protocol_factory, sock=sock)
                    except Exception:
                        sock.close()
                        raise
                else:
                    server = await loop.create_unix_server(protocol_factory, path=path)
            return path, Server(server)
        except OSError as e:
            if iswindows:
                exists = e.winerror in (
                    winutil.ERROR_ACCESS_DENIED,
                    winutil.ERROR_ALREADY_EXISTS,
                    winutil.ERROR_PIPE_BUSY,
                )
            else:
                exists = e.errno in (errno.EADDRINUSE, errno.EEXIST)
            if not exists:
                raise
            random_suffix = ''
    raise RuntimeError(f'Failed to start {name!r} server after {num_attempts} attempts due to name collisions')


async def no_setup() -> None:
    pass


async def handler_with_setup(
    x: Any,  # ruff: ignore[any-type]
    handler: Handler,
    setup: Callable[[], Awaitable[None]],
    setup_done: asyncio.Event,
    setup_lock: asyncio.Lock,
) -> Any:  # ruff: ignore[any-type]
    if not setup_done.is_set():
        async with setup_lock:
            if not setup_done.is_set():
                await setup()
                setup_done.set()
    await setup_done.wait()
    return await handler(x)


async def async_main(
    # async handler that is called to handle each connection
    handler: Callable[..., Awaitable[Any]] = echo,
    # global setup called exactly once when first connection arrives
    delayed_setup: Callable[..., Awaitable[None]] = no_setup,
    # called after server is shutdown
    finalizer: Callable[..., Any] = lambda: None,
    read_input_data: bool = False,
) -> None:
    input_data = None
    if read_input_data:
        for line in sys.stdin:
            input_data = json.loads(line)
            break
        handler = partial(handler, input_data)
        delayed_setup = partial(delayed_setup, input_data)
        finalizer = partial(finalizer, input_data)
    setup_done = asyncio.Event()
    setup_lock = asyncio.Lock()
    wh = partial(handler_with_setup, handler=handler, setup=delayed_setup, setup_done=setup_done, setup_lock=setup_lock)
    stdout_is_tty = sys.stdout.isatty()
    try:
        path, server = await start_server(wh)
        assert sys.__stdout__ is not None
        sys.__stdout__.write(json.dumps(path))
        sys.__stdout__.flush()
        if stdout_is_tty:
            print()
        else:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.__stdout__.fileno())
            os.close(devnull)
        try:
            await server.serve_till_stdin_is_closed()
        except asyncio.exceptions.CancelledError:
            if stdout_is_tty:
                print('Cancelled, closing', file=sys.stderr)
    finally:
        finalizer()


def main(*a: Any, **kw: Any) -> None:  # ruff: ignore[any-type]
    asyncio.run(async_main(*a, **kw))


def relay_stderr(stream: IO[bytes]) -> None:
    # Ignore errors writing to our stderr, there is nowhere to report them
    try:
        while data := os.read(stream.fileno(), 4096):
            try:
                sys.stderr.buffer.write(data)
                sys.stderr.buffer.flush()
            except OSError, AttributeError:
                pass
    except OSError:
        pass  # the worker has exited


def worker_stderr_kwargs() -> StderrKwargs:
    """Keyword arguments to pass to start_pipe_worker() to give the worker a usable stderr.

    The worker is created as a DETACHED_PROCESS on Windows, so if our stderr is a
    console, the stderr handle the worker inherits is invalid there and writing
    to it fails with EINVAL. Windows GUI apps also have no usable stderr. In
    these cases, when running in debug mode pipe the worker's stderr and relay
    it to ours, otherwise discard it. See also calibre.utils.ipc.pool.
    """
    import subprocess

    from calibre.constants import DEBUG

    if not iswindows or not (getattr(sys, 'gui_app', False) or getattr(sys.stderr, 'isatty', lambda: False)()):
        return {}
    return {'stderr': subprocess.PIPE if DEBUG else subprocess.DEVNULL}


def start_worker(handler: str = '', delayed_setup: str = '', finalizer: str = '', input_data: Any = None) -> tuple[str, Callable[[], int]]:  # ruff: ignore[any-type]
    """
    Run the specified handler, delayed_setup and finalizer functions in a worker process, passing input_data (if not None)
    to each function as its first parameter.

    Returns: path the worker is listening on for connections and a function to gracefully kill the worker. The worker
    will anyway gracefully close when its parent process closes. The function is mainly useful for testing.
    """
    from calibre.utils.ipc.simple_worker import start_pipe_worker

    def parse(x: str) -> tuple[str, str]:
        module, _, func = x.partition(':')
        return module, func

    def imp(x: str) -> str:
        m, f = parse(x)
        return f'from {m} import {f}'

    command = [
        'import os, sys',
        'os.set_inheritable(sys.stdout.fileno(), False)',
        'os.set_inheritable(sys.stdin.fileno(), False)',
        'from calibre.web.automate.worker import main',
    ]
    args = []
    if handler:
        command.append(imp(handler))
        args.append(f'handler={parse(handler)[1]}')
    if delayed_setup:
        command.append(imp(delayed_setup))
        args.append(f'delayed_setup={parse(delayed_setup)[1]}')
    if finalizer:
        command.append(imp(finalizer))
        args.append(f'finalizer={parse(finalizer)[1]}')
    if input_data is not None:
        args.append('read_input_data=True')
    invoke = f'main({", ".join(args)})'
    command.append(invoke)
    p = start_pipe_worker('\n'.join(command), **worker_stderr_kwargs())
    if p.stderr is not None:
        Thread(target=relay_stderr, args=(p.stderr,), name='AutomateWorkerStderr', daemon=True).start()
    if input_data is not None:
        stdin = json.dumps(input_data).encode()
        p.stdin.write(stdin)
        p.stdin.write(os.linesep.encode())
        p.stdin.flush()
    path_data = p.stdout.read()
    try:
        socket_path: str = json.loads(path_data)
    except Exception:
        raise ValueError(f'Got invalid response from worker process: {path_data}')

    def close_and_reap() -> int:
        p.stdin.close()
        return p.wait()

    return socket_path, close_and_reap


class Response(NamedTuple):
    response: Any = None
    exception: str = ''
    traceback: str = ''


def connect_to_named_pipe(worker_path: str, timeout: float = 120.0) -> IO[bytes]:
    """Connect to the worker's named pipe, waiting for a free instance of it.

    asyncio's Windows pipe server (see asyncio.windows_events.PipeServer)
    keeps only a single unconnected instance of the pipe around, creating the
    next one only once a client has connected to the current one. So when
    multiple clients connect at the same time all but one of them find the
    pipe busy. The documented remedy is to wait for an instance to become
    free and retry.

    Note that the builtin open() is useless for this. It goes via the CRT's
    _wopen() which maps the Win32 error onto errno, so CPython reports a busy
    pipe as a bare EINVAL with winerror unset, indistinguishable from a real
    failure. Hence CreateFile() is called directly and the handle it returns
    wrapped up in a file object.
    """
    deadline = time.monotonic() + timeout
    while True:
        try:
            h = winutil.create_file(worker_path, winutil.GENERIC_READ | winutil.GENERIC_WRITE, 0, winutil.OPEN_EXISTING, winutil.FILE_ATTRIBUTE_NORMAL)
        except OSError as err:
            if err.winerror != winutil.ERROR_PIPE_BUSY:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise
            try:
                winutil.wait_named_pipe(worker_path, max(1, int(remaining * 1000)))
            except OSError:
                # No instance became free before the deadline (or the pipe
                # went away), report the busy pipe rather than the wait failure
                raise err from None
        else:
            fd = msvcrt.open_osfhandle(int(h), os.O_RDWR | os.O_BINARY | os.O_NOINHERIT)
            h.detach()  # the fd owns the handle now, closing the file closes it
            try:
                return open(fd, 'r+b', buffering=0)
            except Exception:
                os.close(fd)
                raise


def make_request(worker_path: str, data: Any = None) -> Response:  # ruff: ignore[any-type]
    "Make a request and get a response from the worker"
    data = msgpack_dumps(data)
    datalen = struct.pack('!I', len(data))
    if iswindows:
        with connect_to_named_pipe(worker_path) as w:
            w.write(datalen)
            w.write(data)
            w.flush()
            resdata = w.read()
    else:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.connect(worker_path)
            with s.makefile('wb', buffering=0) as f_write:
                f_write.write(datalen)
                f_write.write(data)
                f_write.flush()
            try:
                s.shutdown(socket.SHUT_WR)
            except OSError as err:
                # The worker replies and closes as soon as it has the complete
                # request, so for a fast handler it may already be gone, in
                # which case macOS fails the half close with ENOTCONN, though
                # the reply is still waiting to be read
                if err.errno != errno.ENOTCONN:
                    raise
            with s.makefile('rb') as f_read:
                resdata = f_read.read()
    r = msgpack_loads(resdata)
    return Response(r.get('response'), r.get('exception', ''), r.get('traceback'))


if __name__ == '__main__':
    main(echo)
