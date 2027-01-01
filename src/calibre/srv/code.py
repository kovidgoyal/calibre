#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import hashlib
import random
import shutil
import sys
import zipfile
from json import load as load_json_file
from json import loads as json_loads
from threading import Lock
from typing import IO, TYPE_CHECKING, Never, cast

from calibre import as_unicode
from calibre.constants import in_develop_mode
from calibre.customize import BookAction
from calibre.customize.ui import available_input_formats, content_server_plugins
from calibre.db.categories import category_display_order
from calibre.db.utils import current_day
from calibre.db.view import sanitize_sort_field_name
from calibre.ebooks.metadata.book.render import resolve_default_author_link
from calibre.srv.ajax import search_result
from calibre.srv.errors import BookNotFound, HTTPBadRequest, HTTPForbidden, HTTPNotFound, HTTPRedirect, HTTPTempRedirect
from calibre.srv.last_read import last_read_cache
from calibre.srv.metadata import book_as_json, categories_as_json, categories_settings, get_gpref, icon_map, web_search_link
from calibre.srv.routes import endpoint, json
from calibre.srv.utils import get_library_data, get_use_roman
from calibre.utils.config import prefs, tweaks
from calibre.utils.icu import numeric_sort_key, sort_key
from calibre.utils.localization import _, get_lang, lang_code_for_user_manual, lang_map_for_ui, locale_fallbacks, localize_website_link
from calibre.utils.resources import get_path as P
from calibre.utils.search_query_parser import ParseException, escape_search_value, exact_match_search
from calibre.utils.serialize import json_dumps

if TYPE_CHECKING:
    from collections.abc import Set as AbstractSet
    from typing import TypedDict

    from calibre.db.cache import Cache
    from calibre.ebooks.metadata.book.base import FieldMetadataDict
    from calibre.srv.handler import Context
    from calibre.srv.http_response import ETaggedDynamicOutput, RequestData
    from calibre.srv.last_read import RecentlyReadEntry

    class CustomListTemplate(TypedDict):
        thumbnail: bool
        thumbnail_height: int
        height: str
        comments_fields: list[str]
        lines: list[str]


POSTABLE = frozenset({'GET', 'POST', 'HEAD'})


@endpoint('', auth_required=False)
def index(ctx: Context, rd: RequestData) -> IO[bytes]:
    if rd.opts.url_prefix and rd.request_original_uri:
        # We need a trailing slash for relative URLs to resolve correctly, for
        # example the link to the mobile page in index.html
        from urllib.parse import urlparse, urlunparse

        p = urlparse(rd.request_original_uri)
        if not p.path.endswith(b'/'):
            p = p._replace(path=p.path + b'/')
            raise HTTPRedirect(urlunparse(p).decode('utf-8'))
    # allow serving the data via sendfile() for performance
    return open(P('content-server/index-generated.html'), 'rb')


@endpoint('/index.js.map', auth_required=False)
def index_js_map(ctx: Context, rd: RequestData) -> IO[bytes]:
    rd.outheaders['Content-Type'] = 'application/json'
    # allow serving the data via sendfile() for performance
    return open(P('content-server/index.js.map'), 'rb')


@endpoint('/robots.txt', auth_required=False)
def robots(ctx: Context, rd: RequestData) -> bytes:
    return b'User-agent: *\nDisallow: /'


@endpoint('/service_worker.js', auth_required=False, cache_control='no-cache')
def service_worker_js(ctx: Context, rd: RequestData) -> IO[bytes]:
    rd.outheaders['Content-Type'] = 'application/javascript; charset=UTF-8'
    return open(P('content-server/service_worker.js', allow_user_override=False), 'rb')


@endpoint('/manifest.json', auth_required=False, cache_control='no-cache')
def manifest_json(ctx: Context, rd: RequestData) -> bytes:
    rd.outheaders['Content-Type'] = 'application/manifest+json; charset=UTF-8'
    manifest = {
        'name': 'calibre Content Server',
        'short_name': 'calibre',
        'start_url': ctx.url_for(None),
        'display': 'standalone',
        'display_override': ['window-controls-overlay'],
        'icons': [
            {
                'src': ctx.url_for('/favicon.svg'),
                'sizes': 'any',
                'type': 'image/svg+xml',
                'purpose': 'any',
            },
            {
                'src': ctx.url_for('/favicon-192.png'),
                'sizes': '192x192',
                'type': 'image/png',
            },
            {
                'src': ctx.url_for('/favicon.png'),
                'sizes': '512x512',
                'type': 'image/png',
            },
        ],
    }
    return json_dumps(manifest)


