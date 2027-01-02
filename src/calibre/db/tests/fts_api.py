#!/usr/bin/env python
# License: GPLv3 Copyright: 2021, Kovid Goyal <kovid at kovidgoyal.net>

import builtins
import os
import shutil
import sys
import time
from io import BytesIO, StringIO
from typing import TYPE_CHECKING
from unittest.mock import patch
from zipfile import ZipFile

from calibre.db.fts.text import html_to_text
from calibre.db.tests.base import BaseTest

if TYPE_CHECKING:
    import unittest

    from calibre.db.cache import Cache
    from calibre.db.fts.connect import FTS


def print(*args: object, **kwargs: object) -> None:
    kwargs['file'] = sys.__stdout__
    builtins.print(*args, **kwargs)


class FTSAPITest(BaseTest):
    ae = BaseTest.assertEqual

    def setUp(self) -> None:
        super().setUp()
        from calibre.db.cache import Cache
        from calibre_extensions.sqlite_extension import set_ui_language

        self.orig_sleep_time = Cache.fts_indexing_sleep_time
        Cache.fts_indexing_sleep_time = 0
        # Page counts are not needed and counting them needs a slow worker process
        self.orig_maintain_page_counts = Cache.maintain_page_counts_in_background
        Cache.maintain_page_counts_in_background = False
        set_ui_language('en')
        self.libraries_to_close = []

    def tearDown(self) -> None:
        [c.close() for c in self.libraries_to_close]
        super().tearDown()
        from calibre.db.cache import Cache
        from calibre_extensions.sqlite_extension import set_ui_language

        Cache.fts_indexing_sleep_time = self.orig_sleep_time
        Cache.maintain_page_counts_in_background = self.orig_maintain_page_counts
        set_ui_language('en')

    def new_library(self) -> Cache:
        if os.path.exists(self.library_path):
            try:
                shutil.rmtree(self.library_path)
            except PermissionError:
                time.sleep(5)
                shutil.rmtree(self.library_path)
        os.makedirs(self.library_path)
        self.create_db(self.library_path)
        ans = self.init_cache()
        self.libraries_to_close.append(ans)
        return ans

    def wait_for_fts_to_finish(self, fts: FTS, timeout: float = 30) -> None:
        import apsw

        if fts.pool.initialized:
            st = time.monotonic()

            def all_currently_dirty() -> list[tuple[int, str]] | bool:
                try:
                    return fts.all_currently_dirty()
                except apsw.ThreadingViolationError:
                    return True

            while all_currently_dirty() and time.monotonic() - st < timeout:
                fts.pool.supervisor_thread.join(0.01)

    def text_records(self, fts: FTS) -> tuple[dict[str, object], ...]:
        return fts.get_connection().get_dict('SELECT * FROM fts_db.books_text')

    def make_txtz(self, txt: bytes, **extra: str | bytes) -> BytesIO:
        buf = BytesIO()
        with ZipFile(buf, mode='w') as zf:
            zf.writestr('index.txt', txt)
            for key, val in extra.items():
                zf.writestr(key, val)
        buf.seek(0)
        return buf

    def test_fts_pool(self) -> None:
        cache = self.new_library()
        fts = cache.enable_fts()
        self.wait_for_fts_to_finish(fts)
        self.assertFalse(fts.all_currently_dirty())
        cache.add_format(1, 'TXT', BytesIO(b'a test text'))
        self.wait_for_fts_to_finish(fts)

        def q(rec: dict[str, object], **kw: object) -> None:
            self.ae({x: rec[x] for x in kw}, kw)

        def check(**kw: object) -> None:
            tr = self.text_records(fts)
            self.ae(len(tr), 1)
            q(tr[0], **kw)

        check(id=1, book=1, format='TXT', searchable_text='a test text')
        # check re-adding does not rescan
        cache.add_format(1, 'TXT', BytesIO(b'a test text'))
        self.wait_for_fts_to_finish(fts)
        check(id=1, book=1, format='TXT', searchable_text='a test text')
        # check updating rescans
        cache.add_format(1, 'TXT', BytesIO(b'a test text2'))
        self.wait_for_fts_to_finish(fts)
        check(id=2, book=1, format='TXT', searchable_text='a test text2')
        # check closing shuts down all workers
        cache.close()
        self.assertFalse(fts.pool.initialized.is_set())

        # check enabling scans pre-exisintg
        cache = self.new_library()
        cache.add_format(1, 'TXTZ', self.make_txtz('a test te\u00adxt'.encode()))
        fts = cache.enable_fts()
        self.wait_for_fts_to_finish(fts)
        check(id=1, book=1, format='TXTZ', searchable_text='a test text')
        # check changing the format but not the text doesn't cause a rescan
        cache.add_format(1, 'TXTZ', self.make_txtz(b'a test text', extra='xxx'))
        self.wait_for_fts_to_finish(fts)
        check(id=1, book=1, format='TXTZ', searchable_text='a test text')

        # check max_duration
        for w in fts.pool.workers:
            w.max_duration = -1
        with patch('sys.stderr', new_callable=StringIO):
            cache.add_format(1, 'TXTZ', self.make_txtz(b'a timed out text'))
            self.wait_for_fts_to_finish(fts)
            check(id=2, book=1, format='TXTZ', err_msg='Extracting text from the TXTZ file of size 132 B took too long')
        for w in fts.pool.workers:
            w.max_duration = w.__class__.max_duration

        # check shutdown when workers have hung
        for w in fts.pool.workers:
            w.code_to_exec = 'import time; time.sleep(100)'
        cache.add_format(1, 'TXTZ', self.make_txtz(b'hung worker'))
        workers = list(fts.pool.workers)
        cache.close()
        for w in workers:
            self.assertFalse(w.is_alive())

    def test_fts_indexing_starts_after_init(self) -> None:
        from calibre.db.backend import DB
        from calibre.db.cache import Cache

        cache = self.new_library()
        cache.add_format(1, 'TXT', BytesIO(b'left over text'))
        cache.enable_fts(start_pool=False)
        cache.close()
        # Indexing the books left dirty by the previous session needs the
        # fields, which are only loaded by init(). Earlier it was started by
        # the constructor and dropped the first book it tried to index.
        cache = Cache(DB(self.library_path))
        self.libraries_to_close.append(cache)
        # This is the actual regression check. Whether the first book gets dropped
        # depends on thread timing, so the checks below can pass even if it breaks.
        self.assertIsNone(cache.fts_queue_thread)
        cache.init()
        self.assertIsNotNone(cache.fts_queue_thread)
        fts = cache.backend.fts
        assert fts is not None
        self.wait_for_fts_to_finish(fts)
        self.ae([(r['book'], r['format'], r['searchable_text']) for r in self.text_records(fts)], [(1, 'TXT', 'left over text')])

    def test_fts_search(self) -> None:
        cache = self.new_library()
        fts = cache.enable_fts()
        self.wait_for_fts_to_finish(fts)
        self.assertFalse(fts.all_currently_dirty())
        cache.add_format(1, 'TXT', BytesIO(b'some long text to help with testing search.'))
        cache.add_format(2, 'MD', BytesIO(b'some other long text that will also help with the testing of search'))
        self.assertTrue(fts.all_currently_dirty())
        self.wait_for_fts_to_finish(fts)
        self.assertFalse(fts.all_currently_dirty())
        self.ae({x['id'] for x in cache.fts_search('help')}, {1, 2})
        self.ae({x['id'] for x in cache.fts_search('help', restrict_to_book_ids=(1, 3, 4, 5, 11))}, {1})
        self.ae({x['format'] for x in cache.fts_search('help')}, {'TXT', 'MD'})
        self.ae({x['id'] for x in cache.fts_search('also')}, {2})
        self.ae(
            {x['text'] for x in cache.fts_search('also', highlight_start='[', highlight_end=']')},
            {'some other long text that will [also] help with the testing of search'},
        )
        self.ae(
            {x['text'] for x in cache.fts_search('also', highlight_start='[', highlight_end=']', snippet_size=3)},
            {'…will [also] help…'},
        )
        # More snippets are cut around the other matches, and the first is the one snippet() gives
        self.ae(
            [x['snippets'] for x in cache.fts_search('help', highlight_start='[', highlight_end=']', snippet_size=3, max_snippets=3) if x['id'] == 1],
            [['…to [help] with…']],
        )
        self.ae(
            [x['snippets'] for x in cache.fts_search('text OR search', highlight_start='[', highlight_end=']', snippet_size=3, max_snippets=3) if x['id'] == 2],
            [['…long [text] that…', '…testing of [search]']],
        )
        # Markers can be empty, which once caused an infinite loop, or occur in the text of the book
        for marker in ('', 'e'):
            self.ae(
                [
                    x['snippets']
                    for x in cache.fts_search('text OR search', highlight_start=marker, highlight_end=marker, snippet_size=3, max_snippets=3)
                    if x['id'] == 2
                ],
                [[f'…long {marker}text{marker} that…', f'…testing of {marker}search{marker}']],
            )
        self.assertNotIn('snippets', cache.fts_search('help', highlight_start='[', highlight_end=']', snippet_size=3)[0])
        self.ae({x['text'] for x in cache.fts_search('also', return_text=False)}, {''})
        fts = cache.reindex_fts()
        self.assertTrue(fts.pool.initialized)
        self.wait_for_fts_to_finish(fts)
        self.assertFalse(fts.all_currently_dirty())
        self.ae({x['id'] for x in cache.fts_search('help')}, {1, 2})
        cache.remove_books((1,))
        self.ae({x['id'] for x in cache.fts_search('help')}, {2})
        cache.close()

    def test_fts_triggers(self) -> None:
        cache = self.init_cache()
        # the cache fts jobs will clear dirtied flag so disable it
        cache.queue_next_fts_job = lambda *a: None
        fts = cache.enable_fts(start_pool=False)
        self.ae(fts.all_currently_dirty(), [(1, 'FMT1'), (1, 'FMT2'), (2, 'FMT1')])
        fts.dirty_existing()
        self.ae(fts.all_currently_dirty(), [(1, 'FMT1'), (1, 'FMT2'), (2, 'FMT1')])
        cache.remove_formats({2: ['FMT1']})
        self.ae(fts.all_currently_dirty(), [(1, 'FMT1'), (1, 'FMT2')])
        cache.remove_books((1,))
        self.ae(fts.all_currently_dirty(), [])
        cache.add_format(2, 'ADDED', BytesIO(b'data'))
        self.ae(fts.all_currently_dirty(), [(2, 'ADDED')])
        fts.clear_all_dirty()
        self.ae(fts.all_currently_dirty(), [])
        cache.add_format(2, 'ADDED', BytesIO(b'data2'))
        self.ae(fts.all_currently_dirty(), [(2, 'ADDED')])
        fts.add_text(2, 'ADDED', 'data2')
        self.ae(fts.all_currently_dirty(), [])
        cache.add_format(2, 'ADDED', BytesIO(b'data2'))
        self.ae(fts.all_currently_dirty(), [(2, 'ADDED')])
        fts.add_text(2, 'ADDED', 'data2')
        self.ae(fts.all_currently_dirty(), [])
        fts.dirty_existing()
        j = fts.get_next_fts_job()
        self.ae(j, (2, 'ADDED'))
        self.ae(j, fts.get_next_fts_job())
        fts.remove_dirty(*j)
        self.assertNotEqual(j, fts.get_next_fts_job())
        self.assertFalse(fts.all_currently_dirty())
        cache.reindex_fts_book(2)
        self.ae(fts.all_currently_dirty(), [(2, 'ADDED')])

    def test_fts_indexing_progress(self) -> None:
        cache = self.init_cache()
        self.libraries_to_close.append(cache)
        # the cache fts jobs will index formats, changing the numbers, so disable it
        cache.queue_next_fts_job = lambda *a: None
        cache.enable_fts(start_pool=False)
        self.ae(cache.fts_indexing_progress()[:2], (3, 3))
        cache.remove_formats({2: ['FMT1']})
        self.ae(cache.fts_indexing_progress()[:2], (2, 2))
        cache.remove_books((1,))
        self.ae(cache.fts_indexing_progress()[:2], (0, 0))

    def test_fts_to_text(self) -> None:
        from calibre.ebooks.oeb.polish.parsing import parse

        html = '''
<html><body>
<div>first_para</div><p>second_para</p>
<p>some <i>itali</i>c t<!- c -->ext</p>
<div>nested<p>blocks</p></div>
</body></html>
'''
        root = parse(html)
        self.ae(tuple(html_to_text(root)), ('first_para\n\nsecond_para\n\nsome italic text\n\nnested\n\nblocks',))

        html = '<html><body><p>first<br/>second</p><div><p>third</p>fourth</div><p>one</p><i>two</i><hr/>three</body></html>'
        self.ae(tuple(html_to_text(parse(html))), ('first\nsecond\n\nthird\n\nfourth\n\none\n\ntwo\n\nthree',))

        for tag in ('dt', 'figcaption', 'figure', 'footer', 'main', 'nav', 'summary'):
            with self.subTest(tag=tag):
                html = f'<html><body>a<{tag}>b</{tag}><{tag}>c</{tag}>d</body></html>'
                self.ae(tuple(html_to_text(parse(html))), ('a\n\nb\n\nc\n\nd',))


def find_tests() -> unittest.TestSuite:

    import unittest

    return unittest.defaultTestLoader.loadTestsFromTestCase(FTSAPITest)


def run_tests() -> None:
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
