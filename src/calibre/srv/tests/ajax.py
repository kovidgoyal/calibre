#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import json
import os
from base64 import standard_b64encode
from compression import zlib
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from http.client import BAD_REQUEST, FORBIDDEN, METHOD_NOT_ALLOWED, NOT_FOUND, NOT_MODIFIED, OK
from io import BytesIO
from typing import TYPE_CHECKING, cast
from urllib.parse import quote, urlencode

from calibre.constants import config_dir
from calibre.db.notes.connect import hash_data
from calibre.db.tests.base import days_later
from calibre.ebooks.metadata.meta import get_metadata
from calibre.srv.tests.base import LibraryBaseTest
from calibre.srv.utils import encode_name
from calibre.utils.date import now
from calibre.utils.localization import _
from calibre.utils.resources import get_image_path as I
from calibre.utils.themed_icons import remove_themed_icon_files, theme_variant_names
from polyglot.binary import as_base64_bytes

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping
    from http.client import HTTPConnection, HTTPResponse

    from calibre.ebooks.metadata.book.base import FieldMetadataDict

    # The body of a response: decoded JSON for successful JSON responses, raw bytes otherwise
    type ResponseData = bytes | dict | list


def make_request(
    conn: HTTPConnection,
    url: str,
    headers: Mapping[str | bytes, str | bytes] | None = None,
    prefix: str = '/ajax',
    username: str | None = None,
    password: str | None = None,
    method: str = 'GET',
    data: bytes | None = None,
) -> tuple[HTTPResponse, ResponseData]:
    headers = dict(headers or {})
    if username and password:
        headers[b'Authorization'] = b'Basic ' + as_base64_bytes(username + ':' + password)
    conn.request(method, prefix + url, headers=headers, body=data)
    r = conn.getresponse()
    data = r.read()
    if r.status == OK and data and data[0] in b'{[':
        data = json.loads(data)
    return r, data


class Prefs(dict):
    # Use the defaults for everything not set here, without changing the
    # preferences of the user running the tests
    def __init__(self, fallback: Mapping[str, object], **kw: object) -> None:
        super().__init__(**kw)
        self.fallback = fallback

    def __missing__(self, key: str) -> object:
        return self.fallback[key]


def gui_tag_browser_tags(library_path: str, folders_first_values: tuple[bool, ...]) -> list[list[tuple[str, list[str]]]]:
    # Runs in a worker process, see ContentTest.test_tag_browser_folders_first()
    from calibre.gui2 import config, ensure_app, gprefs
    from calibre.gui2.tag_browser import model
    from calibre.library import db as legacy_db
    from calibre.utils.run_tests import init_env

    init_env()
    ensure_app()
    model.config = Prefs(config, sort_tags_by='name')
    prefs = Prefs(gprefs, tags_browser_collapse_at=0, tag_browser_folders_first=False)
    db = legacy_db(library_path)
    m = model.TagsModel(None, prefs)
    ans = []
    try:
        m.set_database(db)
        for folders_first in folders_first_values:
            prefs['tag_browser_folders_first'] = folders_first
            m.reset_tag_browser()
            tags = next(c for c in m.root_item.children if c.category_key == 'tags')
            ans.append([(c.tag.name, [x.tag.name for x in c.children]) for c in tags.children])
    finally:
        db.close()
    return ans


def gui_tag_browser_tree(library_path: str, categories: tuple[str, ...]) -> tuple[dict[str, list], dict[str, list]]:
    # Runs in a worker process, see ContentTest.test_tag_browser_hierarchy_separators()
    from calibre.gui2 import config, ensure_app, gprefs
    from calibre.gui2.tag_browser import model
    from calibre.library import db as legacy_db
    from calibre.utils.run_tests import init_env

    init_env()
    ensure_app()
    model.config = Prefs(config, sort_tags_by='name')
    prefs = Prefs(gprefs, tags_browser_collapse_at=0, tag_browser_folders_first=False)
    db = legacy_db(library_path)
    m = model.TagsModel(None, prefs)

    def tree(node: model.TagTreeItem) -> list:
        # Partitions are shown as *
        return [('*' if c.type == model.TagTreeItem.CATEGORY else c.tag.name, tree(c)) for c in node.children]

    def trees() -> dict[str, list]:
        return {c.category_key: tree(c) for c in m.root_item.children if c.category_key in categories}

    try:
        m.set_database(db)
        ans = trees()
        prefs['tags_browser_collapse_at'], prefs['tags_browser_partition_method'] = 2, 'partition'
        m.reread_collapse_model({})
        return ans, trees()
    finally:
        db.close()