# auth_required=True needed for Chrome: https://bugs.launchpad.net/calibre/+bug/1982060
@endpoint('/ajax-setup', auth_required=True, cache_control='no-cache', postprocess=json)
def ajax_setup(ctx: Context, rd: RequestData) -> dict[str, object]:
    auto_reload_port = getattr(rd.opts, 'auto_reload_port', 0)
    return {
        'auto_reload_port': max(0, auto_reload_port),
        'allow_console_print': bool(getattr(rd.opts, 'allow_console_print', False)),
        'ajax_timeout': rd.opts.ajax_timeout,
        'in_develop_mode': bool(in_develop_mode),
    }


print_lock = Lock()


@endpoint('/console-print', methods=('POST',))
def console_print(ctx: Context, rd: RequestData) -> str:
    if not getattr(rd.opts, 'allow_console_print', False):
        raise HTTPForbidden('console printing is not allowed')
    with print_lock:
        # Flush so that the address is output before the data written to the underlying buffer
        print(rd.remote_addr, end=' ', flush=True)
        stdout = getattr(sys.stdout, 'buffer', None)
        if stdout is None:  # stdout has been replaced by a text only stream
            sys.stdout.write(rd.request_body_file.read().decode('utf-8', 'replace'))
            sys.stdout.flush()
        else:
            shutil.copyfileobj(rd.request_body_file, stdout)
            stdout.flush()
    return ''


def get_basic_query_data(ctx: Context, rd: RequestData) -> tuple[str, Cache, list[str], list[str], str]:
    db, library_id, library_map, default_library = get_library_data(ctx, rd)
    skeys = db.field_metadata.sortable_field_keys()
    sorts: list[str] = []
    orders: list[str] = []
    for x in rd.query.get('sort', '').split(','):
        if x:
            s, o = x.rpartition('.')[::2]
            if o and not s:
                s, o = o, ''
            if o not in ('asc', 'desc'):
                o = 'asc'
            if s.startswith('_'):
                s = '#' + s[1:]
            s = sanitize_sort_field_name(db.field_metadata, s)
            if s in skeys:
                sorts.append(s), orders.append(o)
    if not sorts:
        sorts, orders = ['timestamp'], ['desc']
    return library_id, db, sorts, orders, rd.query.get('vl') or ''


def get_translations_data() -> bytes | None:
    with zipfile.ZipFile(P('content-server/locales.zip', allow_user_override=False), 'r') as zf:
        names = set(zf.namelist())
        for lang in locale_fallbacks(get_lang()):
            if lang in names:
                return zf.open(lang, 'r').read()


_translations_cache: dict | bool | None = None


def get_translations() -> dict | bool:
    global _translations_cache
    if _translations_cache is None:
        _translations_cache = False
        data = get_translations_data()
        if data:
            _translations_cache = json_loads(data)
    return _translations_cache


_custom_list_template_cache: CustomListTemplate | None = None


def custom_list_template() -> CustomListTemplate:
    global _custom_list_template_cache
    if _custom_list_template_cache is None:
        _custom_list_template_cache = {
            'thumbnail': True,
            'thumbnail_height': 140,
            'height': 'auto',
            'comments_fields': ['comments'],
            'lines': [
                _('<b>{title}</b> by {authors}'),
                _('{series_index} of <i>{series}</i>') + '|||{rating}',
                '{tags}',
                _('Date: {timestamp}') + '|||' + _('Published: {pubdate}') + '|||' + _('Publisher: {publisher}'),
                '',
            ],
        }
    return _custom_list_template_cache


