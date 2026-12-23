#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import http.client
import json
import os
import time
import zipfile
from compression import zlib
from io import BytesIO
from typing import TYPE_CHECKING

from lxml.html import fromstring as html_fromstring

from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.epub import get_metadata
from calibre.ebooks.metadata.opf2 import OPF
from calibre.ptempfile import TemporaryDirectory
from calibre.srv.tests.base import LibraryBaseTest
from calibre.utils.imghdr import identify
from calibre.utils.resources import get_image_path as I
from calibre.utils.resources import get_path as P
from calibre.utils.shared_file import share_open
from polyglot.binary import as_base64_bytes, from_hex_unicode

if TYPE_CHECKING:
    from http.client import HTTPResponse

    from qt.core import QImage


def run_generated_cover_checks() -> list[str]:
    # Runs in a worker process, see ContentTest.test_generated_cover()
    import unittest

    from calibre.gui2 import ensure_app, load_builtin_fonts
    from calibre.utils.run_tests import init_env

    init_env()
    # The QApplication must be created in the main thread, not in the server
    # thread that generates the cover
    ensure_app(), load_builtin_fonts()
    result = unittest.TestResult()
    ContentTest('generated_cover_checks').run(result)
    return [tb for test, tb in result.errors + result.failures]


class ContentTest(LibraryBaseTest):
    def test_static(self) -> None:  # {{{
        "Test serving of static content"
        with self.create_server() as server:
            conn = server.connect()

            def missing(url: str, body: bytes = b'') -> None:
                conn.request('GET', url)
                r = conn.getresponse()
                self.ae(r.status, http.client.NOT_FOUND)
                self.ae(r.read(), body)

            for prefix in ('static', 'icon'):
                missing(f'/{prefix}/missing.xxx')
                missing(f'/{prefix}/../out.html', b'Naughty, naughty!')
                missing(f'/{prefix}/C:/out.html', b'Naughty, naughty!')

            def test_response(r: HTTPResponse) -> None:
                self.assertIn('max-age=', r.getheader('Cache-Control'))
                self.assertIn('public', r.getheader('Cache-Control'))
                self.assertIsNotNone(r.getheader('Expires'))
                self.assertIsNotNone(r.getheader('ETag'))
                self.assertIsNotNone(r.getheader('Content-Type'))

            def test(src: str, url: str, sz: int | None = None) -> None:
                raw = P(src, data=True)
                conn.request('GET', url)
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                data = r.read()
                if sz is None:
                    self.ae(data, raw)
                else:
                    self.ae(sz, identify(data)[1])
                test_response(r)
                conn.request('GET', url, headers={'If-None-Match': r.getheader('ETag')})
                r = conn.getresponse()
                self.ae(r.status, http.client.NOT_MODIFIED)
                self.ae(b'', r.read())

            test('content-server/empty.html', '/static/empty.html')
            test('images/favicon-512.png', '/favicon.png')
            test('images/lt.png', '/icon/lt.png?sz=full')
            test('images/lt.png', '/icon/lt.png', sz=48)
            test('images/lt.png', '/icon/lt.png?sz=16', sz=16)

    # }}}

    def test_mobile_navigation(self) -> None:  # {{{
        with self.create_server() as server:
            conn = server.connect()

            def navigation(url: str) -> dict[str, str]:
                conn.request('GET', url)
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                nav = html_fromstring(r.read()).find_class('navigation')[0]
                return {a.text: a.get('href') for a in nav.iter('a')}

            # A single book left after this page
            links = navigation('/mobile?num=2')
            self.ae(set(links), {'Next', 'Last'})
            self.ae(set(navigation(links['Next'])), {'First', 'Previous'})
            self.ae(navigation('/mobile?num=3'), {})

    # }}}

    def test_generated_cover(self) -> None:
        "Test serving of auto generated covers"
        # Generating covers needs a QApplication, which tests must not create
        # in the test process, so run the checks in a worker process
        from calibre.utils.ipc.simple_worker import fork_job

        errors = fork_job('calibre.srv.tests.content', 'run_generated_cover_checks', no_output=True)['result']
        if errors:
            self.fail('\n'.join(errors))

    def generated_cover_checks(self) -> None:
        with self.create_server() as server:
            conn = server.connect()
            conn.request('GET', '/get/cover/3')  # book 3 has no cover
            r = conn.getresponse()
            data = r.read()
            self.ae(r.status, http.client.OK)
            self.ae(r.getheader('Content-Type'), 'image/jpeg')
            self.ae(identify(data)[0], 'jpeg')
            # Generated covers depend on preferences, so are not immutable
            conn.request('GET', '/get/thumb/3?sz=100&v=1')
            r = conn.getresponse()
            r.read()
            self.ae(r.status, http.client.OK)
            self.assertIsNone(r.getheader('Cache-Control'))

    def test_get(self) -> None:  # {{{
        "Test /get"
        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            conn = server.connect()

            def get(what: str, book_id: int | str, library_id: str | None = None, q: str = '') -> tuple[HTTPResponse, bytes]:
                q = ('?' + q) if q else q
                conn.request('GET', f'/get/{what}/{book_id}' + (('/' + library_id) if library_id else '') + q)
                r = conn.getresponse()
                return r, r.read()

            # Test various invalid parameters
            def bad(*args: str | int) -> None:
                r, data = get(*args)
                self.ae(r.status, http.client.NOT_FOUND)

            bad('xxx', 1)
            bad('fmt1', 10)
            bad('fmt1', 1, 'zzzz')
            bad('fmt1', 'xx')

            # Test simple fetching of format without metadata update
            r, data = get('fmt1', 1, db.server_library_id)
            self.ae(data, db.format(1, 'fmt1'))
            self.assertIsNotNone(r.getheader('Content-Disposition'))
            self.ae(r.getheader('Used-Cache'), 'no')
            r, data = get('fmt1', 1)
            self.ae(data, db.format(1, 'fmt1'))
            self.ae(r.getheader('Used-Cache'), 'yes')
            # A User-Agent that is not valid UTF-8 must not cause a server error
            conn.request('GET', f'/legacy/get/fmt1/1/{db.server_library_id}', headers={'User-Agent': b'Kindle/3\xff'})
            r = conn.getresponse()
            self.ae(r.status, http.client.OK), self.ae(r.read(), db.format(1, 'fmt1'))

            db.add_format(1, 'KEPUB', BytesIO(P('quick_start/eng.epub', data=True)), run_hooks=False)
            kobo4 = (
                'Mozilla/5.0 (Linux; U; Android 2.0; en-us;) AppleWebKit/538.1 (KHTML, like Gecko) Version/4.0 Mobile Safari/538.1 (Kobo Touch 0388/4.38.23852)'
            )
            desktop = 'Mozilla/5.0 (X11; Linux armv7l) AppleWebKit/537.36 (KHTML, like Gecko) QtWebEngine/6.5.2 Chrome/108.0.5359.220 Safari/537.36'
            kobo6 = desktop + ' (eReader/0390/6.1.286258)'
            for ua, fmt, ext in (
                (kobo4, 'kepub', '.kepub.epub'),
                (kobo6, 'kepub', '.kepub.epub'),
                (desktop, 'kepub', '.kepub'),
                (kobo4, 'epub', '.epub'),
                (kobo6, 'epub', '.epub'),
            ):
                conn.request('GET', f'/get/{fmt}/1', headers={'User-Agent': ua})
                r = conn.getresponse()
                r.read()
                self.ae(r.status, http.client.OK)
                filename, encoded_filename = r.getheader('Content-Disposition').split('; ')[1:]
                self.assertTrue(filename.endswith(f'_1{ext}"'), filename)
                self.assertTrue(encoded_filename.endswith(f'_1{ext}'), encoded_filename)
                for url in ('/mobile', f'/legacy/book/1/{db.server_library_id}'):
                    conn.request('GET', url, headers={'User-Agent': ua})
                    r = conn.getresponse()
                    self.ae(r.status, http.client.OK)
                    html = r.read().decode()
                    self.assertIn(f'_1{ext}"', html)
                    if url.startswith('/legacy/book/'):
                        # Browsers prefer the download attribute to Content-Disposition
                        self.assertIn(f'download="{db.field_for("title", 1)}{ext}"', html)
            db.remove_formats({1: ('KEPUB',)})

            # Test that scriptable formats served inline are sandboxed
            db.add_format(1, 'HTML', BytesIO(b'<script>alert(1)</script>'), run_hooks=False)
            for q in ('', 'content_disposition=inline'):
                r, data = get('html', 1, q=q)
                self.ae(r.status, http.client.OK)
                self.assertTrue(r.getheader('Content-Type').startswith('text/html'))
                self.ae(r.getheader('Content-Security-Policy'), 'sandbox allow-scripts allow-downloads')
                self.ae(r.getheader('X-Content-Type-Options'), 'nosniff')
            db.add_format(1, 'TXT', BytesIO(b'<script>alert(1)</script>'), run_hooks=False)
            r, data = get('txt', 1, q='content_disposition=inline')
            self.ae(r.status, http.client.OK)
            self.assertIsNone(r.getheader('Content-Security-Policy'))
            db.remove_formats({1: ('HTML', 'TXT')})

            # Test fetching of format with metadata update
            raw = P('quick_start/eng.epub', data=True)
            r, data = get('epub', 1)
            self.ae(r.status, http.client.OK)
            etag = r.getheader('ETag')
            self.assertIsNotNone(etag)
            self.ae(r.getheader('Used-Cache'), 'no')
            self.assertTrue(data.startswith(b'PK'))
            self.assertGreaterEqual(len(data), len(raw))
            db.set_field('title', {1: 'changed'})
            r, data = get('epub', 1)
            self.assertNotEqual(r.getheader('ETag'), etag)
            etag = r.getheader('ETag')
            self.ae(r.getheader('Used-Cache'), 'no')
            mi = get_metadata(BytesIO(data), extract_cover=False)
            self.ae(mi.title, 'changed')
            r, data = get('epub', 1)
            self.ae(r.getheader('Used-Cache'), 'yes')

            # Test plugboards
            import calibre.library.save_to_disk as c

            orig, c.DEBUG = c.DEBUG, False
            try:
                db.set_pref('plugboards', {'epub': {'content_server': [['changed, {title}', 'title']]}})
                # this is needed as the cache is not invalidated for plugboard changes
                db.set_field('title', {1: 'again'})
                r, data = get('epub', 1)
                self.assertNotEqual(r.getheader('ETag'), etag)
                etag = r.getheader('ETag')
                self.ae(r.getheader('Used-Cache'), 'no')
                mi = get_metadata(BytesIO(data), extract_cover=False)
                self.ae(mi.title, 'changed, again')
            finally:
                c.DEBUG = orig

            # Test the serving of covers
            def change_cover(count: int, book_id: int = 2) -> None:
                cpath = db.format_abspath(book_id, '__COVER_INTERNAL__')
                db.set_cover({2: I('lt.png', data=True)})
                t = time.time() + 1 + count
                # Ensure mtime changes, needed on OS X where HFS+ has a 1s
                # mtime resolution
                os.utime(cpath, (t, t))

            r, data = get('cover', 1)
            self.ae(r.status, http.client.OK)
            self.ae(data, db.cover(1))
            self.ae(r.getheader('Used-Cache'), 'no')
            self.ae(r.getheader('Content-Type'), 'image/jpeg')
            r, data = get('cover', 1)
            self.ae(r.status, http.client.OK)
            self.ae(data, db.cover(1))
            self.ae(r.getheader('Used-Cache'), 'yes')
            r, data = get('thumb', 1)
            self.ae(r.status, http.client.OK)
            self.ae(identify(data), ('jpeg', 60, 60))
            self.ae(r.getheader('Used-Cache'), 'no')
            r, data = get('thumb', 1)
            self.ae(r.status, http.client.OK)
            self.ae(r.getheader('Used-Cache'), 'yes')
            r, data = get('thumb', 1, q='sz=100')
            self.ae(r.status, http.client.OK)
            self.ae(identify(data), ('jpeg', 100, 100))
            self.ae(r.getheader('Used-Cache'), 'no')
            r, data = get('thumb', 1, q='sz=100x100')
            self.ae(r.status, http.client.OK)
            self.ae(r.getheader('Used-Cache'), 'yes')
            # fill scales the cover to cover the box rather than fit inside it
            r, data = get('thumb', 1, q='sz=50x100')
            self.ae(r.status, http.client.OK)
            self.ae(identify(data), ('jpeg', 50, 50))
            r, data = get('thumb', 1, q='sz=50x100&fill=1')
            self.ae(r.status, http.client.OK)
            self.ae(identify(data), ('jpeg', 100, 100))
            self.ae(r.getheader('Used-Cache'), 'no')
            r, data = get('thumb', 1, q='sz=50x100&fill=1')
            self.ae(r.getheader('Used-Cache'), 'yes')
            from calibre.srv.content import fill_box

            self.ae(fill_box(600, 200, 60, 100), (300, 100))
            self.ae(fill_box(100, 600, 60, 100), (60, 360))
            self.ae(fill_box(50, 70, 60, 100), (50, 70))
            change_cover(1, 1)
            r, data = get('thumb', 1, q='sz=100')
            self.ae(r.status, http.client.OK)
            self.ae(identify(data), ('jpeg', 100, 100))
            self.ae(r.getheader('Used-Cache'), 'no')

            # Test file sharing in cache
            r, data = get('cover', 2)
            self.ae(r.status, http.client.OK)
            self.ae(data, db.cover(2))
            self.ae(r.getheader('Used-Cache'), 'no')
            path = from_hex_unicode(r.getheader('Tempfile'))
            f, fdata = share_open(path, 'rb'), data
            # Now force an update
            change_cover(1)
            r, data = get('cover', 2)
            self.ae(r.status, http.client.OK)
            self.ae(data, db.cover(2))
            self.ae(r.getheader('Used-Cache'), 'no')
            path = from_hex_unicode(r.getheader('Tempfile'))
            f2, f2data = share_open(path, 'rb'), data
            # Do it again
            change_cover(2)
            r, data = get('cover', 2)
            self.ae(r.status, http.client.OK)
            self.ae(data, db.cover(2))
            self.ae(r.getheader('Used-Cache'), 'no')
            self.ae(f.read(), fdata)
            self.ae(f2.read(), f2data)

            # Test serving of metadata as opf
            r, data = get('opf', 1)
            self.ae(r.status, http.client.OK)
            self.ae(r.getheader('Content-Type'), 'application/oebps-package+xml; charset=UTF-8')
            self.assertIsNotNone(r.getheader('Last-Modified'))
            opf = OPF(BytesIO(data), populate_spine=False, try_to_guess_cover=False)
            self.ae(db.field_for('title', 1), opf.title)
            self.ae(db.field_for('authors', 1), tuple(opf.authors))
            conn.request('GET', '/get/opf/1', headers={'Accept-Encoding': 'gzip'})
            r = conn.getresponse()
            self.ae(r.status, http.client.OK), self.ae(r.getheader('Content-Encoding'), 'gzip')
            raw = r.read()
            self.ae(zlib.decompress(raw, 16 + zlib.MAX_WBITS), data)

            # Test serving metadata as json
            r, data = get('json', 1)
            self.ae(r.status, http.client.OK)
            self.ae(db.field_for('title', 1), json.loads(data)['title'])
            conn.request('GET', '/get/json/1', headers={'Accept-Encoding': 'gzip'})
            r = conn.getresponse()
            self.ae(r.status, http.client.OK), self.ae(r.getheader('Content-Encoding'), 'gzip')
            raw = r.read()

            # The pages field is filled in asynchronously by the background
            # page counting thread, so it can change between requests
            def without_pages(x: bytes) -> dict[str, object]:
                ans = json.loads(x)
                ans.pop('pages', None)
                return ans

            self.ae(without_pages(zlib.decompress(raw, 16 + zlib.MAX_WBITS)), without_pages(data))

    # }}}

    def test_thumbnail_disk_cache(self) -> None:  # {{{
        "Test the cache of thumbnails that is kept across server restarts"
        from unittest.mock import patch

        from calibre.srv import content, thumbnail_cache
        from calibre.srv.content import IMMUTABLE_CACHE_CONTROL
        from calibre.srv.thumbnail_cache import ThumbnailDiskCache
        from calibre.utils.config_base import tweaks

        with self.create_server() as server, TemporaryDirectory() as tdir:
            ctx = server.handler.router.ctx
            db = ctx.library_broker.get(None)
            conn = server.connect()
            errors: list[str] = []

            def use_cache(location: str) -> None:
                # No automatic pruning, which would run in another thread
                ctx.thumbnail_cache = ThumbnailDiskCache(location, log=lambda *a: errors.append(' '.join(map(str, a))), auto_prune=False)

            def get(q: str = 'sz=100', what: str = 'thumb') -> tuple[HTTPResponse, bytes]:
                conn.request('GET', f'/get/{what}/1?{q}')
                r = conn.getresponse()
                data = r.read()
                self.ae(r.status, http.client.OK)
                return r, data

            scaled: list[bool] = []
            scale_image = content.scale_image

            def counting_scale_image(data: QImage | bytes, width: float, height: float, compression_quality: int) -> tuple[int, int, bytes]:
                scaled.append(True)
                return scale_image(data, width=width, height=height, compression_quality=compression_quality)

            def used_cache(q: str = 'sz=100') -> str | None:
                del scaled[:]
                r, data = get(q)
                self.ae(identify(data)[0], 'jpeg')
                ans = r.getheader('Used-Cache')
                self.ae(bool(scaled), ans == 'no')
                return ans

            with patch.object(content, 'scale_image', counting_scale_image):
                use_cache(tdir)
                r, data = get()
                self.ae(r.getheader('Used-Cache'), 'no')
                self.ae(identify(data), ('jpeg', 100, 100))
                path = from_hex_unicode(r.getheader('Tempfile'))
                self.assertTrue(path.startswith(tdir))
                self.ae(used_cache(), 'yes')
                self.assertIsNone(r.getheader('Cache-Control'))
                # Kept across restarts
                use_cache(tdir)
                r, cached = get()
                self.ae((r.getheader('Used-Cache'), cached), ('yes', data))
                # A truncated entry, from a power loss before it was flushed, is not used
                with open(path, 'r+b') as f:
                    f.truncate(len(data) // 2)
                self.ae(used_cache(), 'no')
                self.ae(used_cache(), 'yes')
                # A failed write leaves nothing behind and the thumbnail is still served
                with patch.object(thumbnail_cache, 'atomic_rename', side_effect=OSError('test')):
                    self.ae(used_cache('sz=90'), 'no')
                self.ae([f for f in os.listdir(os.path.dirname(path)) if f.startswith('_')], [])
                errors.clear()

                # Entries are not used once their inputs change
                self.ae(used_cache('sz=100&fill=1'), 'no')
                q = tweaks['content_server_thumbnail_compression_quality']
                tweaks['content_server_thumbnail_compression_quality'] = q - 10
                try:
                    self.ae(used_cache(), 'no')
                finally:
                    tweaks['content_server_thumbnail_compression_quality'] = q
                self.ae(used_cache(), 'yes')
                cpath = db.format_abspath(1, '__COVER_INTERNAL__')
                t = os.path.getmtime(cpath) - 10
                os.utime(cpath, (t, t))
                self.ae(used_cache(), 'no')
                # The cover may change without its mtime changing on filesystems with a coarse mtime resolution
                db.set_field('title', {1: 'changed title'})
                self.ae(used_cache(), 'no')

                # Versioned URLs of covers are immutable
                r, data = get('sz=100&v=1')
                self.ae(r.getheader('Cache-Control'), IMMUTABLE_CACHE_CONTROL)
                r, data = get('v=1', what='cover')
                self.ae(r.getheader('Cache-Control'), IMMUTABLE_CACHE_CONTROL)

                # A cache that cannot be used falls back to the temporary folder
                # of the server, without scaling the cover for every request
                self.ae(errors, [])
                use_cache(os.path.join(path, 'not-a-dir'))
                self.ae(used_cache('sz=99'), 'no')
                self.ae(used_cache('sz=98'), 'no')
                self.ae(used_cache('sz=98'), 'yes')
                self.ae(len(errors), 1)

            # Pruning removes the least recently used entries and temporary files of killed servers
            cache = ThumbnailDiskCache(os.path.join(tdir, 'prune'), max_size=100, auto_prune=False)
            paths = [cache.path_for((i,)) for i in range(4)]
            for i, p in enumerate(paths):
                f = cache.put(p, b'x' * 30)
                assert f is not None
                f.close()
                os.utime(p, (i, i))
            temp = os.path.join(os.path.dirname(paths[0]), '_x.tmp')
            open(temp, 'wb').close()
            cache.prune(now=10)
            # 120 bytes are pruned to at most 80% of max_size, oldest first
            self.ae([os.path.exists(p) for p in paths], [False, False, True, True])
            self.assertTrue(os.path.exists(temp))
            cache.prune(now=time.time() + 2 * 60 * 60)
            self.assertFalse(os.path.exists(temp))

    # }}}

    def test_set_fields_languages(self) -> None:  # {{{
        "Test /cdb/set-fields with a single language string"
        with self.create_server(auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            db = server.handler.router.ctx.library_broker.get(None)
            conn = server.connect()

            data = json.dumps({
                'changes': {'languages': 'eng'},
                'loaded_book_ids': [1],
            }).encode('utf-8')

            conn.request(
                'POST',
                '/cdb/set-fields/1',
                body=data,
                headers={'Content-Type': 'application/json', 'Authorization': 'Basic ' + as_base64_bytes('12:test').decode()},
            )

            r = conn.getresponse()
            self.ae(r.status, http.client.OK)

            result = json.loads(r.read())
            self.ae(result['1']['languages'], ['eng'])
            self.ae(db.field_for('languages', 1), ('eng',))

    # }}}

    def test_recipe_formats_forbidden(self) -> None:  # {{{
        "Test that recipe formats cannot be added, converted or viewed remotely"
        from calibre.srv.utils import is_recipe_fmt
        from calibre.utils.serialize import MSGPACK_MIME, msgpack_dumps

        bypasses = 'reoriginal_cipe', 'downloaded_reoriginal_cipe', 'x.recipe', 'x.downloaded_recipe', 'rec\u0131pe'
        for fmt in (
            'recipe',
            'RECIPE',
            'original_recipe',
            'downloaded_recipe',
            'DOWNLOADED_RECIPE',
            'original_downloaded_recipe',
            '.downloaded_recipe',
            *bypasses,
        ):
            self.assertTrue(is_recipe_fmt(fmt), fmt)
        for fmt in ('epub', 'original_epub', 'recipes', 'zip'):
            self.assertFalse(is_recipe_fmt(fmt), fmt)

        with self.create_server(auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            db = server.handler.router.ctx.library_broker.get(None)
            auth = {'Authorization': 'Basic ' + as_base64_bytes('12:test').decode()}
            conn = server.connect()

            def request(path: str, body: str | bytes, content_type: str = 'application/json') -> tuple[int, bytes]:
                conn.request('POST', path, body=body, headers={'Content-Type': content_type, **auth})
                r = conn.getresponse()
                return r.status, r.read()

            for fmt in ('recipe', 'original_recipe', 'downloaded_recipe', 'original_downloaded_recipe', *bypasses):
                data = json.dumps({
                    'changes': {'added_formats': [{'ext': fmt, 'data_url': 'data:application/octet-stream;base64,' + as_base64_bytes(b'x').decode()}]},
                    'loaded_book_ids': [1],
                }).encode('utf-8')
                status, _ = request('/cdb/set-fields/1', data)
                self.ae(status, http.client.FORBIDDEN, fmt)

                status, raw = request('/cdb/cmd/add_format/0', msgpack_dumps((1, ('x.' + fmt, b'x'), fmt.upper(), True)), MSGPACK_MIME)
                self.ae(status, http.client.OK, fmt)
                self.assertIn('err', json.loads(raw), fmt)
                self.assertNotIn(fmt.upper(), db.formats(1), fmt)

            # Formats are removed before new ones are added, and nothing is
            # removed if a new file cannot be read
            db.add_format(1, 'TXT', BytesIO(b'old'), run_hooks=False)
            url = 'data:text/plain;base64,' + as_base64_bytes(b'new').decode()
            for data_url, expected_status, expected_data in ((None, http.client.BAD_REQUEST, b'old'), (url, http.client.OK, b'new')):
                data = json.dumps({'changes': {'added_formats': [{'ext': 'txt', 'data_url': data_url}], 'removed_formats': ['TXT']}})
                status, _ = request('/cdb/set-fields/1', data)
                self.ae(status, expected_status)
                self.ae(db.format(1, 'TXT'), expected_data)

            # A Content-Type that is not valid UTF-8 is a bad request, not a server error
            conn.request('POST', '/cdb/cmd/list/0', body=b'x', headers={'Content-Type': b'application/json\xff', **auth})
            r = conn.getresponse()
            r.read()
            self.ae(r.status, http.client.BAD_REQUEST)

            # Recipe formats that are already in the library must not be
            # converted or viewed by remote clients
            db.add_format(1, 'DOWNLOADED_RECIPE', BytesIO(b'x'), run_hooks=False)
            data = json.dumps({'input_fmt': 'downloaded_recipe', 'output_fmt': 'epub', 'options': {}}).encode('utf-8')
            status, _ = request('/conversion/start/1', data)
            self.ae(status, http.client.FORBIDDEN)
            for fmt in bypasses:
                db.add_format(1, fmt, BytesIO(b'x'), run_hooks=False)
                data = json.dumps({'input_fmt': fmt, 'output_fmt': 'epub', 'options': {}}).encode('utf-8')
                status, _ = request('/conversion/start/1', data)
                self.ae(status, http.client.FORBIDDEN, fmt)
            for path in ('/conversion/start/1', '/conversion/status/1'):
                conn.request('GET', path, headers=auth)
                r = conn.getresponse()
                r.read()
                self.ae(r.status, http.client.METHOD_NOT_ALLOWED, path)
            conn.request('GET', '/conversion/book-data/1?input_fmt=downloaded_recipe', headers=auth)
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            self.assertNotIn('DOWNLOADED_RECIPE', json.loads(r.read())['input_formats'])
            conn.request('GET', '/book-manifest/1/DOWNLOADED_RECIPE', headers=auth)
            r = conn.getresponse()
            r.read()
            self.ae(r.status, http.client.FORBIDDEN)

    # }}}

    def test_cdb_export_preserves_plugboards(self) -> None:  # {{{
        from calibre.utils.serialize import MSGPACK_MIME, msgpack_dumps, msgpack_loads

        with self.create_server() as server:
            ctx = server.handler.router.ctx
            assert ctx is not None
            db = ctx.library_broker.get(None)
            assert db is not None
            plugboards = {'epub': {'save_to_disk': [['{title}', 'title']]}}
            db.set_pref('plugboards', plugboards.copy())
            db.add_extra_files(1, {'data/notes.txt': BytesIO(b'notes')})
            conn = server.connect()
            headers = {'Content-Type': MSGPACK_MIME, 'Accept': MSGPACK_MIME}
            conn.request('POST', '/cdb/cmd/export/0', body=msgpack_dumps(['setup', 1, 'all']), headers=headers)
            r = conn.getresponse()
            self.ae(r.status, http.client.OK)
            reply = msgpack_loads(r.read())['result'][1]
            self.ae(list(reply.pop('extra_files_for_export')), ['data/notes.txt'])
            self.ae(reply, plugboards)
            self.ae(db.pref('plugboards'), plugboards)

    # }}}

    def test_cdb_export_requires_integer_id(self) -> None:  # {{{
        "Test that export does not format whatever is sent in place of a book id into its error messages"
        from calibre.utils.serialize import MSGPACK_MIME, msgpack_dumps

        with self.create_server() as server:
            conn = server.connect()
            for action, extra in (('setup', ['all']), ('cover', []), ('fmt', ['TXT', '']), ('extra_file', ['data/x', ''])):
                conn.request('POST', '/cdb/cmd/export/0', body=msgpack_dumps([action, 'not-an-id', *extra]), headers={'Content-Type': MSGPACK_MIME})
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                ans = json.loads(r.read())
                self.assertIn('must be an integer', ans['err'], action)
                self.assertNotIn('not-an-id', ans['err'], action)
            conn.request('POST', '/cdb/cmd/export/0', body=msgpack_dumps(['setup', 1, 'all']), headers={'Content-Type': MSGPACK_MIME})
            r = conn.getresponse()
            self.assertNotIn(b'"err"', r.read())

    # }}}

    def test_server_paths_are_not_sent_to_readers(self) -> None:  # {{{
        "Test that errors sent to users who cannot make changes contain no paths or tracebacks"
        from unittest.mock import patch

        from calibre.srv import books
        from calibre.utils.serialize import MSGPACK_MIME, msgpack_dumps

        class Failed(dict[str, tuple[bool, str]]):
            def pop(self, *args: object) -> tuple[bool, str]:
                return False, 'a traceback'

        with self.create_server(auth=True, auth_mode='basic') as server:
            um = server.handler.ctx.user_manager
            um.add_user('writer', 'test')
            um.add_user('reader', 'test', readonly=True)
            db = server.handler.router.ctx.library_broker.get(None)
            db.add_format(1, 'TXT', BytesIO(b'x'), run_hooks=False)
            conn = server.connect()

            def request(user: str, method: str, path: str, body: bytes = b'') -> dict[str, str]:
                headers = {'Content-Type': MSGPACK_MIME, 'Authorization': 'Basic ' + as_base64_bytes(f'{user}:test').decode()}
                conn.request(method, path, body=body, headers=headers)
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                return json.loads(r.read())

            args = msgpack_dumps(['extra_file', 1, 'data/missing', ''])
            for user in ('reader', 'writer'):
                ans = request(user, 'POST', '/cdb/cmd/export/0', args)
                self.assertNotIn('missing', ans['err'], user)
                self.ae(bool(ans['tb']), user == 'writer')
            with patch.object(books, 'failed_jobs', Failed()):
                # The viewer only reports a failure if the traceback is not empty
                self.assertTrue(request('writer', 'GET', '/book-manifest/1/TXT')['traceback'] == 'a traceback')
                tb = request('reader', 'GET', '/book-manifest/1/TXT')['traceback']
                self.assertTrue(tb)
                self.assertNotIn('a traceback', tb)

    # }}}

    def test_records_from_clients_are_not_decoded(self) -> None:  # {{{
        "Test that requests from content server clients never create metadata objects directly"
        from calibre.utils.serialize import CANARY, MSGPACK_MIME, json_dumps, json_loads, msgpack_dumps, msgpack_loads

        mi = Metadata('title')
        mi.cover_data = 'jpeg', b'data'
        # A negative type indexes the decoders from the end
        negative = json.dumps({CANARY: -3, 'v': {'title': 'title'}})
        for decoded in (
            msgpack_loads(msgpack_dumps([[mi]]), decode_records=False)[0][0],
            json_loads(json_dumps([[mi]]), decode_records=False)[0][0],
            json_loads(negative, decode_records=False),
        ):
            self.assertIs(type(decoded), dict)
            self.ae(decoded['title'], 'title')
        self.ae(json_loads(json_dumps(mi), decode_records=False)['cover_data'], ('jpeg', b'data'))

        # Commands that expect a record still work
        mi = Metadata('title')
        with self.create_server(local_write=True) as server:
            conn = server.connect()
            for args in (['opf', 1, mi], ['opf', 1, 'not a record']):
                conn.request('POST', '/cdb/cmd/set_metadata/0', body=msgpack_dumps(args), headers={'Content-Type': MSGPACK_MIME})
                r = conn.getresponse()
                self.ae(r.status, http.client.OK)
                self.ae(b'"err"' in r.read(), args[2] != mi)

    # }}}

    def test_clone_requires_write_access(self) -> None:  # {{{
        "Test that only users who can make changes can clone a library, and that no paths or history are sent"
        from calibre.utils.serialize import MSGPACK_MIME, msgpack_dumps, msgpack_loads

        with self.create_server(auth=True, auth_mode='basic') as server:
            um = server.handler.ctx.user_manager
            um.add_user('writer', 'test')
            um.add_user('reader', 'test', readonly=True)
            db = server.handler.router.ctx.library_broker.get(None)
            db.set_pref('gui_view_history', [(1, 'A title')])
            conn = server.connect()

            def clone(user: str) -> tuple[int, bytes]:
                headers = {'Content-Type': MSGPACK_MIME, 'Accept': MSGPACK_MIME}
                headers['Authorization'] = 'Basic ' + as_base64_bytes(f'{user}:test').decode()
                conn.request('POST', '/cdb/cmd/clone/0', body=msgpack_dumps([]), headers=headers)
                r = conn.getresponse()
                return r.status, r.read()

            self.ae(clone('reader')[0], http.client.FORBIDDEN)
            status, raw = clone('writer')
            self.ae(status, http.client.OK)
            prefs, library_path = msgpack_loads(raw)['result']
            self.ae(library_path, '')
            self.assertNotIn('gui_view_history', prefs)
            self.assertIn('field_metadata', prefs)
            self.ae(len(db.pref('gui_view_history')), 1)

    # }}}

    def test_recipes_not_run_from_books(self) -> None:  # {{{
        "Test that recipes are not run when converting or viewing books, no matter how they are disguised"
        from calibre.ebooks.conversion.archives import unarchive
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ebooks.oeb.iterator.book import extract_book
        from calibre.utils.logging import DevNull

        with TemporaryDirectory() as tdir:

            def path(name: str) -> str:
                return os.path.join(tdir, name)

            def make_zip(name: str, *members: str) -> str:
                with zipfile.ZipFile(path(name), 'w') as zf:
                    for member in members:
                        zf.writestr(member, '<p>test</p>')
                return path(name)

            def plumber(src: str, allow_recipes: bool) -> Plumber:
                return Plumber(src, path('out.epub'), DevNull(), allow_recipes=allow_recipes)

            for i, ext in enumerate(('recipe', 'downloaded_recipe', 'RECIPE')):
                # Recipes in archives are ignored even when recipes are allowed
                src = make_zip(f'{i}.zip', 'a.' + ext)
                self.assertRaisesRegex(ValueError, 'Could not find an e-book', plumber, src, True)
                self.assertRaisesRegex(ValueError, 'Could not find an e-book', extract_book, src, tdir, DevNull())
                dest = path(f'x{i}')
                os.mkdir(dest)
                self.ae(unarchive(make_zip(f'm{i}.zip', 'a.' + ext, 'b.html'), dest), (os.path.join(dest, 'b.html'), 'html'))

                src = path('b.original_' + ext)
                with open(src, 'wb') as f:
                    f.write(b'x')
                self.ae(plumber(src, True).input_fmt, ext.lower())
                self.assertRaisesRegex(ValueError, 'code execution', plumber, src, False)
                self.assertRaisesRegex(ValueError, 'code execution', extract_book, src, tdir, DevNull())
            # Only a leading original_ is removed
            self.assertRaisesRegex(ValueError, 'No plugin to handle input format', plumber, path('c.reoriginal_cipe'), True)

    # }}}

    def test_html_as_json(self) -> None:  # {{{
        from lxml import html as lxml_html
        from lxml.etree import Comment

        from calibre.ebooks.oeb.parse_utils import html5_parse
        from calibre.srv.render_book import html_as_json
        from calibre_extensions.html_as_json import serialize

        def t(html: str, body_children: list[dict], nsmap: tuple[str, ...] = ('http://www.w3.org/1999/xhtml',)) -> None:
            root = html5_parse(html)
            raw = html_as_json(root)
            # print(raw.decode('utf-8'))
            data = json.loads(raw)
            self.ae(data['version'], 1)
            self.ae(tuple(data['ns_map']), nsmap)
            bc = data['tree']['c'][1]['c']
            self.ae(bc, body_children)

        t('<p>a<!--c-->t</p>l', [{'n': 'p', 'x': 'a', 'l': 'l', 'c': [{'s': 'c', 'x': 'c', 'l': 't'}]}])
        t('<p class="foo" id="bar">a', [{'n': 'p', 'x': 'a', 'a': [['class', 'foo'], ['id', 'bar']]}])
        t(
            '<svg xlink:href="h"></svg>',
            [{'n': 'svg', 's': 1, 'a': [['href', 'h', 2]]}],
            ('http://www.w3.org/1999/xhtml', 'http://www.w3.org/2000/svg', 'http://www.w3.org/1999/xlink'),
        )
        text = '🐈\n\t\\mūs"'
        t(f"<p id='{text}'>Peña", [{'n': 'p', 'x': 'Peña', 'a': [['id', text]]}])
        text = 'a' * (127 * 1024)
        t(f'<p>{text}<p>{text}', [{'n': 'p', 'x': text}, {'n': 'p', 'x': text}])

        # A } in a name that is not in Clark notation is part of the name, not the end of a namespace
        raw = serialize(lxml_html.fromstring('<p }=1 }a=2 b}c=3></p>'), Comment)
        self.ae(json.loads(raw)['tree']['a'], [['}', '1'], ['}a', '2'], ['b}c', '3']])

        # A namespace that is a prefix of an earlier one is a different namespace
        root = lxml_html.fromstring('<p></p>')
        root.set('{urn:ab}x', '1')
        root.set('{urn:a}y', '2')
        data = json.loads(serialize(root, Comment))
        self.ae(data['ns_map'], ['urn:ab', 'urn:a'])
        self.ae(data['tree']['a'], [['x', '1', 0], ['y', '2', 1]])

    # }}}

    def test_last_read_cache(self) -> None:  # {{{
        from calibre.srv.last_read import last_read_cache, path_cache

        path_cache.clear()
        lrc = last_read_cache(':memory:')
        epoch = lrc.add_last_read_position('lib', 1, 'FMT', 'user', 'epubcfi(/)', 0.1, 'tt')
        expected = {
            'library_id': 'lib',
            'book_id': 1,
            'format': 'FMT',
            'cfi': 'epubcfi(/)',
            'epoch': epoch,
            'pos_frac': 0.1,
            'tooltip': 'tt',
        }
        self.ae(lrc.get_recently_read('user'), [expected])
        epoch = lrc.add_last_read_position('lib', 1, 'FMT', 'user', 'epubcfi(/)', 0.2, 'tt')
        expected['epoch'], expected['pos_frac'] = epoch, 0.2
        self.ae(lrc.get_recently_read('user'), [expected])
        for book_id in range(2, 7):
            lrc.add_last_read_position('lib', book_id, 'FMT', 'user', 'epubcfi(/)', 0.1, 'tt')
        self.ae(len(lrc.get_recently_read('user')), lrc.limit)

    # }}}

    def test_clean_render_cache(self) -> None:  # {{{
        from unittest.mock import patch

        from calibre import CurrentDir
        from calibre.srv import books

        with (
            self.create_server() as server,
            TemporaryDirectory() as tdir,
            patch.object(books, 'books_cache_dir', return_value=tdir),
            patch.object(books, 'last_final_clean_time', 0),
            patch.object(books, 'TOUCH_INTERVAL', 30),
        ):
            fdir = os.path.join(tdir, 'f')
            old = time.time() - 120

            def entry(name: str, manifest: bool = True, expired: bool = True) -> str:
                path = os.path.join(fdir, name)
                os.makedirs(path)
                with open(os.path.join(path, 'index.html'), 'w') as f:
                    f.write('x')
                mpath = os.path.join(path, 'calibre-book-manifest.json')
                if manifest:
                    with open(mpath, 'w') as f:
                        f.write('{}')
                if expired:
                    os.utime(mpath if manifest else path, (old, old))
                return name

            os.mkdir(os.path.join(tdir, 's'))
            entry('expired')
            entry('orphaned', manifest=False)
            keep = [entry('fresh', expired=False), entry('fresh-orphan', manifest=False, expired=False)]
            # a book still being downloaded is kept even though it was opened long ago
            db = server.handler.router.ctx.library_broker.get(None)
            conn = server.connect()

            def book_file(size: int, name: str, status: int) -> None:
                conn.request('GET', f'/book-file/1/EPUB/{size}/1/{name}')
                r = conn.getresponse()
                r.read()
                self.ae(r.status, status)
                if status == http.client.OK:
                    self.ae(r.getheader('Content-Security-Policy'), 'sandbox')
                    self.ae(r.getheader('X-Content-Type-Options'), 'nosniff')

            keep.append(entry(books.book_hash(db.library_id, 1, 'EPUB', 1, 1)))
            book_file(1, 'index.html', http.client.OK)
            keep.append(entry(books.book_hash(db.library_id, 1, 'EPUB', 2, 1), manifest=False))
            book_file(2, 'index.html', http.client.OK)
            # requests for files that do not exist do not keep a book
            entry(books.book_hash(db.library_id, 1, 'EPUB', 3, 1))
            book_file(3, 'missing.html', http.client.NOT_FOUND)
            # requests for directories are not found and do not keep a book
            os.mkdir(os.path.join(fdir, entry(books.book_hash(db.library_id, 1, 'EPUB', 4, 1)), 'images'))
            book_file(4, 'images', http.client.NOT_FOUND)
            # a recently accessed book is not touched again on every request
            recent = os.path.join(fdir, entry(books.book_hash(db.library_id, 1, 'EPUB', 5, 1), expired=False), 'calibre-book-manifest.json')
            keep.append(os.path.basename(os.path.dirname(recent)))
            recent_mtime = time.time() - 10
            os.utime(recent, (recent_mtime, recent_mtime))
            book_file(5, 'index.html', http.client.OK)
            self.ae(os.path.getmtime(recent), recent_mtime)
            # stray files are removed once expired
            for name in ('stray-old', 'stray-new'):
                with open(os.path.join(fdir, name), 'w') as f:
                    f.write('x')
            os.utime(os.path.join(fdir, 'stray-old'), (old, old))
            keep.append('stray-new')
            # a same named directory in the working directory must not be touched
            decoy = os.path.join(tdir, 'expired')
            os.mkdir(decoy)
            with CurrentDir(tdir):
                trash = books.clean_final(interval=60)
            self.ae(sorted(os.listdir(fdir)), sorted(keep))
            self.assertTrue(os.path.exists(decoy))
            # expired entries are moved to a trash directory for deletion without holding the lock
            assert trash is not None
            self.ae(os.path.dirname(trash), os.path.join(tdir, 's'))
            self.assertIn('expired', os.listdir(trash))
            self.assertIn('stray-old', os.listdir(trash))
            # cleaning is rate limited
            self.assertIsNone(books.clean_final(interval=60))

    # }}}
