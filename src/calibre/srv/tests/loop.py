#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import http.client
import os
import socket
import ssl
import time
from collections import namedtuple
from glob import glob
from threading import Event
from types import SimpleNamespace
from typing import TYPE_CHECKING, Never
from unittest import skipIf
from unittest.mock import patch

from calibre.ptempfile import TemporaryDirectory
from calibre.srv.pre_activated import has_preactivated_support
from calibre.srv.tests.base import BaseTest, TestServer
from calibre.srv.utils import ServerLog
from calibre.utils.certgen import create_server_cert
from calibre.utils.monotonic import monotonic

if TYPE_CHECKING:
    import unittest

    from calibre.srv.loop import ServerLoop

is_ci = os.environ.get('CI', '').lower() == 'true'


class LoopTest(BaseTest):
    def test_log_rotation(self) -> None:
        "Test log rotation"
        from calibre.ptempfile import TemporaryDirectory
        from calibre.srv.utils import RotatingLog

        with TemporaryDirectory() as tdir:
            fname = os.path.join(tdir, 'log')
            l = RotatingLog(fname, max_size=100)

            def history() -> set[int]:
                return {int(x.rpartition('.')[-1]) for x in glob(fname + '.*')}

            def log_size() -> int:
                ssize = l.outputs[0].stream.tell()
                self.ae(ssize, os.path.getsize(fname))
                return ssize

            self.ae(log_size(), 0)
            l('a' * 99)
            self.ae(log_size(), 100)
            l('b'), l('c')
            self.ae(log_size(), 2)
            self.ae(history(), {1})
            for i in 'abcdefg':
                l(i * 101)
            self.assertLessEqual(log_size(), 100)
            self.ae(history(), {1, 2, 3, 4, 5})

    def test_plugins(self) -> None:
        "Test plugin semantics"

        class Plugin:
            def __init__(self) -> None:
                self.running = Event()
                self.event = Event()
                self.port = None

            def start(self, loop: ServerLoop) -> None:
                self.running.set()
                self.port = loop.bound_address[1]
                self.event.wait()
                self.running.clear()

            def stop(self) -> None:
                self.event.set()

        plugin = Plugin()
        with TestServer(lambda data: 'xxx', plugins=(plugin,)) as server:
            self.assertTrue(plugin.running.wait(0.2))
            self.ae(plugin.port, server.address[1])
        self.assertTrue(plugin.event.wait(5))
        self.assertFalse(plugin.running.is_set())

    def test_workers(self) -> Never:
        "Test worker semantics"
        with TestServer(lambda data: data.path[0] + data.read(), worker_count=3) as server:
            self.ae(3, sum(int(w.is_alive()) for w in server.loop.pool.workers))
        self.ae(0, sum(int(w.is_alive()) for w in server.loop.pool.workers))
        # Test shutdown with hung worker
        block = Event()
        with TestServer(lambda data: block.wait(), worker_count=3, shutdown_timeout=0.1, timeout=0.1) as server:
            pool = server.loop.pool
            self.ae(3, sum(int(w.is_alive()) for w in pool.workers))
            conn = server.connect()
            conn.request('GET', '/')
            with self.assertRaises(socket.timeout):
                res = conn.getresponse()
                if int(res.status) == int(http.client.REQUEST_TIMEOUT):
                    raise TimeoutError('Timeout')
                raise Exception(f'Got unexpected response: code: {res.status} {res.reason} headers: {res.getheaders()!r} data: {res.read()!r}')
            self.ae(pool.busy, 1)
        self.ae(1, sum(int(w.is_alive()) for w in pool.workers))
        block.set()
        for w in pool.workers:
            w.join()
        self.ae(0, sum(int(w.is_alive()) for w in server.loop.pool.workers))

    def test_fallback_interface(self) -> None:
        "Test falling back to default interface"
        with TestServer(lambda data: data.path[0] + data.read(), listen_on='1.1.1.1', fallback_to_detected_interface=True) as server:
            self.assertNotEqual('1.1.1.1', server.address[0])

    def test_no_fallback_for_explicit_interface(self) -> None:
        "Test that binding to an explicit interface does not fall back unless enabled"
        from calibre.srv.http_response import create_http_handler
        from calibre.srv.loop import ServerLoop
        from calibre.srv.opts import Options

        loop = ServerLoop(create_http_handler(lambda data: ''), opts=Options(listen_on='1.1.1.1', port=0), log=ServerLog(level=ServerLog.ERROR))
        try:
            with self.assertRaises(OSError) as cm:
                loop.initialize_socket()
            self.assertIn('1.1.1.1:', str(cm.exception))
            self.assertIsNone(loop.socket)
        finally:
            loop.close_control_connection()
            loop.log.close()

    def test_listen_on_normalization(self) -> None:
        "Test that quotes and whitespace around listen_on are removed and invalid values detected"
        from calibre.srv.opts import Options, normalize_listen_on, parse_config_file, validate_listen_on

        for raw, expected in {
            None: None,
            '': None,
            '  ': None,
            '""': None,
            '::': '::',
            '"::"': '::',
            " '127.0.0.1' ": '127.0.0.1',
            '"\'::\'"': '::',
            '"::': '"::',
            '"': '"',
        }.items():
            self.ae(normalize_listen_on(raw), expected, repr(raw))
        self.ae(Options(listen_on='"::"').listen_on, '::')
        with TemporaryDirectory() as tdir:
            path = os.path.join(tdir, 'server-config.txt')
            with open(path, 'w') as f:
                f.write('listen_on "0.0.0.0"\n')
            self.ae(parse_config_file(path).listen_on, '0.0.0.0')

        for valid in (None, '', '::', '"::"', '0.0.0.0', '127.0.0.1', 'fe80::1%1', 'localhost'):
            self.assertIsNone(validate_listen_on(valid), repr(valid))
        # Only use values that fail the syntax check, so that no slow DNS lookups are made
        for invalid in ('"::', '"::"x', 'not an address', 'a..b', '-a', 'a' * 64):
            self.assertIsNotNone(validate_listen_on(invalid), repr(invalid))

    def test_quoted_listen_on_binds(self) -> None:
        "Test that the server binds when listen_on has surrounding quotes and was not normalized, as from the command line"
        from calibre.srv.http_response import create_http_handler
        from calibre.srv.loop import ServerLoop
        from calibre.srv.opts import Options

        opts = Options(port=0)
        opts.listen_on = '"127.0.0.1"'
        loop = ServerLoop(create_http_handler(lambda data: ''), opts=opts, log=ServerLog(level=ServerLog.ERROR))
        try:
            loop.initialize_socket()
            assert loop.socket is not None
            self.ae(loop.socket.getsockname()[0], '127.0.0.1')
        finally:
            if loop.socket is not None:
                loop.socket.close()
            loop.close_control_connection()
            loop.log.close()

    @skipIf(True, 'Disabled as it is failing on the build server, need to investigate')
    def test_bonjour(self) -> None:
        "Test advertising via BonJour"
        from zeroconf import Zeroconf

        from calibre.srv.bonjour import BonJour

        b = BonJour(wait_for_stop=False)
        with TestServer(lambda data: data.path[0] + data.read(), plugins=(b,), shutdown_timeout=5) as server:
            self.assertTrue(b.started.wait(5), 'BonJour not started')
            self.ae(b.advertised_port, server.address[1])
            service = b.services[0]
            self.ae(service.type, '_calibre._tcp.local.')
            r = Zeroconf()
            info = r.get_service_info(service.type, service.name)
            self.assertIsNotNone(info)
            self.ae(info.text, b'\npath=/opds')

        self.assertTrue(b.stopped.wait(5), 'BonJour not stopped')

    def test_dual_stack(self) -> None:
        from calibre.srv.loop import IPPROTO_IPV6

        with TestServer(lambda data: data.path[0] + data.read().decode('utf-8'), listen_on='::') as server:
            self.ae(server.address[0], '::')
            self.ae(server.loop.socket.getsockopt(IPPROTO_IPV6, socket.IPV6_V6ONLY), 0)
            conn = server.connect(interface='127.0.0.1')
            conn.request('GET', '/test', 'body')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'testbody')

    def test_ring_buffer(self) -> None:
        "Test the ring buffer used for reads"

        class FakeSocket:
            def __init__(self, data: bytes) -> None:
                self.data = data

            def recv_into(self, mv: memoryview) -> int:
                sz = min(len(mv), len(self.data))
                mv[:sz] = self.data[:sz]
                return sz

        from calibre.srv.loop import READ, WRITE, ReadBuffer

        buf = ReadBuffer(100)

        def write(data: bytes) -> int:
            return buf.recv_from(FakeSocket(data))

        def set(data: bytes, rpos: int, wpos: int, state: str) -> None:
            buf.ba = bytearray(data)
            buf.buf = memoryview(buf.ba)
            buf.read_pos, buf.write_pos, buf.full_state = rpos, wpos, state

        self.ae(b'', buf.read(10))
        self.assertTrue(buf.has_space), self.assertFalse(buf.has_data)
        self.ae(write(b'a' * 50), 50)
        self.ae(write(b'a' * 50), 50)
        self.ae(write(b'a' * 50), 0)
        self.ae(buf.read(1000), bytes(buf.ba))
        self.ae(b'', buf.read(10))
        self.ae(write(b'a' * 10), 10)
        numbers = bytes(bytearray(range(10)))
        set(numbers, 1, 3, READ)
        self.ae(buf.read(1), b'\x01')
        self.ae(buf.read(10), b'\x02')
        self.ae(buf.full_state, WRITE)
        set(numbers, 3, 1, READ)
        self.ae(buf.read(1), b'\x03')
        self.ae(buf.read(10), b'\x04\x05\x06\x07\x08\x09\x00')
        set(numbers, 1, 3, READ)
        self.ae(buf.readline(), b'\x01\x02')
        set(b'123\n', 0, 3, READ)
        self.ae(buf.readline(), b'123')
        set(b'123\n', 0, 0, READ)
        self.ae(buf.readline(), b'123\n')
        self.ae(buf.full_state, WRITE)
        set(b'1\n2345', 2, 2, READ)
        self.ae(buf.readline(), b'23451\n')
        self.ae(buf.full_state, WRITE)
        set(b'1\n2345', 1, 1, READ)
        self.ae(buf.readline(), b'\n')
        set(b'1\n2345', 4, 1, READ)
        self.ae(buf.readline(), b'451')
        set(b'1\n2345', 4, 2, READ)
        self.ae(buf.readline(), b'451\n')
        set(b'123456\n7', 4, 2, READ)
        self.ae(buf.readline(), b'56\n')

    def test_ssl(self) -> None:
        "Test serving over SSL"
        address = '127.0.0.1'
        with TemporaryDirectory('srv-test-ssl') as tdir:
            cert_file, key_file, ca_file = (os.path.join(tdir, x) for x in 'cka')
            create_server_cert(address, ca_file, cert_file, key_file, key_size=2048)
            ctx = ssl.create_default_context(cafile=ca_file)
            ctx.verify_flags |= ssl.VERIFY_X509_STRICT
            with TestServer(
                lambda data: data.path[0] + data.read().decode('utf-8'),
                ssl_certfile=cert_file,
                ssl_keyfile=key_file,
                listen_on=address,
                port=0,
            ) as server:
                conn = http.client.HTTPSConnection(address, server.address[1], context=ctx)
                conn.request('GET', '/test', 'body')
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                self.ae(r.read(), b'testbody')
                cert = conn.sock.getpeercert()
                subject = dict(x[0] for x in cert['subject'])
                self.ae(subject['commonName'], address)

    def test_invalid_ssl_config(self) -> None:
        "Test that unloadable or mismatched SSL certificate and key are rejected"
        from calibre.srv.loop import InvalidSSLConfig, create_ssl_context

        with TemporaryDirectory('srv-test-ssl') as tdir:
            cert_file, key_file, ca_file = (os.path.join(tdir, x) for x in 'cka')
            create_server_cert('127.0.0.1', ca_file, cert_file, key_file, key_size=2048)
            create_ssl_context(cert_file, key_file)
            garbage = os.path.join(tdir, 'garbage')
            with open(garbage, 'w') as f:
                f.write('not a certificate')
            for certfile, keyfile in (
                (os.path.join(tdir, 'missing'), key_file),
                (garbage, key_file),
                (cert_file, garbage),
                (key_file, cert_file),
                (ca_file, key_file),  # key does not match the certificate
            ):
                with self.assertRaises(InvalidSSLConfig):
                    create_ssl_context(certfile, keyfile)

    def test_incomplete_ssl_config(self) -> None:
        "Test that the server refuses to start with only one of the SSL certificate and key"
        from calibre.srv.loop import IncompleteSSLConfig, ServerLoop
        from calibre.srv.opts import Options

        for kw, missing in (({'ssl_certfile': 'cert.pem'}, 'ssl_keyfile'), ({'ssl_keyfile': 'key.pem'}, 'ssl_certfile')):
            with self.assertRaises(IncompleteSSLConfig) as cm:
                ServerLoop(lambda *a: None, opts=Options(**kw))  # ty: ignore[invalid-argument-type]
            self.assertIn(missing, str(cm.exception))

    @skipIf(not has_preactivated_support, 'pre_activated_socket not available')
    def test_broken_socket_activation(self) -> None:
        "Test that errors from systemd socket activation are not ignored"
        from calibre.srv.pre_activated import pre_activated_socket

        with patch.dict(os.environ, {'LISTEN_PID': str(os.getpid()), 'LISTEN_FDS': 'invalid'}), self.assertRaises(OSError):
            pre_activated_socket()

    @skipIf(not has_preactivated_support, 'pre_activated_socket not available')
    def test_socket_activation(self) -> None:
        "Test socket activation"
        # Pre-activated sockets must be fd 3, which may be in use in this
        # process, for instance by the DBus connection of a QApplication created
        # by another test. Closing it breaks that connection and hangs the
        # process at exit, so run the test in a child process.
        import gc
        import traceback
        import warnings

        r, w = os.pipe()
        with warnings.catch_warnings():
            warnings.simplefilter('ignore', DeprecationWarning)  # fork() in a multi-threaded process
            pid = os.fork()
        if pid == 0:
            os.close(r)
            # Garbage inherited from the parent may own fd 3. If it were
            # collected after the socket below reuses that fd, its finalizer
            # would close the socket, so never collect it.
            gc.freeze()
            rc = 0
            try:
                self.run_socket_activation_test()
            except BaseException:
                os.write(w, traceback.format_exc().encode('utf-8', 'replace'))
                rc = 1
            os._exit(rc)
        os.close(w)
        with open(r, 'rb') as f:
            output = f.read().decode('utf-8', 'replace')
        status = os.waitpid(pid, 0)[1]
        self.assertEqual(os.waitstatus_to_exitcode(status), 0, output)

    def run_socket_activation_test(self) -> None:
        os.closerange(3, 4)  # Ensure the socket gets fileno == 3
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM, 0)
        s.bind(('localhost', 0))
        s.listen()  # pre-activated sockets are already listening
        port = s.getsockname()[1]
        self.ae(s.fileno(), 3)
        os.environ['LISTEN_PID'] = str(os.getpid())
        os.environ['LISTEN_FDS'] = '1'
        with TestServer(lambda data: data.path[0].encode('utf-8') + data.read(), allow_socket_preallocation=True) as server:
            conn = server.connect()
            conn.request('GET', '/test', 'body')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'testbody')
            self.ae(server.loop.bound_address[1], port)

    def test_monotonic(self) -> None:
        "Test the monotonic() clock"
        a = monotonic()
        b = monotonic()
        self.assertGreaterEqual(b, a)
        a = monotonic()
        time.sleep(0.1)
        b = monotonic()
        self.assertGreaterEqual(b, a)
        self.assertGreaterEqual(b - a, 0.09)
        self.assertLessEqual(b - a, 0.4)

    def test_jobs_manager(self) -> None:
        "Test the jobs manager"
        from calibre.srv.jobs import JobsManager

        O = namedtuple('O', 'max_jobs max_job_time')  # ruff: ignore[collections-named-tuple]

        class FakeLog(list):
            def error(self, *args: str) -> None:
                self.append(' '.join(args))

        s = ('waiting', 'running')
        jm = JobsManager(O(1, 5), FakeLog())

        def job_status(jid: int) -> str | None:
            return jm.job_status(jid)[0]

        # Start jobs
        # Jobs 2 and 3 are checked to be waiting as soon as they are started, so
        # job 1 does not need to run for long to keep them waiting
        job_id1 = jm.start_job('simple test', 'calibre.srv.jobs', 'sleep_test', args=(0.1,))
        job_id2 = jm.start_job('t2', 'calibre.srv.jobs', 'sleep_test', args=(3,))
        job_id3 = jm.start_job('err test', 'calibre.srv.jobs', 'error_test')

        # Job 1
        job_id = job_id1
        status = jm.job_status(job_id)[0]
        self.assertIn(status, s)
        for jid in (job_id2, job_id3):
            self.assertEqual(job_status(jid), 'waiting')
        while job_status(job_id) in s:
            time.sleep(0.01)
        status, result, tb, was_aborted = jm.job_status(job_id)
        self.assertEqual(status, 'finished')
        self.assertFalse(was_aborted)
        self.assertFalse(tb)
        self.assertEqual(result, 0.1)

        # Job 2
        job_id = job_id2
        while job_status(job_id) == 'waiting':
            time.sleep(0.01)
        self.assertEqual('running', job_status(job_id))
        jm.abort_job(job_id)
        self.assertIn(jm.wait_for_running_job(job_id), (True, None))
        status, result, tb, was_aborted = jm.job_status(job_id)
        self.assertEqual('finished', status)
        self.assertTrue(was_aborted)

        # Job 3
        job_id = job_id3
        while job_status(job_id) == 'waiting':
            time.sleep(0.01)
        self.assertIn(jm.wait_for_running_job(job_id), (True, None))
        status, result, tb, was_aborted = jm.job_status(job_id)
        self.assertEqual(status, 'finished')
        self.assertFalse(was_aborted)
        self.assertTrue(tb)
        self.assertIn('a testing error', tb)
        # A job aborted while waiting is never started, and the jobs after it are
        done: list[int] = []
        job_id4 = jm.start_job('t4', 'calibre.srv.jobs', 'sleep_test', args=(0.5,))
        job_id5 = jm.start_job('t5', 'calibre.srv.jobs', 'sleep_test', args=(0.1,), job_done_callback=lambda job: done.append(job.job_id))
        job_id6 = jm.start_job('t6', 'calibre.srv.jobs', 'sleep_test', args=(0.1,))
        while job_status(job_id4) == 'waiting':
            time.sleep(0.01)
        self.assertEqual(job_status(job_id5), 'waiting')
        self.assertTrue(jm.abort_job(job_id5))
        self.assertIsNone(job_status(job_id5))
        self.assertFalse(jm.abort_job(job_id5))
        while job_status(job_id6) != 'finished':
            time.sleep(0.01)
        self.assertEqual(job_status(job_id4), 'finished')
        self.assertIsNone(job_status(job_id5))
        self.assertEqual(done, [])
        self.assertFalse(jm.cancelled_job_ids)
        jm.start_job('simple test', 'calibre.srv.jobs', 'sleep_test', args=(1.0,))
        jm.shutdown(), jm.wait_for_shutdown(monotonic() + 1)

        # A max_job_time of zero means no limit
        jm = JobsManager(O(1, 0), FakeLog())
        job = SimpleNamespace(done=False, abort_event=Event(), start_time=monotonic() - 1000)
        jm.jobs[0] = job  # type: ignore[assignment]
        jm.update_max_block()
        self.assertIsNone(jm.max_block)
        jm.abort_hanging_jobs()
        self.assertFalse(job.abort_event.is_set())
        jm.max_job_time = 60
        jm.update_max_block()
        self.assertEqual(jm.max_block, 0)
        jm.abort_hanging_jobs()
        self.assertTrue(job.abort_event.is_set())


def find_tests() -> unittest.TestSuite:
    import unittest

    return unittest.defaultTestLoader.loadTestsFromTestCase(LoopTest)