def recently_read_by_user(ctx: Context, rd: RequestData, username: str, library_map: dict[str, str]) -> tuple[RecentlyReadEntry, ...]:
    # Maps library_id to the library and the book ids the user may access in it (None means no restriction)
    libraries: dict[str, tuple[Cache, frozenset[int] | None] | None] = {}

    def library_for(library_id: str) -> tuple[Cache, frozenset[int] | None] | None:
        if library_id not in libraries:
            try:
                db = ctx.get_library(rd, library_id)
            except Exception:
                # Libraries that are not accessible or fail to load simply
                # have their entries omitted, as before
                db = None
            libraries[library_id] = None if db is None else (db, ctx.restricted_book_ids(rd, db))
        return libraries[library_id]

    def book_exists(x: RecentlyReadEntry) -> bool:
        if x['library_id'] not in library_map:
            return False
        lib = library_for(x['library_id'])
        if lib is None:
            return False
        db, allowed_book_ids = lib
        if allowed_book_ids is not None and x['book_id'] not in allowed_book_ids:
            return False
        return bool(db.has_format(x['book_id'], x['format']))

    return tuple(x for x in last_read_cache().get_recently_read(username) if book_exists(x))


def book_details_actions(ctx: Context, rd: RequestData) -> list[dict[str, object]]:
    ans: list[dict[str, object]] = []
    prefix = rd.opts.url_prefix or ''
    for plugin in content_server_plugins():
        try:
            for action in plugin.book_details_actions(ctx, rd):
                if not isinstance(action, BookAction):
                    if ctx.log is not None:
                        ctx.log.error(f'Invalid book details action from {plugin.name}: {action!r}')
                    continue
                if (not isinstance(action.label, str) or not isinstance(action.url, str) or
                        not action.url.startswith('/') or action.url.startswith('//')):
                    if ctx.log is not None:
                        ctx.log.error(f'Invalid book details action from {plugin.name}: {action!r}')
                    continue
                ans.append({
                    'label': action.label,
                    'url': prefix + action.url,
                    'icon': action.icon if isinstance(action.icon, str) else 'ellipsis-h',
                    'tooltip': action.tooltip if isinstance(action.tooltip, str) else '',
                    'enabled': action.enabled if isinstance(action.enabled, bool) else True,
                })
        except Exception:
            if ctx.log is not None:
                ctx.log.exception(f'Failed to get book details actions from {plugin.name}')
    return ans


def basic_interface_data(ctx: Context, rd: RequestData) -> dict:
    ans: dict = {
        'username': rd.username,
        'output_format': prefs['output_format'].upper(),
        'input_formats': {x.upper(): True for x in available_input_formats()},
        'gui_pubdate_display_format': tweaks['gui_pubdate_display_format'],
        'gui_timestamp_display_format': tweaks['gui_timestamp_display_format'],
        'gui_last_modified_display_format': tweaks['gui_last_modified_display_format'],
        'completion_mode': tweaks['completion_mode'],
        'use_roman_numerals_for_series_number': get_use_roman(),
        'translations': get_translations(),
        'icon_map': icon_map(),
        'icon_path': ctx.url_for('/icon', which=''),
        'custom_list_template': getattr(ctx, 'custom_list_template', None) or custom_list_template(),
        'search_the_net_urls': getattr(ctx, 'search_the_net_urls', None) or [],
        'num_per_page': rd.opts.num_per_page,
        'default_book_list_mode': rd.opts.book_list_mode,
        'donate_link': localize_website_link('https://calibre-ebook.com/donate'),
        'lang_code_for_user_manual': lang_code_for_user_manual(),
        'default_author_link': resolve_default_author_link(cast('str | None', get_gpref('default_author_link'))),
        'book_details_actions': book_details_actions(ctx, rd),
    }
    ans['library_map'], ans['default_library_id'] = ctx.library_info(rd)
    ans['metadata_writable_library_ids'] = ctx.metadata_writable_library_ids(rd, ans['library_map'])
    if ans['username']:
        ans['recently_read_by_user'] = recently_read_by_user(ctx, rd, ans['username'], ans['library_map'])
    return ans


@endpoint('/interface-data/update/{translations_hash=None}', postprocess=json)
def update_interface_data(ctx: Context, rd: RequestData, translations_hash: str | None) -> dict:
    """
    Return the interface data needed for the server UI
    """
    ans = basic_interface_data(ctx, rd)
    t = ans['translations']
    if t and (t.get('hash') or translations_hash) and t.get('hash') == translations_hash:
        del ans['translations']
    return ans


