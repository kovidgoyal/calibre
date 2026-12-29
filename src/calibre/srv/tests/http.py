#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import hashlib
import http.client
import string
import time
from compression import zlib
from io import BytesIO
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Never

from calibre import guess_type
from calibre.srv.tests.base import BaseTest, TestServer, is_ci
from calibre.srv.utils import eintr_retry_call
from calibre.utils.monotonic import monotonic
from calibre.utils.resources import get_path as P

if TYPE_CHECKING:
    from collections.abc import Callable

    from calibre.srv.http_response import RequestData, StaticOutput


class TestHTTP(BaseTest):
    def test_header_parsing(self) -> None:  # {{{
        "Test parsing of HTTP headers"
        from calibre.srv.http_request import HTTPHeaderParser

        def test(name: str, *lines: bytes, **kwargs: str) -> None:
            p = HTTPHeaderParser()
            p.push(*lines)
            self.assertTrue(p.finished)
            self.assertSetEqual(set(p.hdict.items()), {(k.replace('_', '-').title(), v) for k, v in kwargs.items()}, name + ' failed')

        test(
            'Continuation line parsing',
            b'a: one',
            b'b: two',
            b' 2',
            b'\t3',
            b'c:three',
            b'\r\n',
            a='one',
            b='two 2 3',
            c='three',
        )

        test('Non-ascii headers parsing', 'a:mūs\r'.encode(), b'\r\n', a='mūs')

        test(
            'Comma-separated parsing',
            b'Accept-Encoding: one',
            b'accept-Encoding: two',
            b'\r\n',
            accept_encoding='one, two',
        )

        test('Empty values', b'Connection\r\n', b'\r\n', connection='')

        def parse(*lines: bytes) -> None:
            lines = list(lines)
            lines.append(b'\r\n')
            with self.assertRaises(ValueError, msg=str(lines)):
                HTTPHeaderParser().push(*lines)

        parse('Connection:mūs\r\n'.encode('utf-16'))
        parse(b'Connection:a\r\n', b'\r\n')
        parse(b' Connection:a\n')
        parse(b':a\n')

    # }}}

    def test_accept_encoding(self) -> None:  # {{{
        "Test parsing of Accept-Encoding"
        from calibre.srv.http_response import acceptable_encoding

        def test(name: str, val: str, ans: str | None, allowed: set[str] | None = None) -> None:
            if allowed is None:
                allowed = {'gzip'}
            self.ae(acceptable_encoding(val, allowed), ans, name + ' failed')

        test('Empty field', '', None)
        test('Simple', 'gzip', 'gzip')
        test('Case insensitive', 'GZIp', 'gzip')
        test('Multiple', 'gzip, identity', 'gzip')
        test('Priority', '1;q=0.5, 2;q=0.75, 3;q=1.0', '3', {'1', '2', '3'})
        test('Not acceptable', 'gzip;q=0, identity', None)
        test('Not acceptable with spaces', 'gzip; q=0.0', None)
        test('Not acceptable upper case', 'gzip;Q=0', None)
        for q in ('abc', 'nan', '2', '-1', '', '0;x=1'):
            test(f'Invalid q value: {q}', f'gzip;q={q}', None)
        test('q is not the first parameter', 'gzip;x=1;q=0', None)
        test('Wildcard', '*', 'gzip')
        test('Wildcard with other encodings', 'br, *;q=0.1', 'gzip')
        test('Wildcard not acceptable', '*;q=0', None)
        test('Wildcard does not override refusal', 'gzip;q=0, *', None)
        test('Explicit item overrides wildcard refusal', '*;q=0, gzip', 'gzip')

    # }}}

    def test_accept_language(self) -> None:  # {{{
        "Test parsing of Accept-Language"
        from calibre.srv.http_response import preferred_lang

        def test(name: str, val: str, ans: str) -> None:
            self.ae(preferred_lang(val, lambda x: (True, x, None)), ans, name + ' failed')

        test('Empty field', '', 'en')
        test('Simple', 'de', 'de')
        test('Case insensitive', 'Es', 'es')
        test('Multiple', 'fr, es', 'fr')
        test('Priority', 'en;q=0.1, de;q=0.7, fr;q=0.5', 'de')
        test('Not acceptable', 'de;q=0', 'en')
        test('Priority with spaces', 'de; q=0.5, fr', 'fr')
        try:
            self.do_accept_language()
        except Exception:
            # this test is flaky on the Linux CI machines
            time.sleep(3)
            self.do_accept_language()

    def do_accept_language(self) -> None:
        from calibre.utils.localization import get_translator

        def handler(data: RequestData) -> str:
            return data.lang_code + data._('Unknown')

        with TestServer(handler, timeout=1) as server:
            conn = server.connect()

            def test(al: str, q: str) -> None:
                conn.request('GET', '/', headers={'Accept-Language': al})
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                q += get_translator(q)[-1].gettext('Unknown')
                self.ae(r.read(), q.encode('utf-8'))

            test('en', 'en')
            test('eng', 'en')
            test('es', 'es')

    # }}}

    def test_range_parsing(self) -> None:  # {{{
        "Test parsing of Range header"
        from calibre.srv.http_response import get_ranges

        def test(val: str, *args: tuple[int, int, int] | None) -> None:
            pval = get_ranges(val, 100)
            if len(args) == 1 and args[0] is None:
                self.assertIsNone(pval, val)
            else:
                self.assertListEqual([tuple(x) for x in pval], list(args), val)

        test('crap', None)
        test('crap=', None)
        test('crap=1', None)
        test('crap=1-2', None)
        test('bytes=a-2')
        test('bytes=0-99', (0, 99, 100))
        test('bytes=0-0,-1', (0, 0, 1), (99, 99, 1))
        test('bytes=-5', (95, 99, 5))
        test('bytes=95-', (95, 99, 5))
        test('bytes=-200', (0, 99, 100))
        # Only plain decimal digits are allowed
        test('bytes=+1-2')
        test('bytes=1_0-20')
        test('bytes=--5')
        test('bytes=-0')
        test('bytes=5')
        test('bytes=1--5')
        # Values too large for int() are treated as beyond the end
        huge = '9' * 5000
        test(f'bytes={huge}-')
        test(f'bytes=0-{huge}', (0, 99, 100))
        test(f'bytes=-{huge}', (0, 99, 100))
        test('bytes=0-99999999999999999999', (0, 99, 100))
        # Leading zeros are allowed
        test('bytes=' + '0' * 5000 + '5-' + '0' * 5000 + '10', (5, 10, 6))
        test('bytes=-' + '0' * 5000)
        # Non-overlapping ranges keep their order
        test('bytes=50-60,0-9', (50, 60, 11), (0, 9, 10))
        test('bytes=0-25,26-50', (0, 25, 26), (26, 50, 25))
        # Overlapping ranges are coalesced
        test('bytes=0-99,0-99,0-99', (0, 99, 100))
        test('bytes=10-20,15-30,-5,0-1', (0, 1, 2), (10, 30, 21), (95, 99, 5))
        test('bytes=' + ','.join(['0-'] * 50), (0, 99, 100))
        # Too many ranges cause the header to be ignored
        from calibre.srv.http_response import MAX_RANGES

        test('bytes=' + ','.join(f'{i}-{i}' for i in range(MAX_RANGES)), *((i, i, 1) for i in range(MAX_RANGES)))
        test('bytes=' + ','.join(f'{i}-{i}' for i in range(MAX_RANGES + 1)), None)

    # }}}

    def test_http_basic(self) -> None:  # {{{
        "Test basic HTTP protocol conformance"
        try:
            self.do_http_basic()
        except Exception:
            # this test is a little flaky on the windows CI machine.
            time.sleep(3)
            self.do_http_basic()

    def do_http_basic(self) -> None:
        from calibre.srv.errors import HTTPNotFound, HTTPRedirect

        body = 'Requested resource not found'

        def handler(_data: RequestData) -> Never:
            raise HTTPNotFound(body)

        def raw_send(conn: http.client.HTTPConnection, raw: bytes) -> http.client.HTTPResponse:
            conn.send(raw)
            conn._HTTPConnection__state = http.client._CS_REQ_SENT  # type: ignore
            return conn.getresponse()

        base_timeout = 0.5 if is_ci else 0.1

        with TestServer(
            handler,
            timeout=base_timeout,
            max_header_line_size=100.0 / 1024,
            max_request_body_size=100.0 / (1024 * 1024),
        ) as server:
            conn = server.connect()
            r = raw_send(conn, b'hello\n')
            self.ae(r.status, http.client.BAD_REQUEST)
            self.ae(r.read(), b'HTTP requires CRLF line terminators')

            r = raw_send(conn, b'\r\nGET /index.html HTTP/1.1\r\n\r\n')
            self.ae(r.status, http.client.NOT_FOUND), self.ae(r.read(), b'Requested resource not found')

            r = raw_send(conn, b'\r\n\r\nGET /index.html HTTP/1.1\r\n\r\n')
            self.ae(r.status, http.client.BAD_REQUEST)
            self.ae(r.read(), b'Multiple leading empty lines not allowed')

            r = raw_send(conn, b'hello world\r\n')
            self.ae(r.status, http.client.BAD_REQUEST)
            self.ae(r.read(), b'Malformed Request-Line')

            r = raw_send(conn, b'x' * 200)
            self.ae(r.status, http.client.BAD_REQUEST)
            self.ae(r.read(), b'')

            r = raw_send(conn, b'XXX /index.html HTTP/1.1\r\n\r\n')
            self.ae(r.status, http.client.BAD_REQUEST), self.ae(r.read(), b'Unknown HTTP method')

            # Test 404
            conn.request('HEAD', '/moose')
            r = conn.getresponse()
            self.ae(r.status, http.client.NOT_FOUND)
            self.assertIsNotNone(r.getheader('Date', None))
            self.ae(r.getheader('Content-Length'), str(len(body)))
            self.ae(r.getheader('Content-Type'), 'text/plain; charset=UTF-8')
            self.ae(len(r.getheaders()), 3)
            self.ae(r.read(), b'')
            conn.request('GET', '/choose')
            r = conn.getresponse()
            self.ae(r.status, http.client.NOT_FOUND)
            self.ae(r.read(), b'Requested resource not found')

            # Test 500
            server.change_handler(lambda _data: 1 / 0)
            conn = server.connect()
            conn.request('GET', '/test/')
            r = conn.getresponse()
            self.ae(r.status, http.client.INTERNAL_SERVER_ERROR)

            # Test 301
            def handler(_data: RequestData) -> Never:
                raise HTTPRedirect('/somewhere-else')

            server.change_handler(handler)
            conn = server.connect()
            conn.request('GET', '/')
            r = conn.getresponse()
            self.ae(r.status, http.client.MOVED_PERMANENTLY)
            self.ae(r.getheader('Location'), '/somewhere-else')
            self.ae(b'', r.read())

            server.change_handler(lambda data: data.path[0] + data.read().decode('ascii'))
            conn = server.connect(timeout=base_timeout * 5)

            # Test simple GET
            conn.request('GET', '/test/')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'test')

            # Test TRACE
            lines = ['TRACE /xxx HTTP/1.1', 'Test: value', 'Xyz: abc, def', '', '']
            r = raw_send(conn, ('\r\n'.join(lines)).encode('ascii'))
            self.ae(r.status, http.client.OK)
            self.ae(r.read().decode('utf-8'), '\n'.join(lines[:-2]))

            # Test POST with simple body
            conn.request('POST', '/test', 'body')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'testbody')

            def bad_request(raw: bytes, msg: bytes) -> None:
                conn = server.connect()
                r = raw_send(conn, raw)
                self.ae(r.status, http.client.BAD_REQUEST)
                self.assertIn(msg, r.read())

            # Identical Content-Length headers are harmless, conflicting or
            # malformed ones are rejected before the body is read.
            r = raw_send(server.connect(), b'POST /test HTTP/1.1\r\nContent-Length: 4\r\nContent-Length: 4\r\n\r\nbody')
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'testbody')
            bad_request(
                b'POST /test HTTP/1.1\r\nContent-Length: -1\r\n\r\nbody',
                b'Content-Length is not a valid decimal integer',
            )
            bad_request(
                b'POST /test HTTP/1.1\r\nContent-Length: abc\r\n\r\nbody',
                b'Content-Length is not a valid decimal integer',
            )
            bad_request(
                b'POST /test HTTP/1.1\r\nContent-Length: 4\r\nContent-Length: 5\r\n\r\nbodyx',
                b'Conflicting Content-Length headers',
            )
            bad_request(
                b'POST /test HTTP/1.1\r\nTransfer-Encoding: chunked\r\nContent-Length: 200\r\n\r\n4\r\nbody\r\n0\r\n\r\n',
                b'Cannot specify both Transfer-Encoding and Content-Length',
            )

            # Test POST with chunked transfer encoding
            conn.request('POST', '/test', headers={'Transfer-Encoding': 'chunked'})
            conn.send(b'4\r\nbody\r\na\r\n1234567890\r\n0\r\n\r\n')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.read(), b'testbody1234567890')

            conn.request('GET', '/test' + ('a' * 200))
            r = conn.getresponse()
            self.ae(r.status, http.client.BAD_REQUEST)

            conn = server.connect()
            conn.request('GET', '/test', ('a' * 200))
            r = conn.getresponse()
            self.ae(r.status, http.client.REQUEST_ENTITY_TOO_LARGE)

            conn = server.connect()
            conn.request('POST', '/test', headers={'Transfer-Encoding': 'chunked'})
            conn.send(b'x\r\nbody\r\n0\r\n\r\n')
            r = conn.getresponse()
            self.ae(r.status, http.client.BAD_REQUEST)
            self.assertIn(b'not a valid chunk size', r.read())

            conn.request('POST', '/test', headers={'Transfer-Encoding': 'chunked'})
            conn.send(b'4\r\nbody\r\n200\r\n\r\n')
            r = conn.getresponse()
            self.ae(r.status, http.client.REQUEST_ENTITY_TOO_LARGE)
            conn.request('POST', '/test', body='a' * 200)
            r = conn.getresponse()
            self.ae(r.status, http.client.REQUEST_ENTITY_TOO_LARGE)

            # Chunk sizes must be plain hex digits, in particular negative
            # sizes must not bypass the max request body size check
            for bad_size in (b'-1', b'-200', b'+4', b'0x4', b'0_4', b' -0'):
                conn = server.connect()
                conn.request('POST', '/test', headers={'Transfer-Encoding': 'chunked'})
                conn.send(b'4\r\nbody\r\n' + bad_size + b'\r\n' + b'a' * 200 + b'\r\n0\r\n\r\n')
                r = conn.getresponse()
                self.ae(r.status, http.client.BAD_REQUEST, bad_size)
                self.assertIn(b'not a valid chunk size', r.read())

            conn = server.connect()
            conn.request('POST', '/test', headers={'Transfer-Encoding': 'chunked'})
            conn.send(b'3\r\nbody\r\n0\r\n\r\n')
            r = conn.getresponse()
            self.ae(r.status, http.client.BAD_REQUEST), self.ae(r.read(), b'Chunk does not have trailing CRLF')

            conn = server.connect(timeout=base_timeout * 5)
            conn.request('POST', '/test', headers={'Transfer-Encoding': 'chunked'})
            conn.send(b'30\r\nbody\r\n0\r\n\r\n')
            r = conn.getresponse()
            self.ae(r.status, http.client.REQUEST_TIMEOUT)
            self.assertIn(b'', r.read())

            conn = server.connect()

            # Test closing
            server.loop.opts.timeout = 10  # ensure socket is not closed because of timeout

            def assert_no_active_connections() -> None:
                server.loop.wakeup()
                num = 10
                while num and server.loop.num_active_connections != 0:
                    time.sleep(0.01)
                    num -= 1
                self.ae(server.loop.num_active_connections, 0)

            conn.request('GET', '/close', headers={'Connection': 'Close, Upgrade'})
            r = conn.getresponse()
            self.ae(r.status, 200), self.ae(r.read(), b'close')
            assert_no_active_connections()
            self.assertIsNone(conn.sock)

            conn = server.connect()
            r = raw_send(conn, b'GET /close HTTP/1.0\r\nConnection: keep-alive, close\r\n\r\n')
            self.ae(r.status, 200), self.ae(r.read(), b'close')
            self.assertIsNone(r.getheader('Connection'))
            assert_no_active_connections()
            conn.close()

            conn = server.connect()
            r = raw_send(conn, b'GET /keep-alive HTTP/1.0\r\nConnection: keep-alive, upgrade\r\n\r\n')
            self.ae(r.status, 200), self.ae(r.read(), b'keep-alive')
            self.ae(r.getheader('Connection'), 'Keep-Alive')
            self.assertIsNotNone(conn.sock)
            conn.close()

            # Test timeout
            server.loop.opts.timeout = 0.1
            conn = server.connect(timeout=1)
            conn.request('GET', '/something')
            r = conn.getresponse()
            self.ae(r.status, 200), self.ae(r.read(), b'something')
            self.assertIn(b'Request Timeout', eintr_retry_call(conn.sock.recv, 500))

    # }}}

    def test_http_response(self) -> None:  # {{{
        "Test HTTP protocol responses"
        from calibre.srv.http_response import parse_multipart_byterange

        def handler(conn: RequestData) -> StaticOutput:
            return conn.generate_static_output('test', lambda: ''.join(conn.path))

        with (
            NamedTemporaryFile(suffix='test.epub') as f,
            open(P('localization/locales.zip'), 'rb') as lf,
            TestServer(handler, timeout=1, compress_min_size=0) as server,
        ):
            fdata = (string.ascii_letters * 100).encode('ascii')
            f.write(fdata), f.seek(0)

            # Test ETag
            conn = server.connect()
            conn.request('GET', '/an_etagged_path')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK), self.ae(r.read(), b'an_etagged_path')
            etag = r.getheader('ETag')
            self.ae(etag, '"{}"'.format(hashlib.sha1(b'an_etagged_path').hexdigest()))
            conn.request('GET', '/an_etagged_path', headers={'If-None-Match': etag})
            r = conn.getresponse()
            self.ae(r.status, http.client.NOT_MODIFIED)
            self.ae(r.read(), b'')
            for val in (f'W/{etag}', f'"x", W/{etag}'):
                conn.request('GET', '/an_etagged_path', headers={'If-None-Match': val})
                r = conn.getresponse()
                self.ae(r.status, http.client.NOT_MODIFIED, val)
                self.ae(r.read(), b'')

            # Test that a 304 has the headers that affect caching
            cache_headers = {'Cache-Control': 'max-age=10', 'Content-Location': '/x', 'Expires': 'never', 'Vary': 'Accept'}

            def with_cache_headers(make_output: Callable[[RequestData], object]) -> Callable[[RequestData], object]:
                def handler(data: RequestData) -> object:
                    for k, v in cache_headers.items():
                        data.outheaders[k] = v
                    return make_output(data)

                return handler

            for make_output in (
                lambda data: data.generate_static_output('cached', lambda: 'cached'),
                lambda data: data.etagged_dynamic_response('cached', lambda: 'cached'),
            ):
                server.change_handler(with_cache_headers(make_output))
                conn = server.connect()
                conn.request('GET', '/cached')
                r = conn.getresponse()
                self.ae(r.status, http.client.OK), r.read()
                conn.request('GET', '/cached', headers={'If-None-Match': r.getheader('ETag')})
                r = conn.getresponse()
                self.ae(r.status, http.client.NOT_MODIFIED), r.read()
                self.ae({k: r.getheader(k) for k in cache_headers}, cache_headers | {'Vary': 'Accept, Accept-Encoding'})

            # Test gzip
            raw = b'a' * 20000
            server.change_handler(lambda _conn: raw)
            conn = server.connect()
            conn.request('GET', '/an_etagged_path', headers={'Accept-Encoding': 'gzip'})
            r = conn.getresponse()
            self.ae(str(len(raw)), r.getheader('Calibre-Uncompressed-Length'))
            self.ae(r.status, http.client.OK), self.ae(zlib.decompress(r.read(), 16 + zlib.MAX_WBITS), raw)
            # Ranges are of the uncompressed data, which is sent as is
            server.change_handler(lambda conn: conn.generate_static_output('ranged', lambda: raw))
            conn = server.connect()
            conn.request('GET', '/an_etagged_path', headers={'Accept-Encoding': 'gzip', 'Range': 'bytes=0-9'})
            r = conn.getresponse()
            self.ae(r.status, http.client.PARTIAL_CONTENT)
            self.assertIsNone(r.getheader('Transfer-Encoding'))
            self.assertIsNone(r.getheader('Content-Encoding'))
            self.ae(r.read(), raw[:10])
            # The strong ETag of the uncompressed form can be used to resume it
            etag = r.getheader('ETag')
            conn.request('GET', '/an_etagged_path', headers={'Accept-Encoding': 'gzip', 'Range': 'bytes=10-19', 'If-Range': etag})
            r = conn.getresponse()
            self.ae(r.status, http.client.PARTIAL_CONTENT), self.ae(r.read(), raw[10:20])
            self.ae(r.getheader('ETag'), etag)

            # The compressed form of a response must not have the same strong ETag as the uncompressed form
            for make_output in (
                lambda data: data.generate_static_output('gzipped', lambda: raw),
                lambda data: data.etagged_dynamic_response('gzipped', lambda: raw),
            ):
                server.change_handler(make_output)
                conn = server.connect()
                conn.request('GET', '/gzipped')
                r = conn.getresponse()
                etag = r.getheader('ETag')
                self.assertFalse(etag.startswith('W/'), etag), r.read()
                conn.request('GET', '/gzipped', headers={'Accept-Encoding': 'gzip'})
                r = conn.getresponse()
                self.ae(r.getheader('ETag'), f'W/{etag}'), r.read()
                for val in (etag, f'W/{etag}'):
                    conn.request('GET', '/gzipped', headers={'If-None-Match': val, 'Accept-Encoding': 'gzip' if val != etag else ''})
                    r = conn.getresponse()
                    self.ae(r.status, http.client.NOT_MODIFIED), r.read()
                    self.ae(r.getheader('ETag'), val)

            # Responses that can be compressed vary with Accept-Encoding, however they are sent
            def with_vary(data: RequestData) -> object:
                data.outheaders['Vary'] = 'Accept'
                return data.generate_static_output('vary', lambda: raw)

            for handler_for_vary, vary in (
                (with_vary, 'Accept, Accept-Encoding'),
                (lambda data: data.etagged_dynamic_response('vary', lambda: raw), 'Accept-Encoding'),
            ):
                server.change_handler(handler_for_vary)
                conn = server.connect()
                for headers in ({}, {'Accept-Encoding': 'gzip'}, {'Range': 'bytes=0-9'}):
                    conn.request('GET', '/vary', headers=headers)
                    r = conn.getresponse()
                    self.ae(r.getheader('Vary'), vary, headers), r.read()
                    conn.request('GET', '/vary', headers=headers | {'If-None-Match': r.getheader('ETag')})
                    r = conn.getresponse()
                    self.ae(r.status, http.client.NOT_MODIFIED), r.read()
                    self.ae(r.getheader('Vary'), vary, headers)

            # Responses that are never compressed do not
            def image(data: RequestData) -> object:
                data.outheaders['Content-Type'] = 'image/png'
                return data.generate_static_output('image', lambda: raw)

            server.change_handler(image)
            conn = server.connect()
            conn.request('GET', '/image', headers={'Accept-Encoding': 'gzip'})
            r = conn.getresponse()
            self.assertIsNone(r.getheader('Vary')), r.read()

            server.change_handler(lambda _conn: raw)
            # HTTP/1.0 has no chunked transfer encoding, so no gzip
            conn = server.connect()
            conn.send(b'GET /an_etagged_path HTTP/1.0\r\nAccept-Encoding: gzip\r\n\r\n')
            conn._HTTPConnection__state = http.client._CS_REQ_SENT  # type: ignore
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.assertIsNone(r.getheader('Content-Encoding'))
            self.assertIsNone(r.getheader('Transfer-Encoding'))
            self.ae(r.getheader('Content-Length'), str(len(raw)))
            self.ae(r.read(), raw)
            conn.close()

            # Test generated output, which has no known length
            server.change_handler(lambda _conn: (x for x in (b'gen', b'erated')))
            conn = server.connect()
            conn.request('GET', '/an_etagged_path', headers={'Accept-Encoding': 'gzip'})
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.ae(r.getheader('Transfer-Encoding'), 'chunked')
            self.ae(r.read(), b'generated')

            # Test dynamic etagged content
            num_calls = [0]

            def edfunc() -> bytes:
                num_calls[0] += 1
                return b'data'

            server.change_handler(lambda conn: conn.etagged_dynamic_response('xxx', edfunc))
            conn = server.connect()
            conn.request('GET', '/an_etagged_path')
            r = conn.getresponse()
            self.ae(r.status, http.client.OK), self.ae(r.read(), b'data')
            etag = r.getheader('ETag')
            self.ae(etag, '"xxx"')
            self.ae(r.getheader('Content-Length'), '4')
            # Range requests are not supported for dynamic output
            self.assertIsNone(r.getheader('Accept-Ranges'))
            conn.request('GET', '/an_etagged_path', headers={'If-None-Match': etag})
            r = conn.getresponse()
            self.ae(r.status, http.client.NOT_MODIFIED)
            self.ae(r.read(), b'')
            self.ae(num_calls[0], 1)

            # Test getting a filesystem file
            for use_sendfile in (True, False):
                server.change_handler(lambda _conn: f)
                server.loop.opts.use_sendfile = use_sendfile
                conn = server.connect()
                conn.request('GET', '/test')
                r = conn.getresponse()
                etag = str(r.getheader('ETag'))
                self.assertTrue(etag)
                self.ae(r.getheader('Content-Type'), guess_type(f.name)[0])
                self.ae(str(r.getheader('Accept-Ranges')), 'bytes')
                self.ae(int(r.getheader('Content-Length')), len(fdata))
                self.ae(r.status, http.client.OK), self.ae(r.read(), fdata)

                conn.request('GET', '/test', headers={'Range': 'bytes=2-25'})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT)
                self.ae(str(r.getheader('Accept-Ranges')), 'bytes')
                self.ae(str(r.getheader('Content-Range')), f'bytes 2-25/{len(fdata)}')
                self.ae(int(r.getheader('Content-Length')), 24)
                self.ae(r.read(), fdata[2:26])

                conn.request('GET', '/test', headers={'Range': 'bytes=100000-'})
                r = conn.getresponse()
                self.ae(r.status, http.client.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.ae(str(r.getheader('Content-Range')), f'bytes */{len(fdata)}')
                self.ae(r.read(), b'')

                conn.request('GET', '/test', headers={'Range': 'bytes=25-50', 'If-Range': etag})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT), self.ae(r.read(), fdata[25:51])
                self.ae(int(r.getheader('Content-Length')), 26)

                conn.request('GET', '/test', headers={'Range': 'bytes=0-1000000'})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT), self.ae(r.read(), fdata)

                conn.request('GET', '/test', headers={'Range': 'bytes=25-50', 'If-Range': '"nomatch"'})
                r = conn.getresponse()
                self.ae(r.status, http.client.OK), self.ae(r.read(), fdata)
                self.assertFalse(r.getheader('Content-Range'))
                self.ae(int(r.getheader('Content-Length')), len(fdata))

                # A numeric range beyond Python's integer digit limit must not
                # turn an otherwise valid request into a server error.
                conn.request('GET', '/test', headers={'Range': 'bytes=0-0,' + '9' * 5000 + '-'})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT)
                self.ae(r.read(), fdata[:1])
                conn.request('GET', '/test', headers={'Range': 'bytes=0-' + '9' * 5000})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT)
                self.ae(r.read(), fdata)

                conn.request('GET', '/test', headers={'Range': 'bytes=0-25,26-50'})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT)
                clen = int(r.getheader('Content-Length'))
                data = r.read()
                self.ae(clen, len(data))
                buf = BytesIO(data)
                self.ae(parse_multipart_byterange(buf, r.getheader('Content-Type')), [(0, fdata[:26]), (26, fdata[26:51])])

                # Overlapping ranges must not amplify the response size
                conn.request('GET', '/test', headers={'Range': 'bytes=' + ','.join(['0-'] * 50)})
                r = conn.getresponse()
                self.ae(r.status, http.client.PARTIAL_CONTENT)
                self.ae(str(r.getheader('Content-Range')), f'bytes 0-{len(fdata) - 1}/{len(fdata)}')
                self.ae(r.read(), fdata)

                # Too many ranges cause the Range header to be ignored
                conn.request('GET', '/test', headers={'Range': 'bytes=' + ','.join(f'{i}-{i}' for i in range(500))})
                r = conn.getresponse()
                self.ae(r.status, http.client.OK), self.ae(r.read(), fdata)
                self.assertFalse(r.getheader('Content-Range'))

                # Test sending of larger file
                start_time = monotonic()
                lf.seek(0)
                data = lf.read()
                server.change_handler(lambda _conn: lf)
                conn = server.connect(timeout=1)
                conn.request('GET', '/test')
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                rdata = r.read()
                self.ae(len(data), len(rdata))
                self.ae(hashlib.sha1(data).hexdigest(), hashlib.sha1(rdata).hexdigest())
                self.ae(data, rdata)
                time_taken = monotonic() - start_time
                self.assertLess(time_taken, 1, 'Large file transfer took too long')

    # }}}

    def test_static_generation(self) -> None:  # {{{
        "Test static generation"
        nums = list(map(str, range(10)))

        def handler(conn: RequestData) -> StaticOutput:
            return conn.generate_static_output('test', nums.pop)

        with TestServer(handler) as server:
            conn = server.connect()
            conn.request('GET', '/an_etagged_path')
            r = conn.getresponse()
            data = r.read()
            for _ in range(5):
                conn.request('GET', '/an_etagged_path')
                r = conn.getresponse()
                self.assertEqual(data, r.read())

    # }}}
