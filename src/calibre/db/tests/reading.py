#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import datetime
import os
import shutil
import unittest
from contextlib import redirect_stderr
from io import BytesIO, StringIO
from time import time
from typing import TYPE_CHECKING
from unittest.mock import patch

from calibre.db.tests.base import BaseTest, days_later
from calibre.utils.date import local_tz, utc_tz
from calibre.utils.localization import calibre_langcode_to_name
from calibre.utils.search_query_parser import ParseException

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator

    from apsw import Cursor

    from calibre.db.categories import Tag

    type CategoriesSnapshot = dict[str, list[tuple[str, int | None, int, float, str | None, frozenset[int]]]]


def p(x: str) -> datetime.datetime:
    # Use local midnight so that the date is the same in the local timezone,
    # which is what date searches and sorting operate in, regardless of the
    # timezone the tests are run in.
    return datetime.datetime.strptime(x, '%Y-%m-%d').replace(tzinfo=local_tz)


class ReadingTest(BaseTest):
    def test_read(self) -> None:  # {{{
        "Test the reading of data from the database"
        cache = self.init_cache(self.library_path)
        tests = {
            3: {
                'title': 'Unknown',
                'sort': 'Unknown',
                'authors': ('Unknown',),
                'author_sort': 'Unknown',
                'series': None,
                'series_index': 1.0,
                'rating': None,
                'tags': (),
                'formats': (),
                'identifiers': {},
                'timestamp': datetime.datetime(2011, 9, 7, 19, 54, 41, tzinfo=utc_tz),
                'pubdate': datetime.datetime(2011, 9, 7, 19, 54, 41, tzinfo=utc_tz),
                'last_modified': datetime.datetime(2011, 9, 7, 19, 54, 41, tzinfo=utc_tz),
                'publisher': None,
                'languages': (),
                'comments': None,
                '#enum': None,
                '#authors': (),
                '#date': None,
                '#rating': None,
                '#series': None,
                '#series_index': None,
                '#tags': (),
                '#yesno': None,
                '#comments': None,
                'size': None,
            },
            2: {
                'title': 'Title One',
                'sort': 'One',
                'authors': ('Author One',),
                'author_sort': 'One, Author',
                'series': 'A Series One',
                'series_index': 1.0,
                'tags': ('Tag One', 'Tag Two'),
                'formats': ('FMT1',),
                'rating': 4.0,
                'identifiers': {'test': 'one'},
                'timestamp': datetime.datetime(2011, 9, 5, 21, 6, tzinfo=utc_tz),
                'pubdate': datetime.datetime(2011, 9, 5, 21, 6, tzinfo=utc_tz),
                'publisher': 'Publisher One',
                'languages': ('eng',),
                'comments': '<p>Comments One</p>',
                '#enum': 'One',
                '#authors': ('Custom One', 'Custom Two'),
                '#date': datetime.datetime(2011, 9, 5, 6, 0, tzinfo=utc_tz),
                '#rating': 2.0,
                '#series': 'My Series One',
                '#series_index': 1.0,
                '#tags': ('My Tag One', 'My Tag Two'),
                '#yesno': True,
                '#comments': '<div>My Comments One<p></p></div>',
                'size': 9,
            },
            1: {
                'title': 'Title Two',
                'sort': 'Title Two',
                'authors': ('Author Two', 'Author One'),
                'author_sort': 'Two, Author & One, Author',
                'series': 'A Series One',
                'series_index': 2.0,
                'rating': 6.0,
                'tags': ('Tag One', 'News'),
                'formats': ('FMT1', 'FMT2'),
                'identifiers': {'test': 'two'},
                'timestamp': datetime.datetime(2011, 9, 6, 6, 0, tzinfo=utc_tz),
                'pubdate': datetime.datetime(2011, 8, 5, 6, 0, tzinfo=utc_tz),
                'publisher': 'Publisher Two',
                'languages': ('deu',),
                'comments': '<p>Comments Two</p>',
                '#enum': 'Two',
                '#authors': ('My Author Two',),
                '#date': datetime.datetime(2011, 9, 1, 6, 0, tzinfo=utc_tz),
                '#rating': 4.0,
                '#series': 'My Series Two',
                '#series_index': 3.0,
                '#tags': ('My Tag Two',),
                '#yesno': False,
                '#comments': '<div>My Comments Two<p></p></div>',
                'size': 9,
            },
        }
        for book_id, test in tests.items():
            for field, expected_val in test.items():
                val = cache.field_for(field, book_id)
                if isinstance(val, tuple) and 'authors' not in field and 'languages' not in field:
                    val, expected_val = set(val), set(expected_val)
                self.assertEqual(expected_val, val, f'Book id: {book_id} Field: {field} failed: {expected_val!r} != {val!r}')
        # unknown fields return the default value
        self.assertEqual('d', cache.field_for('#unknown', 1, 'd'))
        self.assertEqual({1: 'd', 2: 'd'}, cache.all_field_for('#unknown', (1, 2), 'd'))
        # }}}

    def test_sorting(self) -> None:  # {{{
        "Test sorting"
        cache = self.init_cache()
        ae = self.assertEqual

        lmap = {x: cache.field_for('languages', x) for x in (1, 2, 3)}
        lq = sorted(lmap, key=lambda x: calibre_langcode_to_name((lmap[x] or ('',))[0]))
        for field, order in {
            'title': [2, 1, 3],
            'authors': [2, 1, 3],
            'series': [3, 1, 2],
            'tags': [3, 1, 2],
            'rating': [3, 2, 1],
            # 'identifiers': [3, 2, 1], There is no stable sort since 1 and
            # 2 have the same identifier keys
            # 'last_modified': [3, 2, 1], There is no stable sort as two
            # records have the exact same value
            'timestamp': [2, 1, 3],
            'pubdate': [1, 2, 3],
            'publisher': [3, 2, 1],
            'languages': lq,
            'comments': [3, 2, 1],
            '#enum': [3, 2, 1],
            '#authors': [3, 2, 1],
            '#date': [3, 1, 2],
            '#rating': [3, 2, 1],
            '#series': [3, 2, 1],
            '#tags': [3, 2, 1],
            '#yesno': [2, 1, 3],
            '#comments': [3, 2, 1],
            'id': [1, 2, 3],
        }.items():
            x = list(reversed(order))
            ae(order, cache.multisort([(field, True)], ids_to_sort=x), f'Ascending sort of {field} failed')
            ae(x, cache.multisort([(field, False)], ids_to_sort=order), f'Descending sort of {field} failed')

        # Test sorting of is_multiple fields.

        # Author like fields should be sorted by generating sort names from the
        # actual values in entry order
        for field in ('authors', '#authors'):
            ae(
                cache.set_field(field, {1: ('aa bb', 'bb cc', 'cc dd'), 2: ('bb aa', 'xx yy'), 3: ('aa bb', 'bb aa')}),
                {1, 2, 3},
            )
            ae([2, 3, 1], cache.multisort([(field, True)], ids_to_sort=(1, 2, 3)))
            ae([1, 3, 2], cache.multisort([(field, False)], ids_to_sort=(1, 2, 3)))

        # All other is_multiple fields should be sorted by sorting the values
        # for each book and using that as the sort key
        for field in ('tags', '#tags'):
            ae(cache.set_field(field, {1: ('b', 'a'), 2: ('c', 'y'), 3: ('b', 'z')}), {1, 2, 3})
            ae([1, 3, 2], cache.multisort([(field, True)], ids_to_sort=(1, 2, 3)))
            ae([2, 3, 1], cache.multisort([(field, False)], ids_to_sort=(1, 2, 3)))

        # Test tweak to sort dates by visible format
        from calibre.utils.config_base import Tweak

        ae(cache.set_field('pubdate', {1: p('2001-3-3'), 2: p('2002-2-3'), 3: p('2003-1-3')}), {1, 2, 3})
        ae([1, 2, 3], cache.multisort([('pubdate', True)]))
        with Tweak('gui_pubdate_display_format', 'MMM'), Tweak('sort_dates_using_visible_fields', True):
            c2 = self.init_cache()
            ae([3, 2, 1], c2.multisort([('pubdate', True)]))
        # A leap day must sort when the visible format has no year
        ae(cache.set_field('pubdate', {1: p('2024-2-29'), 2: p('2023-3-1'), 3: p('2022-1-3')}), {1, 2, 3})
        with Tweak('gui_pubdate_display_format', 'd MMM'), Tweak('sort_dates_using_visible_fields', True):
            c2 = self.init_cache()
            ae([3, 1, 2], c2.multisort([('pubdate', True)]))
        # Books with no date must sort first, on either side of UTC
        ae(cache.set_field('pubdate', {1: p('2022-1-1'), 2: None, 3: p('2023-12-31')}), {1, 2, 3})
        for offset in (-5, 5):
            tz = datetime.timezone(datetime.timedelta(hours=offset))
            for fmt in ('d MMM', 'hh:mm'):
                with patch('calibre.utils.date.local_tz', tz), Tweak('gui_pubdate_display_format', fmt), Tweak('sort_dates_using_visible_fields', True):
                    c2 = self.init_cache()
                    self.assertEqual(2, c2.multisort([('pubdate', True)])[0], f'{fmt} UTC{offset:+}')

        # Test bool sorting when not tristate
        cache.set_pref('bools_are_tristate', False)
        c2 = self.init_cache()
        ae([2, 3, 1], c2.multisort([('#yesno', True), ('id', False)]))

        # Test subsorting
        ae([3, 2, 1], cache.multisort([('identifiers', True), ('title', True)]), 'Subsort failed')
        from calibre.ebooks.metadata.book.base import Metadata

        for i in range(7):
            cache.create_book_entry(Metadata(f'title{i}'), apply_import_tags=False)
        cache.create_custom_column('one', 'CC1', 'int', False)
        cache.create_custom_column('two', 'CC2', 'int', False)
        cache.create_custom_column('three', 'CC3', 'int', False)
        cache.close()
        cache = self.init_cache()
        cache.set_field('#one', {(i + (5 * m)): m for m in (0, 1) for i in range(1, 6)})
        cache.set_field('#two', {i + (m * 3): m for m in (0, 1, 2) for i in (1, 2, 3)})
        cache.set_field('#two', {10: 2})
        cache.set_field('#three', {i: i for i in range(1, 11)})
        ae(
            list(range(1, 11)),
            cache.multisort([('#one', True), ('#two', True)], ids_to_sort=sorted(cache.all_book_ids())),
        )
        ae(
            [4, 5, 1, 2, 3, 7, 8, 9, 10, 6],
            cache.multisort([('#one', True), ('#two', False)], ids_to_sort=sorted(cache.all_book_ids())),
        )
        ae(
            [5, 4, 3, 2, 1, 10, 9, 8, 7, 6],
            cache.multisort([('#one', True), ('#two', False), ('#three', False)], ids_to_sort=sorted(cache.all_book_ids())),
        )

    # }}}

    def test_get_metadata(self) -> None:  # {{{
        "Test get_metadata() returns the same data for both backends"
        from calibre.library.database2 import LibraryDatabase2

        old = LibraryDatabase2(self.library_path)
        old_metadata = {i: old.get_metadata(i, index_is_id=True, get_cover=True, cover_as_data=True) for i in range(1, 4)}
        for mi in old_metadata.values():
            mi.format_metadata = dict(mi.format_metadata)
            if mi.formats:
                mi.formats = tuple(mi.formats)
        old.conn.close()
        old = None

        cache = self.init_cache(self.library_path)

        new_metadata = {i: cache.get_metadata(i, get_cover=True, cover_as_data=True) for i in range(1, 4)}
        cache = None
        for mi2, mi1 in zip(list(new_metadata.values()), list(old_metadata.values())):
            self.compare_metadata(mi1, mi2, exclude=('pages',))

    # }}}

    def test_serialize_metadata(self) -> None:  # {{{
        from calibre.library.field_metadata import fm_as_dict
        from calibre.utils.serialize import json_dumps, json_loads, msgpack_dumps, msgpack_loads

        cache = self.init_cache(self.library_path)
        fm = cache.field_metadata
        for d, l in ((json_dumps, json_loads), (msgpack_dumps, msgpack_loads)):
            fm2 = l(d(fm))
            self.assertEqual(fm_as_dict(fm), fm_as_dict(fm2))
        for i in range(1, 4):
            mi = cache.get_metadata(i, get_cover=True, cover_as_data=True)
            rmi = msgpack_loads(msgpack_dumps(mi))
            self.compare_metadata(mi, rmi, exclude='format_metadata has_cover formats id pages'.split())
            rmi = json_loads(json_dumps(mi))
            self.compare_metadata(mi, rmi, exclude='format_metadata has_cover formats id pages'.split())

    # }}}

    def test_number_format(self) -> None:  # {{{
        "Test that number formats, which can come from untrusted sources, can only format the value itself"
        from calibre.ebooks.metadata.book.base import Metadata

        def formatted(number_format: str, value: float | str) -> str | None:
            mi = Metadata('title')
            mi.set_user_metadata('#x', {'datatype': 'float', 'name': 'x', 'is_multiple': {}, 'display': {'number_format': number_format}, '#value#': value})
            return mi.format_field('#x')[1]

        for number_format, expected in (('{}', '1234.5'), ('{0:.2f}', '1234.50'), ('${:,.2f}', '$1,234.50'), ('{{{0!s}}}', '{1234.5}')):
            self.assertEqual(formatted(number_format, 1234.5), expected, number_format)
        for number_format in (
            '{0.real}',
            '{.__class__}',
            '{0[0]}',
            '{x}',
            '{1}',
            '{0:{0.real}}',
            '{:{.__class__}}',
            '{0} {0.real}',
            '{',
            '{0:101}',
            '{0:.101f}',
            '{0:0>1000000000}',
            '{0:\u0661\u0660\u0660\u0660}',  # non-ASCII digits are accepted by str.format()
            '{0}' * 100,
        ):
            self.assertEqual(formatted(number_format, 1234.5), '1234.5', number_format)
        self.assertEqual(formatted('{0:0100.2f}', 1.5), f'{1.5:0100.2f}')
        # Only numbers are formatted, not, for example, nested records
        self.assertEqual(formatted('<{0}>', 'x'), 'x')

    # }}}

    def test_template_number_format_limits(self) -> None:  # {{{
        "Test that templates cannot use format strings to access attributes or use up memory"
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('A title')
        mi.rating = 8

        def evaluate(template: str) -> str:
            return SafeFormat().safe_format(template, mi, 'ERROR', mi)

        self.assertEqual(evaluate("program: format_number(1234.5, '{0:,.2f}')"), '1,234.50')
        self.assertEqual(evaluate("program: format_number(5, '05d')"), '00005')
        self.assertEqual(evaluate('{title:.5000}'), 'A title')  # only truncates
        # Templates allow wider and longer formats than columns
        self.assertEqual(len(evaluate("program: format_number(1, '{0:x>150}')")), 150)
        self.assertIn('x' * 500, evaluate(f"program: format_number(1, '{'x' * 500}{{0}}')"))
        for fmt in ('{0.__class__}', '{0:x>400000000}', '{0:.400000000f}', '{0:x>1001}', '{0:{0}}', '{0}' * 700):
            self.assertEqual(evaluate(f"program: format_number(1, '{fmt}')"), '', fmt)
        for template in (
            '{title:x>400000000}',
            '{title:0400000000}',
            "program: template('[[title:>400000000]]')",
            '{title:\u0664\u0660\u0660\u0660\u0660}',
            '{rating:.400000000f}',
        ):
            self.assertIn('Invalid format specification', evaluate(template), template)
        self.assertEqual(len(evaluate('{title:x>1000}')), 1000)

    # }}}

    def test_get_cover(self) -> None:  # {{{
        "Test cover() returns the same data for both backends"
        from calibre.library.database2 import LibraryDatabase2

        old = LibraryDatabase2(self.library_path)
        covers = {i: old.cover(i, index_is_id=True) for i in old.all_ids()}
        old.conn.close()
        old = None
        cache = self.init_cache(self.library_path)
        for book_id, cdata in covers.items():
            self.assertEqual(cdata, cache.cover(book_id), 'Reading of cover failed')
            f = cache.cover(book_id, as_file=True)
            try:
                self.assertEqual(cdata, f.read() if f else f, 'Reading of cover as file failed')
            finally:
                if f:
                    f.close()
            if cdata:
                with open(cache.cover(book_id, as_path=True), 'rb') as f:
                    self.assertEqual(cdata, f.read(), 'Reading of cover as path failed')
            else:
                self.assertEqual(cdata, cache.cover(book_id, as_path=True), 'Reading of null cover as path failed')
        buf = BytesIO()
        self.assertFalse(cache.copy_cover_to(99999, buf), 'copy_cover_to() did not return False for non-existent book_id')
        self.assertFalse(cache.copy_cover_to(3, buf), 'copy_cover_to() did not return False for non-existent cover')
        self.assertTrue(cache.copy_cover_to(1, buf))
        self.assertEqual(buf.getvalue(), covers[1])
        cover_path = os.path.join(self.library_path, cache.field_for('path', 1), 'cover.jpg')
        self.assertFalse(cache.copy_cover_to(1, cover_path))
        with open(cover_path, 'r+b') as f:
            self.assertFalse(cache.copy_cover_to(1, f), 'copy_cover_to() did not return False for a stream open on the cover')
            self.assertEqual(f.tell(), 0)

    # }}}

    def test_searching(self) -> None:  # {{{
        "Test searching returns the same data for both backends"
        from calibre.library.database2 import LibraryDatabase2

        old = LibraryDatabase2(self.library_path)
        oldvals = {
            query: set(old.search_getting_ids(query, ''))
            for query in (
                # Date tests
                'date:9/6/2011',
                'date:true',
                'date:false',
                'pubdate:1/9/2011',
                '#date:true',
                'date:<100_daysago',
                'date:>9/6/2011',
                '#date:>9/1/2011',
                '#date:=2011',
                # Number tests
                'rating:3',
                'rating:>2',
                'rating:=2',
                'rating:true',
                'rating:false',
                'rating:>4',
                'tags:#<2',
                'tags:#>7',
                'cover:false',
                'cover:true',
                '#float:>11',
                '#float:<1k',
                '#float:10.01',
                '#float:false',
                'series_index:1',
                'series_index:<3',
                # Bool tests
                '#yesno:true',
                '#yesno:false',
                '#yesno:_yes',
                '#yesno:_no',
                '#yesno:_empty',
                # Keypair tests
                'identifiers:true',
                'identifiers:false',
                'identifiers:test',
                'identifiers:test:false',
                'identifiers:test:one',
                'identifiers:t:n',
                'identifiers:=test:=two',
                'identifiers:x:y',
                'identifiers:z',
                # Text tests
                'title:="Title One"',
                'title:"=Title One"',
                'title:~title',
                '#enum:=one',
                '#enum:tw',
                '#enum:false',
                '#enum:true',
                'series:one',
                'tags:one',
                'tags:true',
                'tags:false',
                'uuid:2',
                'one',
                '20.02',
                '"publisher one"',
                '"my comments one"',
                'series_sort:one',
                # User categories
                '@Good Authors:One',
                '@Good Series.good tags:two',
                # Cover/Formats
                'cover:true',
                'cover:false',
                'formats:true',
                'formats:false',
                'formats:#>1',
                'formats:#=1',
                'formats:=fmt1',
                'formats:=fmt2',
                'formats:=fmt1 or formats:fmt2',
                '#formats:true',
                '#formats:false',
                '#formats:fmt1',
                '#formats:fmt2',
                '#formats:fmt1 and #formats:fmt2',
            )
        }
        old.conn.close()
        old = None

        cache = self.init_cache(self.cloned_library)
        for query, ans in oldvals.items():
            nr = cache.search(query, '')
            self.assertEqual(ans, nr, f'Old result: {ans!r} != New result: {nr!r} for search: {query}')

        # Test searching by id, which was introduced in the new backend
        self.assertEqual(cache.search('id:1', ''), {1})
        self.assertEqual(cache.search('id:>1', ''), {2, 3})

        # Regex identifier types with true/false
        orig_ids = {k: cache.field_for('identifiers', k) for k in (1, 2, 3)}
        cache.set_field('identifiers', {1: {'isbn': '1'}, 2: {'doi': '2'}, 3: {}})
        self.assertEqual(cache.search('identifiers:~^is:true'), {1})
        self.assertEqual(cache.search('identifiers:~^is:false'), {2, 3})
        self.assertEqual(cache.search('identifiers:isbn:false'), {2, 3})
        # An explicit prefix matches true/false as values
        cache.set_field('identifiers', {1: {'test': 'false'}, 2: {'test': 'true'}, 3: {}})
        self.assertEqual(cache.search('identifiers:=test:=false'), {1})
        self.assertEqual(cache.search('identifiers:=test:=true'), {2})
        self.assertEqual(cache.search('identifiers:test:~^true$'), {2})
        self.assertEqual(cache.search('identifiers:test:true'), {1, 2})
        # Case sensitive searching applies to identifier values
        from calibre.db.search import KeyPairSearch

        kps = KeyPairSearch()

        def fi() -> Iterator[tuple[dict[str, str], set[int]]]:
            yield {'ref': 'AbC123'}, {1}
            yield {'ref': 'abc123'}, {2}

        for q, cs, ans in (
            ('ref:AbC', False, {1, 2}),
            ('ref:AbC', True, {1}),
            ('Ref:=abc123', True, {2}),
            ('ref:~^A', True, {1}),
            ('ref:True', True, {1, 2}),
        ):
            self.assertEqual(kps(q, fi, {1, 2, 3}, True, cs), ans, f'{q} with case_sensitive={cs}')
        cache.set_field('identifiers', orig_ids)

        # Numeric/rating searches with relops in the old db were incorrect, so
        # test them specifically here
        cache.set_field('rating', {1: 4, 2: 2, 3: 5})
        self.assertEqual(cache.search('rating:>2'), set())
        self.assertEqual(cache.search('rating:>=2'), {1, 3})
        self.assertEqual(cache.search('rating:<2'), {2})
        self.assertEqual(cache.search('rating:<=2'), {1, 2, 3})
        self.assertEqual(cache.search('rating:<=2'), {1, 2, 3})
        self.assertEqual(cache.search('rating:=2'), {1, 3})
        self.assertEqual(cache.search('rating:2'), {1, 3})
        self.assertEqual(cache.search('rating:!=2'), {2})

        cache.field_metadata.all_metadata()['#rating']['display']['allow_half_stars'] = True
        cache.set_field('#rating', {1: 3, 2: 4, 3: 9})
        self.assertEqual(cache.search('#rating:1'), set())
        self.assertEqual(cache.search('#rating:1.5'), {1})
        self.assertEqual(cache.search('#rating:>4'), {3})
        self.assertEqual(cache.search('#rating:2'), {2})
        self.assertEqual(cache.search('#rating:nan'), set())
        self.assertEqual(cache.search('#rating:inf'), set())
        self.assertEqual(cache.search('#rating:<inf'), {1, 2, 3})
        self.assertEqual(cache.search('#rating:>1e400'), set())
        # Ordering comparisons use the exact value, not the nearest half star
        self.assertEqual(cache.search('#rating:>1.4'), {1, 2, 3})
        self.assertEqual(cache.search('#rating:<1.6'), {1})
        self.assertEqual(cache.search('#rating:>=1.6'), {2, 3})
        self.assertEqual(cache.search('#rating:<=1.4'), set())
        self.assertEqual(cache.search('#rating:>=1.5'), {1, 2, 3})
        self.assertEqual(cache.search('#rating:!=1.6'), {2, 3})
        # Unqualified numbers must match ratings the same way as qualified ones
        self.assertEqual(cache.search('1.5'), {1})
        self.assertEqual(cache.search('4.5'), {3})
        self.assertEqual(cache.search('2'), {1, 2, 3})
        self.assertEqual(cache.search('2.2'), {2})
        self.assertEqual(cache.search('0.2'), set())
        self.assertEqual(cache.search('nan'), set())
        self.assertEqual(cache.search('1e400'), set())
        for q in ('1.3', '1.5', '2', '2.2', '2.5', '4.5', '4.6'):
            # Whole star columns reject non-integer qualified queries
            expected = cache.search('rating:' + q) if q.isdigit() else set()
            expected |= cache.search('#rating:' + q)
            self.assertEqual(cache.search(q), expected, q)

        # template searches
        # Test text search
        self.assertEqual(cache.search('template:"{#formats}#@#:t:fmt1"'), {1, 2})
        self.assertEqual(cache.search('template:"{authors}#@#:t:=Author One"'), {2})
        cache.set_field('pubdate', {1: p('2001-02-06'), 2: p('2001-10-06'), 3: p('2001-06-06')})
        cache.set_field('timestamp', {1: p('2002-02-06'), 2: p('2000-10-06'), 3: p('2001-06-06')})
        # Test numeric compare search
        self.assertEqual(
            cache.search("template:\"program: floor(days_between(field('pubdate'), field('timestamp')))#@#:n:>0\""),
            {2, 3},
        )
        # Test date search
        self.assertEqual(cache.search('template:{pubdate}#@#:d:<2001-09-01"'), {1, 3})
        # Test that the precision of a date search comes from the fields
        # present in the query, not from the separators used
        self.assertEqual(cache.search('pubdate:"6 Oct 2001"'), {2})
        self.assertEqual(cache.search('pubdate:"6 Oct 2001 10am"'), {2})
        self.assertEqual(cache.search('pubdate:6.Oct.2001'), {2})
        self.assertEqual(cache.search('pubdate:6Oct2001'), {2})
        self.assertEqual(cache.search('pubdate:"October 2001"'), {2})
        self.assertEqual(cache.search('pubdate:"October 2001 10am"'), {2})
        self.assertEqual(cache.search('pubdate:">Feb 6, 2001"'), {2, 3})
        self.assertEqual(cache.search('pubdate:"<=June 2001"'), {1, 3})
        self.assertEqual(cache.search('pubdate:"2001 AD"'), {1, 2, 3})
        self.assertEqual(cache.search('pubdate:2001-06'), {3})
        self.assertEqual(cache.search('pubdate:>2001-02-06'), {2, 3})
        self.assertEqual(cache.search('pubdate:10.2001'), {2})
        self.assertEqual(cache.search('pubdate:2001.10'), {2})
        self.assertEqual(cache.search('pubdate:<6.2001'), {1})
        self.assertRaises(ParseException, cache.search, 'pubdate:13.2001')
        # Test relative date searches
        from calibre.db.search import months_ago
        from calibre.utils.date import now

        old_pubdates = {i: cache.field_for('pubdate', i) for i in (1, 2, 3)}
        today = now()
        dates = {i: months_ago(today, m).replace(day=15, hour=12) for i, m in ((1, 0), (2, 1), (3, 14))}

        def ids_where(pred: Callable[[datetime.datetime], bool]) -> set[int]:
            return {i for i, d in dates.items() if pred(d)}

        cache.set_field('pubdate', dates)
        try:
            self.assertEqual(cache.search('pubdate:thismonth'), {1})
            self.assertEqual(cache.search('pubdate:lastmonth'), {2})
            self.assertEqual(cache.search('pubdate:_lastmonth'), {2})
            self.assertEqual(cache.search('pubdate:1monthsago'), {2})
            self.assertEqual(cache.search('pubdate:>=1monthsago'), {1, 2})
            self.assertEqual(cache.search('pubdate:2_monthsago'), set())
            self.assertEqual(cache.search('pubdate:14monthsago'), {3})
            self.assertEqual(cache.search('pubdate:<13monthsago'), {3})
            self.assertEqual(cache.search('pubdate:thisyear'), ids_where(lambda d: d.year == today.year))
            self.assertEqual(cache.search('pubdate:_thisyear'), ids_where(lambda d: d.year == today.year))
            self.assertEqual(cache.search('pubdate:lastyear'), ids_where(lambda d: d.year == today.year - 1))
            self.assertEqual(cache.search('pubdate:1yearsago'), ids_where(lambda d: d.year == today.year - 1))
            self.assertEqual(cache.search('pubdate:<1_yearsago'), ids_where(lambda d: d.year < today.year - 1))
            self.assertEqual(cache.search('pubdate:>=0yearsago'), ids_where(lambda d: d.year == today.year))
            self.assertRaises(ParseException, cache.search, 'pubdate:xmonthsago')
            self.assertRaises(ParseException, cache.search, 'pubdate:99999yearsago')
            self.assertRaisesRegex(ParseException, 'out of range', cache.search, 'pubdate:99999monthsago')
            self.assertRaisesRegex(ParseException, 'out of range', cache.search, 'pubdate:9999999999daysago')
        finally:
            cache.set_field('pubdate', old_pubdates)
        # Test boolean search
        self.assertEqual(cache.search('template:{series}#@#:b:true'), {1, 2})
        self.assertEqual(cache.search('template:{series}#@#:b:false'), {3})

        # test primary search
        cache.set_field('title', {1: 'Gravity’s Raiñbow'})
        self.assertEqual(cache.search('title:"Gravity\'s Rainbow"'), {1})
        # Note that the old db searched uuid for un-prefixed searches, the new
        # db does not, for performance

    # }}}

    def test_get_categories(self) -> None:  # {{{
        "Check that get_categories() returns the same data for both backends"
        from calibre.library.database2 import LibraryDatabase2

        old = LibraryDatabase2(self.library_path)
        old_categories = old.get_categories()
        old.conn.close()
        cache = self.init_cache(self.library_path)
        new_categories = cache.get_categories()
        self.assertEqual(
            set(old_categories),
            set(new_categories),
            'The set of old categories is not the same as the set of new categories',
        )

        def compare_category(category: str, old: Tag, new: Tag) -> None:
            for attr in (
                'name',
                'original_name',
                'id',
                'count',
                'is_hierarchical',
                'is_editable',
                'is_searchable',
                'id_set',
                'avg_rating',
                'sort',
                'use_sort_as_name',
                'category',
            ):
                oval, nval = getattr(old, attr), getattr(new, attr)
                if (
                    (category in {'rating', '#rating'} and attr in {'id_set', 'sort'})
                    or (category == 'series' and attr == 'sort')  # Sorting is wrong in old
                    or (category == 'identifiers' and attr == 'id_set')
                    or (category == '@Good Series')  # Sorting is wrong in old
                    or (category == 'news' and attr in {'count', 'id_set'})
                    or (category == 'formats' and attr == 'id_set')
                ):
                    continue
                self.assertEqual(
                    oval,
                    nval,
                    f'The attribute {attr} for {old.name} in category {category} does not match. Old is {oval!r}, New is {nval!r}',
                )

        for category in old_categories:
            old, new = old_categories[category], new_categories[category]
            self.assertEqual(len(old), len(new), f'The number of items in the category {category} is not the same')
            for o, n in zip(old, new):
                compare_category(category, o, n)

    # }}}

    def test_categories_cache(self) -> None:  # {{{
        "Test the cache of computed categories used to speed up the Tag browser"
        from calibre.db.cache import category_quiet_writes

        # A name wrongly listed as quiet means the Tag browser displays stale
        # data, so check that the list contains only write APIs and that the
        # writes that obviously do change the categories are absent
        self.assertEqual(
            set(),
            category_quiet_writes
            & {
                'add_books',
                'create_custom_column',
                'delete_custom_column',
                'merge_book_metadata',
                'reload_from_db',
                'remove_books',
                'remove_items',
                'rename_items',
                'set_link_map',
                'set_pref',
                'set_sort_for_authors',
            },
            'These writes change the categories, they must not be listed as quiet',
        )

        cache = self.init_cache(self.library_path)
        cc = cache.categories_cache

        # The cache hands out shallow copies of its Tag objects, which must
        # have every slot of the original
        import copy

        from calibre.db.categories import Tag

        tag = Tag('x')
        for i, k in enumerate(Tag.__slots__):
            setattr(tag, k, (k, i))
        c = copy.copy(tag)
        self.assertIsNot(tag, c)
        for k in Tag.__slots__:
            self.assertIs(getattr(tag, k), getattr(c, k), f'Copying a Tag does not copy {k}')

        def names(category: str, **kw: str | bool | tuple[int, ...]) -> list[tuple[str, str, int]]:
            return [(t.name, t.original_name, t.count) for t in cache.get_categories(**kw)[category]]

        # A cached category must not be affected by changes made to the Tag
        # objects handed out for it, as the Tag browser modifies them when
        # building its tree for hierarchical categories
        cache.set_pref('categories_using_hierarchy', ['tags'])
        cache.set_field('tags', {1: ['A.B', 'A.C'], 2: ['A.B']})
        expected = names('tags')
        self.assertEqual([('A.B', 'A.B', 2), ('A.C', 'A.C', 1)], expected)
        for i in range(3):
            tags = cache.get_categories()['tags']
            self.assertEqual(expected, [(t.name, t.original_name, t.count) for t in tags])
            for tag in tags:  # what the Tag browser does to a hierarchical item
                tag.original_name, tag.name = tag.name, tag.name.rpartition('.')[2]
                tag.is_hierarchical = '5state'
                tag.state = 1
                tag.avg_rating = None
                tag.id_set = tag.id_set | {1000 + i}

        # A cached category must be recomputed once its own field changes
        cache.set_field('tags', {2: ['A.D']})
        self.assertEqual([('A.B', 'A.B', 1), ('A.C', 'A.C', 1), ('A.D', 'A.D', 1)], names('tags'))

        # Categories restricted to a set of books must not be cached, as the
        # cache is keyed only on the category
        self.assertEqual([('A.D', 'A.D', 1)], names('tags', book_ids=(2,)))
        self.assertEqual([('A.B', 'A.B', 1), ('A.C', 'A.C', 1), ('A.D', 'A.D', 1)], names('tags'))

        # The value of a composite category is computed from a template that can
        # reference any field, so while one is present an edit to any field at
        # all must be taken to change what the Tag browser shows. The test
        # library has the composite category #comp_tags.
        fm = cache.field_metadata
        before = cc.fingerprint(fm)
        cache.set_field('comments', {1: 'a new comment'})
        self.assertNotEqual(before, cc.fingerprint(fm), 'A composite category must make every field relevant')

        # Without a composite category only the fields the categories are built
        # from matter
        cache.delete_custom_column(label='comp_tags')
        cache = self.init_cache(self.library_path)
        cc, fm = cache.categories_cache, cache.field_metadata
        cache.set_field('tags', {1: ['A.B', 'A.C']})
        before = cc.fingerprint(fm)
        cache.set_field('comments', {1: 'another new comment'})
        self.assertEqual(before, cc.fingerprint(fm), 'Editing comments must not invalidate the Tag browser')
        cache.set_field('tags', {1: ['A.E']})
        self.assertNotEqual(before, cc.fingerprint(fm), 'Editing tags must invalidate the Tag browser')

        # A write that is not listed as quiet invalidates everything
        before = cc.fingerprint(fm)
        cache.set_pref('some-pref', 'some-value')
        self.assertNotEqual(before, cc.fingerprint(fm))

        # When a Virtual library is in use, which books it matches, and so the
        # item counts, can change because of an edit to any field at all
        before, before_all = cc.fingerprint(fm), cc.fingerprint(fm, all_fields=True)
        cache.set_field('title', {1: 'A brand new title'})
        self.assertEqual(before, cc.fingerprint(fm), 'Editing a title must not invalidate the Tag browser')
        self.assertNotEqual(before_all, cc.fingerprint(fm, all_fields=True), 'Editing a title must invalidate a Virtual library')

    # }}}

    def test_incremental_categories(self) -> None:  # {{{
        "Test refreshing only the changed items of a cached category"
        import random
        from unittest.mock import patch

        from calibre.db import categories
        from calibre.db.categories import insert_changed_items

        # Inserting into a sorted list must refuse items with equal sort keys,
        # whose order would not match the order of a full recompute
        cats = [1, 3, 5]
        self.assertTrue(insert_changed_items(cats, [4, 0, 6], lambda x: x))
        self.assertEqual([0, 1, 3, 4, 5, 6], cats)
        self.assertFalse(insert_changed_items([1, 3, 5], [3], lambda x: x))
        self.assertFalse(insert_changed_items([1, 3, 5], [2, 2], lambda x: x))

        cache = self.init_cache(self.library_path)
        cc = cache.categories_cache
        book_ids = sorted(cache.all_book_ids())
        combos = tuple((sort, fl) for sort in ('name', 'popularity', 'rating') for fl in (False, True))
        cache.set_pref('categories_using_hierarchy', ['tags'])

        def snapshot(sort: str, fl: bool) -> CategoriesSnapshot:
            return {
                category: [(t.name, t.id, t.count, t.avg_rating, t.sort, frozenset(t.id_set)) for t in tags]
                for category, tags in cache.get_categories(sort=sort, first_letter_sort=fl).items()
            }

        def current() -> dict[tuple[str, bool], CategoriesSnapshot]:
            return {c: snapshot(*c) for c in combos}

        def check(msg: str) -> None:
            # Compare the categories, refreshed from the out of date entries,
            # with the categories computed from scratch, which leaves every
            # combination of sorts cached again
            got = current()
            cc.invalidate_all()
            expected = current()
            for c in combos:
                for category, tags in expected[c].items():
                    self.assertEqual(tags, got[c][category], f'{msg}: {category} sorted by {c} differs from a full recompute')

        insertions = []

        def counting_insert(*args: object) -> bool:
            insertions.append(insert_changed_items(*args))
            return insertions[-1]

        with patch.object(categories, 'insert_changed_items', counting_insert):
            current()

            # Random edits of the fields categories are built from or depend on
            rng = random.Random(1)
            names = ('Alpha', 'beta', 'Gamma', 'delta', 'Eps.x', 'Eps.y', 'a', 'A b')
            values = {
                'tags': lambda: rng.sample(names, rng.randint(0, 3)) if rng.random() < 0.8 else [rng.choice(names).upper()],
                '#tags': lambda: rng.sample(names, rng.randint(0, 3)),
                'authors': lambda: rng.sample(names, rng.randint(1, 2)),
                'series': lambda: rng.choice(names + (None,)),
                'publisher': lambda: rng.choice(names + (None,)),
                'rating': lambda: rng.choice((None, 2, 4, 6, 8, 10)),
                '#rating': lambda: rng.choice((None, 2, 4, 6, 8, 10)),
                'languages': lambda: rng.sample(('eng', 'fra', 'deu'), rng.randint(0, 2)),
            }
            for i in range(60):
                field = rng.choice(sorted(values))
                cache.set_field(field, {book_id: values[field]() for book_id in rng.sample(book_ids, rng.randint(1, len(book_ids)))})
                if rng.random() < 0.5:  # check after several edits too
                    check(f'Edit {i} of {field}')
            self.assertIn(True, insertions, 'Categories were never refreshed incrementally')

            # Distinct authors with the same author sort have equal sort keys
            # and so require a full recompute
            cache.set_field('authors', {1: ['John Smith']})
            current()
            del insertions[:]
            cache.set_field('authors', {2: ['Smith, John']})
            check('Authors with equal sort keys')
            self.assertIn(False, insertions)

            # A change too old to be remembered requires a full recompute
            version = cc.field_versions['tags']
            for i in range(cc.MAX_CHANGES + 1):
                cache.set_field('tags', {1: [f'tag{i}']})
            self.assertIsNone(cc.changes_since('tags', version))
            self.assertIsNotNone(cc.changes_since('tags', version + 1))
            check('Too many changes')

            # More changed items than can be refreshed are not even remembered
            cc.MAX_INCREMENTAL_ITEMS = 2
            try:
                del insertions[:]
                cache.set_field('tags', {1: ['x1', 'x2', 'x3']})
                self.assertIsNone(cc.changes['tags'][-1][1])
                check('Too many changed items')
                self.assertNotIn(True, insertions)
            finally:
                del cc.MAX_INCREMENTAL_ITEMS

            # Fields without items cannot be categories, so the ids of what
            # changed in them are not remembered
            cache.set_field('comments', {1: 'a comment'})
            self.assertEqual((cc.field_versions['comments'], None, None), cc.changes['comments'][-1])

            # A write that fails may have changed the in memory tables, so the
            # categories must be recomputed afterwards
            current()
            executemany = cache.backend.executemany

            def failing_executemany(sql: str, *args: object) -> Cursor:
                if sql.startswith('INSERT INTO books_tags_link'):
                    raise OSError('Simulated failure')
                return executemany(sql, *args)

            cache.backend.executemany = failing_executemany
            try:
                with self.assertRaises(OSError):
                    cache.set_field('tags', {1: ['A tag from a failed write']})
            finally:
                cache.backend.executemany = executemany
            check('Failed write')

    # }}}

    def test_sort_authors_by_name_in_categories(self) -> None:  # {{{
        "Test the tweak to sort and group authors by name in the Tag browser"
        from unittest.mock import patch

        from calibre.db import categories

        cache = self.init_cache(self.library_path)
        cache.set_field('authors', {1: ['Zed Adams'], 2: ['Amy Zola'], 3: ['Bob Young']})

        def authors(**kw: object) -> list[tuple[str, str | None]]:
            return [(t.name, t.sort) for t in cache.get_categories(**kw)['authors']]

        by_sort = [('Zed Adams', 'Adams, Zed'), ('Bob Young', 'Young, Bob'), ('Amy Zola', 'Zola, Amy')]
        by_name = [('Amy Zola', 'Amy Zola'), ('Bob Young', 'Bob Young'), ('Zed Adams', 'Zed Adams')]
        self.assertEqual(by_sort, authors(first_letter_sort=True))
        tw = dict(categories.tweaks)
        tw['categories_sort_authors_by_name'] = True
        with patch.object(categories, 'tweaks', tw):
            cache.categories_cache.invalidate_all()
            for fl in (False, True):
                self.assertEqual(by_name, authors(first_letter_sort=fl))
            # Items refreshed incrementally also use the name
            cache.set_field('authors', {1: ['Cat Black']})
            self.assertEqual([('Amy Zola', 'Amy Zola'), ('Bob Young', 'Bob Young'), ('Cat Black', 'Cat Black')], authors())
            # Ignored when the author sort is displayed as the name
            tw['categories_use_field_for_author_name'] = 'author_sort'
            cache.categories_cache.invalidate_all()
            self.assertEqual([('Cat Black', 'Black, Cat'), ('Bob Young', 'Young, Bob'), ('Amy Zola', 'Zola, Amy')], authors())

    # }}}

    def test_get_formats(self) -> None:  # {{{
        "Test reading ebook formats using the format() method"
        from calibre.db.cache import NoSuchFormat
        from calibre.library.database2 import LibraryDatabase2

        old = LibraryDatabase2(self.library_path)
        ids = old.all_ids()
        lf = {i: set(old.formats(i, index_is_id=True).split(',')) if old.formats(i, index_is_id=True) else set() for i in ids}
        formats = {i: {f: old.format(i, f, index_is_id=True) for f in fmts} for i, fmts in lf.items()}
        old.conn.close()
        old = None
        cache = self.init_cache(self.library_path)
        for book_id, fmts in lf.items():
            self.assertEqual(fmts, set(cache.formats(book_id)), 'Set of formats is not the same')
            for fmt in fmts:
                old = formats[book_id][fmt]
                self.assertEqual(old, cache.format(book_id, fmt), 'Old and new format disagree')
                with cache.format(book_id, fmt, as_file=True) as f:
                    self.assertEqual(old, f.read(), 'Failed to read format as file')
                with open(cache.format(book_id, fmt, as_path=True, preserve_filename=True), 'rb') as f:
                    self.assertEqual(old, f.read(), 'Failed to read format as path')
                with open(cache.format(book_id, fmt, as_path=True), 'rb') as f:
                    self.assertEqual(old, f.read(), 'Failed to read format as path')
        # Formats of different books with the same file name must not share a path
        cache.set_field('title', {2: cache.field_for('title', 1)})
        cache.set_field('authors', {2: cache.field_for('authors', 1)})
        p1 = cache.format(1, 'FMT1', as_path=True, preserve_filename=True)
        p2 = cache.format(2, 'FMT1', as_path=True, preserve_filename=True)
        self.assertEqual(os.path.basename(p1), os.path.basename(p2))
        self.assertNotEqual(p1, p2)
        with open(p1, 'rb') as f:
            self.assertEqual(cache.format(1, 'FMT1'), f.read())

        buf = BytesIO()
        self.assertRaises(
            NoSuchFormat,
            cache.copy_format_to,
            99999,
            'X',
            buf,
            'copy_format_to() failed to raise an exception for non-existent book',
        )
        self.assertRaises(
            NoSuchFormat,
            cache.copy_format_to,
            1,
            'X',
            buf,
            'copy_format_to() failed to raise an exception for non-existent format',
        )
        fmt = cache.formats(1)[0]
        path = cache.format_abspath(1, fmt)
        changed_path = os.path.join(os.path.dirname(path), 'x' + os.path.basename(path))
        os.rename(path, changed_path)
        self.assertEqual(cache.format_abspath(1, fmt), path)
        self.assertFalse(os.path.exists(changed_path))

        # A registered format whose file is missing is returned as None
        changed_path = os.path.join(self.mkdtemp(), os.path.basename(path))
        shutil.move(path, changed_path)
        try:
            self.assertIn(fmt, cache.formats(1, verify_formats=False))
            self.assertIsNone(cache.format(1, fmt))
            self.assertIsNone(cache.format(1, fmt, as_file=True))
            self.assertIsNone(cache.format(1, fmt, as_path=True))
            self.assertIsNone(cache.format(1, fmt, as_path=True, preserve_filename=True))
        finally:
            shutil.move(changed_path, path)
        self.assertTrue(cache.format(1, fmt))

    # }}}

    def test_size_from_formats(self) -> None:  # {{{
        "Test that sizes read from the scan of the data table match MAX(uncompressed_size)"
        from calibre.db.tables import SizeTable
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache()
        no_formats = cache.create_book_entry(Metadata('no formats'))
        # Simulate a damaged or legacy db without the constraints on data
        cache.backend.execute('''
            ALTER TABLE data RENAME TO data_old;
            CREATE TABLE data (id INTEGER PRIMARY KEY, book INTEGER, format TEXT, uncompressed_size INTEGER, name TEXT);
            DROP TABLE data_old;
        ''')
        rows = (
            (1, 'epub', 10),
            (1, 'EPUB', 1),  # case duplicate with a smaller size after the larger one
            (1, 'mobi', None),
            (2, None, 7),  # NULL format
            (3, 'a', 5),
            (3, 'b', 'xyz'),  # text sorts after numbers in SQLite
            (3, 'c', 'abc'),
            (999, 'epub', 3),  # orphaned row
        )
        cache.backend.executemany('INSERT INTO data (book, format, uncompressed_size, name) VALUES (?,?,?,?)', [r + ('name',) for r in rows])
        expected = {1: 10, 2: 7, 3: 'xyz', no_formats: None}

        sql_table = SizeTable('size', cache.backend.tables['size'].metadata)
        sql_table.read(cache.backend)
        self.assertEqual(expected, sql_table.book_col_map)

        cache.reload_from_db()
        self.assertEqual(expected, cache.fields['size'].table.book_col_map)
        self.assertIsNone(cache.fields['formats'].table.max_sizes)
        cache.backend.execute('INSERT INTO data (book, format, uncompressed_size, name) VALUES (2, "pdf", 100, "x")')
        cache.refresh_format_cache()
        expected[2] = 100
        self.assertEqual(expected, cache.fields['size'].table.book_col_map)

        cache = self.init_cache(cache.backend.library_path)
        self.assertEqual(expected, cache.fields['size'].table.book_col_map)
        # The fallback to the SQL query when the formats table has not been read
        self.assertFalse(cache.fields['size'].table.read_from_formats((1,), cache.fields['formats'].table))
        self.assertEqual(expected, cache.fields['size'].table.book_col_map)

    # }}}

    def test_by_year(self) -> None:
        "Test grouping of books by date fields"
        cache = self.init_cache()
        self.assertEqual(cache.books_by_year(), {2011: {1, 2, 3}})
        self.assertEqual(cache.books_by_year(restrict_to_books={1, 2}), {2011: {1, 2}})
        self.assertEqual(cache.books_by_month(), {(2011, 8): {1}, (2011, 9): {2, 3}})
        self.assertEqual(cache.books_by_month(restrict_to_books={1, 2}), {(2011, 8): {1}, (2011, 9): {2}})
        self.assertEqual(cache.books_by_year(restrict_to_books=range(cache.backend.max_number_of_variables + 200)), {2011: {1, 2, 3}})
        cache.set_field('#date', {3: datetime.datetime(2001, 11, 10).astimezone(utc_tz)})
        self.assertEqual(cache.books_by_year('#date'), {2011: {1, 2}, 2001: {3}})
        self.assertEqual(cache.books_by_year('#date', restrict_to_books={1}), {2011: {1}})
        self.assertEqual(cache.books_by_month('#date'), {(2011, 9): {1, 2}, (2001, 11): {3}})
        self.assertEqual(cache.books_by_month('#date', restrict_to_books={1, 3}), {(2011, 9): {1}, (2001, 11): {3}})

    def test_author_sort_for_authors(self) -> None:  # {{{
        "Test getting the author sort for authors from the db"
        cache = self.init_cache()
        table = cache.fields['authors'].table
        table.set_sort_names({next(iter(table.id_map)): 'Fake Sort'}, cache.backend)

        authors = tuple(table.id_map.values())
        nval = cache.author_sort_from_authors(authors)
        self.assertIn('Fake Sort', nval)

        db = self.init_old()
        self.assertEqual(db.author_sort_from_authors(authors), nval)
        db.close()
        del db

    # }}}

    def test_get_next_series_num(self) -> None:  # {{{
        "Test getting the next series number for a series"
        cache = self.init_cache()
        cache.set_field('series', {3: 'test series'})
        cache.set_field('series_index', {3: 13})
        table = cache.fields['series'].table
        series = tuple(table.id_map.values())
        nvals = {s: cache.get_next_series_num_for(s) for s in series}
        db = self.init_old()
        self.assertEqual({s: db.get_next_series_num_for(s) for s in series}, nvals)
        db.close()

        from calibre.db import _get_next_series_num_for_list
        from calibre.utils.config_base import tweaks

        orig = tweaks['series_index_auto_increment']
        tweaks['series_index_auto_increment'] = 'last_free'
        try:
            for indices, expected in (((1, 3.5), 3), ((1, 3), 2), ((1, 2, 4.5), 4), ((1, 2, 3), 4), ((0.5,), 1.5)):
                self.assertEqual(_get_next_series_num_for_list(indices, unwrap=False), expected, f'{indices=}')
        finally:
            tweaks['series_index_auto_increment'] = orig

    # }}}

    def test_has_book(self) -> None:  # {{{
        "Test detecting duplicates"
        from calibre.ebooks.metadata.book.base import Metadata

        cache = self.init_cache()
        db = self.init_old()
        for title in cache.fields['title'].table.book_col_map.values():
            for x in (db, cache):
                self.assertTrue(x.has_book(Metadata(title)))
                self.assertTrue(x.has_book(Metadata(title.upper())))
                self.assertFalse(x.has_book(Metadata(title + 'XXX')))
                self.assertFalse(x.has_book(Metadata(title[:1])))
        db.close()

    # }}}

    def test_field_maps_for_books(self) -> None:  # {{{
        "Test restricting all_field_names() and get_id_map() to a set of books"
        cache = self.init_cache()
        ae = self.assertEqual
        all_books = cache.all_book_ids()
        for field in ('authors', 'tags', 'publisher', 'series', 'rating', 'languages', 'formats', '#tags', '#series', 'identifiers'):
            ae(cache.all_field_names(field, all_books), cache.all_field_names(field), field)
            ae(cache.all_field_names(field, ()), frozenset(), field)
        for field in ('authors', 'tags', 'publisher', 'series', 'title'):
            ae(cache.get_id_map(field, ()), {}, field)
        ae(cache.get_id_map('title', all_books), cache.get_id_map('title'))
        ae(cache.get_id_map('title', (1, 2, 999)), {1: cache.field_for('title', 1), 2: cache.field_for('title', 2)})
        for book_ids in ((1,), (2,), (3,), (1, 3)):
            expected = {i for b in book_ids for i in cache.field_ids_for('authors', b)}
            ae(set(cache.get_id_map('authors', book_ids)), expected)
            ae(cache.all_field_names('authors', book_ids), frozenset(n for b in book_ids for n in cache.field_for('authors', b)))
            ae(cache.all_field_names('formats', book_ids), frozenset(f for b in book_ids for f in (cache.formats(b) or ())))
        ae(cache.all_field_names('publisher', (3,)), frozenset())
        for field in ('title', 'author_sort', 'tags', 'series'):
            ae(cache.field_ids_for(field, 999), (), field)
            ae(cache.books_for_field(field, 999), set(), field)
        ae(cache.field_ids_for('title', 1), (1,))
        ae(cache.books_for_field('title', 1), {1})
        tag_id = cache.field_ids_for('tags', 1)[0]
        books = cache.books_for_field('tags', tag_id)
        expected = set(books)
        books.clear()
        ae(cache.books_for_field('tags', tag_id), expected)
        with self.assertRaises(ValueError):
            cache.all_field_names('title', (1,))
        with self.assertRaises(ValueError):
            cache.get_id_map('pubdate', (1,))

    # }}}

    def test_datetime(self) -> None:  # {{{
        "Test the reading of datetimes stored in the db"
        from calibre.db.tables import UNDEFINED_DATE, _c_speedup, c_parse
        from calibre.utils.date import parse_date

        # First test parsing of string to UTC time
        for raw in (
            '2013-07-22 15:18:29+05:30',
            '  2013-07-22 15:18:29+00:00',
            '2013-07-22 15:18:29',
            '2003-09-21 23:30:00-06:00',
        ):
            self.assertTrue(_c_speedup(raw))
            ctime = c_parse(raw)
            pytime = parse_date(raw, assume_utc=True)
            self.assertEqual(ctime, pytime)

        self.assertEqual(c_parse(2003).year, 2003)
        for x in (None, '', 'abc'):
            self.assertEqual(UNDEFINED_DATE, c_parse(x))

    # }}}

    def test_restrictions(self) -> None:  # {{{
        "Test searching with and without restrictions"
        cache = self.init_cache()
        se = self.assertSetEqual
        se(cache.all_book_ids(), cache.search(''))
        se({1, 2}, cache.search('', 'not authors:=Unknown'))
        se(set(), cache.search('authors:=Unknown', 'not authors:=Unknown'))
        se({2}, cache.search('not authors:"=Author Two"', 'not authors:=Unknown'))
        se({2}, cache.search('not authors:"=Author Two"', book_ids={1, 2}))
        se({2}, cache.search('not authors:"=Author Two"', 'not authors:=Unknown', book_ids={1, 2, 3}))
        se(set(), cache.search('authors:=Unknown', 'not authors:=Unknown', book_ids={1, 2, 3}))
        se(cache.all_book_ids(), cache.books_in_virtual_library(''))
        se(cache.all_book_ids(), cache.books_in_virtual_library('does not exist'))
        cache.set_pref('virtual_libraries', {'1': 'title:"=Title One"', '12': 'id:1 or id:2'})
        se({2}, cache.books_in_virtual_library('1'))
        se({1, 2}, cache.books_in_virtual_library('12'))
        se({1}, cache.books_in_virtual_library('12', 'id:1'))
        se({2}, cache.books_in_virtual_library('1', 'id:1 or id:2'))

    # }}}

    def test_contains_match(self) -> None:  # {{{
        "Test that the ASCII fast path in _match() matches plain ICU behaviour"
        from calibre.db.search import CONTAINS_MATCH, _match
        from calibre.utils.icu import lower as icu_lower
        from calibre.utils.icu import primary_no_punc_contains

        def icu_match(query: str, value: Iterable[str]) -> bool:
            # what _match() did before the ASCII fast path was added
            return any(primary_no_punc_contains(query, icu_lower(t)) for t in value)

        values = (
            ('The Hobbit',),
            ('Gravity’s Raiñbow',),
            ("O'Brien, Flann", 'Flann O’Brien'),
            ('C++ in 21 Days',),
            ('Sci-Fi & Fantasy #1',),
            ('',),
            (),
            ('ascii only', 'nön ascii'),
        )
        for query in ('hobbit', 'gravitys rainbow', "o'brien", 'obrien', 'c++', 'scifi', '#1', 'raiñbow', 'ñ', '', '-', 'z'):
            query = icu_lower(query)
            for value in values:
                self.assertEqual(
                    icu_match(query, value),
                    _match(query, value, CONTAINS_MATCH),
                    f'_match() differs from ICU for {query!r} in {value!r}',
                )

        # case sensitive and non primary searches must not use the fast path
        self.assertTrue(_match('hobbit', ('The Hobbit',), CONTAINS_MATCH, case_sensitive=False))
        self.assertFalse(_match('hobbit', ('The Hobbit',), CONTAINS_MATCH, case_sensitive=True))
        self.assertTrue(_match('Hobbit', ('The Hobbit',), CONTAINS_MATCH, case_sensitive=True))
        self.assertTrue(_match('the hobbit', ('The Hobbit',), CONTAINS_MATCH, use_primary_find_in_search=False))
        self.assertFalse(_match('thehobbit', ('The Hobbit',), CONTAINS_MATCH, use_primary_find_in_search=False))
        self.assertTrue(_match('thehobbit', ('The Hobbit',), CONTAINS_MATCH, use_primary_find_in_search=True))

        # leading periods are only special in equality matches
        from calibre.db.search import ACCENT_MATCH, EQUALS_MATCH, REGEXP_MATCH

        self.assertFalse(_match('..x', ('ax',), REGEXP_MATCH))
        self.assertTrue(_match('..x', ('abx',), REGEXP_MATCH))
        self.assertFalse(_match('..x', ('a.x',), ACCENT_MATCH))
        self.assertTrue(_match('..x', ('a..x',), ACCENT_MATCH))
        self.assertTrue(_match('..military', ('history.military.wwii',), EQUALS_MATCH))
        self.assertTrue(_match('..military', ('Fiction', 'History.Military.WWII'), EQUALS_MATCH))
        self.assertTrue(_match('..military', ('A', 'History / Military / WWII'), EQUALS_MATCH, hierarchy_separator='/'))
        self.assertFalse(_match('..military', ('Fiction', 'History.MilitaryHistory'), EQUALS_MATCH))

        # regular expressions see the original case so that inline groups can disable IGNORECASE
        self.assertTrue(_match('^alpha$', ('Alpha',), REGEXP_MATCH))
        self.assertTrue(_match('^(?-i:Alpha)$', ('Alpha',), REGEXP_MATCH))
        self.assertFalse(_match('^(?-i:alpha)$', ('Alpha',), REGEXP_MATCH))
        self.assertTrue(_match('^(?-i:[A-Z])', ('Alpha',), REGEXP_MATCH))

        # all ways of failing to compile are reported as an invalid query
        from calibre.utils.search_query_parser import ParseException

        for query in ('(', '(?a)x', '(?V0)x', '(' * 3000 + ')' * 3000):
            with self.assertRaises(ParseException, msg=query[:10]):
                _match(query, ('x',), REGEXP_MATCH)

    # }}}

    def test_search_caching(self) -> None:  # {{{
        "Test caching of searches"
        from calibre.db.search import LRUCache

        class TestCache(LRUCache):
            hit_counter = 0
            miss_counter = 0

            def get(self, key: str, default: set[int] | None = None) -> set[int] | None:
                ans = LRUCache.get(self, key, default=default)
                if ans is not None:
                    self.hit_counter += 1
                else:
                    self.miss_counter += 1
                return ans

            def clean_counts(self) -> None:
                self.hit_counter = self.miss_counter = 0

            @property
            def counts(self) -> tuple[int, int]:
                return self.hit_counter, self.miss_counter

        cache = self.init_cache()
        cache._search_api.cache = c = TestCache()

        ae = self.assertEqual

        def test(hit: bool, result: set[int], *args: str, **kw: int) -> None:
            c.clean_counts()
            num = kw.get('num', 2)
            ae(cache.search(*args), result)
            # A hit returns at the first lookup, a miss may do up to two lookups
            ae(c.counts, (1, 0) if hit else (0, num))
            c.clean_counts()

        test(False, {3}, 'Unknown')
        test(True, {3}, 'Unknown')
        test(True, {3}, 'Unknown')
        cache._search_api.MAX_CACHE_UPDATE = 0
        cache.set_field('title', {3: 'xxx'})
        test(False, {3}, 'Unknown')  # cache cleared
        test(True, {3}, 'Unknown')
        c.limit = 5
        for i in range(6):
            test(False, set(), f'nomatch_{i}')
        test(False, {3}, 'Unknown')  # cached search expired
        test(False, {3}, '', 'unknown', num=1)
        test(True, {3}, '', 'unknown', num=1)
        test(True, {3}, 'Unknown', 'unknown', num=1)
        cache._search_api.MAX_CACHE_UPDATE = 100
        test(False, {2, 3}, 'title:=xxx or title:"=Title One"')
        cache.set_field('publisher', {3: 'ppppp', 2: 'other'})
        # Test cache update worked
        test(True, {2, 3}, 'title:=xxx or title:"=Title One"')
        # Modifying a returned result must not change the cached result
        cache.search('title:=xxx').add(1)
        cache.search('', 'title:=xxx').add(1)
        test(True, {3}, 'title:=xxx')
        test(True, {3}, '', 'title:=xxx', num=1)

    # }}}

    def test_caches_expire_when_day_changes(self) -> None:  # {{{
        "Test that nothing computed from the current date is used on a later day"
        cache = self.init_cache()
        cache.create_custom_column('cvl', 'CVL', 'composite', False, display={'composite_template': '{virtual_libraries}'})
        cache.close()
        cache = self.init_cache()
        now = datetime.datetime.now(local_tz)
        old = now - datetime.timedelta(days=30)
        cache.set_field('timestamp', {1: now, 2: old, 3: old})
        cache.set_field('pubdate', {1: now, 2: old, 3: old})
        cache.set_pref('grouped_search_make_user_categories', ['added'])
        cache.set_pref('grouped_search_terms', {'added': ['title', 'date'], 'tmpl': ['title', 'template']})
        cache.set_pref('virtual_libraries', {'New': 'date:today'})
        cache.saved_search_add('new', 'date:today')
        queries = 'date:today', 'date:>7daysago', 'pubdate:today', 'added:today', '@added:today', 'search:"=new"', 'vl:New', '#cvl:=New'

        def check(books: set[int], vls: tuple[str, ...]) -> None:
            # Twice, so that the second time the cached values are used
            for _ in range(2):
                for query in queries:
                    with self.subTest(query=query, books=books):
                        self.assertEqual(books, cache.search(query))
                        self.assertEqual(books, cache.search('', query))
                self.assertEqual(books, cache.books_in_virtual_library('New'))
                self.assertEqual(vls, cache.virtual_libraries_for_books((1,))[1])
                self.assertEqual(', '.join(vls), cache.field_for('#cvl', 1))

        check({1}, ('New',))
        self.assertTrue(set(queries).issubset(cache._search_api.current_cache().item_map))
        with days_later(10):
            check(set(), ())
        # The clock going backwards is also a change of day
        check({1}, ('New',))

        # Each cache notices the change of day even when it is the first one used
        for days, func, expected in (
            (20, lambda: cache.virtual_libraries_for_books((1,))[1], ()),
            (30, lambda: cache.field_for('#cvl', 1), ''),
            (40, lambda: cache.get_proxy_metadata(1).get('#cvl'), ''),
            (50, lambda: list(cache.multisort([('#cvl', True), ('id', True)])), [1, 2, 3]),
        ):
            check({1}, ('New',))
            with days_later(days), self.subTest(days=days):
                self.assertEqual(expected, func())

        # Updating cached searches after a change to books discards results from previous days
        check({1}, ('New',))
        with days_later(10):
            cache.set_field('title', {2: 'changed'})
            self.assertEqual(set(), cache.search('date:today'))

        # A search that finishes after midnight is not cached for the new day
        search_api = cache._search_api
        search_api.clear_caches()
        date_search = search_api.date_search

        def search_across_midnight(*args: object) -> object:
            with days_later(1):
                search_api.current_cache()
            return date_search(*args)

        with patch.object(search_api, 'date_search', search_across_midnight):
            cache.search('date:today')
        self.assertNotIn('date:today', search_api.cache.item_map)

        # Fetching metadata the next day does not repeatedly discard the composite caches
        cache.virtual_libraries_for_books((1,))
        with days_later(1), patch.object(cache, 'clear_composite_caches') as clear:
            for _ in range(3):
                cache.get_metadata(1)
            self.assertLessEqual(clear.call_count, 1)

        # Cached vl: searches are not updated using other not yet updated searches
        cache.set_field('timestamp', {1: old})
        search_api.clear_caches()
        with patch.object(search_api.cache, 'limit', 3):
            # Evict date:today and search it again so that it is newer than vl:New
            for query in ('date:today', 'vl:New', 'title:a', 'title:b', 'vl:New', 'date:today'):
                cache.search(query)
        self.assertEqual({'vl:New', 'date:today'} - set(search_api.cache.item_map), set())
        cache.set_field('timestamp', {1: now})
        self.assertEqual({1}, cache.search('vl:New'))

        # Template searches can depend on the time of day, so are not cached
        template = 'template:"{title}#@#:t:Title One"'
        cache.saved_search_add('tmpl', template)
        for query in (template, 'search:"=tmpl"'):
            cache.search(query)
            self.assertNotIn(query, cache._search_api.current_cache().item_map)

        # Searches that use templates indirectly are cached until the day changes
        cache.set_pref('virtual_libraries', {'T': template})
        for query in ('vl:T', 'tmpl:"{title}#@#:t:Title One"'):
            cache.search(query)
            self.assertIn(query, cache._search_api.current_cache().item_map)
            with days_later(1):
                self.assertNotIn(query, cache._search_api.current_cache().item_map)

    # }}}

    def test_restore_format_from_trash_clears_caches(self) -> None:  # {{{
        "Test that composite columns and cached searches are not stale after a format is restored from the trash"
        cache = self.init_cache()
        cache.create_custom_column('cfmt', 'CFMT', 'composite', False, display={'composite_template': '{formats}'})
        cache.close()
        cache = self.init_cache()
        self.assertEqual('FMT1', cache.field_for('#cfmt', 2))
        self.assertIn(2, cache.search('formats:FMT1'))
        cache.remove_formats({2: ['FMT1']})
        self.assertEqual('', cache.field_for('#cfmt', 2))
        self.assertNotIn(2, cache.search('formats:FMT1'))
        cache.move_format_from_trash(2, 'FMT1')
        self.assertEqual('FMT1', cache.field_for('#cfmt', 2))
        self.assertIn(2, cache.search('formats:FMT1'))

    # }}}

    def test_composite_of_virtual_libraries(self) -> None:  # {{{
        "Test that a composite column showing the Virtual libraries is not stale after a book changes Virtual library"
        cache = self.init_cache()
        cache.create_custom_column('cvl', 'CVL', 'composite', False, display={'composite_template': '{virtual_libraries}'})
        cache.close()
        cache = self.init_cache()
        cache.set_pref('virtual_libraries', {'VL Rated': 'rating:>=4', 'VL Tagged': 'tags:true'})
        # Rendering the composite for the books computes their Virtual libraries while a cached search uses it
        cache.search('#cvl:"~VL"')
        for book_id in (1, 2, 3):
            cache.field_for('#cvl', book_id)
        cache.set_field('rating', {2: 10})
        self.assertEqual('VL Rated, VL Tagged', cache.field_for('#cvl', 2))

    # }}}

    def test_saved_search_add_clears_search_cache(self) -> None:  # {{{
        "Test that redefining a saved search does not leave stale cached searches"
        cache = self.init_cache()
        cache.saved_search_add('Mine', 'tags:true')
        self.assertEqual({1, 2}, cache.search('search:"=Mine"'))
        cache.saved_search_add('Mine', 'series:true and rating:>=3')
        self.assertEqual({1}, self.init_cache(cache.backend.library_path).search('search:"=Mine"'))
        self.assertEqual({1}, cache.search('search:"=Mine"'))

    # }}}

    def test_escaped_search_values(self) -> None:  # {{{
        "Test that values containing backslashes and quotes can be searched for exactly"
        from calibre.utils.search_query_parser import escape_search_value, exact_match_search

        cache = self.init_cache()
        names = ('a\\', 'a\\\\b', 'x\\"y\\(')
        cache.set_field('tags', {i: (name,) for i, name in enumerate(names, start=1)})
        for i, name in enumerate(names, start=1):
            self.assertEqual({i}, cache.search(exact_match_search('tags', name)), name)
            self.assertEqual({i}, cache.search(f'tags:"=.{escape_search_value(name)}"'), name)

        # Values with leading periods must be matched literally, not as
        # hierarchical searches
        names = ('..f(o)', '.f(o)', 'a.f(o)')
        cache.set_field('tags', {i: (name,) for i, name in enumerate(names, start=1)})
        for i, name in enumerate(names, start=1):
            self.assertEqual({i}, cache.search(exact_match_search('tags', name)), name)
        cache.set_field('#float', {1: 0.5, 2: 1.5})
        self.assertEqual({1}, cache.search(exact_match_search('#float', '.5')))

    # }}}

    def test_hierarchy_separators(self) -> None:  # {{{
        "Test choosing the separator between the levels of hierarchical categories"
        from calibre.db.categories import hierarchy_components
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        self.assertEqual(['A', 'B'], hierarchy_components('A.B'))
        for name in ('U.S.A.', '.A', 'A..B', 'A. B'):
            self.assertEqual([name], hierarchy_components(name), f'{name!r} is not a clean hierarchy')
        self.assertEqual(['FICTION', 'Fantasy'], hierarchy_components('FICTION / Fantasy', ' / '))
        self.assertEqual(['FICTION / Fantasy'], hierarchy_components('FICTION / Fantasy', '/'))
        self.assertEqual(['Biography', 'U.S.A.'], hierarchy_components('Biography/U.S.A.', '/'))

        cache = self.init_cache()
        cache.set_field('tags', {1: ['Biography/U.S.A.', 'A.B'], 2: ['Biography/U.K.', 'Biography a/x'], 3: ['FICTION / Fantasy / Urban']})
        cache.set_pref('categories_using_hierarchy', ['tags', 'series'])
        # Only valid separators of hierarchical categories are used
        cache.set_pref('categories_hierarchy_separators', {'tags': '/', 'series': 'x', 'authors': '/'})
        self.assertEqual({'tags': '/', 'series': '.'}, cache.hierarchy_separators())
        self.assertEqual('.', cache.hierarchy_separator('authors'))

        def s(query: str) -> set[int]:
            return cache.search(query)

        # Searching for the same thing before and after changing the separator
        # checks that the cached search results are cleared
        self.assertEqual({1, 2}, s('tags:"=.Biography"'))
        self.assertEqual({1}, s('tags:"=.Biography/U.S.A."'))
        self.assertEqual(set(), s('tags:"=.Biography/U"'))
        self.assertEqual({1}, s('tags:"=..U.S.A."'))
        self.assertEqual(set(), s('tags:"=.A"'), 'A.B is not hierarchical with the / separator')
        self.assertEqual(set(), s('tags:"=.FICTION"'))
        cache.set_pref('categories_hierarchy_separators', {'tags': ' / '})
        self.assertEqual({3}, s('tags:"=.FICTION"'))
        self.assertEqual({3}, s('tags:"=.fiction / fantasy"'))
        self.assertEqual({3}, s('tags:"=..Fantasy"'))
        self.assertEqual(set(), s('tags:"=.Biography"'))
        cache.set_pref('categories_hierarchy_separators', {})
        self.assertEqual({1}, s('tags:"=.A"'))
        self.assertEqual({1}, s('tags:"=..B"'))
        self.assertEqual(set(), s('tags:"=.Biography"'))
        # A separator is used only while its category is hierarchical
        cache.set_pref('categories_hierarchy_separators', {'tags': '/'})
        self.assertEqual({1, 2}, s('tags:"=.Biography"'))
        cache.set_pref('categories_using_hierarchy', [])
        self.assertEqual(set(), s('tags:"=.Biography"'))
        self.assertEqual({}, cache.hierarchy_separators())
        cache.set_pref('categories_using_hierarchy', ['tags'])

        # The separator sorts before other characters, so that a hierarchy
        # stays together in the Tag browser
        def names(**kw: str | bool) -> list[str]:
            return [t.name for t in cache.get_categories(**kw)['tags'] if t.name.startswith('Biography')]

        expected = ['Biography/U.K.', 'Biography/U.S.A.', 'Biography a/x']
        self.assertEqual(expected, names())
        self.assertEqual(expected, names(first_letter_sort=True))
        cache.set_pref('categories_hierarchy_separators', {'tags': '.'})
        self.assertEqual(['Biography a/x', 'Biography/U.K.', 'Biography/U.S.A.'], names())

        # The template function subitems() takes an optional separator
        mi = Metadata('Title', ['Author One'])
        mi.tags = ['FICTION / Fantasy / Urban', 'History.Military']

        def t(template: str, expected: str) -> None:
            self.assertEqual(SafeFormat().safe_format(template, {}, 'TEMPLATE ERROR', mi), expected)

        t('{tags:subitems(0,1)}', 'FICTION / Fantasy / Urban, History')
        t('{tags:subitems(0,2, / )}', 'FICTION / Fantasy, History.Military')
        t("program: subitems($tags, -1, 0, ' / ')", 'History.Military, Urban')
        t("program: subitems('A/B/C, D/E', 1, 0, '/')", 'B/C, E')
        t("program: subitems('A//B', 0, 1, '/')", 'A//B')
        self.assertTrue(SafeFormat().safe_format("program: subitems($tags, 0, 1, '')", {}, 'TEMPLATE ERROR', mi).startswith('TEMPLATE ERROR'))

        # subitems_field() and hierarchy_separator() use the separator configured for the field
        cache.set_field('tags', {1: ['FICTION / Fantasy / Urban', 'History / Military', 'A.B']})
        cache.set_field('series', {1: 'Saga / Part'})
        cache.set_field('#authors', {1: ['X / Y', 'Z']})
        cache.set_field('#tags', {1: ()})
        cache.set_pref('categories_using_hierarchy', ['tags', 'series', '#authors'])
        cache.set_pref('categories_hierarchy_separators', {'tags': ' / ', '#authors': ' / '})
        pmi = cache.get_proxy_metadata(1)

        def pt(template: str, expected: str) -> None:
            self.assertEqual(SafeFormat().safe_format(template, {}, 'TEMPLATE ERROR', pmi, database=cache), expected, template)

        pt("program: subitems_field('tags', 0, 1)", 'A.B, FICTION, History')
        pt("program: subitems_field('tags', 0, 2)", 'A.B, FICTION / Fantasy, History / Military')
        pt("program: subitems_field('tag', -1, 0)", 'A.B, Military, Urban')
        pt("program: subitems_field('#authors', 1, 0)", 'Y')
        pt("program: subitems_field('series', 0, 1)", 'Saga / Part')
        pt("{:'subitems_field('series', 0, 1)'}", 'Saga / Part')
        pt("program: subitems_field('title', 0, 1)", 'Title Two')
        pt("program: subitems_field('#tags', 0, 1)", '')
        pt("program: '[' & hierarchy_separator('tags') & ']'", '[ / ]')
        pt("program: hierarchy_separator('series')", '.')
        pt("program: hierarchy_separator('authors')", '')
        pt("program: hierarchy_separator(' Tags ')", '/')
        pt("program: subitems_field('#Authors', 1, 0)", 'Y')
        cache.set_pref('categories_using_hierarchy', ['series'])
        pt("program: subitems_field('tags', 0, 1)", 'A, FICTION / Fantasy / Urban, History / Military')
        pt("program: hierarchy_separator('tags')", '')
        for template in ("subitems_field('nonexistent', 0, 1)", "subitems_field('pubdate', 0, 1)", "hierarchy_separator('nonexistent')"):
            self.assertTrue(SafeFormat().safe_format('program: ' + template, {}, 'TEMPLATE ERROR', pmi, database=cache).startswith('TEMPLATE ERROR'), template)
        # The library is needed to know the separator
        self.assertTrue(SafeFormat().safe_format("program: hierarchy_separator('tags')", {}, 'TEMPLATE ERROR', mi).startswith('TEMPLATE ERROR'))

        # Composite columns are recomputed when the separators change
        cache.create_custom_column('comp', 'Comp', 'composite', False, display={'composite_template': "{:'subitems_field('tags', 0, 1)'}"})
        cache.close()
        cache = self.init_cache()
        self.assertEqual('A, FICTION / Fantasy / Urban, History / Military', cache.field_for('#comp', 1))
        cache.set_pref('categories_using_hierarchy', ['tags'])
        self.assertEqual('A.B, FICTION, History', cache.field_for('#comp', 1))
        cache.set_pref('categories_hierarchy_separators', {})
        self.assertEqual('A, FICTION / Fantasy / Urban, History / Military', cache.field_for('#comp', 1))

    # }}}

    def test_search_uses_templates(self) -> None:  # {{{
        "Test detection of templates in search expressions without evaluating them"
        from calibre.utils.search_query_parser import ParseException

        cache = self.init_cache()
        tpl = 'template:"program: 1#@#:t:1"'
        cache.saved_search_add('tpl', tpl)
        cache.saved_search_add('plain', 'tags:true')
        cache.set_pref('grouped_search_terms', {'grp': ['title', 'template'], 'plaingrp': ['title', 'tags']})
        for query, expected in (
            ('tags:true', False),
            ('search:plain or vl:x', False),
            ('plaingrp:x', False),
            ('title:template', False),
            (tpl, True),
            ('TEMPLATE:"program: 1#@#:t:1"', True),
            # Matches no books, so evaluating it would never reach the template
            (f'id:9999 and {tpl}', True),
            ('not (tags:false or search:tpl)', True),
            ('search:"=plain" and search:"=tpl"', True),
            ('grp:"program: 1#@#:t:1"', True),
        ):
            with self.subTest(query=query):
                self.assertIs(cache.search_uses_templates(query), expected)
        for query in ('(tags:true', 'search:nonexistent'):
            with self.subTest(query=query), self.assertRaises(ParseException):
                cache.search_uses_templates(query)

    # }}}

    def test_proxy_metadata(self) -> None:  # {{{
        "Test the ProxyMetadata object used for composite columns"
        from calibre.ebooks.metadata.book.base import STANDARD_METADATA_FIELDS

        cache = self.init_cache()
        for book_id in cache.all_book_ids():
            mi = cache.get_metadata(book_id, get_user_categories=True)
            pmi = cache.get_proxy_metadata(book_id)
            self.assertSetEqual(set(mi.custom_field_keys()), set(pmi.custom_field_keys()))

            for field in STANDARD_METADATA_FIELDS | {'#series_index'}:
                if field == 'formats':

                    def f(x: Iterable[str] | None) -> tuple[str, ...] | None:
                        return x if x is None else tuple(x)

                else:

                    def f(x: object) -> object:
                        return x

                self.assertEqual(
                    f(getattr(mi, field)),
                    f(getattr(pmi, field)),
                    f'Standard field: {field} not the same for book {book_id}',
                )
                self.assertEqual(
                    mi.format_field(field),
                    pmi.format_field(field),
                    f'Standard field format: {field} not the same for book {book_id}',
                )

                def f(x: object) -> object:
                    try:
                        x.pop('rec_index', None)
                    except Exception:
                        pass
                    return x

                if field != '#series_index':
                    v = pmi.get_standard_metadata(field)
                    self.assertTrue(v is None or isinstance(v, dict))
                    self.assertEqual(
                        f(mi.get_standard_metadata(field, False)),
                        f(v),
                        f'get_standard_metadata() failed for field {field}',
                    )
            for field, meta in cache.field_metadata.custom_iteritems():
                if meta['datatype'] != 'composite':
                    self.assertEqual(
                        f(getattr(mi, field)),
                        f(getattr(pmi, field)),
                        f'Custom field: {field} not the same for book {book_id}',
                    )
                    self.assertEqual(
                        mi.format_field(field),
                        pmi.format_field(field),
                        f'Custom field format: {field} not the same for book {book_id}',
                    )

        # Test handling of recursive templates
        cache.create_custom_column('comp2', 'comp2', 'composite', False, display={'composite_template': '{title}'})
        cache.create_custom_column('comp1', 'comp1', 'composite', False, display={'composite_template': 'foo{#comp2}'})
        cache.close()
        cache = self.init_cache()
        mi, pmi = cache.get_metadata(1), cache.get_proxy_metadata(1)
        self.assertEqual(mi.get('#comp1'), pmi.get('#comp1'))

        # Test overridden Metadata methods

        self.assertTrue(pmi.has_key('tags') == mi.has_key('tags'))

        self.assertFalse(pmi.has_key('taggs'), 'taggs attribute')
        self.assertTrue(pmi.has_key('taggs') == mi.has_key('taggs'))

        self.assertSetEqual(set(pmi.custom_field_keys()), set(mi.custom_field_keys()))

        self.assertEqual(pmi.get_extra('#series', 0), 3)
        self.assertEqual(pmi.get_extra('#series', 0), mi.get_extra('#series', 0))

        self.assertDictEqual(pmi.get_identifiers(), {'test': 'two'})
        self.assertDictEqual(pmi.get_identifiers(), mi.get_identifiers())

        self.assertTrue(pmi.has_identifier('test'))
        self.assertTrue(pmi.has_identifier('test') == mi.has_identifier('test'))

        self.assertListEqual(list(pmi.custom_field_keys()), list(mi.custom_field_keys()))

        # ProxyMetadata has the virtual fields while Metadata does not.
        self.assertSetEqual(
            set(pmi.all_field_keys()) - {'id', 'series_sort', 'path', 'in_tag_browser', 'sort', 'ondevice', 'au_map', 'marked', '#series_index'},
            set(mi.all_field_keys()),
        )

        # mi.get_standard_metadata() doesn't include the rec_index metadata key
        fm_pmi = pmi.get_standard_metadata('series')
        fm_pmi.pop('rec_index')
        self.assertDictEqual(fm_pmi, mi.get_standard_metadata('series', make_copy=False))

        # The ProxyMetadata versions don't include the values. Note that the mi
        # version of get_standard_metadata won't return custom columns while the
        # ProxyMetadata version will
        fm_mi = mi.get_user_metadata('#series', make_copy=False)
        fm_mi.pop('#extra#')
        fm_mi.pop('#value#')
        self.assertDictEqual(pmi.get_standard_metadata('#series'), fm_mi)
        self.assertDictEqual(pmi.get_user_metadata('#series'), fm_mi)

        fm_mi = mi.get_all_user_metadata(make_copy=False)
        for one in fm_mi:
            fm_mi[one].pop('#extra#', None)
            fm_mi[one].pop('#value#', None)
        self.assertDictEqual(pmi.get_all_user_metadata(make_copy=False), fm_mi)

        # Check the unimplemented methods
        self.assertRaises(NotImplementedError, lambda: 'foo' in pmi)
        self.assertRaises(NotImplementedError, pmi.set, 'a', 'a')
        self.assertRaises(NotImplementedError, pmi.set_identifiers, 'a')
        self.assertRaises(NotImplementedError, pmi.set_identifier, 'a', 'a')
        self.assertRaises(NotImplementedError, pmi.all_non_none_fields)
        self.assertRaises(NotImplementedError, pmi.set_all_user_metadata, {})
        self.assertRaises(NotImplementedError, pmi.set_user_metadata, 'a', {})
        self.assertRaises(NotImplementedError, pmi.remove_stale_user_metadata, {})
        self.assertRaises(NotImplementedError, pmi.template_to_attribute, {}, {})
        self.assertRaises(NotImplementedError, pmi.smart_update, {})

    # }}}

    def test_proxy_metadata_repeated_access(self) -> None:  # {{{
        "Test that repeated access to identifier and language attributes of ProxyMetadata is stable"
        cache = self.init_cache()
        cache.set_field('identifiers', {1: {'isbn': '9781234567897'}})
        cache.set_field('languages', {1: ('eng', 'deu')})
        pmi = cache.get_proxy_metadata(1)
        self.assertEqual((pmi.isbn, pmi.isbn), ('9781234567897', '9781234567897'))
        self.assertEqual((pmi.language, pmi.language), ('eng', 'eng'))
        pmi = cache.get_proxy_metadata(1)
        self.assertEqual((pmi.identifiers, pmi.isbn), ({'isbn': '9781234567897'}, '9781234567897'))
        self.assertEqual((pmi.languages, pmi.language), (['eng', 'deu'], 'eng'))
        cache.set_field('identifiers', {1: {}})
        cache.set_field('languages', {1: ()})
        pmi = cache.get_proxy_metadata(1)
        self.assertEqual((pmi.isbn, pmi.isbn), (None, None))
        self.assertEqual((pmi.language, pmi.language), ('und', 'und'))

    # }}}

    def test_marked_field(self) -> None:  # {{{
        "Test the marked field"
        db = self.init_legacy()
        db.set_marked_ids({3: 1, 2: 3})
        ids = [1, 2, 3]
        db.multisort([('marked', True)], only_ids=ids)
        self.assertListEqual([1, 3, 2], ids)
        db.multisort([('marked', False)], only_ids=ids)
        self.assertListEqual([2, 3, 1], ids)

    # }}}

    def test_unsortable_fields_in_sort_history(self) -> None:  # {{{
        "Test that fields in field_metadata that cannot be sorted on are ignored when sorting"
        db = self.init_legacy()
        expected = db.data.cache.multisort([('title', True), ('id', False)])
        for field in ('series_sort', 'au_map'):
            db.data.multisort([(field, True), ('title', True), ('id', False)])
            self.assertListEqual(expected, list(db.data._map), f'Sorting with {field} failed')

    # }}}

    def test_composites(self) -> None:  # {{{
        "Test sorting and searching in composite columns"
        cache = self.init_cache()
        cache.create_custom_column('mult', 'CC1', 'composite', True, display={'composite_template': 'b,a,c'})
        cache.create_custom_column('single', 'CC2', 'composite', False, display={'composite_template': 'b,a,c'})
        cache.create_custom_column('number', 'CC3', 'composite', False, display={'composite_template': '{#float}', 'composite_sort': 'number'})
        cache.create_custom_column(
            'size',
            'CC4',
            'composite',
            False,
            display={'composite_template': '{#float:human_readable()}', 'composite_sort': 'number'},
        )
        cache.create_custom_column(
            'ccdate',
            'CC5',
            'composite',
            False,
            display={
                'composite_template': "{:'format_date(raw_field('pubdate'), 'dd-MM-yy')'}",
                'composite_sort': 'date',
            },
        )
        cache.create_custom_column('bool', 'CC6', 'composite', False, display={'composite_template': '{#yesno}', 'composite_sort': 'bool'})
        cache.create_custom_column('ccm', 'CC7', 'composite', True, display={'composite_template': '{#tags}'})
        cache.create_custom_column('ccp', 'CC8', 'composite', True, display={'composite_template': '{publisher}'})
        cache.create_custom_column('ccf', 'CC9', 'composite', True, display={'composite_template': "{:'approximate_formats()'}"})

        cache = self.init_cache()
        # Test searching
        self.assertEqual({1, 2, 3}, cache.search('#mult:=a'))
        self.assertEqual(set(), cache.search('#mult:=b,a,c'))
        self.assertEqual({1, 2, 3}, cache.search('#single:=b,a,c'))
        self.assertEqual(set(), cache.search('#single:=b'))

        # Test numeric sorting
        cache.set_field('#float', {1: 2, 2: 10, 3: 0.0001})
        self.assertEqual([3, 1, 2], cache.multisort([('#number', True)]))
        cache.set_field('#float', {1: 3, 2: 2 * 1024, 3: 1 * 1024 * 1024})
        self.assertEqual([1, 2, 3], cache.multisort([('#size', True)]))

        # Test date sorting
        cache.set_field('pubdate', {1: p('2001-02-06'), 2: p('2001-10-06'), 3: p('2001-06-06')})
        self.assertEqual([1, 3, 2], cache.multisort([('#ccdate', True)]))

        # Test bool sorting
        self.assertEqual([2, 1, 3], cache.multisort([('#bool', True)]))

        # Test is_multiple sorting
        cache.set_field('#tags', {1: 'b, a, c', 2: 'a, b, c', 3: 'a, c, b'})
        self.assertEqual([1, 2, 3], cache.multisort([('#ccm', True)]))

        # Test that lock downgrading during update of search cache works
        self.assertEqual(cache.search('#ccp:One'), {2})
        cache.set_field('publisher', {2: 'One', 1: 'One'})
        self.assertEqual(cache.search('#ccp:One'), {1, 2})

        self.assertEqual(cache.search('#ccf:FMT1'), {1, 2})
        cache.remove_formats({1: ('FMT1',)})
        self.assertEqual('FMT2', cache.field_for('#ccf', 1))

    # }}}

    def test_find_identical_books(self) -> None:  # {{{
        "Test find_identical_books"
        from calibre.db.utils import find_identical_books
        from calibre.ebooks.metadata.book.base import Metadata

        # 'find_identical_books': [(,), (Metadata('unknown'),), (Metadata('xxxx'),)],
        cache = self.init_cache(self.library_path)
        cache.set_field('languages', {1: ('fra', 'deu')})
        data = cache.data_for_find_identical_books()
        lm = cache.get_metadata(1)
        lm2 = cache.get_metadata(1)
        lm2.languages = ['eng']
        for mi, books in (
            (Metadata('title one', ['author one']), {2}),
            (Metadata('Unknown', ['Unknown']), {3}),
            (Metadata('title two', ['author one']), {1}),
            (lm, {1}),
            (lm2, set()),
        ):
            self.assertEqual(books, cache.find_identical_books(mi))
            self.assertEqual(books, find_identical_books(mi, data))
        # Author names containing double quotes and backslashes
        for author in ('John "Red" Smith', 'John \\ Smith'):
            qmi = Metadata('An Evening', [author])
            q = cache.create_book_entry(qmi)
            cache.create_book_entry(Metadata('An Evening', [author.replace('"', '').replace('\\', '')]))
            self.assertEqual({q}, cache.find_identical_books(qmi))
            self.assertEqual({q}, find_identical_books(qmi, cache.data_for_find_identical_books()))

    # }}}

    def test_last_read_positions(self) -> None:  # {{{
        cache = self.init_cache(self.library_path)
        self.assertFalse(cache.get_last_read_positions(1, 'x', 'u'))
        self.assertRaises(Exception, cache.set_last_read_position, 12, 'x', cfi='c')  # ruff: ignore[assert-raises-exception-or-base-exception]
        epoch = time()
        cache.set_last_read_position(1, 'EPUB', 'user', 'device', 'cFi', epoch, 0.3)
        self.assertFalse(cache.get_last_read_positions(1, 'x', 'u'))
        self.assertEqual(
            cache.get_last_read_positions(1, 'ePuB', 'user'),
            ({'epoch': epoch, 'device': 'device', 'cfi': 'cFi', 'pos_frac': 0.3, 'format': 'EPUB', 'user': 'user'},),
        )
        cache.set_last_read_position(1, 'EPUB', 'user', 'device')
        self.assertFalse(cache.get_last_read_positions(1, 'ePuB', 'user'))

    # }}}

    def test_storing_conversion_options(self) -> None:  # {{{
        cache = self.init_cache(self.library_path)
        opts = {1: b'binary', 2: 'unicode'}
        cache.set_conversion_options(opts, 'PIPE')
        for book_id, val in opts.items():
            got = cache.conversion_options(book_id, 'PIPE')
            if not isinstance(val, bytes):
                val = val.encode('utf-8')
            self.assertEqual(got, val)

    # }}}

    def test_template_db_functions(self) -> None:  # {{{
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        formatter = SafeFormat()

        db = self.init_cache(self.library_path)
        db.create_custom_column('mult', 'CC1', 'composite', True, display={'composite_template': 'b,a,c'})
        db.create_custom_column('pages', 'Pages', 'int', False)
        db.set_pages(2, 100, format='FMT1')
        db.set_pages(2, 100, format='FMT2')
        db.set_last_read_position(2, 'FMT1', pos_frac=0.25, cfi='epubcfi(/2)', epoch=2)
        db.set_last_read_position(2, 'FMT2', pos_frac=0.35, cfi='epubcfi(/2)', epoch=1)
        db.close()
        db = self.init_cache(self.library_path)
        db.set_field('#pages', {1: '11', 2: '22', 3: '33'})
        mi = db.get_metadata(2)

        # test reading_progress
        def trp(expected: str, args: str = '') -> None:
            self.assertEqual(expected, formatter.safe_format(f'{{id:reading_progress({args})}}', {}, 'TEMPLATE ERROR', mi))

        trp('25 / 100')
        trp('25%', ',percent')
        trp('25%', '_,percent')
        trp('0.35', ',pos_frac,furthest')
        trp('0.25', ',pos_frac,furthest,fmt1')
        # test raw_list with the lazily evaluated list of formats
        for m in (db.get_metadata(1), db.get_proxy_metadata(1)):
            v = formatter.safe_format("program: raw_list('formats', '-')", {}, 'TEMPLATE ERROR', m)
            self.assertEqual(v, 'FMT1-FMT2')
        # test width_from_pages
        v = formatter.safe_format('{#pages:width_from_pages(2,2,0.5)}', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '1.0')
        v = formatter.safe_format('{#pages:width_from_pages()}', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(int(float(v) * 1000), 26)
        v = formatter.safe_format('{#pages:width_from_pages(1500)}', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(int(float(v) * 1000), 26)
        v = formatter.safe_format('{#pages:width_from_pages(1500,2)}', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(int(float(v) * 1000), 26)
        v = formatter.safe_format('{#pages:width_from_pages(1500,2,11)}', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(int(float(v) * 1000), 26)
        for template, expected in (
            ('program: width_from_pages(add(1000, 500))', '1.0'),
            ("program: width_from_pages('1500.5')", '0.3'),
            ("program: width_from_pages('')", '0.3'),
        ):
            self.assertEqual(formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi), expected, template)
        # test extra file functions with a missing file
        for template in (
            "program: extra_file_modtime('missing.txt', '')",
            "program: extra_file_modtime('missing.txt', 'yyyy-MM-dd')",
            "program: extra_file_size('missing.txt')",
        ):
            self.assertEqual(formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi), '-1', template)

        # test counting books matching the search
        v = formatter.safe_format('program: book_count("series:true", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '2')

        # test python templates
        v = formatter.safe_format('python:\ndef evaluate(book, ctx): return "x"', {}, 'TEMPLATE ERROR', mi)
        if os.environ.get('CALIBRE_ALLOW_PYTHON_TEMPLATES', '1') == '1':
            self.assertEqual(v, 'x')
        else:
            self.assertTrue(v.startswith('TEMPLATE ERROR'))

        # test counting books when none match the search
        v = formatter.safe_format('program: book_count("series:afafaf", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '0')

        # test is_multiple values
        v = formatter.safe_format('program: book_values("tags", "tags:true", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'Tag One', 'News', 'Tag Two'})

        # test not is_multiple values
        v = formatter.safe_format('program: book_values("series", "series:true", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, 'A Series One')

        # test returning values for a column not searched for
        v = formatter.safe_format('program: book_values("tags", "series:\\"A Series One\\"", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'Tag One', 'News', 'Tag Two'})

        # test getting a singleton value from books where the column is empty
        v = formatter.safe_format('program: book_values("series", "series:false", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '')

        # test getting a multiple value from books where the column is empty
        v = formatter.safe_format('program: book_values("tags", "tags:false", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '')

        # test fetching an unknown column
        v = formatter.safe_format('program: book_values("taaags", "tags:false", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, "TEMPLATE ERROR The column taaags doesn't exist")

        # test finding all books
        v = formatter.safe_format('program: book_values("id", "title:true", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'1', '2', '3'})

        # test getting value of a composite
        v = formatter.safe_format('program: book_values("#mult", "id:1", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'b', 'c', 'a'})

        # test getting value of a custom float
        v = formatter.safe_format('program: book_values("#float", "title:true", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'20.02', '10.01'})

        # test getting value of an int (rating)
        v = formatter.safe_format('program: book_values("rating", "title:true", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'4', '6'})

        # test getting the size, which is named book_size in the metadata object
        v = formatter.safe_format('program: book_values("size", "id:1", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, str(db.field_for('size', 1)))
        self.assertNotEqual(v, '0')

        # test getting cover, which is not a raw value in the metadata object
        v = formatter.safe_format('program: book_values("cover", "id:1", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '1')
        v = formatter.safe_format('program: book_values("cover", "cover:false", ",", 0)', {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '0')

    # }}}

    def test_template_language(self) -> None:  # {{{
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata('Title', ['Author One'])
        mi.rating = 8.0

        def t(template: str, expected: str) -> None:
            self.assertEqual(SafeFormat().safe_format('program: ' + template, {}, 'TEMPLATE ERROR', mi), expected)

        # return inside for loops over range()
        t("for i in range(5): if i == 3 then return 'found ' & i fi rof; 'not found'", 'found 3')
        t('def f(lim): for i in range(10): if i * i >=# lim then return i fi rof; -1 fed; f(10)', '4')
        t("for x in 'a,b': for i in range(3): if i == 1 then return x & i fi rof rof; 'none'", 'a1')

        # for loops over fields that have no value
        t("r = 'none'; for x in 'series': r = x rof; r", 'none')
        t("for x in 'publisher': x rof", '')
        # for loops over fields with a single value that is not a string
        t("for x in 'rating': x rof", '8.0')
        # names of methods of the book are used as literal lists
        t("for x in 'get': x rof", 'get')

        # return, break and continue inside the operands of operators
        t("if (if 1 then return 'ret' fi) && 1 then 'x' fi", 'ret')
        t("if 1 ==# (if 1 then return 'ret' fi) then 'x' fi", 'ret')
        t("for x in 'a,b,c': r = x; if (if x == 'b' then break fi) || '' then 'y' fi rof; r", 'b')
        t("r = ''; for x in 'a,b,c': if !(if x == 'b' then continue fi) then r = r & x fi rof; r", 'ac')

        # list_union has the items of list2 first, then those only in list1.
        # Items in both lists use the spelling from list1, duplicates in a
        # list use the first spelling
        t("list_union('A, B', 'C, a', ',')", 'C, A, B')
        t("list_union('a, B', 'b, C', ',')", 'B, C, a')
        t("list_union('', 'b, a, B', ',')", 'b, a')
        t("list_union('x, X', '', ',')", 'x')
        t("merge_lists('A&B', 'C&b', '&')", 'C&B&A')

        # list_re replaces case insensitively, as it matches, and removes
        # duplicates case insensitively
        t("list_re('Fiction, History', ',', 'fiction', 'Fic')", 'Fic')
        t(r"list_re('Fiction, history', ',', '^(f|h)', 'X\1')", 'XFiction, Xhistory')
        t("list_re('Fiction, fiction', ',', 'fic', '')", 'Fiction')
        t("list_re_group('Fiction, fiction, History', ',', '.', '(f)', 'X')", 'Xiction, History')

    # }}}

    @unittest.skipIf(os.environ.get('CALIBRE_ALLOW_PYTHON_TEMPLATES', '1') != '1', 'Python templates disallowed')
    def test_python_templates_in_paths(self) -> None:  # {{{
        "Test that Python templates in columns defined by book files are not run when creating paths"
        from calibre.devices.utils import create_upload_path
        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.library.save_to_disk import get_components

        python = "python:\ndef evaluate(book, ctx):\n    return 'executed'"
        templates = {
            '#py': python,
            '#nested': '{#py}',
            '#func': '''program: template('[[#py]]')''',
            '#inline': f'program: template("{python}")',
            '#plain': 'program: strcat("plain ", $title)',
        }

        def path(mi: Metadata, template: str) -> str:
            with redirect_stderr(StringIO()):  # the formatter prints tracebacks for disallowed templates
                return '/'.join(get_components(template, mi, 1))

        untrusted = Metadata('T')
        for key, template in templates.items():
            untrusted.set_user_metadata(
                key, {'datatype': 'composite', 'name': key, 'label': key[1:], 'is_multiple': {}, 'display': {'composite_template': template}}
            )
        for mi in (untrusted, untrusted.deepcopy(), untrusted.deepcopy_metadata()):
            for key in templates:
                for template in (f'{{{key}}}/{{title}}', f'program: ${key}', f"program: field('{key}')", f"program: raw_field('{key}')"):
                    self.assertNotIn('executed', path(mi, template), template)
            self.assertEqual(path(mi, '{#plain}/{title}'), 'plain T/T')
            # The template being formatted is from the user, so is trusted, even after using an untrusted column
            self.assertEqual(path(mi, python), 'executed')
            self.assertEqual(path(mi, f'program: strcat($#py, template("{python}"))').count('executed'), 1)
        with redirect_stderr(StringIO()):
            self.assertNotIn('executed', create_upload_path(untrusted, 'x.epub', '{#py}/{title}', lambda x: x))

        # Columns defined in the library are trusted
        cache = self.init_cache(self.library_path)
        for key, template in templates.items():
            cache.create_custom_column(key[1:], key[1:], 'composite', False, display={'composite_template': template})
        cache = self.init_cache(self.library_path)
        mi = cache.get_metadata(1)
        for key in ('#py', '#nested', '#func', '#inline'):
            self.assertEqual(path(mi, f'{{{key}}}'), 'executed', key)

    # }}}

    @unittest.skipIf(os.environ.get('CALIBRE_ALLOW_PYTHON_TEMPLATES', '1') != '1', 'Python templates disallowed')
    def test_python_templates(self) -> None:  # {{{
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        formatter = SafeFormat()

        # need an empty metadata object to pass to the formatter
        db = self.init_legacy(self.library_path)
        mi = db.get_metadata(1)

        # test counting books matching a search
        template = '''python:
def evaluate(book, ctx):
    ids = ctx.db.new_api.search("series:true")
    return str(len(ids))
'''
        v = formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '2')

        # test counting books when none match the search
        template = '''python:
def evaluate(book, ctx):
    ids = ctx.db.new_api.search("series:afafaf")
    return str(len(ids))
'''
        v = formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, '0')

        # test is_multiple values
        template = '''python:
def evaluate(book, ctx):
    tags = ctx.db.new_api.all_field_names('tags')
    return ','.join(list(tags))
'''
        v = formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'Tag One', 'News', 'Tag Two'})

        # test using a custom context class
        template = '''python:
def evaluate(book, ctx):
    tags = ctx.db.new_api.all_field_names('tags')
    return ','.join(list(ctx.helper_function(tags)))
'''
        from calibre.utils.formatter import PythonTemplateContext

        class CustomContext(PythonTemplateContext):
            def helper_function(self, arg: Iterable[str]) -> set[str]:

                s = set(arg)
                s.add('helper called')
                return s

        v = formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi, python_context_object=CustomContext())
        self.assertEqual(set(v.split(',')), {'Tag One', 'News', 'Tag Two', 'helper called'})

        # test is_multiple values
        template = '''python:
def evaluate(book, ctx):
    tags = ctx.db.new_api.all_field_names('tags')
    return ','.join(list(tags))
'''
        v = formatter.safe_format(template, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(set(v.split(',')), {'Tag One', 'News', 'Tag Two'})

        # test calling a python stored template from a GPM template
        from calibre.utils.formatter_functions import load_user_template_functions, unload_user_template_functions

        load_user_template_functions(
            'aaaaa',
            [
                [
                    'python_stored_template',
                    '',
                    0,
                    '''python:
def evaluate(book, ctx):
    tags = set(ctx.db.new_api.all_field_names('tags'))
    tags.add(ctx.arguments[0])
    return ','.join(list(tags))
''',
                ]
            ],
            None,
        )
        v = formatter.safe_format('program: python_stored_template("one argument")', {}, 'TEMPLATE ERROR', mi)
        unload_user_template_functions('aaaaa')
        self.assertEqual(set(v.split(',')), {'Tag One', 'News', 'Tag Two', 'one argument'})

        # test that recursive template() calls inherit the python template policy
        # The outer GPM calls template() with a python template string argument.
        # The single-quoted string spans a newline; re.DOTALL allows this.
        recursive_python = "program: template('python:\ndef evaluate(book, ctx): return \"recursive_ran\"')"

        # with allow_python_templates=True, the recursive template should succeed
        formatter2 = SafeFormat()
        formatter2.allow_python_templates = True
        v = formatter2.safe_format(recursive_python, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, 'recursive_ran')

        # with allow_python_templates=False, the recursive template should be blocked.
        # The inner safe_format (called inside template()) returns the disallow error
        # prefixed with its own error_value 'TEMPLATE'; the outer formatter returns
        # that string as a normal result rather than its own 'TEMPLATE ERROR' prefix.
        formatter3 = SafeFormat()
        formatter3.allow_python_templates = False
        v = formatter3.safe_format(recursive_python, {}, 'TEMPLATE ERROR', mi)
        self.assertNotEqual(v, 'recursive_ran')
        self.assertTrue(v.startswith('TEMPLATE'))

        # test that eval() inherits the python template policy.
        # eval() uses EvalFormatter with book=None, so the python template must
        # not access ctx.db.
        eval_python = "program: eval('python:\ndef evaluate(book, ctx): return \"eval_ran\"')"

        formatter4 = SafeFormat()
        formatter4.allow_python_templates = True
        v = formatter4.safe_format(eval_python, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, 'eval_ran')

        formatter5 = SafeFormat()
        formatter5.allow_python_templates = False
        v = formatter5.safe_format(eval_python, {}, 'TEMPLATE ERROR', mi)
        self.assertNotEqual(v, 'eval_ran')
        self.assertTrue(v.startswith('EVAL'))

        # test that re_group() inherits the python template policy.
        # The template substitution arg to re_group() is evaluated by EvalFormatter
        # with book=None, so the python template must not access ctx.db.
        re_group_python = "program: re_group('hello', '(hello)', 'python:\ndef evaluate(book, ctx): return \"re_group_ran\"')"

        formatter6 = SafeFormat()
        formatter6.allow_python_templates = True
        v = formatter6.safe_format(re_group_python, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, 're_group_ran')

        formatter7 = SafeFormat()
        formatter7.allow_python_templates = False
        v = formatter7.safe_format(re_group_python, {}, 'TEMPLATE ERROR', mi)
        self.assertNotEqual(v, 're_group_ran')

        # test that list_re_group() inherits the python template policy.
        list_re_group_python = "program: list_re_group('hello', ',', 'hello', '(hello)', 'python:\ndef evaluate(book, ctx): return \"list_re_group_ran\"')"

        formatter8 = SafeFormat()
        formatter8.allow_python_templates = True
        v = formatter8.safe_format(list_re_group_python, {}, 'TEMPLATE ERROR', mi)
        self.assertEqual(v, 'list_re_group_ran')

        formatter9 = SafeFormat()
        formatter9.allow_python_templates = False
        v = formatter9.safe_format(list_re_group_python, {}, 'TEMPLATE ERROR', mi)
        self.assertNotEqual(v, 'list_re_group_ran')

    # }}}

    def test_cover_cache(self) -> None:
        from calibre.gui2.library.caches import test_cover_cache

        test_cover_cache(self)