def get_field_list(db: Cache) -> list[str]:
    fieldlist: list[tuple[str, bool]] = list(db.pref('book_display_fields', ()))
    names = frozenset(x[0] for x in fieldlist)
    available = frozenset(db.field_metadata.displayable_field_keys())
    for field in available:
        if field not in names:
            fieldlist.append((field, True))
    return [f for f, d in fieldlist if d and f in available]


BROWSE_FIELD_ORDER = ('series', 'authors', 'publisher', 'tags', 'formats', 'rating', 'pubdate')
BROWSE_FIELD_ICONS = {
    'series': 'book',
    'authors': 'user',
    'publisher': 'library',
    'tags': 'tags',
    'formats': 'convert',
    'rating': 'star',
    'pubdate': 'date',
}
BROWSE_FIELD_DESCRIPTIONS = {
    'series': _('Browse all series'),
    'authors': _('Browse all authors'),
    'publisher': _('Browse all publishers'),
    'tags': _('Browse all tags'),
    'formats': _('Browse all formats'),
    'rating': _('Browse by rating'),
    'pubdate': _('Browse by published date'),
}
BROWSE_IGNORED_CATEGORIES = frozenset({'identifiers', 'news', 'search'})


def browse_field_kind(key: str, metadata: FieldMetadataDict | None) -> str:
    if metadata is None or metadata.get('kind') != 'field':
        return ''
    if key == 'pubdate' or (metadata.get('is_custom') and metadata.get('datatype') == 'datetime'):
        return 'date'
    if metadata.get('is_category') and key not in BROWSE_IGNORED_CATEGORIES:
        return 'category'
    return ''


def browse_field_custom_icon_url(ctx: Context, key: str) -> str:
    # Only the file_type_icons entry is a dict, it is not a field key
    icon = cast('str | None', icon_map().get(key))
    if icon and icon.startswith('_'):
        # icon_map() returns custom icon names with the leading _ already URL quoted.
        return ctx.url_for('/icon', which='') + '/' + icon
    return ''


def browse_field_entry(ctx: Context, key: str, metadata: FieldMetadataDict, kind: str, hidden_categories: AbstractSet[str]) -> dict[str, object]:
    name = metadata.get('name') or key
    return {
        'key': key,
        'name': name,
        'description': BROWSE_FIELD_DESCRIPTIONS.get(key) or _('Browse {0}').format(name),
        'kind': kind,
        'icon': BROWSE_FIELD_ICONS.get(key) or ('date' if kind == 'date' else 'tags'),
        'custom_icon_url': browse_field_custom_icon_url(ctx, key),
        'is_custom': bool(metadata.get('is_custom')),
        'datatype': metadata.get('datatype') or '',
        'default_visible': key not in hidden_categories,
    }


def browse_field_map(ctx: Context, db: Cache) -> dict[str, dict[str, object]]:
    fm = db.field_metadata
    hidden_categories = frozenset(db.pref('tag_browser_hidden_categories', set()))
    ans: dict[str, dict[str, object]] = {}
    for key in BROWSE_FIELD_ORDER:
        metadata = fm.get(key)
        kind = browse_field_kind(key, metadata)
        if kind:
            # browse_field_kind() returns '' when metadata is None
            ans[key] = browse_field_entry(ctx, key, cast('FieldMetadataDict', metadata), kind, hidden_categories)
    custom_fields: list[tuple[bytes, str, FieldMetadataDict, str]] = []
    for key, metadata in fm.custom_field_metadata(include_composites=False).items():
        kind = browse_field_kind(key, metadata)
        if kind and key not in ans:
            custom_fields.append((sort_key(metadata.get('name') or key), key, metadata, kind))
    for unused_sort_key, key, metadata, kind in sorted(custom_fields):
        ans[key] = browse_field_entry(ctx, key, metadata, kind, hidden_categories)
    return ans


def get_browse_fields(ctx: Context, db: Cache) -> tuple[dict[str, object], ...]:
    fields = browse_field_map(ctx, db)
    return tuple(fields[key] for key in category_display_order(db.pref('tag_browser_category_order', ()), tuple(fields)))


