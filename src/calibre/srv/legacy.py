#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import http.client
from functools import partial
from typing import TYPE_CHECKING, Never
from urllib.parse import urlencode

from lxml.html import tostring
from lxml.html.builder import E as E_

from calibre import as_unicode, strftime
from calibre.constants import __appname__
from calibre.db.view import sanitize_sort_field_name
from calibre.ebooks.metadata import authors_to_string
from calibre.srv.content import book_filename, get
from calibre.srv.errors import BookNotFound, HTTPBadRequest, HTTPRedirect
from calibre.srv.legacy_book_details import render_legacy_book_details
from calibre.srv.routes import endpoint
from calibre.srv.utils import get_library_data, header_as_str, http_date
from calibre.utils.cleantext import clean_xml_chars
from calibre.utils.date import dt_as_local, is_date_undefined, timestampfromdt
from calibre.utils.localization import _
from calibre.utils.search_query_parser import ParseException
from polyglot.builtins import as_bytes

if TYPE_CHECKING:
    from collections.abc import Callable

    from lxml.html import HtmlElement

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.library.field_metadata import FieldMetadata
    from calibre.srv.handler import Context
    from calibre.srv.http_response import RequestData
    from calibre.srv.routes import RouteFunction

# /mobile {{{


def clean(x: object) -> object:
    if isinstance(x, (str, bytes)):
        x = clean_xml_chars(x)
    return x


class _EBuilder:
    def __call__(self, tag: str, *children: object, **attribs: object) -> HtmlElement:
        cleaned = list(map(clean, children))
        attribs = {k.rstrip('_').replace('_', '-'): clean(v) for k, v in attribs.items()}
        return getattr(E_, tag)(*cleaned, **attribs)

    def __getattr__(self, tag: str) -> Callable[..., HtmlElement]:
        return partial(self, tag)


E = _EBuilder()


def html(ctx: Context, rd: RequestData, endpoint: RouteFunction, output: bytes | HtmlElement) -> bytes:
    rd.outheaders.set('Content-Type', 'text/html; charset=UTF-8', replace_all=True)
    if isinstance(output, bytes):
        ans = output  # Assume output is already UTF-8 encoded html
    else:
        ans = tostring(
            output,
            include_meta_content_type=True,
            pretty_print=True,
            encoding='utf-8',
            doctype='<!DOCTYPE html>',
            with_tail=False,
        )
        if not isinstance(ans, bytes):
            ans = ans.encode('utf-8')
    return ans


def build_search_box(
    num: int, search: str | None, sort: str, order: str, ctx: Context, field_metadata: FieldMetadata, library_id: str | None
) -> HtmlElement:  # {{{
    div = E.div(id='search_box')
    form = E.form(_('Show '), method='get', action=ctx.url_for('/mobile'))
    form.set('accept-charset', 'UTF-8')

    div.append(form)

    num_select = E.select(name='num')
    for option in (5, 10, 25, 100):
        kwargs = {'value': str(option)}
        if option == num:
            kwargs['SELECTED'] = 'SELECTED'
        num_select.append(E.option(str(option), **kwargs))
    num_select.tail = ' books matching '
    form.append(num_select)

    searchf = E.input(name='search', id='s', value=search or '')
    searchf.tail = _(' sorted by ')
    form.append(searchf)

    sort_select = E.select(name='sort')
    for option in ('date', 'author', 'title', 'rating', 'size', 'tags', 'series'):
        q = sanitize_sort_field_name(field_metadata, option)
        kwargs = {'value': option}
        if q == sanitize_sort_field_name(field_metadata, sort):
            kwargs['SELECTED'] = 'SELECTED'
        sort_select.append(E.option(option, **kwargs))
    form.append(sort_select)

    order_select = E.select(name='order')
    for option in ('ascending', 'descending'):
        kwargs = {'value': option}
        if option == order:
            kwargs['SELECTED'] = 'SELECTED'
        order_select.append(E.option(option, **kwargs))
    form.append(order_select)

    if library_id:
        form.append(E.input(name='library_id', type='hidden', value=library_id))

    form.append(E.input(id='go', type='submit', value=_('Search')))

    return div


# }}}


def build_navigation(start: int, num: int, total: int, url_base: str) -> HtmlElement:  # {{{
    end = min((start + num - 1), total)
    tagline = E.span(f'Books {start} to {end} of {total}', style='display: block; text-align: center;')
    left_buttons = E.td(class_='button', style='text-align:left')
    right_buttons = E.td(class_='button', style='text-align:right')

    if start > 1:
        for t, s in [('First', 1), ('Previous', max(start - num, 1))]:
            left_buttons.append(E.a(t, href=f'{url_base}&start={s}'))

    if total > start + num:
        for t, s in [('Next', start + num), ('Last', total - num + 1)]:
            right_buttons.append(E.a(t, href=f'{url_base}&start={s}'))

    buttons = E.table(E.tr(left_buttons, right_buttons), class_='buttons')
    return E.div(tagline, buttons, class_='navigation')