class ContentTest(LibraryBaseTest):
    def test_ajax_book(self) -> None:  # {{{
        "Test /ajax/book"
        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            conn = server.connect()
            request = partial(make_request, conn, prefix='/ajax/book')
            r, data = request('/x')
            self.ae(r.status, NOT_FOUND)

            r, onedata = request('/1')
            self.ae(r.status, OK)
            self.ae(request('/1/' + db.server_library_id)[1], onedata)
            self.ae(request('/{}?id_is_uuid=true'.format(db.field_for('uuid', 1)))[1], onedata)

            r, data = request('s')
            self.ae(set(data), set(map(str, db.all_book_ids())))
            r, zdata = request('s', headers={'Accept-Encoding': 'gzip'})
            self.ae(r.getheader('Content-Encoding'), 'gzip')
            self.ae(json.loads(zlib.decompress(zdata, 16 + zlib.MAX_WBITS)), data)
            r, data = request('s?ids=1,2')
            self.ae(set(data), {'1', '2'})

            # The paths of files on the server are not sent
            for prefix, url in (('/ajax/book', '/1'), ('/ajax/books', '?ids=1'), ('/get/json', '/1')):
                r, data = make_request(conn, url, prefix=prefix)
                formats = data.get('1', data)['format_metadata']
                self.assertTrue(formats, prefix)
                for fm in formats.values():
                    self.assertIn('size', fm)
                    self.assertNotIn('path', fm, prefix)

    # }}}

    def test_scripts_removed_from_comments(self) -> None:  # {{{
        from unittest.mock import Mock

        from calibre.srv.metadata import add_field

        def value(val: str, datatype: str = 'comments', **display: object) -> dict[str, object]:
            ans: dict[str, object] = {}
            add_field('#f', Mock(_field_for=Mock(return_value=val)), 1, ans, cast('FieldMetadataDict', {'datatype': datatype, 'display': display}))
            return ans

        evil = '<p onclick="x()">a<script>x()</script><a href="javascript:x()">b</a><a href="calibre://show-book/_/1">c</a></p>'
        clean = '<p>a<a>b</a><a href="calibre://show-book/_/1">c</a></p>'
        self.ae(value(evil), {'#f': clean})
        self.ae(value(evil, interpret_as='markdown'), {'#f': clean, '#f#markdown#': evil})
        self.ae(value(evil, 'composite', contains_html=True), {'#f': clean})
        self.ae(value(evil, 'composite', composite_show_in_comments=True), {'#f': clean})
        # These are not displayed as HTML
        for ctype in ('long-text', 'short-text'):
            self.ae(value(evil, interpret_as=ctype), {'#f': evil})
        self.ae(value(evil, 'composite'), {'#f': evil})
        self.ae(value('a & b', 'composite', composite_show_in_comments=True), {'#f': 'a & b'})

    # }}}

    def test_move_duplicate_to_library(self) -> None:  # {{{
        "Test that ignored duplicates are not removed when moving to another library"
        target_library_path = self.mkdtemp()
        self.create_db(target_library_path)
        with self.create_server(libraries=(self.library_path, target_library_path), auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            ctx = server.handler.router.ctx
            library_map = ctx.library_broker.library_map
            target_library_id = next(library_id for library_id, name in library_map.items() if name == os.path.basename(target_library_path))
            source_db = ctx.library_broker.get(None)
            target_db = ctx.library_broker.get(target_library_id)
            target_book_ids = target_db.all_book_ids()
            self.assertTrue(source_db.has_id(1))
            conn = server.connect()
            r, data = make_request(
                conn,
                f'/cdb/copy-to-library/{target_library_id}/{source_db.server_library_id}',
                username='12',
                password='test',
                prefix='',
                method='POST',
                headers={'Content-Type': 'application/json'},
                data=json.dumps({
                    'book_ids': [1],
                    'move': True,
                    'duplicate_action': 'ignore',
                    'automerge_action': 'overwrite',
                }).encode('utf-8'),
            )
            self.ae(r.status, OK)
            self.assertTrue(data['1']['ok'])
            self.ae(data['1']['payload']['action'], 'duplicate')
            self.assertIsNone(data['1']['payload']['new_book_id'])
            self.assertTrue(source_db.has_id(1))
            self.ae(target_db.all_book_ids(), target_book_ids)

    # }}}

    def test_fts_actions_change_only_the_requested_library(self) -> None:  # {{{
        other_library_path = self.mkdtemp()
        self.create_db(other_library_path)
        with self.create_server(libraries=(self.library_path, other_library_path), auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            ctx = server.handler.router.ctx
            library_map = ctx.library_broker.library_map
            other_library_id = next(library_id for library_id, name in library_map.items() if name == os.path.basename(other_library_path))
            default_db = ctx.library_broker.get(None)
            other_db = ctx.library_broker.get(other_library_id)
            conn = server.connect()

            def request(path: str, library_id: str | None = None, method: str = 'POST', data: bytes | None = None, **query: str) -> int:
                if library_id is not None:
                    query['library_id'] = library_id
                return make_request(conn, f'{path}?{urlencode(query)}', username='12', password='test', prefix='', method=method, data=data)[0].status

            self.ae(request('/fts/indexing', other_library_id, data=b'true'), OK)
            self.assertTrue(other_db.is_fts_enabled())
            self.assertFalse(default_db.is_fts_enabled())
            self.ae(request('/fts/reindex', other_library_id, data=b'"all"'), OK)
            self.ae(request('/fts/search', other_library_id, method='GET', query='x'), OK)
            # A library that does not exist must not fall back to the default one
            self.ae(request('/fts/indexing', 'no-such-library', data=b'true'), NOT_FOUND)
            self.ae(request('/fts/reindex', 'no-such-library', data=b'"all"'), NOT_FOUND)
            self.ae(request('/fts/disable', 'no-such-library'), NOT_FOUND)
            self.ae(request('/fts/search', 'no-such-library', method='GET', query='x'), NOT_FOUND)
            self.ae(request('/fts/snippets/1', 'no-such-library', method='GET', query='x'), NOT_FOUND)
            # Nor must any other endpoint that changes the database
            self.ae(request('/conversion/start/1', 'no-such-library', data=b'{}'), NOT_FOUND)
            self.assertFalse(default_db.is_fts_enabled())
            # Disabling destroys the index, so it must not be possible with GET
            self.ae(request('/fts/disable', other_library_id, method='GET'), METHOD_NOT_ALLOWED)
            self.assertTrue(other_db.is_fts_enabled())
            self.ae(request('/fts/disable', other_library_id), OK)
            self.assertFalse(other_db.is_fts_enabled())
            # No library_id means the default library
            self.ae(request('/fts/indexing', data=b'true'), OK)
            self.assertTrue(default_db.is_fts_enabled())
            self.ae(request('/fts/disable'), OK)
            self.assertFalse(default_db.is_fts_enabled())
            self.assertFalse(other_db.is_fts_enabled())

    # }}}

    def test_fts_search_sort(self) -> None:  # {{{
        with self.create_server() as server:
            ctx = server.handler.router.ctx
            assert ctx is not None
            db = ctx.library_broker.get(None)
            assert db is not None
            db.set_field('title', {1: 'Beta', 2: 'Gamma', 3: 'Alpha'})
            # Results in order of relevance, the formats of a book need not be adjacent
            relevance = ((2, 'FMT1'), (1, 'EPUB'), (3, 'TXT'), (2, 'EPUB'))

            def fake_fts_search(query: str, process_each_result: Callable[[dict[str, object]], object] | None = None, **kwargs: object) -> Iterator[object]:
                for i, (book_id, fmt) in enumerate(relevance):
                    result: dict[str, object] = {'id': i, 'book_id': book_id, 'format': fmt}
                    yield process_each_result(result) if process_each_result else result

            db.is_fts_enabled = lambda: True
            db.fts_indexing_progress = lambda: (0, 0, None)
            db.fts_search = fake_fts_search
            conn = server.connect()

            def search(**query: str) -> list[tuple[int, str]] | int:
                r, data = make_request(conn, '/fts/search?' + urlencode({'query': 'x', **query}), prefix='')
                if r.status != OK:
                    return r.status
                assert isinstance(data, dict)
                return [(x['book_id'], x['format']) for x in data['results']]

            self.ae(search(), list(relevance))
            self.ae(search(sort='relevance', sort_order='asc'), list(relevance))
            # The formats of each book stay in order of relevance
            self.ae(search(sort='title', sort_order='asc'), [(3, 'TXT'), (1, 'EPUB'), (2, 'FMT1'), (2, 'EPUB')])
            self.ae(search(sort='title', sort_order='desc'), [(2, 'FMT1'), (2, 'EPUB'), (1, 'EPUB'), (3, 'TXT')])
            # The book list sends the hidden sort fields
            self.ae(search(sort='sort', sort_order='asc'), [(3, 'TXT'), (1, 'EPUB'), (2, 'FMT1'), (2, 'EPUB')])
            self.ae(search(sort='id'), [(3, 'TXT'), (2, 'FMT1'), (2, 'EPUB'), (1, 'EPUB')])
            # Books with equal values stay in order of relevance
            db.set_field('rating', {1: 4, 2: 4, 3: 4})
            by_book = [(2, 'FMT1'), (2, 'EPUB'), (1, 'EPUB'), (3, 'TXT')]
            self.ae(search(sort='rating', sort_order='asc'), by_book)
            self.ae(search(sort='rating', sort_order='desc'), by_book)
            for field in ('no-such-field', 'marked', 'series_sort', 'au_map'):
                self.ae(search(sort=field), BAD_REQUEST, field)

    # }}}

    def test_data_file_paths_are_confined_to_book_dir(self) -> None:  # {{{
        with self.create_server(auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            db = server.handler.router.ctx.library_broker.get(None)
            bookdir = os.path.dirname(db.format_abspath(1, 'FMT1'))
            sibling = bookdir + ' sibling'
            os.makedirs(sibling)
            victim = os.path.join(sibling, 'victim')
            with open(victim, 'wb') as f:
                f.write(b'outside')

            conn = server.connect()
            url_for = server.handler.router.url_for
            bad_name = '../../' + os.path.basename(sibling) + '/victim'
            r, data = make_request(
                conn,
                url_for('/data-files/upload', book_id=1),
                prefix='',
                method='POST',
                username='12',
                password='test',
                headers={'Content-Type': 'application/json'},
                data=json.dumps([
                    {
                        'name': bad_name,
                        'data_url': 'data:application/octet-stream;base64,' + standard_b64encode(b'bad').decode('ascii'),
                    }
                ]).encode('utf-8'),
            )
            self.ae(r.status, OK)
            with open(victim, 'rb') as f:
                self.ae(f.read(), b'outside')
            self.assertNotIn('data/' + bad_name, data['data_files'])

            def remove(relpath: str) -> int:
                return make_request(
                    conn,
                    url_for('/data-files/remove', book_id=1),
                    prefix='',
                    method='POST',
                    username='12',
                    password='test',
                    headers={'Content-Type': 'application/json'},
                    data=json.dumps([relpath]).encode('utf-8'),
                )[0].status

            self.ae(remove('data/' + bad_name), OK)
            with open(victim, 'rb') as f:
                self.ae(f.read(), b'outside')
            # Only data files can be removed, not the other files of a book
            self.ae(remove(os.path.basename(db.format_abspath(1, 'FMT1'))), BAD_REQUEST)
            self.assertTrue(os.path.exists(db.format_abspath(1, 'FMT1')))

    # }}}

    def test_tag_browser_folders_first(self) -> None:  # {{{
        "Test showing items that only contain sub-items first in the Tag browser"
        from calibre.utils.ipc.simple_worker import fork_job

        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            db.set_pref('categories_using_hierarchy', ['tags'])
            # Yak and [X] have no books of their own, Alpha has books and sub-items
            db.set_field('tags', {1: ['Zebra', '[X].a'], 2: ['[X].b', 'Alpha', 'Alpha.b'], 3: ['Yak.c']})
            conn = server.connect()

            def server_tags(**query: str) -> list[tuple[str, list[str]]]:
                query.update({'library_id': db.server_library_id, 'sort_tags_by': 'name'})
                r, data = make_request(conn, '/interface-data/tag-browser?' + urlencode(query), prefix='')
                self.ae(r.status, OK)
                items = data['item_map']
                tags = next(c for c in data['root']['children'] if items[c['id']].get('category') == 'tags')
                return [(items[c['id']]['name'], [items[x['id']]['name'] for x in c['children']]) for c in tags['children']]

            normal = [('[X]', ['a', 'b']), ('Alpha', ['b']), ('Yak', ['c']), ('Zebra', [])]
            folders_first = [('[X]', ['a', 'b']), ('Yak', ['c']), ('Alpha', ['b']), ('Zebra', [])]
            self.ae(server_tags(partition_method='disable'), normal)
            self.ae(server_tags(partition_method='disable', folders_first='no'), normal)
            self.ae(server_tags(partition_method='disable', folders_first='yes'), folders_first)
            # Partitions are not moved, the folders are moved within them
            r = server_tags(partition_method='first letter', collapse_at='2', folders_first='yes')
            self.ae([x[0] for x in r], ['[', 'A', 'Y', 'Z'])

            # The GUI Tag browser must give the same results, including when the
            # setting is changed for an already built tree
            res = fork_job('calibre.srv.tests.ajax', 'gui_tag_browser_tags', args=(self.library_path, (False, True, False)), no_output=True)['result']
            self.ae(res, [normal, folders_first, normal])

    # }}}

    def test_caches_expire_when_day_changes(self) -> None:  # {{{
        "Test that the server does not use searches or categories computed on a previous day"
        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            # A category whose items change with the date while the set of books it is computed for does not
            db.create_custom_column('cvl', 'CVL', 'composite', False, display={'composite_template': '{virtual_libraries}', 'make_category': True})
        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            db.set_field('timestamp', {book_id: now() for book_id in db.all_book_ids()})
            db.set_pref('virtual_libraries', {'New': 'date:today'})
            conn = server.connect()

            def get(url: str, **query: str) -> dict:
                r, data = make_request(conn, f'{url}?' + urlencode({'library_id': db.server_library_id} | query), prefix='')
                self.ae(r.status, OK)
                return data

            def check(num: int) -> None:
                self.ae(get('/ajax/search', query='date:today')['total_num'], num)
                self.ae(get('/ajax/search', vl='New')['total_num'], num)
                items = get('/interface-data/tag-browser')['item_map']
                self.ae('New' in {x['name'] for x in items.values()}, bool(num))
                names = {x['name'] for x in get('/ajax/category/' + encode_name('#cvl'))['items']}
                self.ae('New' in names, bool(num))

            def tag_browser_status(etag: str = '') -> tuple[int, str]:
                url = '/interface-data/tag-browser?' + urlencode({'library_id': db.server_library_id, 'vl': 'New'})
                r = make_request(conn, url, headers={'If-None-Match': etag} if etag else {}, prefix='')[0]
                return r.status, r.getheader('ETag')

            check(len(db.all_book_ids()))
            etag = tag_browser_status()[1]
            self.ae(tag_browser_status(etag)[0], NOT_MODIFIED)
            with days_later(1):
                check(0)
                self.ae(tag_browser_status(etag)[0], OK)

    # }}}

    def test_tag_browser_hierarchy_separators(self) -> None:  # {{{
        "Test hierarchical categories whose levels are not separated by periods"
        from calibre.utils.ipc.simple_worker import fork_job

        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            db.set_pref('categories_using_hierarchy', ['tags', 'series'])
            db.set_pref('categories_hierarchy_separators', {'tags': ' / '})
            db.set_field('tags', {1: ['FICTION / Fantasy / Urban', 'U.S.A.'], 2: ['FICTION / Mystery', 'FICTION', 'A/B'], 3: ['FICTION /Bad']})
            db.set_field('series', {1: 'S.T'})
            db.set_pref('user_categories', {'UC': [['FICTION / Mystery', 'tags', 0]]})
            expected = {
                'tags': [
                    ('A/B', []),
                    ('FICTION', [('Fantasy', [('Urban', [])]), ('Mystery', [])]),
                    ('FICTION /Bad', []),
                    ('U.S.A.', []),
                ],
                # Series sort on their sort value, 'Series One, A'
                'series': [('S', [('T', [])]), ('A Series One', [])],
                '@UC': [('FICTION', [('Mystery', [])])],
            }
            conn = server.connect()

            items: dict = {}

            def tree(node: dict) -> list:
                # Partitions are shown as *
                return [('*' if items[c['id']].get('is_category') else items[c['id']]['name'], tree(c)) for c in node['children']]

            def server_trees(categories: tuple[str, ...], **q: str) -> dict[str, list]:
                nonlocal items
                query = {'library_id': db.server_library_id, 'sort_tags_by': 'name'} | q
                r, data = make_request(conn, '/interface-data/tag-browser?' + urlencode(query), prefix='')
                self.ae(r.status, OK)
                items = data['item_map']
                return {items[c['id']]['category']: tree(c) for c in data['root']['children'] if items[c['id']]['category'] in categories}

            self.ae(expected, server_trees(tuple(expected), partition_method='disable'))
            # Partitioning must not split the children of a hierarchical item
            partitioned = {
                'tags': [
                    ('*', [('A/B', []), ('FICTION', [('Fantasy', [('Urban', [])]), ('Mystery', [])])]),
                    ('*', [('FICTION /Bad', []), ('U.S.A.', [])]),
                ]
            }
            res, gui_partitioned = fork_job('calibre.srv.tests.ajax', 'gui_tag_browser_tree', args=(self.library_path, tuple(expected)), no_output=True)[
                'result'
            ]
            self.ae(partitioned['tags'], gui_partitioned['tags'])
            self.ae(partitioned, server_trees(('tags',), partition_method='partition', collapse_at='2'))
            self.ae(expected, res)

            # The old category browsing API
            r, data = make_request(conn, '/category/' + encode_name('tags'))
            self.ae(r.status, OK)
            self.ae(['FICTION'], [x['name'] for x in data['subcategories']])
            self.ae({'A/B', 'FICTION', 'FICTION /Bad', 'U.S.A.'}, {x['name'] for x in data['items']})
            r, data = make_request(conn, data['subcategories'][0]['url'], prefix='')
            self.ae(r.status, OK)
            self.ae(['Fantasy'], [x['name'] for x in data['subcategories']])
            # Fantasy has no books of its own, so it is only a sub category
            self.ae([('Mystery', False)], [(x['name'], x['has_children']) for x in data['items']])
            r, data = make_request(conn, data['subcategories'][0]['url'], prefix='')
            self.ae(r.status, OK)
            self.ae(['Tags', 'FICTION', 'Fantasy'], data['category_name'])
            self.ae(['Urban'], [x['name'] for x in data['items']])

            # The separators are sent to the browser, for completion when editing
            r, data = make_request(conn, '/interface-data/books-init?' + urlencode({'library_id': db.server_library_id}), prefix='')
            self.ae(r.status, OK)
            self.ae({'tags': ' / ', 'series': '.'}, data['hierarchy_separators'])

    # }}}

    def test_init_data_offset(self) -> None:  # {{{
        "Test loading a page of books other than the first with the initial data"
        with self.create_server() as server:
            conn = server.connect()
            r, data = make_request(conn, '/interface-data/books-init?sort=id.asc&num=5', prefix='')
            all_ids = data['search_result']['book_ids']
            self.assertGreater(len(all_ids), 2)
            for endpoint in ('books-init', 'init'):
                r, data = make_request(conn, f'/interface-data/{endpoint}?sort=id.asc&num=1&offset=1', prefix='')
                self.ae(r.status, OK)
                self.ae(data['search_result']['offset'], 1)
                self.ae(data['search_result']['book_ids'], all_ids[1:2])
                self.ae(set(data['metadata']), {str(all_ids[1])})
                r, data = make_request(conn, f'/interface-data/{endpoint}?offset=x', prefix='')
                self.ae(r.status, 400)

    # }}}

    def test_tag_browser_value_icon_templates(self) -> None:  # {{{
        "Test that value icon templates get the count and average rating including children"
        from calibre.db.constants import TEMPLATE_ICON_INDICATOR
        from calibre.srv.metadata import get_gprefs

        gprefs = get_gprefs()
        old_value_icons = gprefs.get('tags_browser_value_icons')
        gprefs['tags_browser_value_icons'] = {'tags': {TEMPLATE_ICON_INDICATOR: ('{count}-{avg_rating}.png', False)}}
        try:
            with self.create_server() as server:
                db = server.handler.router.ctx.library_broker.get(None)
                db.set_pref('categories_using_hierarchy', ['tags'])
                db.set_field('tags', {1: ['Fiction.Mystery'], 2: ['Fiction.Romance'], 3: ['Fiction']})
                db.set_field('rating', {1: 4, 2: 8, 3: None})
                query = {'library_id': db.server_library_id, 'sort_tags_by': 'name', 'partition_method': 'disable'}
                r, data = make_request(server.connect(), '/interface-data/tag-browser?' + urlencode(query), prefix='')
                self.ae(r.status, OK)
                icons = {x['name']: x.get('value_icon') for x in data['item_map'].values() if x.get('category') == 'tags' and not x.get('is_category')}
                self.ae(icons, {'Fiction': 'template_icons/3-3.0.png', 'Mystery': 'template_icons/1-2.0.png', 'Romance': 'template_icons/1-4.0.png'})
        finally:
            if old_value_icons is None:
                del gprefs['tags_browser_value_icons']
            else:
                gprefs['tags_browser_value_icons'] = old_value_icons

    # }}}

    def test_nested_user_categories(self) -> None:  # {{{
        with self.create_server() as server:
            ctx = server.handler.router.ctx
            assert ctx is not None
            db = ctx.library_broker.get(None)
            assert db is not None
            db.set_pref(
                'user_categories',
                {
                    'Shelf.Fiction': [['Tag One', 'tags', 0]],
                    'Shelf.Fiction.Mystery': [['Tag Two', 'tags', 0]],
                },
            )
            conn = server.connect()
            r, categories = make_request(conn, '/categories')
            self.ae(r.status, OK)
            assert isinstance(categories, list)
            url = next(x['url'] for x in categories if x['name'] == 'Shelf')
            for path, tags in (('Shelf', []), ('Shelf.Fiction', ['Tag One']), ('Shelf.Fiction.Mystery', ['Tag Two'])):
                r, data = make_request(conn, url, prefix='')
                self.ae(r.status, OK, path)
                assert isinstance(data, dict)
                self.ae(data['category_name'], path.split('.'))
                self.ae([x['name'] for x in data['items']], tags)
                if path == 'Shelf.Fiction.Mystery':
                    self.ae(data['subcategories'], [])
                else:
                    (child,) = data['subcategories']
                    self.ae(child['name'], 'Fiction' if path == 'Shelf' else 'Mystery')
                    url = child['url']
            r, data = make_request(conn, '/category/' + encode_name('@Shelf.Missing'))
            self.ae(r.status, NOT_FOUND)

    # }}}

    def test_ajax_categories(self) -> None:  # {{{
        "Test /ajax/categories and /ajax/search"
        with self.create_server() as server:
            db = server.handler.router.ctx.library_broker.get(None)
            assert db is not None
            db.set_pref('virtual_libraries', {'1': 'title:"=Title One"'})
            searches = {'pick': 1, '=pick': 2, r'a(b': 1, r'a\(b': 2}
            db.saved_search_set_all({name: f'id:{book_id}' for name, book_id in searches.items()})
            conn = server.connect()
            request = partial(make_request, conn)

            r, data = request('/categories')
            self.ae(r.status, OK)
            r, xdata = request('/categories/' + db.server_library_id)
            self.ae(r.status, OK)
            self.ae(data, xdata)
            names = {x['name']: x['url'] for x in data}
            for q in (_('Newest'), _('All books'), _('Tags'), _('Authors'), _('Enum'), _('Composite Tags')):
                self.assertIn(q, names)
            r, data = request(names[_('Saved searches')], prefix='')
            self.ae(r.status, OK)
            assert isinstance(data, dict)
            search_urls = {x['name']: x['url'] for x in data['items']}
            for name, book_id in searches.items():
                r, data = request(search_urls[name], prefix='')
                self.ae(r.status, OK)
                assert isinstance(data, dict)
                self.ae(data['book_ids'], [book_id], name)

            # Sorting the items must not affect other users of the cached categories
            opds_url = '/opds/navcatalog/' + encode_name('Ntags')
            opds_tags = request(opds_url, prefix='')[1]
            r, data = request(names[_('Tags')] + '?sort=name&sort_order=desc', prefix='')
            self.ae(r.status, OK)
            self.ae(request(opds_url, prefix='')[1], opds_tags)
            r, data = request(names[_('Tags')], prefix='')
            self.ae(r.status, OK)
            names = {x['name']: x['url'] for x in data['items']}
            self.ae(set(names), set('Tag One,Tag Two,News'.split(',')))
            r, data = request(names['Tag One'], prefix='')
            self.ae(r.status, OK)
            self.ae(set(data['book_ids']), {1, 2})
            r, data = request('/search?' + urlencode({'query': 'tags:"=Tag One"'}))
            self.ae(r.status, OK)
            self.ae(set(data['book_ids']), {1, 2})
            r, data = request('/search?' + urlencode({'query': 'tags:"=Tag One"', 'vl': '1'}))
            self.ae(set(data['book_ids']), {2})
            r, data = request('/search?' + urlencode({'query': 'template:"{tags}#@#:t:=Tag One"'}))
            self.ae(r.status, 400)
            r, data = request('/search?' + urlencode({'query': 'rating:abc'}))
            self.ae(r.status, 400)
            body = json.dumps({'query': 'rating:abc', 'offset': 0, 'sort': 'title', 'sort_order': 'asc', 'vl': ''})
            r, data = request('/interface-data/more-books', prefix='', method='POST', data=body)
            self.ae(r.status, BAD_REQUEST)
            r, data = request('/mobile?' + urlencode({'search': 'rating:abc'}), prefix='')
            self.ae(r.status, BAD_REQUEST)
            self.ae(r.getheader('Content-Type'), 'text/html; charset=UTF-8')
            self.assertIn(b'Invalid search expression', data)

    # }}}

    def test_ajax_composite_category(self) -> None:  # {{{
        with self.create_server() as server:
            ctx = server.handler.router.ctx
            assert ctx is not None
            db = ctx.library_broker.get(None)
            assert db is not None
            db.set_field('tags', {1: ['007', 'A:B'], 2: ['7']})
            conn = server.connect()
            r, data = make_request(conn, '/category/' + encode_name('#comp_tags'))
            self.ae(r.status, OK)
            assert isinstance(data, dict)
            urls = {x['name']: x['url'] for x in data['items']}
            for label, book_id in (('A:B', 1), ('007', 1), ('7', 2)):
                with self.subTest(label=label):
                    r, books = make_request(conn, urls[label], prefix='')
                    self.ae(r.status, OK)
                    assert isinstance(books, dict)
                    self.ae(books['book_ids'], [book_id])
            # The ISBN composite column has not been made a category.
            for key in ('#isbn', 'tags'):
                r, data = make_request(conn, '/books_in/' + encode_name(key) + '/' + encode_name('Fiction'))
                self.ae(r.status, NOT_FOUND, key)

    # }}}

    def test_interface_data_browse_fields(self) -> None:  # {{{
        "Test /interface-data browse field data"
        with self.create_server() as server:
            from calibre.gui2 import gprefs
            from calibre.srv import metadata as srv_metadata

            db = server.handler.router.ctx.library_broker.get(None)
            db.set_pref('tag_browser_category_order', ['tags', 'authors', '#date', 'series', '#enum'])
            db.set_pref('tag_browser_hidden_categories', ['authors', '#date'])
            icon_name = 'webui browse field test icon.png'
            icon_dir = os.path.join(config_dir, 'tb_icons')
            icon_path = os.path.join(icon_dir, icon_name)
            old_category_icons = dict(gprefs.get('tags_browser_category_icons', {}))
            try:
                os.makedirs(icon_dir, exist_ok=True)
                with open(I('lt.png'), 'rb') as src, open(icon_path, 'wb') as f:
                    light_data = src.read()
                    f.write(light_data)
                with open(I('ok.png'), 'rb') as src, open(theme_variant_names(icon_path)[2], 'wb') as f:
                    dark_data = src.read()
                    f.write(dark_data)
                category_icons = dict(old_category_icons)
                category_icons['#enum'] = icon_name
                gprefs['tags_browser_category_icons'] = category_icons
                srv_metadata.icon_map.cache_clear()
                conn = server.connect()
                request = partial(make_request, conn, prefix='')
                r, data = request('/interface-data/books-init?num=1')
                self.ae(r.status, OK)
                self.assertNotIn('browse_field_options', data)
                self.ae([x['key'] for x in data['browse_fields'][:5]], ['tags', 'authors', '#date', 'series', '#enum'])
                fields = {x['key']: x for x in data['browse_fields']}
                for key in 'series authors publisher tags formats rating pubdate'.split():
                    self.assertIn(key, fields)
                self.ae(fields['#enum']['name'], 'Enum')
                self.ae(fields['#enum']['kind'], 'category')
                self.ae(fields['#enum']['custom_icon_url'], f'/icon/_{quote(icon_name)}')
                r, icon_data = request(fields['#enum']['custom_icon_url'])
                self.ae(r.status, OK)
                self.assertTrue(icon_data)
                # Theme variants of user icons
                for query, expected in (('', light_data), ('&theme=light', light_data), ('&theme=dark', dark_data), ('&theme=bad', light_data)):
                    r, raw = request(fields['#enum']['custom_icon_url'] + '?sz=full' + query)
                    self.ae(r.status, OK)
                    self.ae(raw, expected, query)
                scaled = {}
                for theme in ('light', 'dark'):
                    r, scaled[theme] = request(fields['#enum']['custom_icon_url'] + '?sz=32&theme=' + theme)
                    self.ae(r.status, OK)
                self.assertNotEqual(scaled['light'], scaled['dark'])
                r, raw = request(fields['#enum']['custom_icon_url'] + '?sz=32')
                self.ae(raw, scaled['light'])
                self.ae(r.getheader('Cache-Control'), 'no-cache, must-revalidate')
                # Requesting a variant by name finds the variant for the requested theme
                dark_url = '/icon/_' + quote(theme_variant_names(icon_name)[2])
                for query, expected in (('', dark_data), ('&theme=light', light_data), ('&theme=dark', dark_data)):
                    r, raw = request(dark_url + '?sz=full' + query)
                    self.ae(raw, expected, query)
                # Only light and dark variants, without a plain file, as can be
                # the case for template icons placed by the user
                old_mtime = os.stat(icon_path).st_mtime_ns
                os.replace(icon_path, theme_variant_names(icon_path)[1])
                for query, expected in (('&theme=light', light_data), ('&theme=dark', dark_data)):
                    r, raw = request(fields['#enum']['custom_icon_url'] + '?sz=full' + query)
                    self.ae(raw, expected, query)
                r, raw = request(fields['#enum']['custom_icon_url'] + '?sz=full')
                self.ae(r.status, NOT_FOUND)
                # Replacing an icon is picked up by the scaled icon cache
                os.replace(theme_variant_names(icon_path)[2], icon_path)
                os.utime(icon_path, ns=(old_mtime + 10**9, old_mtime + 10**9))
                r, raw = request(fields['#enum']['custom_icon_url'] + '?sz=32')
                self.ae(raw, scaled['dark'])
                # The theme is ignored for built-in icons
                r, raw = request('/icon/ok.png?sz=full&theme=dark')
                self.ae(raw, dark_data)
                self.ae(fields['#date']['name'], 'My Date')
                self.ae(fields['#date']['kind'], 'date')
                self.ae(fields['#date']['custom_icon_url'], '')
                self.ae(fields['authors']['default_visible'], False)
                self.ae(fields['#date']['default_visible'], False)
                self.ae(fields['tags']['default_visible'], True)
                self.ae(fields['#enum']['default_visible'], True)

                r, data = request('/interface-data/browse-field/' + quote('#enum', safe=''))
                self.ae(r.status, OK)
                enum_items = {x['name']: x for x in data['items']}
                self.ae(set(enum_items), {'One', 'Two'})
                self.ae(enum_items['One']['search'], '#enum:"=One"')
                r, data = request('/interface-data/browse-field/_enum')
                self.ae(r.status, NOT_FOUND)

                r, data = request('/interface-data/browse-field/rating')
                self.ae(r.status, OK)
                rating_items = {x['name']: x for x in data['items']}
                self.ae(rating_items['★★']['search'], 'rating:2')

                r, data = request('/interface-data/browse-field/' + quote('#date', safe='') + '?date_group=ym')
                self.ae(r.status, OK)
                self.ae(
                    data['items'],
                    [
                        {
                            'name': '2011-09',
                            'count': 2,
                            'avg_rating': None,
                            'search': '#date:>=2011-09-01 and #date:<2011-10-01',
                        }
                    ],
                )

                db.set_pref('categories_using_hierarchy', ['tags'])
                db.set_field('tags', {1: ['Fiction.Mystery'], 2: ['Fiction.Romance']})
                r, data = request('/interface-data/browse-field/tags?partition_method=disable')
                self.ae(r.status, OK)
                tag_items = {x['name']: x for x in data['items']}
                self.ae(set(tag_items), {'Fiction', 'Mystery', 'Romance'})
                self.ae(tag_items['Mystery']['search_name'], 'Fiction.Mystery')
                self.ae(tag_items['Mystery']['search'], 'tags:"=.Fiction.Mystery"')
            finally:
                gprefs['tags_browser_category_icons'] = old_category_icons
                srv_metadata.icon_map.cache_clear()
                cleanup_failures = remove_themed_icon_files(icon_path)
            self.ae(cleanup_failures, [])

    # }}}

    def test_srv_restrictions(self) -> None:  # {{{
        "Test that virtual lib. + search restriction works on all end points"
        with self.create_server(auth=True, auth_mode='basic') as server:
            db = server.handler.router.ctx.library_broker.get(None)
            db.set_pref('virtual_libraries', {'1': 'id:1', '12': 'id:1 or id:2'})
            db.set_field('tags', {1: ['present'], 3: ['missing']})
            db.add_extra_files(1, {'data/visible.txt': BytesIO(b'visible')})
            db.add_extra_files(3, {'data/hidden.txt': BytesIO(b'hidden')})
            self.assertTrue(db.has_id(3))
            server.handler.ctx.user_manager.add_user(
                '12',
                'test',
                restriction={'library_restrictions': {os.path.basename(db.backend.library_path): 'id:1 or id:2'}},
            )
            server.handler.ctx.user_manager.add_user('inv', 'test', restriction={'library_restrictions': {os.path.basename(db.backend.library_path): '"1'}})
            conn = server.connect()

            def url_for(path: str, **kw: object) -> str:
                p, q = path.partition('?')[::2]
                ans = server.handler.router.url_for(p, **kw)
                if q:
                    ans += '?' + q
                return ans

            ae = self.assertEqual

            def r(path: str, status: int = OK, method: str = 'GET') -> ResponseData:
                r, data = make_request(conn, path, username='12', password='test', prefix='', method=method)
                ae(status, r.status)
                if status == NOT_FOUND:
                    p = data.partition(b':')[0]
                    ae(p, b'No book with id')
                return data

            ok = r
            nf = partial(r, status=NOT_FOUND)

            # ajax.py
            ok(url_for('/ajax/book', book_id=1))
            nf(url_for('/ajax/book', book_id=3))
            data = ok(url_for('/ajax/books'))
            self.assertIsNone(data['3'])
            for i in '12':
                self.assertIsNotNone(data[i])
            ae(set(r(url_for('/ajax/search'))['book_ids']), {1, 2})
            ae(set(r(url_for('/ajax/search?query=id:2'))['book_ids']), {2})
            ae(set(r(url_for('/ajax/search?vl=1'))['book_ids']), {1})
            data = make_request(conn, '/ajax/search', username='inv', password='test', prefix='', method='GET')[1]
            ae(data['bad_restriction'], _('Invalid syntax. Expected a lookup name or a word'))

            # books.py
            nf(url_for('/book-manifest', book_id=3, fmt='TXT'))
            nf(url_for('/book-file', book_id=3, fmt='TXT', size=1, mtime=1, name='x'))
            data = ok(url_for('/book-get-last-read-position', library_id=db.server_library_id, which='1-TXT_3-TXT'))
            ae(set(data), {'1:TXT'})
            nf(
                url_for('/book-set-last-read-position', book_id=3, library_id=db.server_library_id, fmt='TXT'),
                method='POST',
            )

            # cdb.py
            r(url_for('/cdb/cmd', which='list'), status=FORBIDDEN, method='POST')
            r(url_for('/cdb/add-book', job_id=1, add_duplicates='n', filename='test.epub'), status=FORBIDDEN, method='POST')
            r(url_for('/cdb/delete-books', book_ids='1'), status=FORBIDDEN, method='POST')
            r(url_for('/cdb/delete-books', book_ids='1'), status=METHOD_NOT_ALLOWED)

            # code.py
            def sr(path: str, **k: object) -> set[int]:
                return set(ok(url_for(path, **k))['search_result']['book_ids'])

            for q in 'books-init init get-books'.split():
                ae(sr('/interface-data/' + q), {1, 2})
            ae(sr('/interface-data/get-books?vl=1'), {1})
            for q in 'books-init init'.split():
                ae(set(ok(url_for('/interface-data/' + q) + '?extra_books=1,3')['metadata']), {'1', '2'})
            ok(url_for('/interface-data/book-metadata', book_id=1))
            nf(url_for('/interface-data/book-metadata', book_id=3))

            # content.py
            ok(url_for('/get', what='thumb', book_id=1))
            nf(url_for('/get', what='thumb', book_id=3))
            ae(ok(url_for('/data-files/get', book_id=1, relpath='data/visible.txt')), b'visible')
            nf(url_for('/data-files/get', book_id=3, relpath='data/hidden.txt'))
            nf(url_for('/data-files/upload', book_id=3), method='POST')
            nf(url_for('/data-files/remove', book_id=3), method='POST')

            # fts.py
            def fake_fts_search(
                query: str,
                use_stemming: bool = True,
                return_text: bool = True,
                process_each_result: Callable[[dict[str, object]], object] | None = None,
                restrict_to_book_ids: Iterable[int] | None = None,
                **kwargs: object,
            ) -> Iterator[object]:
                candidate_ids = {1, 3} if restrict_to_book_ids is None else set(restrict_to_book_ids) & {1, 3}
                max_snippets = kwargs.get('max_snippets', 1)
                for book_id in sorted(candidate_ids):
                    for fmt in ('TXT', 'EPUB'):
                        result: dict[str, object] = {'id': book_id, 'book_id': book_id, 'format': fmt, 'text': 'matching text'}
                        if isinstance(max_snippets, int) and max_snippets > 1:
                            result['snippets'] = ['matching text', f'more {fmt}', 'matching  text'][:max_snippets]
                        yield process_each_result(result) if process_each_result else result

            db.is_fts_enabled = lambda: True
            db.fts_indexing_progress = lambda: (0, 0, None)
            db.fts_search = fake_fts_search
            data = ok('/fts/search?' + urlencode({'query': 'matching'}))
            ae({x['book_id'] for x in data['results']}, {1})
            data = ok('/fts/search?' + urlencode({'query': 'matching', 'restriction': 'tags:missing'}))
            ae({x['book_id'] for x in data['results']}, set())
            data = ok('/fts/snippets/1,3?' + urlencode({'query': 'matching'}))
            ae(set(map(int, data['snippets'])), {1})
            ae(data['snippets']['1'], [{'formats': ['TXT', 'EPUB'], 'text': 'matching text'}])
            # Several snippets per format, merged when they are the same in
            # different formats or differ only in whitespace
            data = ok('/fts/snippets/1?' + urlencode({'query': 'matching', 'snippets_per_format': 3}))
            ae(
                data['snippets']['1'],
                [
                    {'formats': ['TXT', 'EPUB'], 'text': 'matching text'},
                    {'formats': ['TXT'], 'text': 'more TXT'},
                    {'formats': ['EPUB'], 'text': 'more EPUB'},
                ],
            )

            # Not going test legacy and opds as they are too painful

    # }}}

    def test_user_virtual_libraries(self) -> None:  # {{{
        "Test that virtual libraries defined by users in their session data are used by all end points"
        with self.create_server(auth=True, auth_mode='basic') as server:
            db = server.handler.router.ctx.library_broker.get(None)
            lid = db.server_library_id
            db.set_pref('virtual_libraries', {'12': 'id:1 or id:2', 'clash': 'id:3'})
            db.set_field('tags', {1: ['one'], 2: ['two'], 3: ['three']})
            um = server.handler.ctx.user_manager
            um.add_user('u', 'test')
            um.add_user('other', 'test')
            um.add_user('restricted', 'test', restriction={'library_restrictions': {os.path.basename(db.backend.library_path): 'not id:2'}})
            conn = server.connect()
            ae = self.assertEqual

            def r(path: str, username: str = 'u', method: str = 'GET', data: bytes | None = None) -> ResponseData:
                resp, ans = make_request(conn, path, username=username, password='test', prefix='', method=method, data=data)
                ae(resp.status, OK, ans)
                return ans

            def set_vls(*items: tuple[str, str, str], username: str = 'u') -> None:
                vls = [{'library_id': lid, 'name': name, 'search': search, 'vl': base} for name, search, base in items]
                vls.append({'library_id': 'other library', 'name': 'other', 'search': 'id:1', 'vl': ''})
                r('/interface-data/set-session-data', username=username, method='POST', data=json.dumps({'saved_virtual_libraries': vls}).encode())

            def books(vl: str, username: str = 'u', search: str = '') -> set[int]:
                q = urlencode({'library_id': lid, 'vl': vl, 'search': search})
                return set(r('/interface-data/get-books?' + q, username=username)['search_result']['book_ids'])

            def tags(vl: str, username: str = 'u') -> set[str]:
                q = urlencode({'library_id': lid, 'vl': vl})
                return {x['name'] for x in r('/interface-data/browse-field/tags?' + q, username=username)['items']}

            set_vls(('mine', 'id:2 or id:3', '12'), ('clash', 'id:1', ''), ('ref', '', '12'), ('tmpl', 'template:"program: 1"#@#:n:=1', ''))
            ae(books('mine'), {2})
            ae(books('ref'), {1, 2})
            ae(books('other'), {1, 2, 3})  # virtual library of another library
            # User defined virtual libraries take precedence
            ae(books('clash'), {1})
            ae(books('clash', username='other'), {3})
            ae(books('mine', username='other'), {1, 2, 3})
            # Templates are not allowed in search expressions from users
            ae(books('tmpl'), set())
            ae(tags('mine'), {'two'})
            ae(r('/ajax/search?' + urlencode({'library_id': lid, 'vl': 'mine'}))['book_ids'], [2])
            sr = r('/interface-data/get-books?' + urlencode({'library_id': lid, 'vl': 'ref', 'search': 'id:1'}))['search_result']
            ae((sr['book_ids'], sr['num_books_without_search']), ([1], 2))
            categories = r('/interface-data/tag-browser?' + urlencode({'library_id': lid, 'vl': 'mine'}))
            ae({x['name'] for x in categories['item_map'].values() if x.get('category') == 'tags' and not x.get('is_category')}, {'two'})

            # A user virtual library whose base no longer exists matches no books
            set_vls(('gone', '', 'deleted from library'))
            ae(books('gone'), set())

            # Full text search is restricted to the virtual library
            def fake_fts_search(query: str, restrict_to_book_ids: Iterable[int] | None = None, **kwargs: object) -> Iterator[object]:
                for book_id in sorted({1, 2, 3} if restrict_to_book_ids is None else set(restrict_to_book_ids)):
                    yield {'book_id': book_id}

            db.is_fts_enabled = lambda: True
            db.fts_indexing_progress = lambda: (0, 0, None)
            db.fts_search = fake_fts_search
            set_vls(('mine', 'id:2 or id:3', '12'))
            data = r('/fts/search?' + urlencode({'library_id': lid, 'query': 'x', 'vl': 'mine'}))
            ae([x['book_id'] for x in data['results']], [2])

            # Changing the definition is reflected immediately, including in the cached tag browser
            tb_url = '/interface-data/tag-browser?' + urlencode({'library_id': lid, 'vl': 'mine'})
            resp, _ = make_request(conn, tb_url, username='u', password='test', prefix='')
            etag = resp.getheader('ETag')
            set_vls(('mine', 'id:1', ''))
            ae(books('mine'), {1})
            ae(tags('mine'), {'one'})
            resp, categories = make_request(conn, tb_url, headers={'If-None-Match': etag}, username='u', password='test', prefix='')
            ae(resp.status, OK)
            ae({x['name'] for x in categories['item_map'].values() if x.get('category') == 'tags' and not x.get('is_category')}, {'one'})

            # User restrictions still apply
            set_vls(('mine', 'id:1 or id:2', ''), username='restricted')
            ae(books('mine', username='restricted'), {1})
            ae(tags('mine', username='restricted'), {'one'})

    # }}}

    def test_srv_restrictions_notes_and_field_maps(self) -> None:  # {{{
        "Test that notes, field maps and recently read books respect per library restrictions"
        with self.create_server(auth=True, auth_mode='basic') as server:
            ctx = server.handler.router.ctx
            db = ctx.library_broker.get(None)
            lid = db.server_library_id
            lname = os.path.basename(db.backend.library_path)
            ctx.user_manager.add_user('admin', 'test')
            ctx.user_manager.add_user('12', 'test', restriction={'library_restrictions': {lname: 'id:1 or id:2'}})
            ctx.user_manager.add_user('inv', 'test', restriction={'library_restrictions': {lname: '"1'}})
            # Author "Unknown" is only used by book 3, "Author One" by books 1 and 2
            hidden_author, visible_author = db.get_item_id('authors', 'Unknown'), db.get_item_id('authors', 'Author One')
            assert hidden_author is not None and visible_author is not None
            hidden_res = db.add_notes_resource(b'hidden resource', 'hidden.png')
            visible_res = db.add_notes_resource(b'visible resource', 'visible.png')
            shared_res = db.add_notes_resource(b'shared resource', 'shared.png')
            db.set_notes_for('authors', hidden_author, 'hidden note', resource_hashes=(hidden_res, shared_res))
            db.set_notes_for('authors', visible_author, 'visible note', resource_hashes=(visible_res, shared_res))
            ae = self.assertEqual
            ae(db.items_using_notes_resource(shared_res), {('authors', hidden_author), ('authors', visible_author)})
            ae(db.items_using_notes_resource(hidden_res), {('authors', hidden_author)})
            ae(db.items_using_notes_resource('xxh64:missing'), frozenset())
            conn = server.connect()

            def r(path: str, user: str = '12', status: int = OK, method: str = 'GET', data: bytes | None = None) -> ResponseData:
                res, ans = make_request(conn, path, username=user, password='test', prefix='', method=method, data=data)
                ae(status, res.status, f'{path} as {user}: {ans!r}')
                return ans

            def res_url(h: str) -> str:
                scheme, digest = h.split(':', 1)
                return f'/get-note-resource/{scheme}/{digest}/{lid}'

            # Notes
            ae(r(f'/get-note/authors/{visible_author}/{lid}'), b'visible note')
            r(f'/get-note/authors/{hidden_author}/{lid}', status=NOT_FOUND)
            r(f'/get-note/authors/999999/{lid}', status=NOT_FOUND)
            ae(r(f'/get-note-from-item-val/authors/Author%20One/{lid}')['html'], 'visible note')
            r(f'/get-note-from-item-val/authors/Unknown/{lid}', status=NOT_FOUND)
            ae(r(f'/get-note/authors/{hidden_author}/{lid}', user='admin'), b'hidden note')
            ae(r(f'/get-note/authors/{db.get_item_id("authors", "Author Two")}/{lid}', user='admin'), b'')
            # Non-existent items and fields that do not support notes give 404 rather than a server error
            for user in ('admin', '12'):
                r(f'/get-note/authors/999999/{lid}', user=user, status=NOT_FOUND)
                r(f'/get-note/title/1/{lid}', user=user, status=NOT_FOUND)
                r(f'/get-note/nosuchfield/1/{lid}', user=user, status=NOT_FOUND)
                r(f'/get-note-from-item-val/authors/No%20Such%20Author/{lid}', user=user, status=NOT_FOUND)
                r(f'/get-note-from-item-val/title/Title%20One/{lid}', user=user, status=NOT_FOUND)
                r(f'/get-note-from-item-val/nosuchfield/x/{lid}', user=user, status=NOT_FOUND)
            r(f'/get-note/authors/{visible_author}/{lid}', user='inv', status=NOT_FOUND)
            ae(r(res_url(visible_res)), b'visible resource')
            ae(r(res_url(shared_res)), b'shared resource')
            r(res_url(hidden_res), status=NOT_FOUND)
            r(res_url(visible_res), user='inv', status=NOT_FOUND)
            ae(r(res_url(hidden_res), user='admin'), b'hidden resource')
            note = json.dumps({'html': 'changed', 'searchable_text': 'changed', 'images': {}}).encode()
            for item_id in (hidden_author, visible_author):
                r(f'/set-note/authors/{item_id}/{lid}', status=FORBIDDEN, method='POST', data=note)
            ae(db.notes_for('authors', hidden_author), 'hidden note')
            ae(db.notes_for('authors', visible_author), 'visible note')
            r(f'/set-note/authors/{visible_author}/{lid}', user='admin', method='POST', data=note)
            img_note = json.dumps({
                'html': 'x',
                'searchable_text': 'x',
                'images': {'k': {'data': 'data:image/png;base64,eA==', 'filename': 'orphan.png'}},
            }).encode()
            for path in ('/set-note/authors/999999', '/set-note/title/1', '/set-note/nosuchfield/1'):
                r(f'{path}/{lid}', user='admin', status=NOT_FOUND, method='POST', data=img_note)
            # The image in the rejected requests must not have been added as an orphaned resource
            self.assertIsNone(db.get_notes_resource(hash_data(b'x')))
            ae(db.notes_for('authors', visible_author), 'changed')

            # Field names and id maps
            ae(r(f'/interface-data/field-names/authors?library_id={lid}'), ['Author One', 'Author Two'])
            ae(r(f'/interface-data/field-names/authors?library_id={lid}', user='admin'), ['Author One', 'Author Two', 'Unknown'])
            ae(r(f'/interface-data/field-names/formats?library_id={lid}'), sorted(db.all_field_names('formats', (1, 2))))
            ae(r(f'/interface-data/field-names/authors?library_id={lid}', user='inv'), [])
            ae(r(f'/interface-data/field-id-map/title?library_id={lid}'), {'1': 'Title Two', '2': 'Title One'})
            ae(r(f'/interface-data/field-id-map/title?library_id={lid}', user='admin'), {'1': 'Title Two', '2': 'Title One', '3': 'Unknown'})
            ae(set(r(f'/interface-data/field-id-map/authors?library_id={lid}').values()), {'Author One', 'Author Two'})
            ae(r(f'/interface-data/field-id-map/authors?library_id={lid}', user='inv'), {})
            r(f'/interface-data/field-names/title?library_id={lid}', status=NOT_FOUND)

            # Recently read books are filtered by the current restriction
            pos = b'{"device": "d", "cfi": "epubcfi(/2/4)", "pos_frac": 0.1}'
            r(f'/book-set-last-read-position/{lid}/1/FMT1', method='POST', data=pos)

            def recently_read() -> set[int]:
                return {x['book_id'] for x in r('/interface-data/update')['recently_read_by_user']}

            ae(recently_read(), {1})
            ctx.user_manager.update_user_restrictions('12', {'library_restrictions': {lname: 'id:2'}})
            ae(recently_read(), set())
            ctx.user_manager.update_user_restrictions('12', {'library_restrictions': {lname: 'id:1 or id:2'}})
            ae(recently_read(), {1})

    # }}}

    def test_book_storage(self) -> None:  # {{{
        "Test the per book storage endpoints"

        ae = self.assertEqual

        with self.create_server() as server:
            # Storage is not saved on the server for anonymous users
            db = server.handler.router.ctx.library_broker.get(None)
            lid = db.server_library_id
            conn = server.connect()
            r, data = make_request(conn, f'/book-get-storage/{lid}/1/FMT1', prefix='')
            ae((r.status, data), (OK, b'null'))
            r, data = make_request(conn, f'/book-set-storage/{lid}/1/FMT1', prefix='', method='POST', data=b'{"timestamp": 1, "data": {}}')
            ae(r.status, FORBIDDEN)
            self.assertIsNone(db.book_storage_for_book(1, 'FMT1', user_type='web', user='*'))

        with self.create_server(local_write=True) as server:
            # Last read positions are not saved for anonymous users, even with write access
            db = server.handler.router.ctx.library_broker.get(None)
            lid = db.server_library_id
            conn = server.connect()
            pos = b'{"device": "d", "cfi": "epubcfi(/2/4)", "pos_frac": 0.1}'
            r, data = make_request(conn, f'/book-set-last-read-position/{lid}/1/FMT1', prefix='', method='POST', data=pos)
            ae(r.status, FORBIDDEN)
            ae(db.get_last_read_positions(1, 'FMT1'), ())

        with self.create_server(auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            server.handler.ctx.user_manager.add_user('other', 'test')
            server.handler.ctx.user_manager.add_user('ro', 'test', readonly=True)
            db = server.handler.router.ctx.library_broker.get(None)
            lid = db.server_library_id
            conn = server.connect()

            def get(book_id: int = 1, fmt: str = 'FMT1', username: str = '12', status: int = OK) -> ResponseData | None:
                r, data = make_request(conn, f'/book-get-storage/{lid}/{book_id}/{fmt}', prefix='', username=username, password='test')
                ae(r.status, status)
                return None if data == b'null' else data

            def put(entry: bytes | dict[str, object], book_id: int = 1, fmt: str = 'FMT1', username: str = '12', status: int = OK) -> ResponseData:
                raw = entry if isinstance(entry, bytes) else json.dumps(entry).encode('utf-8')
                r, data = make_request(conn, f'/book-set-storage/{lid}/{book_id}/{fmt}', prefix='', username=username, password='test', method='POST', data=raw)
                ae(r.status, status)
                return data

            self.assertIsNone(get())
            e1 = {'timestamp': 10.0, 'data': {'key': 'value', 'ü': '\U0001f600'}}
            ae(put(e1), e1)
            ae(get(), e1)
            ae(db.book_storage_for_book(1, 'FMT1', user_type='web', user='12'), e1)
            # Storage is per user, book and format
            self.assertIsNone(get(username='other'))
            self.assertIsNone(get(book_id=2))
            self.assertIsNone(get(fmt='FMT2'))
            # Older entries do not overwrite newer ones
            ae(put({'timestamp': 5, 'data': {'old': 'x'}}), e1)
            ae(get(), e1)
            e2 = {'timestamp': 11.0, 'data': {}}
            ae(put(e2), e2)
            ae(get(), e2)
            # Invalid data is rejected
            put(b'not json', status=BAD_REQUEST)
            put({'timestamp': 20, 'data': {'a': 1}}, status=BAD_REQUEST)
            put({'data': {}}, status=BAD_REQUEST)
            ae(get(), e2)
            # Read only users cannot write
            put({'timestamp': 30, 'data': {}}, username='ro', status=FORBIDDEN)
            # Non-existent books
            get(book_id=1000, status=NOT_FOUND)
            put(e1, book_id=1000, status=NOT_FOUND)

    # }}}

    def test_srv_add_book(self) -> None:  # {{{
        with self.create_server(auth=True, auth_mode='basic') as server:
            server.handler.ctx.user_manager.add_user('12', 'test')
            server.handler.ctx.user_manager.add_user('ro', 'test', readonly=True)
            conn = server.connect()

            ae = self.assertEqual

            def a(
                filename: str,
                data: bytes | None = None,
                status: int = OK,
                method: str = 'POST',
                username: str = '12',
                add_duplicates: str = 'n',
                job_id: int = 1,
            ) -> ResponseData:
                r, data = make_request(
                    conn,
                    '/cdb/add-book/{}/{}/{}'.format(job_id, add_duplicates, quote(filename.encode('utf-8'))),
                    username=username,
                    password='test',
                    prefix='',
                    method=method,
                    data=data,
                )
                ae(status, r.status)
                return data

            def d(book_ids: Iterable[int], username: str = '12', status: int = OK) -> ResponseData:
                book_ids = ','.join(map(str, book_ids))
                r, data = make_request(conn, f'/cdb/delete-books/{book_ids}', username=username, password='test', prefix='', method='POST')
                ae(status, r.status)
                return data

            a('test.epub', None, username='ro', status=FORBIDDEN)
            content = b'content'
            filename = 'test add - XXX.txt'
            data = a(filename, content)
            s = BytesIO(content)
            s.name = filename
            mi = get_metadata(s, stream_type='txt')
            ae(
                data,
                {
                    'title': mi.title,
                    'book_id': data['book_id'],
                    'authors': mi.authors,
                    'languages': mi.languages,
                    'id': '1',
                    'filename': filename,
                },
            )
            r, q = make_request(conn, '/get/txt/{}'.format(data['book_id']), username='12', password='test', prefix='')
            ae(r.status, OK)
            ae(q, content)

            # Simultaneous uploads of different files with the same name
            contents = [str(i).encode() * 1024 * 1024 for i in range(4)]

            def upload(content: bytes) -> ResponseData:
                conn = server.connect()
                r, data = make_request(conn, '/cdb/add-book/1/y/same.txt', username='12', password='test', prefix='', method='POST', data=content)
                ae(r.status, OK)
                assert isinstance(data, dict)
                return make_request(conn, f'/get/txt/{data["book_id"]}', username='12', password='test', prefix='')[1]

            with ThreadPoolExecutor(len(contents)) as executor:
                for expected, actual in zip(contents, executor.map(upload, contents)):
                    self.assertTrue(expected == actual, 'Contents of simultaneous uploads mixed up')
            # Uploaded files are not left behind
            ae([x for _, _, files in os.walk(server.loop.tdir) for x in files if x in (filename, 'same.txt')], [])
            d((1,), username='ro', status=FORBIDDEN)
            d((1, data['book_id']))

    # }}}