def category_browse_search_expression(field: str, item: dict) -> str:
    search = item.get('search_expression')
    if search:
        return search
    search_name = item.get('original_name') or item.get('name') or ''
    if field == 'rating':
        stars = str(search_name).count('★')
        if 1 <= stars <= 5:
            return f'rating:{stars}'
    if item.get('is_hierarchical'):
        # Use prefix match so an intermediate node (e.g. "History") matches both
        # "History" and its children such as "History.Military".
        return f'{field}:"=.{escape_search_value(search_name)}"'
    # Use exact (=) match to avoid a CONTAINS match where one series/tag name
    # is a prefix of another (e.g. "Awakening" matching "Awakening Lands").
    return exact_match_search(field, search_name)


def category_browse_items(ctx: Context, rd: RequestData, db: Cache, field: str, vl: str) -> tuple[dict[str, object], ...]:
    opts = categories_settings(rd.query, db, gst_container=tuple)
    categories = json_loads(categories_as_json(ctx, rd, db, opts, vl))
    root = categories.get('root') or {}
    item_map = categories.get('item_map') or {}
    category_node = None
    for child in root.get('children', ()):
        item = item_map.get(child.get('id')) or {}
        if item.get('is_category') and item.get('category') == field:
            category_node = child
            break
    if category_node is None:
        return ()
    ans: list[dict[str, object]] = []
    seen: set[str] = set()

    def walk(node: dict) -> None:
        for child in node.get('children', ()):
            item = item_map.get(child.get('id')) or {}
            name = item.get('name') or ''
            if name and not item.get('is_category') and name not in seen:
                seen.add(name)
                search_name = item.get('original_name') or name
                ans.append({
                    'name': name,
                    'count': item.get('count'),
                    'avg_rating': item.get('avg_rating'),
                    'search_name': search_name,
                    'search': category_browse_search_expression(field, item),
                })
            walk(child)

    walk(category_node)
    return tuple(ans)


def next_month(year: int, month: int) -> tuple[int, int]:
    month += 1
    if month > 12:
        return year + 1, 1
    return year, month


def date_browse_items(ctx: Context, rd: RequestData, db: Cache, field: str, vl: str) -> tuple[dict[str, object], ...]:
    from calibre.db.search import TemplatesNotAllowed

    try:
        book_ids, parse_error = ctx.search(rd, db, rd.query.get('search') or '', vl=vl, report_restriction_errors=True)
    except TemplatesNotAllowed:
        raise HTTPBadRequest(_('templates are not allowed in search expressions'))
    if parse_error is not None:
        raise HTTPBadRequest(str(parse_error))
    group = rd.query.get('date_group') or 'y'
    if group == 'ym':
        groups = db.books_by_month(field=field, restrict_to_books=book_ids)
        items = sorted(groups, reverse=True)
        return tuple(
            {
                'name': f'{year:04d}-{month:02d}',
                'count': len(groups[year, month]),
                'avg_rating': None,
                'search': '{}:>={:04d}-{:02d}-01 and {}:<{:04d}-{:02d}-01'.format(field, year, month, field, *next_month(year, month)),
            }
            for year, month in items
            if groups[year, month]
        )
    groups = db.books_by_year(field=field, restrict_to_books=book_ids)
    return tuple(
        {
            'name': f'{year:04d}',
            'count': len(groups[year]),
            'avg_rating': None,
            'search': f'{field}:>={year:04d}-01-01 and {field}:<{year + 1:04d}-01-01',
        }
        for year in sorted(groups, reverse=True)
        if groups[year]
    )


def offset_from_query(rd: RequestData) -> int:
    try:
        return max(0, int(rd.query.get('offset', 0)))
    except ValueError:
        raise HTTPBadRequest('Invalid offset: {!r}'.format(rd.query.get('offset')))