# }}}


def build_choose_library(ctx: Context, library_map: dict[str, str]) -> HtmlElement:
    select = E.select(name='library_id')
    for library_id, library_name in library_map.items():
        select.append(E.option(library_name, value=library_id))
    return E.div(
        E.form(
            _('Change library to: '),
            select,
            ' ',
            E.input(type='submit', value=_('Change library')),
            method='GET',
            action=ctx.url_for('/mobile'),
            accept_charset='UTF-8',
        ),
        id='choose_library',
    )


def build_logo(ctx: Context) -> HtmlElement:
    return E.div(E.img(src=ctx.url_for('/static', what='calibre.png'), alt=__appname__), id='logo')


def build_page(ctx: Context, body: HtmlElement) -> HtmlElement:
    return E.html(
        E.head(
            E.title(__appname__ + ' Library'),
            E.link(rel='icon', href=ctx.url_for('/favicon.png'), type='image/png'),
            E.link(rel='stylesheet', type='text/css', href=ctx.url_for('/static', what='mobile.css')),
            E.link(rel='apple-touch-icon', href=ctx.url_for('/static', what='calibre.png')),
            E.meta(name='robots', content='noindex'),
        ),
        body,
    )


def build_search_error(num: int, search: str, sort: str, order: str, error: str, ctx: Context, field_metadata: FieldMetadata, library_id: str) -> HtmlElement:
    body = E.body(
        build_logo(ctx),
        build_search_box(num, search, sort, order, ctx, field_metadata, library_id),
        E.div(
            E.p(_('Invalid search expression: {}').format(error)),
            E.a(_('Show all books'), href=ctx.url_for('/mobile') + '?' + urlencode({'library_id': library_id})),
            class_='search-error',
        ),
    )
    return build_page(ctx, body)


def build_index(
    rd: RequestData,
    books: list[Metadata],
    num: int,
    search: str | None,
    sort: str,
    order: str,
    start: int,
    total: int,
    url_base: str,
    field_metadata: FieldMetadata,
    ctx: Context,
    library_map: dict[str, str],
    library_id: str | None,
) -> HtmlElement:  # {{{
    logo = build_logo(ctx)
    search_box = build_search_box(num, search, sort, order, ctx, field_metadata, library_id)
    navigation = build_navigation(start, num, total, url_base)
    navigation2 = build_navigation(start, num, total, url_base)
    if library_map:
        choose_library = build_choose_library(ctx, library_map)
    books_table = E.table(id='listing')

    body = E.body(logo, search_box, navigation, E.hr(class_='spacer'), books_table, E.hr(class_='spacer'), navigation2)

    for book in books:
        # Link to book details page (legacy-safe)
        book_link = ctx.url_for('/legacy/book', book_id=book.id, library_id=library_id)

        thumbnail = E.td(
            E.a(
                E.img(
                    type='image/jpeg',
                    border='0',
                    src=ctx.url_for('/get', what='thumb', book_id=book.id, library_id=library_id),
                    class_='thumbnail',
                ),
                href=book_link,  # Make cover clickable
            )
        )

        data = E.td()
        for fmt in book.formats or ():
            if not fmt or fmt.lower().startswith('original_'):
                continue
            s = E.span(
                E.a(
                    fmt.lower(),
                    href=ctx.url_for(
                        '/legacy/get',
                        what=fmt,
                        book_id=book.id,
                        library_id=library_id,
                        filename=book_filename(rd, book.id, book, fmt),
                    ),
                ),
                class_='button',
            )
            s.tail = ''
            data.append(s)

        div = E.div(class_='data-container')
        data.append(div)

        series = (f'[{book.series} - {book.series_index}]') if book.series else ''
        tags = ('Tags=[{}]'.format(', '.join(book.tags))) if book.tags else ''

        ctext = ''
        for key in filter(ctx.is_field_displayable, field_metadata.ignorable_field_keys()):
            fm = field_metadata[key]
            if fm['datatype'] == 'comments':
                continue
            name, val = book.format_field(key)
            if val:
                ctext += f'{name}=[{val}] '

        # Make title clickable
        first = E.span(E.a(f'{book.title} {series} by {authors_to_string(book.authors)}', href=book_link), class_='first-line')
        div.append(first)

        ds = '' if book.timestamp is None or is_date_undefined(book.timestamp) else strftime('%d %b, %Y', t=dt_as_local(book.timestamp).timetuple())
        second = E.span(f'{ds} {tags} {ctext}', class_='second-line')
        div.append(second)

        books_table.append(E.tr(thumbnail, data))

    if library_map:
        body.append(choose_library)
    body.append(
        E.div(
            E.a(
                _('Switch to the full interface (non-mobile interface)'),
                href=ctx.url_for(None),
                style='text-decoration: none; color: blue',
                title=_('The full interface gives you many more features, but it may not work well on a small screen'),
            ),
            style='text-align:center',
        )
    )

    return build_page(ctx, body)


