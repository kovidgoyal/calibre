#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import glob
import os
import shutil
from contextlib import suppress
from datetime import timedelta
from io import BytesIO
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Never
from unittest.mock import patch

from calibre.db.constants import METADATA_FILE_NAME
from calibre.db.tests.base import IMG, BaseTest
from calibre.ptempfile import PersistentTemporaryFile
from calibre.utils.date import UNDEFINED_DATE, now, utcnow
from calibre.utils.img import image_from_path
from calibre.utils.resources import get_image_path

if TYPE_CHECKING:
    from collections.abc import Callable

    from apsw import Cursor

    from calibre.db.cache import Cache
    from calibre.ebooks.metadata.book.base import Metadata


def import_test(replacement_data: bytes, replacement_fmt: str | None = None) -> Callable[[str, str], str]:
    def func(path: str, fmt: str) -> str:
        if not path.endswith('.' + fmt.lower()):
            raise AssertionError('path extension does not match format')
        ext = (replacement_fmt or fmt).lower()
        with PersistentTemporaryFile('.' + ext) as f:
            f.write(replacement_data)
        return f.name

    return func


class AddRemoveTest(BaseTest):
    def test_add_format(self) -> None:  # {{{
        "Test adding formats to an existing book record"
        af, ae, at = self.assertFalse, self.assertEqual, self.assertTrue

        cache = self.init_cache()
        table = cache.fields['formats'].table
        NF = b'test_add_formatxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx'

        # Test that replace=False works
        previous = cache.format(1, 'FMT1')
        af(cache.add_format(1, 'FMT1', BytesIO(NF), replace=False))
        ae(previous, cache.format(1, 'FMT1'))

        # Test that replace=True works
        lm = cache.field_for('last_modified', 1)
        at(cache.add_format(1, 'FMT1', BytesIO(NF), replace=True))
        ae(NF, cache.format(1, 'FMT1'))
        ae(cache.format_metadata(1, 'FMT1')['size'], len(NF))
        at(cache.field_for('size', 1) >= len(NF))
        at(cache.field_for('last_modified', 1) > lm)
        ae(('FMT2', 'FMT1'), cache.formats(1))
        at(1 in table.col_book_map['FMT1'])

        # Test adding a format to a record with no formats
        at(cache.add_format(3, 'FMT1', BytesIO(NF), replace=True))
        ae(NF, cache.format(3, 'FMT1'))
        ae(cache.format_metadata(3, 'FMT1')['size'], len(NF))
        ae(('FMT1',), cache.formats(3))
        at(3 in table.col_book_map['FMT1'])
        at(cache.add_format(3, 'FMTX', BytesIO(NF), replace=True))
        at(3 in table.col_book_map['FMTX'])
        ae(('FMT1', 'FMTX'), cache.formats(3))

        # Test running on import plugins
        import calibre.db.cache as c

        orig = c.run_plugins_on_import
        try:
            c.run_plugins_on_import = import_test(b'replacement data')
            at(cache.add_format(3, 'REPL', BytesIO(NF)))
            ae(b'replacement data', cache.format(3, 'REPL'))
            c.run_plugins_on_import = import_test(b'replacement data2', 'REPL2')
            with NamedTemporaryFile(suffix='_test_add_format.repl') as f:
                f.write(NF)
                f.seek(0)
                at(cache.add_format(3, 'REPL', BytesIO(NF)))
                ae(b'replacement data', cache.format(3, 'REPL'))
                ae(b'replacement data2', cache.format(3, 'REPL2'))

        finally:
            c.run_plugins_on_import = orig

        # Test adding FMT with path
        with NamedTemporaryFile(suffix='_test_add_format.fmt9') as f:
            f.write(NF)
            f.seek(0)
            at(cache.add_format(2, 'FMT9', f))
            ae(NF, cache.format(2, 'FMT9'))
            ae(cache.format_metadata(2, 'FMT9')['size'], len(NF))
            at(cache.field_for('size', 2) >= len(NF))
            at(2 in table.col_book_map['FMT9'])

        del cache
        # Test that the old interface also shows correct format data
        db = self.init_old()
        ae(db.formats(3, index_is_id=True), ','.join(['FMT1', 'FMTX', 'REPL', 'REPL2']))  # ruff: ignore[unnecessary-str-join]
        ae(db.format(3, 'FMT1', index_is_id=True), NF)
        ae(db.format(1, 'FMT1', index_is_id=True), NF)

        db.close()
        del db

    # }}}

    def test_add_format_failure(self) -> None:  # {{{
        "Test that a failure while writing a format does not destroy the existing file"
        from calibre.constants import iswindows

        class FailingStream(BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                ans = super().read(4)
                if not ans:
                    raise OSError('simulated read failure')
                return ans

        cache = self.init_cache()
        book_dir = os.path.dirname(cache.format_abspath(1, 'FMT1'))
        previous = cache.format(1, 'FMT1')
        path = cache.format_abspath(1, 'FMT1')
        if not iswindows:
            os.chmod(path, 0o640)

        def leftover_temp_files() -> list[str]:
            return [x for x in os.listdir(book_dir) if x.startswith('.calibre-format-')]

        # Replacing an existing format
        with self.assertRaises(OSError):
            cache.add_format(1, 'FMT1', FailingStream(b'new data'), run_hooks=False)
        self.assertEqual(previous, cache.format(1, 'FMT1'))
        self.assertEqual([], leftover_temp_files())

        # Adding a new format must not leave a partial file behind
        before = set(os.listdir(book_dir))
        with self.assertRaises(OSError):
            cache.add_format(1, 'NEWFMT', FailingStream(b'new data'), run_hooks=False)
        self.assertEqual(before, set(os.listdir(book_dir)))
        self.assertNotIn('NEWFMT', cache.formats(1))

        # A successful replace keeps the permissions of the existing file
        self.assertTrue(cache.add_format(1, 'FMT1', BytesIO(b'replaced'), run_hooks=False))
        self.assertEqual(b'replaced', cache.format(1, 'FMT1'))
        self.assertEqual([], leftover_temp_files())
        if not iswindows:
            self.assertEqual(0o640, os.stat(path).st_mode & 0o777)

            # Hardlinks to a format file must not be broken by a replace
            link = os.path.join(self.mkdtemp(), 'link')
            os.link(path, link)
            self.assertTrue(cache.add_format(1, 'FMT1', BytesIO(b'via link'), run_hooks=False))
            with open(link, 'rb') as f:
                self.assertEqual(b'via link', f.read())
            self.assertTrue(os.path.samefile(path, link))
            self.assertEqual([], leftover_temp_files())

    # }}}

    def test_add_extra_file_failure(self) -> None:  # {{{
        "Test that a failure while writing an extra file does not destroy the existing file"
        from calibre.constants import iswindows

        class FailingStream(BytesIO):
            def read(self, size: int | None = -1) -> bytes:
                ans = super().read(4)
                if not ans:
                    raise OSError('simulated read failure')
                return ans

        cache = self.init_cache()
        cache.add_extra_files(1, {'sub/extra.txt': BytesIO(b'old extra')})
        book_dir = os.path.join(cache.backend.library_path, cache.field_for('path', 1))
        path = os.path.join(book_dir, 'sub', 'extra.txt')
        if not iswindows:
            os.chmod(path, 0o640)

        def listing() -> list[str]:
            return sorted(os.path.relpath(os.path.join(r, f), book_dir) for r, _, files in os.walk(book_dir) for f in files)

        def read(path: str) -> bytes:
            with open(path, 'rb') as f:
                return f.read()

        before = listing()
        with self.assertRaises(OSError):
            cache.add_extra_files(1, {'sub/extra.txt': FailingStream(b'new extra')})
        self.assertEqual(b'old extra', read(path))
        self.assertEqual(before, listing())
        # A new file must not be left behind partially written
        with self.assertRaises(OSError):
            cache.add_extra_files(1, {'sub/new.txt': FailingStream(b'new extra')})
        self.assertEqual(before, listing())
        self.assertEqual(['sub/extra.txt'], [x.relpath for x in cache.list_extra_files(1)])

        # A successful replace keeps the permissions of the existing file
        cache.add_extra_files(1, {'sub/extra.txt': BytesIO(b'replaced')})
        self.assertEqual(b'replaced', read(path))
        self.assertEqual(before, listing())
        if not iswindows:
            self.assertEqual(0o640, os.stat(path).st_mode & 0o777)
            # Hardlinks to an extra file must not be broken by a replace
            link = os.path.join(self.mkdtemp(), 'link')
            os.link(path, link)
            cache.add_extra_files(1, {'sub/extra.txt': BytesIO(b'via link')})
            self.assertEqual(b'via link', read(link))
            self.assertTrue(os.path.samefile(path, link))
            self.assertEqual(before, listing())

        # Copying from a path keeps the timestamps of the source, as before
        src = os.path.join(self.mkdtemp(), 'src.txt')
        with open(src, 'wb') as f:
            f.write(b'from path')
        os.utime(src, (1000000000, 1000000000))
        cache.add_extra_files(1, {'sub/extra.txt': src})
        self.assertEqual(b'from path', read(path))
        self.assertEqual(1000000000, int(os.stat(path).st_mtime))
        self.assertEqual(before, listing())

    # }}}

    def test_add_format_categories(self) -> None:  # {{{
        "Test that adding a format keeps the cached formats category correct"
        from io import BytesIO

        cache = self.init_cache()

        def shown() -> set[tuple[str, int]]:
            return {(t.original_name or t.name, t.count) for t in cache.get_categories()['formats']}

        def check(label: str) -> None:
            cached = shown()
            # Throw the cache away and compute the category again, which is what
            # the cached value must have agreed with
            cache.categories_cache.invalidate_all()
            self.assertEqual(shown(), cached, f'the cached formats category is stale after {label}')

        cache.get_categories()  # so that there is a cached category to go stale
        check('no change')

        # A format the library has not seen before must appear
        self.assertTrue(cache.add_format(1, 'ZZZNEW', BytesIO(b'xxxx')))
        self.assertIn(('ZZZNEW', 1), shown())
        check('adding a new format')

        # A second book with it must raise the count
        self.assertTrue(cache.add_format(2, 'ZZZNEW', BytesIO(b'yyyy')))
        self.assertIn(('ZZZNEW', 2), shown())
        check('adding the same format to another book')

        # Replacing a format, and a name differing only in case, change nothing
        before = shown()
        self.assertTrue(cache.add_format(1, 'ZZZNEW', BytesIO(b'zzzzzz'), replace=True))
        self.assertEqual(before, shown())
        self.assertTrue(cache.add_format(1, 'zzznew', BytesIO(b'aaaa'), replace=True))
        self.assertEqual(before, shown())
        self.assertFalse(cache.add_format(1, 'ZZZNEW', BytesIO(b'bbbb'), replace=False))
        self.assertEqual(before, shown())
        check('replacing a format')

        # Removing it from every book must make the item disappear
        cache.remove_formats({1: ['ZZZNEW'], 2: ['ZZZNEW']})
        self.assertNotIn('ZZZNEW', {name for name, count in shown()})
        check('removing the format from every book')

        # A failure part way through must not leave the category stale
        table = cache.fields['size'].table
        orig = table.update_sizes

        def raise_error(size_map: dict[int, int]) -> Never:
            raise RuntimeError('simulated failure after the formats table changed')

        table.update_sizes = raise_error
        try:
            with self.assertRaises(RuntimeError):
                cache.add_format(1, 'ZZZFAIL', BytesIO(b'xxxx'))
        finally:
            table.update_sizes = orig
        check('a failure part way through adding a format')

        # A failure inside update_fmt(), after the in memory tables changed but
        # before the database did, must not leave the category stale either
        from unittest.mock import patch

        orig_execute = cache.backend.execute

        def failing_execute(sql: str, *args: object, **kw: object) -> Cursor:
            if sql.startswith('INSERT OR REPLACE INTO data'):
                raise RuntimeError('simulated failure while updating the formats table')
            return orig_execute(sql, *args, **kw)

        with patch.object(cache.backend, 'execute', failing_execute), self.assertRaises(RuntimeError):
            cache.add_format(2, 'ZZZFAIL2', BytesIO(b'xxxx'))
        check('a failure inside updating the formats table')

    # }}}

    def test_format_writes_report_changes(self) -> None:  # {{{
        "Test that the quiet writes of formats and new books report everything they change"
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache()
        cc = cache.categories_cache

        def all_shown() -> dict[str, list[tuple[str, int]]]:
            return {k: [(t.original_name or t.name, t.count) for t in v] for k, v in cache.get_categories().items()}

        def check(label: str) -> None:
            cached = all_shown()
            cache.categories_cache.invalidate_all()
            self.assertEqual(all_shown(), cached, f'the cached categories are stale after {label}')

        all_shown()
        global_version = cc.global_version

        # Adding a format reports the size of the book, as a Virtual library can
        # depend on it, and does not throw away every cached category
        size_version = cc.field_versions.get('size', 0)
        self.assertTrue(cache.add_format(1, 'ZZZNEW', BytesIO(b'xxxx')))
        self.assertGreater(cc.field_versions.get('size', 0), size_version)
        self.assertEqual(global_version, cc.global_version)
        check('adding a format')

        # Restoring a format from the trash behaves the same as adding it
        cache.remove_formats({1: ['ZZZNEW']})
        all_shown()
        global_version, size_version = cc.global_version, cc.field_versions.get('size', 0)
        cache.move_format_from_trash(1, 'ZZZNEW')
        self.assertIn('ZZZNEW', cache.formats(1))
        self.assertIn(('ZZZNEW', 1), [(t.name, t.count) for t in cache.get_categories()['formats']])
        self.assertGreater(cc.field_versions.get('size', 0), size_version)
        self.assertEqual(global_version, cc.global_version)
        check('restoring a format from the trash')

        # Creating a book reports the fields it writes directly, which a Virtual
        # library can depend on
        books_table_fields = ('size', 'sort', 'series_index', 'author_sort', 'uuid', 'cover')
        # Links are only set for items that already exist
        cache.set_field('authors', {2: ('Linked Author',)})
        all_shown()
        global_version, authors_version = cc.global_version, cc.field_versions.get('authors', 0)
        before = {f: cc.field_versions.get(f, 0) for f in books_table_fields}
        mi = Metadata('Linked book', authors=('Linked Author',))
        mi.link_maps = {'authors': {'Linked Author': 'https://example.com/linked'}}
        ids, duplicates = cache.add_books([(mi, {'ZZZNEW': BytesIO(b'yyyy')})])
        self.assertEqual(1, len(ids))
        self.assertEqual(global_version, cc.global_version)
        for f in books_table_fields:
            self.assertGreater(cc.field_versions.get(f, 0), before[f], f'creating a book did not report {f}')
        self.assertEqual('https://example.com/linked', cache.get_link_map('authors').get('Linked Author'))
        # Setting the link must force the whole authors category to be
        # recomputed, set_field() alone would have reported only some items
        self.assertIsNone(cc.changes_since('authors', authors_version)[0])
        check('creating a book with links')

    # }}}

    def test_remove_formats(self) -> None:  # {{{
        "Test removal of formats from book records"
        af, ae, at = self.assertFalse, self.assertEqual, self.assertTrue

        cache = self.init_cache()

        # Test removal of non-existing format does nothing
        formats = {bid: tuple(cache.formats(bid)) for bid in (1, 2, 3)}
        lm = {bid: cache.field_for('last_modified', bid) for bid in (1, 2, 3)}
        ae(cache.remove_formats({1: {'NF'}, 2: {'NF'}, 3: {'NF'}}), {})
        nformats = {bid: tuple(cache.formats(bid)) for bid in (1, 2, 3)}
        ae(formats, nformats)
        ae(lm, {bid: cache.field_for('last_modified', bid) for bid in (1, 2, 3)})

        # Test full removal of format
        af(cache.format(1, 'FMT1') is None)
        at(cache.has_format(1, 'FMT1'))
        ap = cache.format_abspath(1, 'FMT1')
        at(os.path.exists(ap))
        cache.remove_formats({1: {'FMT1'}})
        at(cache.format(1, 'FMT1') is None)
        af(bool(cache.format_metadata(1, 'FMT1')))
        af(bool(cache.format_metadata(1, 'FMT1', allow_cache=False)))
        af('FMT1' in cache.formats(1))
        af(cache.has_format(1, 'FMT1'))
        af(os.path.exists(ap))

        # Test db only removal
        at(cache.has_format(1, 'FMT2'))
        ap = cache.format_abspath(1, 'FMT2')
        if ap and os.path.exists(ap):
            cache.remove_formats({1: {'FMT2'}}, db_only=True)
            af(bool(cache.format_metadata(1, 'FMT2')))
            af(cache.has_format(1, 'FMT2'))
            at(os.path.exists(ap))

        # Test that the old interface agrees
        db = self.init_old()
        at(db.format(1, 'FMT1', index_is_id=True) is None)

        db.close()
        del db

    # }}}

    def test_create_book_entry(self) -> None:  # {{{
        "Test the creation of new book entries"
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache()
        cache.set_field('authors', {1: 'Creator Two'})
        cache.set_link_map('authors', {'Creator Two': 'original'})
        mi = Metadata('Created One', authors=('Creator One', 'Creator Two'))
        mi.link_maps = {'authors': {'Creator One': 'link1', 'Creator Two': 'changed'}}

        book_id = cache.create_book_entry(mi)
        self.assertIsNot(book_id, None)

        def do_test(cache: Cache, book_id: int) -> None:
            for field in (
                'path',
                'uuid',
                'author_sort',
                'timestamp',
                'pubdate',
                'title',
                'authors',
                'series_index',
                'sort',
            ):
                self.assertTrue(cache.field_for(field, book_id))
            for field in ('size', 'cover'):
                self.assertFalse(cache.field_for(field, book_id))
            self.assertEqual(book_id, cache.fields['uuid'].table.uuid_to_id_map[cache.field_for('uuid', book_id)])
            self.assertLess(now() - cache.field_for('timestamp', book_id), timedelta(seconds=30))
            self.assertEqual(
                ('Created One', ('Creator One', 'Creator Two')),
                (cache.field_for('title', book_id), cache.field_for('authors', book_id)),
            )
            self.assertEqual(cache.field_for('series_index', book_id), 1.0)
            self.assertEqual(cache.field_for('pubdate', book_id), UNDEFINED_DATE)
            self.assertEqual(
                cache.get_all_link_maps_for_book(book_id),
                {'authors': {'Creator One': 'link1', 'Creator Two': 'original'}},
            )

        do_test(cache, book_id)
        # Test that the db contains correct data
        cache = self.init_cache()
        do_test(cache, book_id)

        self.assertIs(None, cache.create_book_entry(mi, add_duplicates=False), 'Duplicate added incorrectly')
        book_id = cache.create_book_entry(mi, cover=IMG)
        self.assertIsNot(book_id, None)
        self.assertEqual(IMG, cache.cover(book_id))

        import calibre.db.cache as c

        orig = c.prefs
        c.prefs = {'new_book_tags': ('newbook', 'newbook2')}
        try:
            book_id = cache.create_book_entry(mi)
            self.assertEqual(('newbook', 'newbook2'), cache.field_for('tags', book_id))
            mi.tags = ('one', 'two')
            book_id = cache.create_book_entry(mi)
            self.assertEqual(('one', 'two') + ('newbook', 'newbook2'), cache.field_for('tags', book_id))
            mi.tags = ()
        finally:
            c.prefs = orig

        mi.uuid = 'a preserved uuid'
        book_id = cache.create_book_entry(mi, preserve_uuid=True)
        self.assertEqual(mi.uuid, cache.field_for('uuid', book_id))

        # A composite column rendered when the new book is added must use the series index assigned to it
        cache.create_custom_column('cidx', 'CIDX', 'composite', False, display={'composite_template': '{series}:{series_index}'})
        cache.close()
        cache = self.init_cache()
        cache.search('#cidx:true')
        mi = Metadata('Created Two', authors=('Creator One',))
        mi.series = 'A Series One'  # has books 1 (index 2) and 2 (index 1), so the new book gets index 3
        book_id = cache.create_book_entry(mi)
        self.assertEqual(3.0, cache.field_for('series_index', book_id))
        self.assertEqual('A Series One:3', cache.field_for('#cidx', book_id))
        self.assertIn(book_id, cache.search('#cidx:true'))
        # The values from the books table are in memory before the metadata is set, so the caches need no second refresh
        resynced = []
        orig = cache._read_books_table_fields

        def read_books_table_fields(book_id: int) -> bool:
            resynced.append(orig(book_id))
            return resynced[-1]

        cache._read_books_table_fields = read_books_table_fields
        mi = Metadata('Created Three', authors=('Creator One',))
        mi.series, mi.title_sort, mi.author_sort = 'A Series One', 'Three, Created', 'One, Creator'
        book_id = cache.create_book_entry(mi, preserve_uuid=True)
        self.assertEqual([True, False], resynced)
        self.assertEqual('A Series One:4', cache.field_for('#cidx', book_id))
        row = cache.backend.execute('SELECT sort, series_index, author_sort, uuid FROM books WHERE id=?', (book_id,))
        self.assertEqual(next(row), tuple(cache.field_for(f, book_id) for f in ('sort', 'series_index', 'author_sort', 'uuid')))
        self.assertEqual(book_id, cache.lookup_by_uuid(cache.field_for('uuid', book_id)))

    # }}}

    def test_add_books(self) -> None:  # {{{
        "Test the adding of new books"
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache()
        mi = Metadata('Created One', authors=('Creator One', 'Creator Two'))
        FMT1, FMT2 = b'format1', b'format2'
        format_map = {'FMT1': BytesIO(FMT1), 'FMT2': BytesIO(FMT2)}
        ids, duplicates = cache.add_books([(mi, format_map)])
        self.assertTrue(len(ids) == 1)
        self.assertFalse(duplicates)
        book_id = ids[0]
        self.assertEqual(set(cache.formats(book_id)), {'FMT1', 'FMT2'})
        self.assertEqual(cache.format(book_id, 'FMT1'), FMT1)
        self.assertEqual(cache.format(book_id, 'FMT2'), FMT2)

    # }}}

    def test_templates_in_book_files_are_not_evaluated(self) -> None:  # {{{
        "Test that composite column templates from book files are never evaluated"
        import json
        from unittest.mock import patch
        from xml.sax.saxutils import quoteattr

        from calibre.ebooks.metadata.meta import get_metadata
        from calibre.ebooks.metadata.opf2 import OPF
        from calibre.ebooks.metadata.xmp import metadata_from_xmp_packet, metadata_to_xmp_packet
        from calibre.utils.formatter import TemplateFormatter

        definition = {'datatype': 'composite', 'name': 'n', 'label': 'x', 'is_multiple': None, 'display': {'composite_template': 'program: "ran"'}}

        def opf(version: str, column: dict[str, object]) -> bytes:
            if version == '2.0':
                meta = f'<meta name="calibre:user_metadata:#x" content={quoteattr(json.dumps(column))}/>'
            else:
                meta = f'<meta property="calibre:user_metadata">{json.dumps({"#x": column}).replace("<", "&lt;")}</meta>'
            return f'''<package xmlns="http://www.idpf.org/2007/opf" version="{version}" unique-identifier="id" prefix="calibre: https://calibre-ebook.com">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier><dc:title>T</dc:title>{meta}</metadata>
<manifest/><spine/></package>'''.encode()

        cache = self.init_cache()
        evaluate = TemplateFormatter.evaluate
        evaluated = []

        def record(self: TemplateFormatter, template: str, *args: object, **kwargs: object) -> str:
            evaluated.append(template)
            return evaluate(self, template, *args, **kwargs)

        with patch.object(TemplateFormatter, 'evaluate', record):
            # A value of null is the same as no value
            for version, column in (('2.0', definition), ('3.0', definition), ('2.0', definition | {'#value#': None})):
                mi = get_metadata(BytesIO(opf(version, column)), 'opf')
                self.assertIn('#x', mi.custom_field_keys(), version)
                cache.add_books([(mi, {})])
            source = get_metadata(BytesIO(opf('2.0', definition | {'#value#': 'stored'})), 'opf')
            self.assertEqual(source.get('#x'), 'stored')
            source.set_user_metadata('#x', definition | {'is_multiple': {}, '#value#': ''})
            mi = metadata_from_xmp_packet(metadata_to_xmp_packet(source))
            self.assertIn('#x', mi.custom_field_keys())
            cache.add_books([(mi, {})])
            # Clearing null values must not cause the file's template to run
            target = OPF(BytesIO(opf('2.0', definition | {'#value#': 'stored'})), populate_spine=False)
            empty = get_metadata(BytesIO(opf('2.0', definition | {'#value#': ''})), 'opf')
            target.smart_update(empty, apply_null=True)
        self.assertNotIn('program: "ran"', evaluated)

        # Nor from the metadata.calibre of a device
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.json_codec import JsonCodec

        column = definition | {'#value#': None}
        books: list[Metadata] = []
        with patch.object(TemplateFormatter, 'evaluate', record):
            raw = json.dumps([{'lpath': 'x.epub', 'title': 'T', 'user_metadata': {'#x': column, '#y': column | {'#value#': 'stored'}}}])
            JsonCodec().decode_from_file(BytesIO(raw.encode()), books, lambda prefix, lpath: Metadata('T'), '')
            JsonCodec().encode_booklist_metadata(books)
        self.assertEqual((books[0].get('#x'), books[0].get('#y')), ('', 'stored'))
        self.assertNotIn('program: "ran"', evaluated)

        # Nor by overwriting the values or internals of the book object, the
        # other keys the wireless device driver uses are still loaded
        book = {'lpath': 'x.epub', 'user_metadata': {'#x': column}, '_is_read_': True}
        overrides = ({'#x': None}, {'_data': {'user_metadata': {'#x': column}}}, {'__dict__': {'_data': {'user_metadata': {'#x': column}}}})
        with patch.object(TemplateFormatter, 'evaluate', record):
            for override in overrides:
                books.clear()
                raw = json.dumps([book | override])
                JsonCodec().decode_from_file(BytesIO(raw.encode()), books, lambda prefix, lpath: Metadata('T'), '')
                JsonCodec().encode_booklist_metadata(books)
                self.assertEqual((books[0].get('#x'), books[0].get('_is_read_')), ('', True), override)
        self.assertNotIn('program: "ran"', evaluated)

    # }}}

    def test_clients_cannot_write_outside_data(self) -> None:  # {{{
        "Test that content server clients cannot put files such as metadata.opf in book folders, for restore to use"
        from calibre.db.cli.cmd_add_format import implementation as add_format
        from calibre.db.restore import Restore
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache(self.cloned_library)
        bookdir = os.path.dirname(cache.format_abspath(1, 'FMT1'))

        def add(relpath: str, notify: object = lambda *a: None) -> bool:
            return add_format(cache, notify, 1, ('x', b'data'), '.EXTRA_DATA_FILE:' + relpath, True)

        for relpath in ('metadata.opf', 'x (9)/metadata.opf', 'data/../metadata.opf', 'data\\..\\metadata.opf', 'data', 'data/', '/data/x'):
            with self.assertRaises(ValueError, msg=relpath):
                add(relpath)
        self.assertTrue(add('data/sub/notes: a.txt'))

        # Restore does not look for books among the data files of a book that has no metadata.opf
        cache.dump_metadata()
        # The folder name matches the id, so only skipping data/ prevents the restore
        os.mkdir(os.path.join(bookdir, 'data', 'x (1)'))
        os.replace(os.path.join(bookdir, 'metadata.opf'), os.path.join(bookdir, 'data', 'x (1)', 'metadata.opf'))
        # An author can be called data, even if the library folder is named like a book folder
        data_book = cache.create_book_entry(Metadata('t', ['data']))
        cache.dump_metadata()
        library_path = cache.backend.library_path
        cache.close()
        # Restore creates a temporary library next to this one, so do not nest
        # it any deeper, to stay within the path length limit on Windows
        renamed = library_path + ' (2)'
        shutil.move(library_path, renamed)
        restorer = Restore(renamed)
        restorer.run()
        self.assertIsNone(restorer.tb, restorer.tb)
        restored = self.init_cache(renamed).all_book_ids()
        self.assertNotIn(1, restored)
        self.assertIn(data_book, restored)

    # }}}

    def test_add_actions(self) -> None:  # {{{
        "Test that content server clients cannot call arbitrary functions with the add command"
        from calibre.db.cli.cmd_add import implementation as add

        cache = self.init_cache()
        for action in ('prints', 'do_adding', 'implementation', '__builtins__'):
            with self.assertRaises(KeyError, msg=action):
                add(cache, lambda *a: None, action)

    # }}}

    def test_records_from_clients(self) -> None:  # {{{
        "Test that only the values of custom columns are taken from records sent by clients"
        from calibre.ebooks.metadata.book.serialize import metadata_from_client

        fm = self.init_cache().field_metadata
        template = {'composite_template': 'program: strcat("x")', 'number_format': '{0:>50}'}

        def column(datatype: str, value: object) -> dict[str, object]:
            return {'datatype': datatype, 'name': 'n', 'is_multiple': {}, 'display': template, '#value#': value}

        mi = metadata_from_client(
            {'title': 'T', 'user_metadata': {'#float': column('float', 1.5), '#new': column('composite', None), '#enum': column('int', 1)}}, fm
        )
        self.assertEqual(list(mi.custom_field_keys()), ['#float'])
        self.assertEqual(mi.get('#float'), 1.5)
        self.assertEqual(mi.get_user_metadata('#float', False)['display'], fm['#float']['display'])
        with self.assertRaises(TypeError):
            metadata_from_client('not a record', fm)

    # }}}

    def test_set_metadata_field_names(self) -> None:  # {{{
        "Test that content server clients can set only real fields, not arbitrary attributes of the metadata object"
        from calibre.db.cli.cmd_set_metadata import implementation as set_metadata

        cache = self.init_cache()
        title = cache.field_for('title', 1)
        for name in ('_data', '__class__', '__dict__', 'formatter', 'template_cache', 'cover_data', 'user_metadata', '_data_index', 1):
            with self.assertRaises(ValueError, msg=repr(name)):
                set_metadata(cache, lambda *a: None, 'fields', 1, [('title', 'changed'), (name, {})])
        self.assertEqual(cache.field_for('title', 1), title)
        set_metadata(cache, lambda *a: None, 'fields', 1, [('title', 'changed'), ('title_sort', 'sorted'), ('#tags', ['a']), ('series_index', 3.0)])
        self.assertEqual(cache.field_for('title', 1), 'changed')
        self.assertEqual(cache.field_for('sort', 1), 'sorted')
        self.assertEqual(cache.field_for('#tags', 1), ('a',))
        set_metadata(cache, lambda *a: None, 'fields', 1, [('isbn', '123'), ('language', 'fra')])
        self.assertEqual(cache.field_for('identifiers', 1)['isbn'], '123')
        self.assertEqual(cache.field_for('languages', 1), ('fra',))

    # }}}

    def test_set_metadata_sort_fields(self) -> None:  # {{{
        "Test that calibredb set_metadata --field keeps the sort values in sync with the title and authors"
        from calibre.db.cli.cmd_set_metadata import implementation as set_metadata

        cache = self.init_cache()

        def t(title_sort: str, author_sort: str, *fvals: tuple[str, object]) -> None:
            set_metadata(cache, None, 'fields', 1, fvals)
            self.assertEqual(cache.field_for('sort', 1), title_sort)
            self.assertEqual(cache.field_for('author_sort', 1), author_sort)

        cache.set_field('languages', {1: ('eng',)})
        cache.set_field('author_sort', {1: 'custom'})
        t('Zebra, The', 'custom', ('title', 'The Zebra'))
        t('Zebra, The', 'Doe, Jane & Smith, Bob', ('authors', ['Jane Doe', 'Bob Smith']))
        t('mine', 'Doe, Jane & Smith, Bob', ('title', 'An Ant'), ('title_sort', 'mine'))
        t('mine', 'yours', ('authors', ['Al Green']), ('author_sort', 'yours'))
        # Unchanged values do not replace custom sort values
        t('mine', 'yours', ('title', 'An Ant'), ('authors', ['Al Green']), ('tags', ['x']))
        # The language of the book decides which articles are moved
        t('Chat, Le', 'yours', ('title', 'Le Chat'), ('languages', ['fra']))
        # Clients can send no authors
        t('Chat, Le', 'Unknown', ('authors', None))

    # }}}

    def test_untrusted_paths(self) -> None:  # {{{
        "Test that paths from books, clients and metadata.db cannot escape the library"
        from calibre.db.cli.cmd_set_metadata import implementation as set_metadata
        from calibre.ebooks.metadata.book.serialize import metadata_from_dict
        from calibre.ebooks.metadata.meta import get_metadata
        from calibre.utils.zipfile import ZipFile

        victim = os.path.join(os.path.dirname(self.library_path), 'victim')
        os.mkdir(victim)
        self.addCleanup(__import__('shutil').rmtree, victim, ignore_errors=True)
        secret = os.path.join(victim, 'secret.png')
        with open(secret, 'wb') as f:
            f.write(IMG)
        cache = self.init_cache()

        # A cover path in the OPF of an EPUB must not be read when adding it
        opf = f'''<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="id">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:identifier id="id">x</dc:identifier><dc:title>T</dc:title></metadata>
<manifest/><spine/><guide><reference type="cover" href="{secret}"/></guide></package>'''
        epub = BytesIO()
        with ZipFile(epub, 'w') as zf:
            zf.writestr('mimetype', 'application/epub+zip')
            zf.writestr(
                'META-INF/container.xml',
                '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0"><rootfiles>'
                '<rootfile full-path="c.opf" media-type="application/oebps-package+xml"/></rootfiles></container>',
            )
            zf.writestr('c.opf', opf)
        mi = get_metadata(epub, 'epub', force_read_metadata=True)
        self.assertEqual(mi.title, 'T')
        self.assertIsNone(mi.cover)
        (book_id,), _ = cache.add_books([(mi, {'epub': epub})])
        self.assertIsNone(cache.cover(book_id))

        # A cover path sent by a content server client must not be read
        set_metadata(cache, lambda *a: None, 'opf', book_id, {'title': 'T', 'authors': ['A'], 'cover': secret})
        self.assertIsNone(cache.cover(book_id))

        # Nor can it be smuggled in by replacing the internals of the record
        internals = {'title': 'T', 'authors': ['A'], 'languages': [], 'identifiers': {}, 'user_metadata': {}, 'cover': secret, 'cover_data': (None, None)}
        record = {
            'title': 'T',
            'authors': ['A'],
            '_data': internals,
            '__class__': 'x',
            'formatter': 'x',
            'user_metadata': {'cover': {'datatype': 'text', 'is_multiple': {}, '#value#': secret}},
        }
        mi = metadata_from_dict(record)
        self.assertIsNone(mi.cover)
        self.assertNotIsInstance(mi.formatter, str)
        self.assertEqual(list(mi.custom_field_keys()), [])
        set_metadata(cache, lambda *a: None, 'opf', book_id, record)
        self.assertIsNone(cache.cover(book_id))

        # Paths in metadata.db must not escape the library
        cache.add_format(1, 'PNG', BytesIO(b'real'))
        rel = os.path.relpath(victim, self.library_path).replace(os.sep, '/')
        cache.backend.execute('UPDATE books SET path=? WHERE id=1', (rel,))
        cache.backend.execute('UPDATE data SET name=? WHERE book=1 AND format="PNG"', ('../' * 8 + os.path.splitext(secret)[0].lstrip('/'),))
        cache.backend.execute('INSERT INTO data (book, format, name, uncompressed_size) VALUES (2, "X/../../Y", "a", 1)')
        cache.close()
        cache = self.init_cache()
        self.assertEqual(cache.field_for('path', 1), '')
        self.assertNotIn('X/../../Y', cache.formats(2))
        self.assertNotEqual(cache.format(1, 'PNG'), IMG)
        cache.set_field('title', {1: 'Changed title'})
        self.assertTrue(os.path.exists(secret))
        with open(secret, 'rb') as f:
            self.assertEqual(f.read(), IMG)
        self.assertNotEqual(cache.field_for('path', 1), '')
        self.assertRaises(ValueError, cache.backend.add_format, 1, '/../x', BytesIO(b'x'), 't', 'a', 'p', None)

    # }}}

    def test_remove_books(self) -> None:  # {{{
        "Test removal of books"
        cl = self.cloned_library
        cl2 = self.cloned_library
        cl3 = self.cloned_library
        cache = self.init_cache()
        af, ae = self.assertFalse, self.assertEqual
        authors = cache.fields['authors'].table

        # Delete a single book, with no formats and check cleaning
        self.assertIn('Unknown', set(authors.id_map.values()))
        olen = len(authors.id_map)
        item_id = {v: k for k, v in authors.id_map.items()}['Unknown']
        cache.remove_books((3,))
        for c in (cache, self.init_cache()):
            table = c.fields['authors'].table
            self.assertNotIn(3, c.all_book_ids())
            self.assertNotIn('Unknown', set(table.id_map.values()))
            self.assertNotIn(item_id, table.asort_map)
            self.assertNotIn(item_id, table.link_map)
            ae(len(table.id_map), olen - 1)

        # Check that files are removed
        fmtpath = cache.format_abspath(1, 'FMT1')
        bookpath = os.path.dirname(fmtpath)
        authorpath = os.path.dirname(bookpath)
        os.mkdir(os.path.join(authorpath, '.DS_Store'))
        open(os.path.join(authorpath, 'Thumbs.db'), 'wb').close()
        item_id = {v: k for k, v in cache.fields['#series'].table.id_map.items()}['My Series Two']
        cache.remove_books((1,), permanent=True)
        for x in (fmtpath, bookpath, authorpath):
            af(os.path.exists(x), f'The file {x} exists, when it should not')
        for c in (cache, self.init_cache()):
            table = c.fields['authors'].table
            self.assertNotIn(1, c.all_book_ids())
            self.assertNotIn('Author Two', set(table.id_map.values()))
            self.assertNotIn(6, set(c.fields['rating'].table.id_map.values()))
            self.assertIn('A Series One', set(c.fields['series'].table.id_map.values()))
            self.assertNotIn('My Series Two', set(c.fields['#series'].table.id_map.values()))
            self.assertNotIn(item_id, c.fields['#series'].table.col_book_map)
            self.assertNotIn(1, c.fields['#series'].table.book_col_map)

        # Test emptying the db
        cache.remove_books(cache.all_book_ids(), permanent=True)
        for f in ('authors', 'series', '#series', 'tags'):
            table = cache.fields[f].table
            self.assertFalse(table.id_map)
            self.assertFalse(table.book_col_map)
            self.assertFalse(table.col_book_map)

        # Test the delete service
        # test basic delete book and cache expiry
        cache = self.init_cache(cl)
        fmtpath = cache.format_abspath(1, 'FMT1')
        bookpath = os.path.dirname(fmtpath)
        title = cache.field_for('title', 1)
        os.mkdir(os.path.join(bookpath, 'xyz'))
        open(os.path.join(bookpath, 'xyz', 'abc'), 'w').close()
        authorpath = os.path.dirname(bookpath)
        item_id = {v: k for k, v in cache.fields['#series'].table.id_map.items()}['My Series Two']
        cache.remove_books((1,))
        for x in (fmtpath, bookpath, authorpath):
            af(os.path.exists(x), f'The file {x} exists, when it should not')
        b, f = cache.list_trash_entries()
        self.assertEqual(len(b), 1)
        self.assertEqual(len(f), 0)
        self.assertEqual(b[0].title, title)
        self.assertTrue(os.path.exists(b[0].cover_path))
        cache.backend.expire_old_trash(1000)
        self.assertTrue(os.path.exists(b[0].cover_path))
        cache.backend.expire_old_trash(0)
        self.assertFalse(os.path.exists(b[0].cover_path))

        # test restoring of books
        cache = self.init_cache(cl2)
        cache.set_cover({1: image_from_path(get_image_path('lt.png', allow_user_override=False))})
        cache.set_field('languages', {1: ()})
        fmtpath = cache.format_abspath(1, 'FMT1')
        bookpath = os.path.dirname(fmtpath)
        cache.set_annotations_for_book(1, 'FMT1', [({'title': 'else', 'type': 'bookmark', 'timestamp': utcnow().isoformat()}, 1)])
        annots_before = cache.all_annotations_for_book(1)
        fm_before = (
            cache.format_metadata(1, 'FMT1', allow_cache=False),
            cache.format_metadata(1, 'FMT2', allow_cache=False),
        )
        os.mkdir(os.path.join(bookpath, 'xyz'))
        open(os.path.join(bookpath, 'xyz', 'abc'), 'w').close()
        with suppress(FileNotFoundError):
            os.remove(os.path.join(bookpath, METADATA_FILE_NAME))
        # The UI language must be a real one for it to be detected if stored
        with patch.dict(os.environ, {'CALIBRE_OVERRIDE_LANG': 'de'}):
            cache.remove_books((1,))
        cache.move_book_from_trash(1)
        self.assertEqual(cache.field_for('languages', 1), ())
        b, f = cache.list_trash_entries()
        self.assertEqual(len(b), 0)
        self.assertEqual(len(f), 0)
        self.assertEqual(fmtpath, cache.format_abspath(1, 'FMT1'))
        self.assertEqual(
            fm_before,
            (cache.format_metadata(1, 'FMT1', allow_cache=False), cache.format_metadata(1, 'FMT2', allow_cache=False)),
        )
        self.assertEqual(annots_before, cache.all_annotations_for_book(1))
        self.assertTrue(cache.cover(1))
        self.assertTrue(os.path.exists(os.path.join(bookpath, 'xyz', 'abc')))

        # test restoring of formats
        cache = self.init_cache(cl3)
        all_formats = cache.formats(1)
        cache.remove_formats({1: all_formats})
        self.assertFalse(cache.formats(1))
        b, f = cache.list_trash_entries()
        self.assertEqual(len(b), 0)
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].title, title)
        self.assertTrue(f[0].cover_path)
        for fmt in all_formats:
            cache.move_format_from_trash(1, fmt)
        self.assertEqual(all_formats, cache.formats(1))
        self.assertFalse(os.listdir(os.path.join(cache.backend.trash_dir, 'f')))
        self.assertTrue(f[0].restorable)

        # removed formats of a deleted book are listed but not restorable,
        # until the book is restored
        cache.remove_formats({1: all_formats})
        cache.remove_books((1,))
        b, f = cache.list_trash_entries()
        self.assertEqual([e.book_id for e in b], [1])
        self.assertEqual([(e.book_id, e.restorable, e.cover_path) for e in f], [(1, False, '')])
        self.assertRaises(ValueError, cache.move_format_from_trash, 1, all_formats[0])
        cache.move_book_from_trash(1)
        b, f = cache.list_trash_entries()
        self.assertEqual([(e.book_id, e.restorable) for e in f], [(1, True)])
        for fmt in all_formats:
            cache.move_format_from_trash(1, fmt)
        self.assertEqual(set(all_formats), set(cache.formats(1)))

        # removed formats of a permanently deleted book can still be saved
        cache.remove_formats({1: all_formats})
        cache.remove_books((1,), permanent=True)
        b, f = cache.list_trash_entries()
        self.assertEqual([(e.book_id, e.restorable) for e in f], [(1, False)])
        dest = os.path.join(self.mkdtemp(), 'saved_format')
        cache.copy_format_from_trash(1, all_formats[0], dest)
        self.assertTrue(os.path.exists(dest))

    # }}}

    def test_remove_books_failures(self) -> None:  # {{{
        "Test that books whose files cannot be removed are left intact"
        import shutil
        from unittest.mock import patch

        from calibre.db.errors import BooksNotRemoved
        from calibre.utils.copy_files import SourceDeletionFailed, copy_tree

        def trash_dir(cache: Cache, book_id: int) -> str:
            return os.path.join(cache.backend.trash_dir, 'b', str(book_id))

        # Copying into the trash fails: the book must be unchanged and no
        # incomplete trash entry left behind
        cache = self.init_cache(self.cloned_library)
        fmtpath = cache.format_abspath(1, 'FMT1')
        fmtdata = cache.format(1, 'FMT1')
        bookdir = os.path.dirname(fmtpath)

        def failing_copy(src: str, dest: str, delete_source: bool = False) -> None:
            if os.path.samefile(src, bookdir):
                os.makedirs(dest, exist_ok=True)
                open(os.path.join(dest, 'partial'), 'wb').close()
                raise OSError('simulated copy failure')
            return copy_tree(src, dest, delete_source=delete_source)

        with patch('calibre.db.backend.copy_tree', failing_copy), self.assertRaises(BooksNotRemoved) as cm:
            cache.remove_books((1, 2))
        self.assertEqual(set(cm.exception.failures), {1})
        self.assertEqual(cm.exception.removed, (2,))
        self.assertIn('simulated copy failure', cm.exception.failures[1])
        for c in (cache, self.init_cache(cache.backend.library_path)):
            self.assertEqual(c.all_book_ids(), {1, 3})
            self.assertEqual(c.format(1, 'FMT1'), fmtdata)
        self.assertFalse(os.path.exists(trash_dir(cache, 1)))
        self.assertTrue(os.path.exists(trash_dir(cache, 2)))
        # Retrying must work
        cache.remove_books((1,))
        self.assertNotIn(1, cache.all_book_ids())
        self.assertFalse(os.path.exists(bookdir))
        self.assertEqual({b.book_id for b in cache.list_trash_entries()[0]}, {1, 2})
        self.assertTrue(os.path.exists(os.path.join(trash_dir(cache, 1), os.path.basename(fmtpath))))

        # Deleting the book folder after copying it into the trash fails: the
        # book is safely in the trash so it must be removed
        cache = self.init_cache(self.cloned_library)
        bookdir = os.path.dirname(cache.format_abspath(1, 'FMT1'))

        def failing_delete(src: str, dest: str, delete_source: bool = False) -> None:
            copy_tree(src, dest)
            if os.path.samefile(src, bookdir):
                raise SourceDeletionFailed('simulated delete failure')
            if delete_source:
                shutil.rmtree(src)

        with patch('calibre.db.backend.copy_tree', failing_delete):
            cache.remove_books((1,))
        for c in (cache, self.init_cache(cache.backend.library_path)):
            self.assertNotIn(1, c.all_book_ids())
        self.assertTrue(os.path.exists(os.path.join(trash_dir(cache, 1), os.path.basename(fmtpath))))

        # A book whose folder is missing must not replace an existing trash
        # entry with an empty folder
        cache = self.init_cache(self.cloned_library)
        bookdir = os.path.dirname(cache.format_abspath(1, 'FMT1'))
        cache.backend.ensure_trash_dir()
        shutil.copytree(bookdir, trash_dir(cache, 1))
        shutil.rmtree(bookdir)
        cache.remove_books((1,))
        self.assertNotIn(1, cache.all_book_ids())
        self.assertFalse(os.path.exists(bookdir))
        self.assertTrue(os.path.exists(os.path.join(trash_dir(cache, 1), os.path.basename(fmtpath))))

    # }}}

    def test_original_fmt(self) -> None:  # {{{
        "Test management of original fmt"
        af, ae, at = self.assertFalse, self.assertEqual, self.assertTrue
        db = self.init_cache()
        fmts = db.formats(1)
        af(db.has_format(1, 'ORIGINAL_FMT1'))
        at(db.save_original_format(1, 'FMT1'))
        at(db.has_format(1, 'ORIGINAL_FMT1'))
        raw = db.format(1, 'FMT1')
        # Passing the name of the current format must not remove it
        af(db.restore_original_format(1, 'FMT1'))
        ae(set(db.formats(1)), set(fmts) | {'ORIGINAL_FMT1'})
        ae(raw, db.format(1, 'ORIGINAL_FMT1'))
        db.add_format(1, 'FMT1', BytesIO(b'replacedfmt'))
        self.assertNotEqual(db.format(1, 'FMT1'), db.format(1, 'ORIGINAL_FMT1'))
        db.set_field('last_modified', {1: UNDEFINED_DATE})
        at(db.restore_original_format(1, 'ORIGINAL_FMT1'))
        ae(raw, db.format(1, 'FMT1'))
        af(db.has_format(1, 'ORIGINAL_FMT1'))
        ae(set(fmts), set(db.formats(1, verify_formats=False)))
        ae(db.format_metadata(1, 'FMT1')['size'], len(raw))
        ae(db.field_for('size', 1), max(len(raw), len(db.format(1, 'FMT2'))))
        self.assertNotEqual(db.field_for('last_modified', 1), UNDEFINED_DATE)

        # Restoring when the current format is missing
        at(db.save_original_format(1, 'FMT1'))
        db.remove_formats({1: ('FMT1',)})
        af(db.has_format(1, 'FMT1'))
        at(db.restore_original_format(1, 'ORIGINAL_FMT1'))
        ae(raw, db.format(1, 'FMT1'))
        af(db.has_format(1, 'ORIGINAL_FMT1'))
        ae(set(fmts), set(db.formats(1)))

        # A failed restore must not damage the current format
        at(db.save_original_format(1, 'FMT1'))
        db.add_format(1, 'FMT1', BytesIO(b'replacedfmt'))

        def fail(*a: object) -> Never:
            raise OSError('simulated rename failure')

        db.backend.rename_format_file = fail
        with self.assertRaises(OSError):
            db.restore_original_format(1, 'ORIGINAL_FMT1')
        ae(db.format(1, 'FMT1'), b'replacedfmt')
        ae(db.format(1, 'ORIGINAL_FMT1'), raw)
        ae(db.format_metadata(1, 'FMT1')['size'], len(b'replacedfmt'))

    # }}}

    def test_format_orphan(self) -> None:  # {{{
        "Test that adding formats does not create orphans if the file name algorithm changes"
        cache = self.init_cache()
        path = cache.format_abspath(1, 'FMT1')
        base, name = os.path.split(path)
        prefix = 'mushroomxx'
        os.rename(path, os.path.join(base, prefix + name))
        cache.fields['formats'].table.fname_map[1]['FMT1'] = prefix + os.path.splitext(name)[0]
        old = glob.glob(os.path.join(base, '*.fmt1'))
        cache.add_format(1, 'FMT1', BytesIO(b'xxxx'), run_hooks=False)
        new = glob.glob(os.path.join(base, '*.fmt1'))
        self.assertNotEqual(old, new)
        self.assertEqual(len(old), len(new))
        self.assertNotIn(prefix, cache.fields['formats'].format_fname(1, 'FMT1'))

    # }}}

    def test_copy_to_library(self) -> None:  # {{{
        from calibre.db.copy_to_library import copy_one_book
        from calibre.ebooks.metadata import authors_to_string
        from calibre.utils.date import EPOCH, utcnow

        src_db = self.init_cache()
        dest_db = self.init_cache(self.cloned_library)

        def read(x: str, mode: str = 'r') -> str | bytes:
            with open(x, mode) as f:
                return f.read()

        def a(**kw: object) -> tuple[dict[str, object], float]:
            ts = utcnow()
            kw['timestamp'] = utcnow().isoformat()
            return kw, (ts - EPOCH).total_seconds()

        annot_list = [
            a(type='bookmark', title='bookmark1 changed', seq=1),
            a(type='highlight', highlighted_text='text1', uuid='1', seq=2),
            a(type='highlight', highlighted_text='text2', uuid='2', seq=3, notes='notes2 some word changed again'),
        ]
        src_db.set_annotations_for_book(1, 'FMT1', annot_list)
        bookdir = os.path.dirname(src_db.format_abspath(1, '__COVER_INTERNAL__'))
        with open(os.path.join(bookdir, 'exf'), 'w') as f:
            f.write('exf')
        os.mkdir(os.path.join(bookdir, 'sub'))
        with open(os.path.join(bookdir, 'sub', 'recurse'), 'w') as f:
            f.write('recurse')

        def make_rdata(book_id: int = 1, new_book_id: int | None = None, action: str = 'add') -> dict[str, object]:
            return {
                'title': src_db.field_for('title', book_id),
                'authors': list(src_db.field_for('authors', book_id)),
                'author': authors_to_string(src_db.field_for('authors', book_id)),
                'book_id': book_id,
                'new_book_id': new_book_id,
                'action': action,
            }

        def compare_field(field: str, func: Callable[[object, object], None] = self.assertEqual) -> None:
            func(src_db.field_for(field, rdata['book_id']), dest_db.field_for(field, rdata['new_book_id']))

        def assert_has_extra_files(book_id: int) -> None:
            bookdir = os.path.dirname(dest_db.format_abspath(book_id, '__COVER_INTERNAL__'))
            self.assertEqual('exf', read(os.path.join(bookdir, 'exf')))
            self.assertEqual('recurse', read(os.path.join(bookdir, 'sub', 'recurse')))

        def assert_does_not_have_extra_files(book_id: int) -> None:
            bookdir = os.path.dirname(dest_db.format_abspath(book_id, '__COVER_INTERNAL__'))
            self.assertFalse(os.path.exists(os.path.join(bookdir, 'exf')))
            self.assertFalse(os.path.exists(os.path.join(bookdir, 'sub', 'recurse')))

        def clear_extra_files(book_id: int) -> None:
            for ef in dest_db.list_extra_files(book_id):
                os.remove(ef.file_path)

        assert_does_not_have_extra_files(1)

        rdata = copy_one_book(1, src_db, dest_db)
        self.assertEqual(rdata, make_rdata(new_book_id=max(dest_db.all_book_ids())))
        compare_field('timestamp')
        compare_field('uuid', self.assertNotEqual)
        self.assertEqual(src_db.all_annotations_for_book(1), dest_db.all_annotations_for_book(max(dest_db.all_book_ids())))
        assert_has_extra_files(rdata['new_book_id'])
        clear_extra_files(rdata['new_book_id'])

        rdata = copy_one_book(1, src_db, dest_db, preserve_date=False, preserve_uuid=True)
        self.assertEqual(rdata, make_rdata(new_book_id=max(dest_db.all_book_ids())))
        compare_field('timestamp', self.assertNotEqual)
        compare_field('uuid')
        assert_has_extra_files(rdata['new_book_id'])
        clear_extra_files(rdata['new_book_id'])

        rdata = copy_one_book(1, src_db, dest_db, duplicate_action='ignore')
        self.assertIsNone(rdata['new_book_id'])
        self.assertEqual(rdata['action'], 'duplicate')
        src_db.add_format(1, 'FMT1', BytesIO(b'replaced'), run_hooks=False)
        assert_does_not_have_extra_files(1)

        rdata = copy_one_book(1, src_db, dest_db, duplicate_action='add_formats_to_existing')
        self.assertEqual(rdata['action'], 'automerge')
        for new_book_id in (1, 4, 5):
            self.assertEqual(dest_db.format(new_book_id, 'FMT1'), b'replaced')
            assert_has_extra_files(new_book_id)
            clear_extra_files(new_book_id)

        src_db.add_format(1, 'FMT1', BytesIO(b'second-round'), run_hooks=False)
        rdata = copy_one_book(1, src_db, dest_db, duplicate_action='add_formats_to_existing', automerge_action='ignore')
        self.assertEqual(rdata['action'], 'automerge')
        for new_book_id in (1, 4, 5):
            self.assertEqual(dest_db.format(new_book_id, 'FMT1'), b'replaced')
            # extra files must be merged even when no formats are added
            assert_has_extra_files(new_book_id)
        # copying again must not create duplicate merge conflict files
        copy_one_book(1, src_db, dest_db, duplicate_action='add_formats_to_existing', automerge_action='ignore')
        for new_book_id in (1, 4, 5):
            self.assertEqual({ef.relpath for ef in dest_db.list_extra_files(new_book_id)}, {'exf', 'sub/recurse'})
        # conflicting files must be renamed, not discarded
        with open(os.path.join(os.path.dirname(dest_db.format_abspath(1, '__COVER_INTERNAL__')), 'exf'), 'w') as f:
            f.write('different')
        copy_one_book(1, src_db, dest_db, duplicate_action='add_formats_to_existing', automerge_action='ignore')
        self.assertEqual({ef.relpath for ef in dest_db.list_extra_files(1)}, {'exf', 'merge conflict/exf', 'sub/recurse'})
        for new_book_id in (1, 4, 5):
            clear_extra_files(new_book_id)

        rdata = copy_one_book(1, src_db, dest_db, duplicate_action='add_formats_to_existing', automerge_action='new record')
        self.assertEqual(rdata['action'], 'automerge')
        for new_book_id in (1, 4, 5):
            self.assertEqual(dest_db.format(new_book_id, 'FMT1'), b'replaced')
            assert_does_not_have_extra_files(new_book_id)
        self.assertEqual(dest_db.format(rdata['new_book_id'], 'FMT1'), b'second-round')
        assert_has_extra_files(rdata['new_book_id'])

        import calibre.db.cache as cache_mod
        import calibre.db.copy_to_library as ctl_mod

        src_db.set_field('tags', {1: ('orig',)})
        orig_cache_prefs, orig_ctl_prefs = cache_mod.prefs, ctl_mod.prefs
        cache_mod.prefs = {'new_book_tags': ('newbook',)}
        ctl_mod.prefs = {'add_new_book_tags_when_importing_books': True}
        try:
            rdata = copy_one_book(1, src_db, dest_db)
            self.assertEqual(('orig', 'newbook'), dest_db.field_for('tags', rdata['new_book_id']))
            ctl_mod.prefs = {'add_new_book_tags_when_importing_books': False}
            rdata = copy_one_book(1, src_db, dest_db)
            self.assertEqual(('orig',), dest_db.field_for('tags', rdata['new_book_id']))
        finally:
            cache_mod.prefs, ctl_mod.prefs = orig_cache_prefs, orig_ctl_prefs

    # }}}

    def test_automerge_annotations(self) -> None:
        from calibre.db.copy_to_library import copy_one_book
        from calibre.utils.date import EPOCH

        src = self.init_cache()
        dest = self.init_cache(self.cloned_library)
        # Two matching records, both of which receive the incoming formats.
        other = copy_one_book(1, src, dest)['new_book_id']
        assert other is not None

        def a(age: int, **kw: object) -> tuple[dict[str, object], float]:
            kw['timestamp'] = (EPOCH + timedelta(seconds=age)).isoformat()
            return kw, float(age)

        older = a(1, type='highlight', uuid='h1', notes='Old')
        newer = a(2, type='highlight', uuid='h1', notes='New')
        kept = a(1, type='bookmark', title='Destination')
        added = a(2, type='bookmark', title='Source')
        removed = a(3, type='highlight', uuid='h2', removed=True)
        dest.set_annotations_for_book(1, 'FMT1', [newer, kept, a(1, type='highlight', uuid='h2')])
        src.set_annotations_for_book(1, 'FMT2', [added], user_type='web', user='Sam')
        dest.set_annotations_for_book(1, 'FMT2', [kept], user_type='web', user='Jo')

        latest = a(4, type='highlight', uuid='h1', notes='Latest')
        for action, incoming, expected in (('ignore', older, newer), ('overwrite', latest, latest)):
            src.set_annotations_for_book(1, 'FMT1', [incoming, added, removed])
            result = copy_one_book(1, src, dest, duplicate_action='add_formats_to_existing', automerge_action=action)
            self.assertIsNone(result['new_book_id'])
            self.assertEqual(result['action'], 'automerge')
            self.assertCountEqual(dest.annotations_map_for_book(1, 'FMT1')['highlight'], [expected[0], removed[0]])
            self.assertCountEqual(dest.annotations_map_for_book(1, 'FMT1')['bookmark'], [kept[0], added[0]])
            self.assertEqual(dest.annotations_map_for_book(1, 'FMT2', 'web', 'Jo'), {'bookmark': [kept[0]]})
            for book_id in (1, other):
                self.assertEqual(dest.annotations_map_for_book(book_id, 'FMT2', 'web', 'Sam'), {'bookmark': [added[0]]})
                self.assertFalse(dest.annotations_map_for_book(book_id, 'FMT2'))
            self.assertCountEqual(dest.all_annotations_for_book(other), src.all_annotations_for_book(1))

        # Annotations only follow a format into books that end up with the incoming file.
        src.set_annotations_for_book(1, 'FMT1', [added])
        for action, merged in (('ignore', False), ('overwrite', True)):
            dest.add_format(1, 'FMT1', BytesIO(b'another edition'), run_hooks=False)
            dest.set_annotations_for_book(1, 'FMT1', [kept])
            dest.set_annotations_for_book(other, 'FMT1', [])
            dest.remove_formats({1: ('FMT2',)})
            dest.set_annotations_for_book(1, 'FMT2', [], user_type='web', user='Sam')
            copy_one_book(1, src, dest, duplicate_action='add_formats_to_existing', automerge_action=action)
            self.assertCountEqual(dest.annotations_map_for_book(1, 'FMT1')['bookmark'], [kept[0], added[0]] if merged else [kept[0]])
            self.assertEqual(dest.annotations_map_for_book(other, 'FMT1'), {'bookmark': [added[0]]})
            self.assertEqual(dest.annotations_map_for_book(1, 'FMT2', 'web', 'Sam'), {'bookmark': [added[0]]})

        # With a conflicting format, "new record" should only copy annotations into the new record.
        before = dest.all_annotations_for_book(1)
        src.set_annotations_for_book(1, 'FMT1', [a(4, type='bookmark', title='Separate copy')])
        result = copy_one_book(1, src, dest, duplicate_action='add_formats_to_existing', automerge_action='new record')
        new_id = result['new_book_id']
        assert new_id is not None
        self.assertCountEqual(dest.all_annotations_for_book(new_id), src.all_annotations_for_book(1))
        self.assertCountEqual(dest.all_annotations_for_book(1), before)

    def test_automerge_bookmarks_with_the_same_title(self) -> None:  # {{{
        from calibre.db.copy_to_library import copy_one_book

        src = self.init_cache()
        dest = self.init_cache(self.cloned_library)
        timestamp = '2026-01-01T00:00:00+00:00'
        mine = {'type': 'bookmark', 'title': 'one', 'pos': 'a', 'timestamp': timestamp}
        theirs = mine | {'pos': 'b', 'timestamp': '2026-02-01T00:00:00+00:00'}
        dest.merge_annotations_for_book(1, 'FMT1', [mine])
        # Copying again must not add more renamed bookmarks, and deleting the
        # bookmark in the source must not delete the one in the destination
        for incoming in (theirs, theirs, {'type': 'bookmark', 'title': 'one', 'removed': True, 'timestamp': '2026-03-01T00:00:00+00:00'}):
            src.set_annotations_for_book(1, 'FMT1', [(incoming, 0.0)])
            copy_one_book(1, src, dest, duplicate_action='add_formats_to_existing', automerge_action='overwrite')
            self.assertCountEqual(dest.annotations_map_for_book(1, 'FMT1')['bookmark'], [mine, theirs | {'title': 'one (2)'}])

    # }}}

    def test_copy_to_library_without_formats(self) -> None:  # {{{
        from calibre.db.copy_to_library import copy_one_book

        actions = ('overwrite', 'ignore', 'new record')
        dest_dbs = {action: self.init_cache(self.cloned_library) for action in actions}
        src_db = self.init_cache()
        src_db.remove_formats({1: src_db.formats(1)})
        self.assertFalse(src_db.formats(1))
        src_db.set_annotations_for_book(1, 'FMT1', [({'type': 'bookmark', 'title': 'Saved', 'timestamp': '1970-01-01T00:00:00Z'}, 0)])
        data = b'extra data without an ebook format'
        src_db.add_extra_files(1, {'data/notes.txt': BytesIO(data)})

        for action, dest_db in dest_dbs.items():
            with self.subTest(automerge_action=action):
                self.assertFalse(dest_db.list_extra_files(1))
                book_ids = dest_db.all_book_ids()
                rdata = copy_one_book(1, src_db, dest_db, duplicate_action='add_formats_to_existing', automerge_action=action)
                self.assertEqual(rdata['action'], 'automerge')
                self.assertIsNone(rdata['new_book_id'])
                self.assertEqual(dest_db.all_book_ids(), book_ids)
                self.assertFalse(dest_db.all_annotations_for_book(1))  # no format was moved
                extra_files = {ef.relpath: ef.file_path for ef in dest_db.list_extra_files(1)}
                self.assertEqual(set(extra_files), {'data/notes.txt'})
                with open(extra_files['data/notes.txt'], 'rb') as f:
                    self.assertEqual(f.read(), data)

    # }}}

    def test_merging_extra_files(self) -> None:  # {{{
        db = self.init_cache()

        def add_extra(book_id: int, relpath: str) -> None:
            db.add_extra_files(book_id, {relpath: BytesIO(f'{book_id}:{relpath}'.encode())})

        def extra_files_for(book_id: int) -> dict[str, str]:

            ans = {}
            for ef in db.list_extra_files(book_id):
                with open(ef.file_path) as f:
                    ans[ef.relpath] = f.read()
            return ans

        add_extra(1, 'one'), add_extra(1, 'sub/one')
        add_extra(2, 'one'), add_extra(2, 'sub/one'), add_extra(2, 'two/two')
        add_extra(3, 'one'), add_extra(3, 'sub/one'), add_extra(3, 'three')

        self.assertEqual(
            extra_files_for(1),
            {
                'one': '1:one',
                'sub/one': '1:sub/one',
            },
        )
        db.merge_extra_files(1, (2, 3))
        self.assertEqual(
            extra_files_for(1),
            {
                'one': '1:one',
                'sub/one': '1:sub/one',
                'merge conflict/one': '2:one',
                'sub/merge conflict/one': '2:sub/one',
                'two/two': '2:two/two',
                'three': '3:three',
                'merge conflict 1/one': '3:one',
                'sub/merge conflict 1/one': '3:sub/one',
            },
        )

    # }}}

    def test_merging_annotations_within_library(self) -> None:  # {{{
        from calibre.db.copy_to_library import merge_annotations_within_library

        db = self.init_cache()
        for book_id in (1, 2, 3):
            db.add_format(book_id, 'FMT1', BytesIO(b'same file'), run_hooks=False)
            db.add_format(book_id, 'FMT2', BytesIO(b'edition %d' % book_id), run_hooks=False)
            bookmark = {'type': 'bookmark', 'title': str(book_id), 'timestamp': '2026-01-01T00:00:00+00:00'}
            for fmt in ('FMT1', 'FMT2'):
                db.merge_annotations_for_book(book_id, fmt, [bookmark])
        merge_annotations_within_library(db, 1, (2, 3))
        for fmt, expected in (('FMT1', '123'), ('FMT2', '1')):
            self.assertCountEqual([b['title'] for b in db.annotations_map_for_book(1, fmt)['bookmark']], expected)

    # }}}

    def test_merging_bookmarks_within_library(self) -> None:  # {{{
        from calibre.db.copy_to_library import merge_annotations_within_library

        db = self.init_cache()

        def bookmark(title: str, pos: str = '', month: int = 1) -> dict[str, str | bool]:
            ans: dict[str, str | bool] = {'type': 'bookmark', 'title': title, 'timestamp': f'2026-{month:02}-01T00:00:00+00:00'}
            ans |= {'pos': pos, 'pos_type': 'epubcfi'} if pos else {'removed': True}
            return ans

        records = {
            1: [bookmark('collides', 'a'), bookmark('deleted in source', 'a'), bookmark('deleted later', month=3), bookmark('deleted earlier')],
            2: [bookmark('collides', 'b', 2), bookmark('collides (2)', 'c'), bookmark('deleted in source', month=2)]
            + [bookmark('deleted later', 'b', 2), bookmark('deleted earlier', 'b', 2)],
            # Already present, under the original and under the new title
            3: [bookmark('collides', 'b'), bookmark('collides (2)', 'c')],
        }
        for book_id, annots in records.items():
            db.add_format(book_id, 'FMT1', BytesIO(b'same file'), run_hooks=False)
            db.merge_annotations_for_book(book_id, 'FMT1', annots)
        merge_annotations_within_library(db, 1, (2, 3))
        bookmarks = db.annotations_map_for_book(1, 'FMT1')['bookmark']
        self.assertEqual(
            {b['title']: b['pos'] for b in bookmarks if not b.get('removed')},
            {
                'collides': 'a',
                'collides (2)': 'c',
                'collides (3)': 'b',
                'deleted in source': 'a',
                'deleted later (2)': 'b',
                'deleted earlier': 'b',
            },
        )

    # }}}

    def test_custom_column_defaults(self) -> None:  # {{{
        "Test that custom column defaults are applied correctly when adding books"
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache()
        # Create an enumeration column with a default value
        cache.create_custom_column(
            'status',
            'Status',
            'enumeration',
            False,
            display={'enum_values': ['new', 'in-progress', 'done'], 'default_value': 'new'},
        )
        cache.close()
        cache = self.init_cache()

        # Test the regression fix: adding a book without a value for the custom
        # column should apply the default value to the new record
        mi_without_fm = Metadata('Test Default Book', authors=('Author One',))
        mi_with_fm = Metadata('Test Default Book', authors=('Author One',))
        mi_with_fm.set_user_metadata('#status', cache.field_metadata.custom_field_metadata()['#status'])
        for mi in (mi_without_fm, mi_with_fm):
            book_id = cache.create_book_entry(mi)
            self.assertIsNotNone(book_id)
            self.assertEqual(cache.field_for('#status', book_id), 'new', 'Default value not applied to new book entry')

        # Test the original bug fix: duplicating a book that already has a value
        # for the custom column should preserve that value, not override with the default
        cache.set_field('#status', {book_id: 'done'})
        self.assertEqual(cache.field_for('#status', book_id), 'done')
        mi = cache.get_metadata(book_id)
        dup_book_id = cache.create_book_entry(mi)
        self.assertIsNotNone(dup_book_id)
        self.assertEqual(
            cache.field_for('#status', dup_book_id),
            'done',
            'Duplicated book value was overridden by column default value',
        )

    # }}}