def get_library_init_data(ctx: Context, rd: RequestData, db: Cache, num: int, sorts: list[str], orders: list[str], vl: str, offset: int = 0) -> dict:
    ans: dict = {}
    with db.safe_read_lock:
        try:
            ans['search_result'] = search_result(ctx, rd, db, rd.query.get('search', ''), num, offset, ','.join(sorts), ','.join(orders), vl)
        except ParseException:
            ans['search_result'] = search_result(ctx, rd, db, '', num, offset, ','.join(sorts), ','.join(orders), vl)
        sf = db.field_metadata.ui_sortable_field_keys()
        sf.pop('ondevice', None)
        ans['sortable_fields'] = sorted(
            ((sanitize_sort_field_name(db.field_metadata, k), v) for k, v in sf.items()),
            key=lambda field_name: sort_key(field_name[1]),
        )
        ans['field_metadata'] = db.field_metadata.all_metadata()
        ans['virtual_libraries'] = db._pref('virtual_libraries', {})
        ans['bools_are_tristate'] = db._pref('bools_are_tristate', True)
        ans['book_display_fields'] = get_field_list(db)
        ans['browse_fields'] = get_browse_fields(ctx, db)
        ans['fts_enabled'] = db.is_fts_enabled()
        ans['book_details_vertical_categories'] = db._pref('book_details_vertical_categories', ())
        ans['fields_that_support_notes'] = tuple(cast('AbstractSet[str]', db._field_supports_notes()))
        ans['categories_using_hierarchy'] = db._pref('categories_using_hierarchy', ())
        ans['hierarchy_separators'] = db._hierarchy_separators()
        mdata = ans['metadata'] = {}
        try:
            extra_books = {int(x) for x in rd.query.get('extra_books', '').split(',')}
        except Exception:
            extra_books = ()
        if extra_books:
            # Do not return metadata for books hidden by the user's library restriction
            allowed_book_ids = ctx.allowed_book_ids(rd, db)
            extra_books = {book_id for book_id in extra_books if book_id in allowed_book_ids}
        for coll in (ans['search_result']['book_ids'], extra_books):
            for book_id in coll:
                if book_id not in mdata:
                    data = book_as_json(db, book_id)
                    if data is not None:
                        mdata[book_id] = data
    return ans


@endpoint('/interface-data/books-init', postprocess=json)
def books(ctx: Context, rd: RequestData) -> dict:
    """
    Get data to create list of books

    Optional: ?num=50&offset=0&sort=timestamp.desc&library_id=<default library>
              &search=''&extra_books=''&vl=''
    """
    ans = {}
    try:
        num = int(rd.query.get('num', rd.opts.num_per_page))
    except Exception:
        raise HTTPNotFound('Invalid number of books: {!r}'.format(rd.query.get('num')))
    offset = offset_from_query(rd)
    library_id, db, sorts, orders, vl = get_basic_query_data(ctx, rd)
    ans = get_library_init_data(ctx, rd, db, num, sorts, orders, vl, offset)
    ans['library_id'] = library_id
    return ans


@endpoint('/interface-data/init', postprocess=json)
def interface_data(ctx: Context, rd: RequestData) -> dict:
    """
    Return the data needed to create the server UI as well as a list of books.

    Optional: ?num=50&offset=0&sort=timestamp.desc&library_id=<default library>
              &search=''&extra_books=''&vl=''
    """
    ans = basic_interface_data(ctx, rd)
    ud = {}
    if rd.username:
        # Override session data with stored values for the authenticated user,
        # if any
        ud = ctx.user_manager.get_session_data(rd.username)
        lid = ud.get('library_id')
        if lid and lid in ans['library_map']:
            rd.query.set('library_id', lid)
        usort = ud.get('sort')
        if usort:
            rd.query.set('sort', usort)
    ans['library_id'], db, sorts, orders, vl = get_basic_query_data(ctx, rd)
    ans['user_session_data'] = ud
    try:
        num = int(rd.query.get('num', rd.opts.num_per_page))
    except Exception:
        raise HTTPNotFound('Invalid number of books: {!r}'.format(rd.query.get('num')))
    ans.update(get_library_init_data(ctx, rd, db, num, sorts, orders, vl, offset_from_query(rd)))
    return ans


@endpoint('/interface-data/newly-added', postprocess=json)
def newly_added(ctx: Context, rd: RequestData) -> dict[str, object]:
    """
    Get newly added books.

    Optional: ?num=3&library_id=<default library>
    """
    db, library_id = get_library_data(ctx, rd)[:2]
    count = int(rd.query.get('num', 3))
    nbids = ctx.newest_book_ids(rd, db, count=count)
    with db.safe_read_lock:
        titles = db._all_field_for('title', nbids)
        authors = db._all_field_for('authors', nbids)
    return {'library_id': library_id, 'books': nbids, 'titles': titles, 'authors': authors}