# }}}


@endpoint('/mobile', postprocess=html)
def mobile(ctx: Context, rd: RequestData) -> HtmlElement:
    db, library_id, library_map, default_library = get_library_data(ctx, rd)
    try:
        start = max(1, int(rd.query.get('start', 1)))
    except ValueError:
        raise HTTPBadRequest('start is not an integer')
    try:
        num = max(0, int(rd.query.get('num', 25)))
    except ValueError:
        raise HTTPBadRequest('num is not an integer')
    search = rd.query.get('search') or ''
    ascending = rd.query.get('order', '').lower().strip() == 'ascending'
    order = 'ascending' if ascending else 'descending'
    with db.safe_read_lock:
        sort_by = sanitize_sort_field_name(db.field_metadata, rd.query.get('sort') or 'date')
        try:
            book_ids = ctx.search(rd, db, search)
        except ParseException as err:
            rd.status_code = http.client.BAD_REQUEST
            return build_search_error(num, search, sort_by, order, as_unicode(err), ctx, db.field_metadata, library_id)
        total = len(book_ids)
        try:
            book_ids = db.multisort([(sort_by, ascending)], book_ids)
        except Exception:
            sort_by = 'date'
            book_ids = db.multisort([(sort_by, ascending)], book_ids)
        books = [db.get_metadata(book_id) for book_id in book_ids[(start - 1) : (start - 1) + num]]
    rd.outheaders['Last-Modified'] = http_date(timestampfromdt(db.last_modified()))
    q = {
        b'search': search.encode('utf-8'),
        b'order': order.encode('ascii'),
        b'sort': sort_by.encode('utf-8'),
        b'num': as_bytes(num),
        'library_id': library_id,
    }
    url_base = ctx.url_for('/mobile') + '?' + urlencode(q)
    lm = {k: v for k, v in library_map.items() if k != library_id}
    return build_index(rd, books, num, search, sort_by, order, start, total, url_base, db.field_metadata, ctx, lm, library_id)


# }}}


@endpoint('/browse/{+rest=""}')
def browse(ctx: Context, rd: RequestData, rest: str) -> bytes:
    if rest.startswith('book/'):
        try:
            book_id = int(rest[5:])
        except Exception:
            raise HTTPRedirect(ctx.url_for(None))
        # implementation of https://bugs.launchpad.net/calibre/+bug/1698411
        # redirect old server book URLs to new URLs
        redirect = ctx.url_for(None) + f'#book_id={book_id}&amp;panel=book_details'
        from lxml import etree as ET

        return html(
            ctx,
            rd,
            browse,
            E.html(
                E.head(
                    ET.XML('<meta http-equiv="refresh" content="0;url=' + redirect + '"/>'),
                    ET.XML('<script language="javascript">' + 'window.location.href = "' + redirect + '"' + '</script>'),
                )
            ),
        )
    else:
        raise HTTPRedirect(ctx.url_for(None))


@endpoint('/stanza/{+rest=""}')
def stanza(ctx: Context, rd: RequestData, rest: str) -> Never:
    raise HTTPRedirect(ctx.url_for('/opds'))


@endpoint('/legacy/get/{what}/{book_id}/{library_id}/{+filename=""}', android_workaround=True)
def legacy_get(ctx: Context, rd: RequestData, what: str, book_id: str, library_id: str, filename: str) -> object:
    # See https://www.mobileread.com/forums/showthread.php?p=3531644 for why
    # this is needed for Kobo browsers
    ua = header_as_str(rd.inheaders.get('User-Agent', ''))
    is_old_kindle = 'Kindle/3' in ua
    ans = get(ctx, rd, what, book_id, library_id)
    if is_old_kindle:
        # Content-Disposition causes downloads to fail when the filename has non-ascii chars in it
        # https://www.mobileread.com/forums/showthread.php?t=364015
        rd.outheaders.pop('Content-Disposition', '')
    return ans


@endpoint('/legacy/book/{book_id}/{library_id}')
def legacy_book(ctx: Context, rd: RequestData, book_id: str | int, library_id: str) -> bytes:
    # Set library_id in query to match get_library_data expectations
    rd.query['library_id'] = library_id
    db, library_id, library_map, default_library = get_library_data(ctx, rd)
    # book_id arrives from the route as a str
    try:
        book_id = int(book_id)
    except Exception:
        raise HTTPRedirect(ctx.url_for('/mobile'))
    with db.safe_read_lock:
        if not ctx.has_id(rd, db, book_id):
            raise BookNotFound(book_id, db)
        mi = db.get_metadata(book_id, get_cover=False)
    rd.outheaders['Last-Modified'] = http_date(timestampfromdt(db.last_modified()))
    html_str = render_legacy_book_details(ctx, rd, mi, library_id)
    rd.outheaders.set('Content-Type', 'text/html; charset=UTF-8', replace_all=True)
    return html_str.encode('utf-8')