@endpoint('/interface-data/more-books', postprocess=json, methods=POSTABLE)
def more_books(ctx: Context, rd: RequestData) -> dict:
    """
    Get more results from the specified search-query, which must
    be specified as JSON in the request body.

    Optional: ?num=50&library_id=<default library>
    """
    db, library_id = get_library_data(ctx, rd)[:2]

    try:
        num = int(rd.query.get('num', rd.opts.num_per_page))
    except Exception:
        raise HTTPNotFound('Invalid number of books: {!r}'.format(rd.query.get('num')))
    try:
        search_query = load_json_file(rd.request_body_file)
        query, offset, sorts, orders, vl = (
            search_query['query'],
            search_query['offset'],
            search_query['sort'],
            search_query['sort_order'],
            search_query['vl'],
        )
    except KeyError as err:
        raise HTTPBadRequest(f'Search query missing key: {as_unicode(err)}')
    except Exception as err:
        raise HTTPBadRequest(f'Invalid query: {as_unicode(err)}')
    ans: dict = {}
    with db.safe_read_lock:
        try:
            ans['search_result'] = search_result(ctx, rd, db, query, num, offset, sorts, orders, vl)
        except ParseException as err:
            raise HTTPBadRequest(f'Invalid search expression: {as_unicode(err)}')
        mdata = ans['metadata'] = {}
        for book_id in ans['search_result']['book_ids']:
            data = book_as_json(db, book_id)
            if data is not None:
                mdata[book_id] = data

    return ans


@endpoint('/interface-data/set-session-data', postprocess=json, methods=POSTABLE)
def set_session_data(ctx: Context, rd: RequestData) -> None:
    """
    Store session data persistently so that it is propagated automatically to
    new logged in clients
    """
    if rd.username:
        try:
            new_data = load_json_file(rd.request_body_file)
            if not isinstance(new_data, dict):
                raise TypeError('session data must be a dict')
        except Exception as err:
            raise HTTPBadRequest(f'Invalid data: {as_unicode(err)}')
        ctx.user_manager.update_session_data(rd.username, new_data)


@endpoint('/interface-data/get-books', postprocess=json)
def get_books(ctx: Context, rd: RequestData) -> dict:
    """
    Get books for the specified query

    Optional: ?library_id=<default library>&num=50&sort=timestamp.desc&search=''&vl=''
    """
    library_id, db, sorts, orders, vl = get_basic_query_data(ctx, rd)
    try:
        num = int(rd.query.get('num', rd.opts.num_per_page))
    except Exception:
        raise HTTPNotFound('Invalid number of books: {!r}'.format(rd.query.get('num')))
    searchq = rd.query.get('search', '')
    db = get_library_data(ctx, rd)[0]
    ans: dict = {}
    mdata = ans['metadata'] = {}
    with db.safe_read_lock:
        try:
            ans['search_result'] = search_result(ctx, rd, db, searchq, num, 0, ','.join(sorts), ','.join(orders), vl)
        except ParseException as err:
            # This must not be translated as it is used by the front end to
            # detect invalid search expressions
            raise HTTPBadRequest(f'Invalid search expression: {as_unicode(err)}')
        for book_id in ans['search_result']['book_ids']:
            data = book_as_json(db, book_id)
            if data is not None:
                mdata[book_id] = data
    return ans


@endpoint('/interface-data/book-metadata/{book_id=0}', postprocess=json)
def book_metadata(ctx: Context, rd: RequestData, book_id: int) -> dict:
    """
    Get metadata for the specified book. If no book_id is specified, return metadata for a random book.

    Optional: ?library_id=<default library>&vl=<virtual library>
    """
    library_id, db, sorts, orders, vl = get_basic_query_data(ctx, rd)

    if not book_id:
        all_ids = ctx.allowed_book_ids(rd, db)
        book_id = random.choice(tuple(all_ids))
    elif not ctx.has_id(rd, db, book_id):
        raise BookNotFound(book_id, db)
    data = book_as_json(db, book_id)
    if data is None:
        raise BookNotFound(book_id, db)
    data['id'] = book_id  # needed for random book view (when book_id=0)
    return data


@endpoint('/web-search/{book_id}/{field}/{item_val}', postprocess=json)
def web_search(ctx: Context, rd: RequestData, book_id: str | int, field: str, item_val: str) -> Never:
    """
    Redirect to a web search URL for the specified item.
    Optional: ?library_id=<default library>
    """
    db, library_id = get_library_data(ctx, rd)[:2]
    try:
        book_id = int(book_id)
    except Exception:
        raise HTTPNotFound(f'Book with id {book_id!r} does not exist')
    if db is None:
        raise HTTPNotFound(f'Library {library_id!r} not found')
    with db.safe_read_lock:
        if not ctx.has_id(rd, db, book_id):
            raise BookNotFound(book_id, db)
        url, tooltip = web_search_link(db, book_id, field, item_val)
        if url:
            raise HTTPTempRedirect(url)
    raise HTTPNotFound(f'No web search URL for {field} {item_val}')


@endpoint('/interface-data/tag-browser')
def tag_browser(ctx: Context, rd: RequestData) -> ETaggedDynamicOutput:
    """
    Get the Tag Browser serialized as JSON
    Optional: ?library_id=<default library>&sort_tags_by=name&partition_method=first letter
              &collapse_at=25&dont_collapse=&hide_empty_categories=&folders_first=&vl=''
    """
    db, library_id = get_library_data(ctx, rd)[:2]
    opts = categories_settings(rd.query, db, gst_container=tuple)
    vl = rd.query.get('vl') or ''
    # The books in a Virtual library can change with the date, see current_day()
    etag = json_dumps([
        db.last_modified().isoformat(),
        current_day().isoformat(),
        rd.username,
        library_id,
        vl,
        ctx.user_virtual_library(rd, db, vl),
        list(opts),
    ])
    etag = hashlib.sha256(etag).hexdigest()

    def generate() -> str | bytes:
        # json() returns the JSON encoded bytes
        return cast('bytes', json(ctx, rd, tag_browser, categories_as_json(ctx, rd, db, opts, vl)))

    return rd.etagged_dynamic_response(etag, generate)


@endpoint('/interface-data/browse-field/{field}', postprocess=json)
def browse_field(ctx: Context, rd: RequestData, field: str) -> dict[str, object]:
    """
    Get browse-list items for the specified metadata field.
    Optional: ?library_id=<default library>&vl=&date_group=y
    """
    db = get_library_data(ctx, rd)[0]
    fields = browse_field_map(ctx, db)
    field_data = fields.get(field)
    if field_data is None:
        raise HTTPNotFound(f'{field} is not a browse field')
    vl = rd.query.get('vl') or ''
    if field_data['kind'] == 'date':
        items = date_browse_items(ctx, rd, db, field, vl)
    else:
        items = category_browse_items(ctx, rd, db, field, vl)
    return {'field': field, 'items': items}


_all_lang_names_cache: tuple[str, ...] | None = None


def all_lang_names() -> tuple[str, ...]:
    global _all_lang_names_cache
    if _all_lang_names_cache is None:
        _all_lang_names_cache = tuple(sorted(lang_map_for_ui().values(), key=numeric_sort_key))
    return _all_lang_names_cache


@endpoint('/interface-data/field-names/{field}', postprocess=json)
def field_names(ctx: Context, rd: RequestData, field: str) -> tuple[str, ...]:
    """
    Get a list of all names for the specified field
    Optional: ?library_id=<default library>
    """
    if field == 'languages':
        ans = all_lang_names()
    else:
        db, library_id = get_library_data(ctx, rd)[:2]
        try:
            ans = tuple(sorted(db.all_field_names(field, ctx.restricted_book_ids(rd, db)), key=numeric_sort_key))
        except ValueError:
            raise HTTPNotFound(f'{field} is not a one-one or many-one field')
    return ans


@endpoint('/interface-data/field-id-map/{field}', postprocess=json)
def field_id_map(ctx: Context, rd: RequestData, field: str) -> dict[int, str]:
    """
    Get a map of all ids:names for the specified field
    Optional: ?library_id=<default library>
    """
    db, library_id = get_library_data(ctx, rd)[:2]
    try:
        return db.get_id_map(field, ctx.restricted_book_ids(rd, db))
    except ValueError:
        raise HTTPNotFound(f'{field} is not a one-one or many-one field')
