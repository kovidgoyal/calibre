#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid at kovidgoyal.net>

import os
import re
import sys
from contextlib import suppress
from functools import lru_cache, partial
from math import ceil
from time import monotonic
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from qt.core import (
    QAction,
    QApplication,
    QClipboard,
    QColor,
    QDialog,
    QEasingCurve,
    QFontMetrics,
    QIcon,
    QKeySequence,
    QMenu,
    QMimeData,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
    QPoint,
    QPropertyAnimation,
    QRect,
    QSize,
    QSizePolicy,
    QSplitter,
    Qt,
    QTimer,
    QUrl,
    QWidget,
    pyqtProperty,
    pyqtSignal,
)

from calibre import fit_image, prints, sanitize_file_name
from calibre.constants import DEBUG, config_dir, ismacos, iswindows
from calibre.db.constants import DATA_DIR_NAME, DATA_FILE_PATTERN, NO_SEARCH_LINK, RESOURCE_URL_SCHEME
from calibre.ebooks import BOOK_EXTENSIONS
from calibre.ebooks.metadata.book.base import Metadata, field_metadata
from calibre.ebooks.metadata.book.render import decode_internal_link, is_internal_link, mi_to_html
from calibre.ebooks.metadata.search_internet import all_author_searches, all_book_searches, name_for, url_for_author_search, url_for_book_search
from calibre.gui2 import (
    NO_URL_FORMATTING,
    choose_save_file,
    clip_border_radius,
    config,
    default_author_link,
    gprefs,
    pixmap_to_data,
    qapplication_or_fail,
    question_dialog,
    rating_font,
    safe_open_url,
    themed_icon_from_path,
)
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.dialogs.confirm_delete import confirm as confirm_delete
from calibre.gui2.dnd import dnd_get_files, dnd_get_image, dnd_has_extension, dnd_has_image, image_extensions
from calibre.gui2.widgets2 import HTMLDisplay
from calibre.startup import connect_lambda
from calibre.utils.config import tweaks
from calibre.utils.img import blend_image, image_from_x
from calibre.utils.localization import _, is_rtl, langnames_to_langcodes
from calibre.utils.resources import get_path as P
from calibre.utils.search_query_parser import exact_match_search


class InternetSearch(NamedTuple):
    author: str | None
    where: str


if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Container, Iterable
    from typing import TypedDict

    from qt.core import QContextMenuEvent, QDragEnterEvent, QDragMoveEvent, QDropEvent, QImage, QMouseEvent, QObject, QPaintEvent, QResizeEvent, QTextBrowser

    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.dialogs.book_info import BookInfo as DialogBookInfo
    from calibre.gui2.dialogs.book_info import Cover as DialogCover
    from calibre.gui2.metadata.basic_widgets import Cover as BasicCover
    from calibre.library.field_metadata import FieldMetadata

    class ActionData(TypedDict, total=False):
        # The data encoded in the action: and notes: links in the book details
        # HTML, see calibre.ebooks.metadata.book.render
        type: str
        kind: str
        book_id: int
        fmt: str
        path: str
        fname: str
        name: str
        title: str
        url: str
        loc: int | str
        term: str
        field: str | None
        value: str
        original_value: str
        id_type: str
        item_id: int
        reindex_fmt_added: bool


def db_for_mi(mi: Metadata | None) -> tuple[LibraryDatabase, bool]:
    from calibre.gui2.ui import get_gui

    lp = getattr(mi, 'external_library_path', None)
    if lp:
        return get_gui(fail_if_absent=True).library_broker.get_library(lp), True
    return get_gui(fail_if_absent=True).current_db, False


def set_html(mi: Metadata, html: str, text_browser: QTextBrowser) -> None:
    book_id = getattr(mi, 'id', None)
    search_paths = []
    db, _ = db_for_mi(mi)
    if db and book_id is not None:
        try:
            path = db.abspath(book_id, index_is_id=True)
        except Exception:  # deleted book
            path = ''
        if path:
            search_paths = [path]
    text_browser.setSearchPaths(search_paths)
    text_browser.setHtml(html)


_css_cache: dict[str, str] = {}


def css(reset: bool = False) -> str:
    if reset:
        _css_cache.clear()
    if (ans := _css_cache.get('ans')) is None:
        val = P('templates/book_details.css', data=True).decode('utf-8')
        ans = re.sub(r'/\*.*?\*/', '', val, flags=re.DOTALL)
        if iswindows:
            # On Windows the default monospace font family is Courier which is ugly
            ans = 'pre { font-family: "Segoe UI Mono", "Consolas", monospace; }\n\n' + ans
        _css_cache['ans'] = ans
    return ans


def resolve_colors(css: str) -> str:
    app = qapplication_or_fail()
    col = app.palette().color(QPalette.ColorRole.PlaceholderText).name() if app.is_dark_theme else '#666'
    return css.replace('palette(placeholder-text)', col)


def resolved_css() -> str:
    return resolve_colors(css())


def copy_all(text_browser: QTextBrowser) -> None:
    mf = getattr(text_browser, 'details', text_browser)
    c = QApplication.clipboard()
    assert c is not None
    md = QMimeData()
    html = mf.toHtml()
    md.setHtml(html)
    from html5_parser import parse
    from lxml import etree

    root = parse(html)
    tables = tuple(root.iterdescendants('table'))
    for tag in root.iterdescendants(('table', 'tr', 'tbody')):
        tag.tag = 'div'
    parent = root
    is_vertical = getattr(text_browser, 'vertical', True)
    if not is_vertical:
        parent = tables[1]
    for tag in parent.iterdescendants('td'):
        for child in tag.iterdescendants('br'):
            child.tag = 'span'
            child.text = '\ue000'
        tt = etree.tostring(tag, method='text', encoding='unicode')
        tag.tag = 'span'
        for child in tuple(tag):
            tag.remove(child)
        tag.text = tt.strip()
    if not is_vertical:
        for tag in root.iterdescendants('td'):
            tag.tag = 'div'
    for tag in root.iterdescendants('a'):
        tag.attrib.pop('href', None)
    from calibre.utils.html2text import html2text

    simplified_html = etree.tostring(root, encoding='unicode')
    txt = html2text(simplified_html, single_line_break=True).strip()
    txt = txt.replace('\ue000', '\n\t')
    if iswindows:
        txt = os.linesep.join(txt.splitlines())
    # print(simplified_html)
    # print(txt)
    md.setText(txt)
    c.setMimeData(md)


def create_search_internet_menu(callback: Callable[[Any], None], author: str | None = None) -> QMenu:
    m = QMenu(_('Search the internet for the author {}').format(author) if author is not None else _('Search the internet for this book'))
    ma = m.menuAction()
    assert ma is not None
    ma.setIcon(QIcon.ic('search.png'))
    items = all_book_searches() if author is None else all_author_searches()

    def _sort_key(k: str) -> str:
        nfk = name_for(k)
        assert nfk is not None
        return nfk.lower()

    for k in sorted(items, key=_sort_key):
        m.addAction(QIcon.ic('search.png'), name_for(k), partial(callback, InternetSearch(author, k)))
    return m


def is_category(field: str | None) -> bool:
    from calibre.db.categories import find_categories
    from calibre.gui2.ui import get_gui

    gui = get_gui(fail_if_absent=True)
    fm = gui.current_db.field_metadata
    return field in {x[0] for x in find_categories(fm) if fm.is_custom_field(x[0])}


def is_boolean(field: str) -> bool:
    from calibre.gui2.ui import get_gui

    gui = get_gui(fail_if_absent=True)
    fm = gui.current_db.field_metadata
    return fm.get(field, {}).get('datatype') == 'bool'


def escape_for_menu(x: str) -> str:
    return x.replace('&', '&&')


def init_manage_action(ac: FormatAction, field: str, value: str) -> FormatAction:
    from calibre.library.field_metadata import category_icon_map

    ic = category_icon_map.get(field) or 'blank.png'
    ac.setIcon(QIcon.ic(ic))
    ac.setText(_('Manage %s') % escape_for_menu(value))
    ac.current_fmt = field, value
    return ac


def add_notes_context_menu_actions(menu: QMenu, book_info: QWidget, field: str, value: str) -> None:
    from calibre.gui2.ui import get_gui

    db = get_gui(fail_if_absent=True).current_db.new_api
    if db.field_supports_notes(field):
        item_id = db.get_item_id(field, value)
        if item_id is not None:
            val = escape_for_menu(value)

            def edit_note() -> None:
                gui = get_gui(fail_if_absent=True)
                from calibre.gui2.dialogs.edit_category_notes import EditNoteDialog

                d = EditNoteDialog(field, item_id, gui.current_db.new_api, parent=book_info)
                if d.exec() == QDialog.DialogCode.Accepted:
                    gui.do_field_item_value_changed()

            ac = menu.addAction(_('Edit note for {}').format(val))
            assert ac is not None
            ac.triggered.connect(edit_note)
            ac.setIcon(QIcon.ic('edit_input.png'))

            def delete_note() -> None:
                gui = get_gui(fail_if_absent=True)
                if question_dialog(
                    gui,
                    _('Are you sure?'),
                    _('Are you sure you want to delete the note for {} from this library? There is no undo.').format(val),
                    skip_dialog_name='book_details_delete_note_context_menu',
                ):
                    db = gui.current_db.new_api
                    db.set_notes_for(field, item_id, '')
                    gui.do_field_item_value_changed()

            ac = menu.addAction(_('Delete note for {}').format(escape_for_menu(value)))
            assert ac is not None
            ac.triggered.connect(delete_note)
            ac.setIcon(QIcon.ic('trash.png'))


def init_find_in_tag_browser(menu: QMenu, ac: FormatAction, field: str, value: str) -> None:
    from calibre.gui2.ui import get_gui

    hidden_cats = get_gui(fail_if_absent=True).tags_view._model.hidden_categories
    if field not in hidden_cats:
        ac.setIcon(QIcon.ic('search.png'))
        ac.setText(_('Find %s in the Tag browser') % escape_for_menu(value))
        ac.current_fmt = field, value
        menu.addAction(ac)


def download_cover(parent: QWidget, book_id: int | None, current_cover_pixmap: QPixmap | None) -> QPixmap | None:
    from calibre.ebooks.metadata.sources.update import update_sources
    from calibre.gui2.ui import get_gui

    update_sources()
    from calibre.gui2.metadata.single_download import CoverFetch

    db = get_gui(fail_if_absent=True).current_db.new_api
    # field_for() returns the default value when there is no book (book_id is None)
    bid = cast('int', book_id)
    title = db.field_for('title', bid)
    authors = db.field_for('authors', bid)
    identifiers = db.field_for('identifiers', bid, default_value={})
    d = CoverFetch(current_cover_pixmap, parent)
    if d.start(title, authors, identifiers) == QDialog.DialogCode.Accepted:
        return d.cover_pixmap


def get_category_icon(f: str, prefix: str) -> QIcon:
    from calibre.library.field_metadata import category_icon_map

    custom_icons = gprefs['tags_browser_category_icons']
    ci = custom_icons.get(prefix + f, '')
    if ci:
        return themed_icon_from_path(os.path.join(config_dir, 'tb_icons', ci))
    if prefix:
        return QIcon.ic(category_icon_map['gst'])
    return QIcon.ic(category_icon_map.get(f, 'search.png'))


def init_find_in_grouped_search(menu: QMenu, field: str, value: str, book_info: BookInfo) -> None:
    from calibre.gui2.ui import get_gui

    db = get_gui(fail_if_absent=True).current_db
    fm = db.field_metadata
    field_name = fm.get(field, {}).get('name', None)
    if field_name is None:
        # I don't think this can ever happen, but ...
        return
    gsts = db.prefs.get('grouped_search_terms', {})
    gsts_to_show = []
    for v in gsts:  # ty: ignore[not-iterable]
        fk = fm.search_term_to_field_key(v)
        if field in fk:
            gsts_to_show.append(v)

    if gsts_to_show:
        m = QMenu((_('Search calibre for %s') + '...') % escape_for_menu(value), menu)
        m.setIcon(QIcon.ic('search.png'))
        menu.addMenu(m)
        m.addAction(
            get_category_icon(field, ''),
            _('in category %s') % escape_for_menu(field_name),
            lambda g=field: book_info.search_requested.emit(exact_match_search(g, value), ''),
        )
        for gst in gsts_to_show:
            m.addAction(
                get_category_icon(gst, '@'),
                _('in grouped search %s') % gst,
                lambda g=gst: book_info.search_requested.emit(exact_match_search(g, value), ''),
            )
    else:
        menu.addAction(
            QIcon.ic('search.png'),
            _('Search calibre for {val} in category {name}').format(val=escape_for_menu(value), name=escape_for_menu(field_name)),
            lambda g=field: book_info.search_requested.emit(exact_match_search(g, value), ''),
        )


@lru_cache(maxsize=2)
def comments_pat() -> re.Pattern[str]:
    return re.compile(r'<!--.*?-->', re.DOTALL)


def render_html(
    mi: Metadata,
    vertical: bool,
    widget: QObject | None,
    all_fields: bool = False,
    render_data_func: Callable[..., tuple[str, list[str]]] | None = None,
    pref_name: str = 'book_display_fields',
    pref_value: object = None,
) -> tuple[str, str, str]:  # {{{
    db, is_external = db_for_mi(mi)
    show_links = not is_external
    func = render_data_func or partial(render_data, vertical_fields=cast('Container[str]', db.prefs.get('book_details_vertical_categories') or ()))
    try:
        table, comment_fields = func(
            mi,
            all_fields=all_fields,
            show_links=show_links,
            use_roman_numbers=config['use_roman_numerals_for_series_number'],
            pref_name=pref_name,
        )
    except TypeError:
        table, comment_fields = func(
            mi,
            all_fields=all_fields,
            show_links=show_links,
            use_roman_numbers=config['use_roman_numerals_for_series_number'],
        )

    def color_to_string(col: QColor) -> str:
        ans = '#000000'
        if col.isValid():
            col = col.toRgb()
            if col.isValid():
                ans = str(col.name())
        return ans

    comments = ''
    if comment_fields:
        comments = '\n'.join(f'<div>{x}</div>' for x in comment_fields)
        # Comments cause issues with rendering in QTextBrowser
        comments = comments_pat().sub('', comments)

    html = render_parts(table, comments, vertical)
    return html, table, comments


def render_parts(table: str, comments: str, vertical: bool) -> str:
    templ = '''\
    <html>
        <head></head>
        <body class="%s">
        %%s
        </body>
    <html>
    ''' % ('vertical' if vertical else 'horizontal')
    right_pane = comments

    if vertical:
        ans = templ % (table + right_pane)
    else:
        ans = templ % (f'<table><tr><td valign="top" width="40%">{table}</td><td valign="top" width="60%">{right_pane}</td></tr></table>')
    return ans


def get_field_list(fm: FieldMetadata, use_defaults: bool = False, pref_name: str = 'book_display_fields', mi: Metadata | None = None) -> list[tuple[str, bool]]:
    db, _ = db_for_mi(mi)
    if use_defaults:
        src = db.prefs.defaults
    else:
        old_val = gprefs.get(pref_name, None)
        if old_val is not None and not db.prefs.has_setting(pref_name):
            src = gprefs
        else:
            src = db.prefs
    fieldlist = list(cast('Iterable[tuple[str, bool]]', src[pref_name]))
    names = frozenset(x[0] for x in fieldlist)
    available = frozenset(fm.displayable_field_keys())
    for field in available - names:
        fieldlist.append((field, True))
    return [(f, d) for f, d in fieldlist if f in available]


def render_data(
    mi: Metadata,
    use_roman_numbers: bool = True,
    all_fields: bool = False,
    pref_name: str = 'book_display_fields',
    vertical_fields: Container[str] = (),
    show_links: bool = True,
) -> tuple[str, list[str]]:
    field_list = get_field_list(getattr(mi, 'field_metadata', field_metadata), pref_name=pref_name, mi=mi)
    field_list = [(x, all_fields or display) for x, display in field_list]
    db, _ = db_for_mi(mi)
    db = db.new_api
    field_maps: dict[str, dict[str, int]] = {}

    def item_id_if_has_note(field: str, item_val: str) -> int | None:
        if db.field_supports_notes(field):
            nmap = field_maps.get(field)
            if nmap is None:
                nmap = field_maps[field] = db.get_item_name_map(field)
            item_id = nmap.get(item_val)
            if item_id is not None:
                if db.notes_for(field, item_id):
                    return item_id

    # Compute the size of the link and note icons by scaling the current font
    # height by the option specified in Preferences / L&F / Book details.
    icon_size = int(QFontMetrics(QApplication.font()).height() * gprefs['book_details_note_link_icon_width'])
    return mi_to_html(
        mi,
        field_list=field_list,
        use_roman_numbers=use_roman_numbers,
        rtl=is_rtl(),
        rating_font=rating_font(),
        default_author_link=default_author_link(),
        comments_heading_pos=gprefs['book_details_comments_heading_pos'],
        for_qt=True,
        vertical_fields=vertical_fields,
        show_links=show_links,
        item_id_if_has_note=item_id_if_has_note,
        link_note_icon_size=icon_size,
    )


# }}}

# Context menu {{{


def add_format_entries(menu: QMenu, data: ActionData, book_info: BookInfo, copy_menu: QMenu, search_menu: QMenu) -> None:
    from calibre.ebooks.oeb.polish.main import SUPPORTED
    from calibre.gui2.ui import get_gui

    book_id = int(data['book_id'])
    fmt = data['fmt']
    init_find_in_tag_browser(search_menu, book_info.find_in_tag_browser_action, 'formats', fmt)
    init_find_in_grouped_search(search_menu, 'formats', fmt, book_info)
    db = get_gui(fail_if_absent=True).current_db.new_api
    ofmt = fmt.upper() if fmt.startswith('ORIGINAL_') else 'ORIGINAL_' + fmt
    nfmt = ofmt[len('ORIGINAL_') :]
    fmts = {x.upper() for x in db.formats(book_id)}
    for a, t in [
        ('remove', _('Delete the %s format')),
        ('save', _('Save the %s format to disk')),
        ('restore', _('Restore the %s format')),
        ('compare', ''),
        ('set_cover', _('Set the book cover from the %s file')),
    ]:
        if a == 'restore' and not fmt.startswith('ORIGINAL_'):
            continue
        if a == 'compare':
            if ofmt not in fmts or nfmt not in SUPPORTED:
                continue
            t = _('Compare to the %s format') % (fmt[9:] if fmt.startswith('ORIGINAL_') else ofmt)
        else:
            t = t % fmt
        ac = getattr(book_info, f'{a}_format_action')
        ac.current_fmt = (book_id, fmt)
        ac.setText(t)
        menu.addAction(ac)
    if not fmt.upper().startswith('ORIGINAL_'):
        from calibre.gui2.open_with import edit_programs, populate_menu

        m = QMenu(_('Open %s with...') % fmt.upper())

        def connect_action(ac: QAction, entry: object) -> None:
            connect_lambda(ac.triggered, book_info, lambda book_info: book_info.open_with(book_id, fmt, entry))

        populate_menu(m, connect_action, fmt)
        if len(m.actions()) == 0:
            menu.addAction(
                QIcon.ic('exec.png'),
                _('Open %s with...') % fmt.upper(),
                partial(book_info.choose_open_with, book_id, fmt),
            )
        else:
            m.setIcon(QIcon.ic('exec.png'))
            m.addSeparator()
            m.addAction(
                QIcon.ic('plus.png'),
                _('Add other application for %s files...') % fmt.upper(),
                partial(book_info.choose_open_with, book_id, fmt),
            )
            m.addAction(_('Edit Open with applications...'), partial(edit_programs, fmt, book_info))
            menu.addMenu(m)
            setattr(menu, 'ow', m)
        if fmt.upper() in SUPPORTED:
            menu.addSeparator()
            menu.addAction(QIcon.ic('edit_book.png'), _('Edit %s format') % fmt.upper(), partial(book_info.edit_fmt, book_id, fmt))
    path = data['path']
    if path:
        if data.get('fname'):
            path = os.path.join(path, data['fname'] + '.' + data['fmt'].lower())
        ac = book_info.copy_link_action
        ac.current_url = path
        ac.setText(_('Path to file'))
        copy_menu.addAction(ac)
    if db.is_fts_enabled():
        menu.addSeparator()
        ac = menu.addAction(
            _('Re-index the {} format for full text searching').format(fmt.upper()),
            partial(book_info.reindex_fmt, book_id, fmt),
        )
        assert ac is not None
        ac.setIcon(QIcon.ic('fts.png'))


def add_link_submenu(menu: QMenu, link: str, book_info: BookInfo, field: str = '', item_name: str = '') -> None:
    if field and item_name:
        m = menu.addMenu(QIcon.ic('external-link'), _('Associated link'))
        assert m is not None
        m.addAction(QIcon.ic('reference'), _('Open: {}').format(link), lambda: book_info.link_clicked.emit(link))
        m.addAction(
            QIcon.ic('minus'),
            _('Remove the link').format(link),
            lambda: book_info.link_removal_requested.emit(field, item_name),
        )
    else:
        menu.addAction(QIcon.ic('external-link'), _('Open associated link').format(link), lambda: book_info.link_clicked.emit(link))


def add_item_specific_entries(menu: QMenu, data: ActionData, book_info: BookInfo, copy_menu: QMenu, search_menu: QMenu) -> bool:
    from calibre.gui2.ui import get_gui

    search_internet_added = False
    find_action = book_info.find_in_tag_browser_action
    dt = data['type']

    def add_copy_action(name: str) -> None:
        def _do_copy() -> None:
            cb = qapplication_or_fail().clipboard()
            assert cb is not None
            cb.setText(name)

        copy_menu.addAction(QIcon.ic('edit-copy.png'), _('The text: {}').format(name), _do_copy)

    if dt == 'format':
        add_format_entries(menu, data, book_info, copy_menu, search_menu)
        data['reindex_fmt_added'] = True
    elif dt == 'author':
        author = data['name']
        if data['url'] not in ('calibre', NO_SEARCH_LINK):
            ac = book_info.copy_link_action
            ac.current_url = data['url']
            ac.setText(_('&Author link'))
            copy_menu.addAction(ac)
        add_copy_action(author)
        init_find_in_tag_browser(search_menu, find_action, 'authors', author)
        init_find_in_grouped_search(search_menu, 'authors', author, book_info)
        menu.addAction(init_manage_action(book_info.manage_action, 'authors', author))
        add_notes_context_menu_actions(menu, book_info, 'authors', author)
        if hasattr(book_info, 'search_internet'):
            search_menu.addSeparator()
            sim = create_search_internet_menu(book_info.search_internet.emit, author)
            setattr(search_menu, 'sim', sim)
            for ac in sim.actions():
                search_menu.addAction(ac)
                ac.setText(_('Search {0} for {1}').format(ac.text(), author))
            search_internet_added = True
        if hasattr(book_info, 'remove_item_action'):
            ac = book_info.remove_item_action
            book_id = get_gui(fail_if_absent=True).library_view.current_id
            ac.data = ('authors', author, book_id)
            ac.setText(_('Remove %s from this book') % escape_for_menu(author))
            menu.addAction(ac)
        # See if we need to add a click associated link menu line for the author
        link_map = get_gui(fail_if_absent=True).current_db.new_api.get_all_link_maps_for_book(data.get('book_id', -1))
        link = link_map.get('authors', {}).get(author)
        if link:
            add_link_submenu(menu, link, book_info, 'authors', author)
    elif dt in ('path', 'devpath'):
        path = data['loc']
        ac = book_info.copy_link_action
        if isinstance(path, int):
            path = get_gui(fail_if_absent=True).current_db.abspath(path, index_is_id=True)
        ac.current_url = path
        ac.setText(_('The location of the book'))
        copy_menu.addAction(ac)
    elif dt == 'data-path':
        path = data['loc']
        ac = book_info.copy_link_action
        path = get_gui(fail_if_absent=True).current_db.abspath(cast('int', data['loc']), index_is_id=True)
        if path:
            path = os.path.join(path, DATA_DIR_NAME)
            ac.current_url = path
            ac.setText(_("The location of the book's data files"))
            copy_menu.addAction(ac)
    else:
        field = data.get('field')
        if field is not None:
            book_id = int(data['book_id'])
            value = remove_value = data['value']
            remove_name = ''
            if field == 'identifiers':
                ac = book_info.copy_link_action
                ac.current_url = value
                ac.setText(_('&Identifier'))
                copy_menu.addAction(ac)
                if data.get('url'):
                    book_info.copy_identifiers_url_action.current_url = data['url']
                    copy_menu.addAction(book_info.copy_identifiers_url_action)
                remove_value = data['id_type']
                init_find_in_tag_browser(search_menu, find_action, field, remove_value)
                init_find_in_grouped_search(search_menu, field, remove_value, book_info)
                menu.addAction(book_info.edit_identifiers_action)
                remove_name = data.get('name') or value
            elif field in ('tags', 'series', 'publisher') or is_category(field):
                add_copy_action(value)
                init_find_in_tag_browser(search_menu, find_action, field, value)
                init_find_in_grouped_search(search_menu, field, value, book_info)
                menu.addAction(init_manage_action(book_info.manage_action, field, value))
                add_notes_context_menu_actions(menu, book_info, field, value)
            elif field == 'languages':
                remove_value = langnames_to_langcodes((value,)).get(value, 'Unknown')
                init_find_in_tag_browser(search_menu, find_action, field, value)
                init_find_in_grouped_search(search_menu, field, value, book_info)
            else:
                v = data.get('original_value') or data.get('value')

                def _copy_v() -> None:
                    cb = qapplication_or_fail().clipboard()
                    assert cb is not None
                    cb.setText(v)

                copy_menu.addAction(QIcon.ic('edit-copy.png'), _('The text: {}').format(v), _copy_v)
            if field not in ('size', 'id', 'last_modified', 'sort', 'series_sort', 'uuid', 'author_sort', 'pages'):
                fm = get_gui(fail_if_absent=True).current_db.new_api.field_metadata.get(field) or {}
                if fm.get('datatype') != 'composite':
                    ac = book_info.remove_item_action
                    ac.data = (field, remove_value, book_id)
                    ac.setText(_('Remove %s from this book') % escape_for_menu(remove_name or data.get('original_value') or value))
                    menu.addAction(ac)
            # See if we need to add a click associated link menu line
            link_map = get_gui(fail_if_absent=True).current_db.new_api.get_all_link_maps_for_book(data.get('book_id', -1))
            link = link_map.get(field, {}).get(value)
            if link:
                add_link_submenu(menu, link, book_info, field, value)
        else:
            v = data.get('original_value') or data.get('value')
            if v:

                def _copy_v2() -> None:
                    cb = qapplication_or_fail().clipboard()
                    assert cb is not None
                    cb.setText(v)

                copy_menu.addAction(QIcon.ic('edit-copy.png'), _('The text: {}').format(v), _copy_v2)
    return search_internet_added


def create_copy_links(menu: QMenu, data: ActionData | None = None) -> None:
    from calibre.gui2.ui import get_gui

    db = get_gui(fail_if_absent=True).current_db.new_api
    library_id = getattr(db, 'server_library_id', None)
    if not library_id:
        return
    library_id = '_hex_-' + library_id.encode('utf-8').hex()
    # current_id can be None, in which case the links are generated with None
    # as the book id, as they always have been
    book_id = cast('int', get_gui(fail_if_absent=True).library_view.current_id)

    def copy_to_clipboard_action(menu_text: str, value_text: str, before_action: QAction | None = None) -> None:
        def doit() -> None:
            cb = qapplication_or_fail().clipboard()
            assert cb is not None
            cb.setText(value_text)

        if before_action is not None:
            action = QWidget(menu).addAction(QIcon.ic('edit-copy.png'), menu_text, doit)
            menu.insertAction(before_action, action)
        else:
            menu.addAction(QIcon.ic('edit-copy.png'), menu_text, doit)

    all_links: list[str] = []

    def link_action(text: str, url: str) -> None:
        nonlocal all_links
        all_links.append(url)
        copy_to_clipboard_action(text, url)

    sep = menu.addSeparator()  # Note: separators are really actions

    if data and data.get('type', '') == 'cc_url' and (u := data.get('url', '')):
        link_action(_('Custom web search link'), u)
    link_action(_('Link to show book in calibre'), f'calibre://show-book/{library_id}/{book_id}')
    link_action(_('Link to show book details in a popup window'), f'calibre://book-details/{library_id}/{book_id}')
    mi = db.new_api.get_proxy_metadata(book_id)
    if mi and mi.path:
        with suppress(Exception):
            data_files = db.new_api.list_extra_files(book_id, use_cache=True, pattern=DATA_FILE_PATTERN)
            if data_files:
                data_path = os.path.join(db.backend.library_path, mi.path, DATA_DIR_NAME)  # ty: ignore[no-matching-overload]
                link_action(
                    _("Link to open book's data files folder"),
                    bytes(QUrl.fromLocalFile(data_path).toEncoded()).decode('utf-8'),
                )
    if data:
        if data.get('kind', '') == 'notes':
            field = data['field']
            assert field is not None
            item_id = data['item_id']
            note_data = db.notes_data_for(field, item_id)
            if note_data is not None:
                copy_to_clipboard_action(_('HTML for note'), note_data['doc'], sep)
                copy_to_clipboard_action(_('Text for note'), note_data['searchable_text'].partition('\n')[2], sep)
            if field.startswith('#'):
                field = '_' + field[1:]
            url = f'calibre://show-note/{library_id}/{field}/id_{item_id}'
            link_action(_('Link to show note in calibre'), url)
        else:
            field = data.get('field')
            if data['type'] == 'author':
                field = 'authors'
            if (field and field in ('tags', 'series', 'publisher', 'authors')) or is_category(field):
                name = data['name' if data['type'] == 'author' else 'value']
                assert field is not None  # is_category() is False for None
                eq = exact_match_search(field, name).encode().hex()
                link_action(
                    _('Link to show books matching {} in calibre').format(name),
                    f'calibre://search/{library_id}?eq={eq}',
                )

    for fmt in db.formats(book_id):
        fmt = fmt.upper()
        link_action(_('Link to view {} format of book').format(fmt.upper()), f'calibre://view-book/{library_id}/{book_id}/{fmt}')

    if all_links:
        menu.addSeparator()
        all_links.insert(0, '')
        all_links.insert(0, mi.title + ' - ' + ' & '.join(mi.authors))
        link_action(_('Copy all the above links'), '\n'.join(all_links))


def details_context_menu_event(
    view: QTextBrowser, ev: QContextMenuEvent, book_info: BookInfo, add_popup_action: bool = False, edit_metadata: Callable[[], object] | None = None
) -> None:
    if not (url := view.anchorAt(ev.pos())) and (dpr := ceil(view.devicePixelRatio())) > 1:
        # Attempt to compensate for high density displays. When tabbing into an
        # anchor (URL) Qt picks a point on the outer right edge for the
        # position. Theory: on high-resolution displays, the outer right edge
        # can be a few real pixels to the right of the bounding box for the
        # anchor. As a result, Qt's chosen point isn't in the box. Compensate
        # for that by moving the position slightly to the left and see if an
        # anchor is found and, if so, use it. When back-tabbing into an anchor,
        # Qt uses the left hand side of the bounding box, which isn't affected
        # by high density. Note that this compensation could cause Qt to find
        # an anchor when the user clicks in narrow empty space between anchors.
        # I think this is ok because exact pixel mouse clicking is extremely
        # difficult.
        p = ev.pos()
        p += QPoint(-dpr, 0)
        url = view.anchorAt(p)
        if DEBUG:

            def pnt_to_str(p: QPoint) -> str:
                return f'{p.x()}, {p.y()}'

            def rect_to_str(p: QRect) -> str:
                return f'{p.x()}, {p.y()}, {p.width()}, {p.height()}'

            print(
                f'BD ctxt menu pos. ev.pos: ({pnt_to_str(ev.pos())}), '
                f'npos: ({pnt_to_str(p)}), cursor rect: ({rect_to_str(view.cursorRect())}), '
                f'has url: {bool(url)}'
            )
    menu = QMenu(view)
    copy_menu = menu.addMenu(QIcon.ic('edit-copy.png'), _('Copy'))
    assert copy_menu is not None
    copy_menu.addAction(QIcon.ic('edit-copy.png'), _('All book details'), partial(copy_all, view))
    if view.textCursor().hasSelection():
        copy_menu.addAction(QIcon.ic('edit-copy.png'), _('Selected text'), view.copy)
    copy_menu.addSeparator()
    copy_links_added = False
    search_internet_added = False
    search_menu = QMenu(_('Search'), menu)
    search_menu.setIcon(QIcon.ic('search.png'))
    reindex_fmt_added = False
    if url:
        if is_internal_link(url):
            data = cast('ActionData | None', decode_internal_link(url))
            # Links forged by the book get no entries in the menu
            if data is not None:
                data['kind'] = url.partition(':')[0]
                if data['kind'] == 'action':
                    search_internet_added = add_item_specific_entries(menu, data, book_info, copy_menu, search_menu)
                    reindex_fmt_added = 'reindex_fmt_added' in data
                else:
                    search_internet_added = True
                    field = data['field']
                    assert field is not None
                    add_notes_context_menu_actions(menu, view, field, data['value'])
                create_copy_links(copy_menu, data)
                copy_links_added = True
        elif not url.startswith('#'):
            ac = book_info.copy_link_action
            ac.current_url = url
            ac.setText(_('Copy link location'))
            menu.addAction(ac)
            add_link_submenu(menu, url, book_info)
    if not copy_links_added:
        create_copy_links(copy_menu)

    if not search_internet_added and hasattr(book_info, 'search_internet'):
        sim = create_search_internet_menu(book_info.search_internet.emit)
        if search_menu.isEmpty():
            search_menu = sim
        else:
            search_menu.addSeparator()
            for ac in sim.actions():
                search_menu.addAction(ac)
                ac.setText(_('Search {0} for this book').format(ac.text()))
    if not search_menu.isEmpty():
        menu.addMenu(search_menu)
    for ac in tuple(menu.actions()):
        if not ac.isEnabled():
            menu.removeAction(ac)
    menu.addSeparator()
    from calibre.gui2.ui import get_gui

    if add_popup_action:
        menu.addMenu(get_gui(fail_if_absent=True).iactions['Show Book Details'].qaction.menu())
    # We can't open edit metadata from a locked window because EM expects to
    # be editing the current book, which this book probably isn't
    elif edit_metadata is not None:
        ema = get_gui(fail_if_absent=True).iactions['Edit Metadata'].menuless_qaction
        menu.addAction(
            _('Open the Edit metadata window') + '\t' + ema.shortcut().toString(QKeySequence.SequenceFormat.NativeText),
            edit_metadata,
        )
    menu.addSeparator()
    # current_id can be None, the actions are added regardless, as they always have been
    book_id = cast('int', get_gui(fail_if_absent=True).library_view.current_id)
    if not reindex_fmt_added:
        ac_fts = menu.addAction(_('Re-index this book for full text searching'), partial(book_info.reindex_fmt, book_id, ''))
        assert ac_fts is not None
        ac_fts.setIcon(QIcon.ic('fts.png'))
    ac_pages = menu.addAction(_('Re-count the pages in this book'), partial(book_info.recount_pages, book_id))
    assert ac_pages is not None
    ac_pages.setIcon(QIcon.ic('bookshelf.png'))
    if len(menu.actions()) > 0:
        menu.exec(ev.globalPos())


# }}}


def create_open_cover_with_menu(self: CoverView | DialogCover | BasicCover, parent_menu: QMenu, text: str = '') -> QMenu:
    from calibre.gui2.open_with import edit_programs, populate_menu

    m = QMenu(text or _('Open cover with...'))

    def connect_action(ac: QAction, entry: object) -> None:
        connect_lambda(ac.triggered, self, lambda self: self.open_with(entry))

    populate_menu(m, connect_action, 'cover_image')
    if len(m.actions()) == 0:
        parent_menu.addAction(text or _('Open cover with...'), self.choose_open_with)
    else:
        m.addSeparator()
        m.addAction(_('Add another application to open cover with...'), self.choose_open_with)
        m.addAction(_('Edit Open with applications...'), partial(edit_programs, 'cover_image', self))
        setattr(parent_menu, 'ocw', m)
        parent_menu.addMenu(m)
    return m


class CoverView(QWidget):  # {{{
    cover_changed = pyqtSignal(object, object)
    cover_removed = pyqtSignal(object)
    open_cover_with = pyqtSignal(object, object)
    search_internet = pyqtSignal(object)

    def __init__(self, vertical: bool, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self._current_pixmap_size = QSize(120, 120)
        self.change_layout(vertical)

        self.animation = QPropertyAnimation(self, b'current_pixmap_size', self)
        self.animation.setEasingCurve(QEasingCurve(QEasingCurve.Type.OutExpo))
        self.animation.setDuration(1000)
        self.animation.setStartValue(QSize(0, 0))
        self.animation.valueChanged.connect(self.value_changed)

        self.default_pixmap = qapplication_or_fail().cached_qpixmap('default_cover.png', device_pixel_ratio=self.devicePixelRatio())
        self.pixmap = self.default_pixmap
        self.pwidth = self.pheight = None
        self.data: dict[str, int | None] = {}
        self.last_trim_id: int | None = None
        self.last_trim_pixmap: QPixmap | None = None

        self.do_layout()

    def change_layout(self, vertical: bool) -> None:
        self.vertical = vertical
        self.setSizePolicy(QSizePolicy.Policy.Expanding if vertical else QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)

    def value_changed(self, val: object) -> None:
        self.update()

    def setCurrentPixmapSize(self, val: QSize) -> None:
        self._current_pixmap_size = val

    def minimumSizeHint(self) -> QSize:
        return QSize(100, 100)

    def do_layout(self) -> None:
        if self.rect().width() == 0 or self.rect().height() == 0:
            return
        pixmap = self.pixmap
        pwidth, pheight = pixmap.width(), pixmap.height()
        try:
            self.pwidth, self.pheight = fit_image(pwidth, pheight, self.rect().width(), self.rect().height())[1:]
        except Exception:
            self.pwidth, self.pheight = self.rect().width() - 1, self.rect().height() - 1
        self.current_pixmap_size = QSize(self.pwidth, self.pheight)
        self.animation.setEndValue(self.current_pixmap_size)

    def show_data(self, data: Metadata) -> None:
        self.animation.stop()
        same_item = getattr(data, 'id', True) == self.data.get('id', False)
        self.data = {'id': cast('int | None', data.get('id', None))}
        if data.cover_data[1]:
            # The GUI stores the cover as a QImage in cover_data
            self.pixmap = QPixmap.fromImage(cast('QImage', data.cover_data[1]))
            if self.pixmap.isNull() or self.pixmap.width() < 5 or self.pixmap.height() < 5:
                self.pixmap = self.default_pixmap
        else:
            self.pixmap = self.default_pixmap
        self.do_layout()
        self.update()
        if not same_item and not config['disable_animations'] and self.isVisible():
            self.animation.start()

    def paintEvent(self, a0: QPaintEvent | None) -> None:
        canvas_size = self.rect()
        width = self.current_pixmap_size.width()
        extrax = canvas_size.width() - width
        extrax = max(extrax, 0)
        x = int(extrax // 2)
        height = self.current_pixmap_size.height()
        extray = canvas_size.height() - height
        extray = max(extray, 0)
        y = int(extray // 2)
        target = QRect(x, y, width, height)
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        try:
            dpr = self.devicePixelRatioF()
        except AttributeError:
            dpr = self.devicePixelRatio()
        spmap = self.pixmap.scaled(target.size() * dpr, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
        spmap.setDevicePixelRatio(dpr)
        with clip_border_radius(p, target):
            p.drawPixmap(target, spmap)
        if gprefs['bd_overlay_cover_size']:
            sztgt = target.adjusted(0, 0, 0, -4)
            f = p.font()
            f.setBold(True)
            p.setFont(f)
            sz = f'\xa0{self.pixmap.width()} x {self.pixmap.height()}\xa0'
            flags = Qt.AlignmentFlag.AlignBottom | Qt.AlignmentFlag.AlignRight | Qt.TextFlag.TextSingleLine
            szrect = p.boundingRect(sztgt, flags, sz)
            p.fillRect(szrect.adjusted(0, 0, 0, 4), QColor(0, 0, 0, 200))
            p.setPen(QPen(QColor(255, 255, 255)))
            p.drawText(sztgt, flags, sz)
        p.end()

    current_pixmap_size = pyqtProperty('QSize', fget=lambda self: self._current_pixmap_size, fset=setCurrentPixmapSize)

    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        assert a0 is not None
        cm = QMenu(self)
        paste = cm.addAction(QIcon.ic('edit-paste.png'), _('Paste cover'))
        download = cm.addAction(QIcon.ic('download-metadata.png'), _('Download cover from internet'))
        copy = cm.addAction(QIcon.ic('edit-copy.png'), _('Copy cover'))
        save = cm.addAction(QIcon.ic('save.png'), _('Save cover to disk'))
        remove = cm.addAction(QIcon.ic('trash.png'), _('Remove cover'))
        gc = cm.addAction(QIcon.ic('default_cover.png'), _('Generate cover from metadata'))
        assert paste is not None
        assert download is not None
        assert copy is not None
        assert save is not None
        assert remove is not None
        assert gc is not None
        cm.addSeparator()
        if self.pixmap is not self.default_pixmap and self.data.get('id'):
            book_id = self.data['id']
            tc = QMenu(_('Trim cover'))
            tc.addAction(QIcon.ic('trim.png'), _('Automatically trim borders'), self.trim_cover)
            tc.addAction(_('Trim borders manually'), self.manual_trim_cover)
            tc.addSeparator()
            ac_undo = tc.addAction(QIcon.ic('edit-undo.png'), _('Undo last trim'), self.undo_last_trim)
            assert ac_undo is not None
            ac_undo.setEnabled(self.last_trim_id == book_id)
            cm.addMenu(tc)
            cm.addSeparator()
        _cb = qapplication_or_fail().clipboard()
        assert _cb is not None
        _mime = _cb.mimeData()
        assert _mime is not None
        if not _mime.hasImage():
            paste.setEnabled(False)
        copy.triggered.connect(self.copy_to_clipboard)
        paste.triggered.connect(self.paste_from_clipboard)
        remove.triggered.connect(self.remove_cover)
        download.triggered.connect(self.download_cover)
        gc.triggered.connect(self.generate_cover)
        save.triggered.connect(self.save_cover)
        create_open_cover_with_menu(self, cm)
        m = create_search_internet_menu(self.search_internet.emit)
        cm.addMenu(m)
        cm.exec(a0.globalPos())

    def trim_cover(self) -> None:
        book_id = self.data.get('id')
        if not book_id:
            return
        from calibre.utils.img import remove_borders_from_image

        img = image_from_x(self.pixmap)
        nimg = remove_borders_from_image(img)
        if nimg is not img:
            self.last_trim_id = book_id
            self.last_trim_pixmap = self.pixmap
            self.update_cover(QPixmap.fromImage(nimg))

    def manual_trim_cover(self) -> None:
        book_id = self.data.get('id')
        if not book_id:
            return
        from calibre.gui2.dialogs.trim_image import TrimImage
        from calibre.utils.img import image_to_data

        cdata = image_to_data(image_from_x(self.pixmap), fmt='PNG', png_compression_level=1)
        d = TrimImage(cdata, parent=self)
        if d.exec() == QDialog.DialogCode.Accepted and d.image_data is not None:
            self.last_trim_id = book_id
            self.last_trim_pixmap = self.pixmap
            self.update_cover(cdata=d.image_data)

    def undo_last_trim(self) -> None:
        book_id = self.data.get('id')
        if not book_id or book_id != self.last_trim_id:
            return
        pmap = self.last_trim_pixmap
        self.last_trim_pixmap = self.last_trim_id = None
        self.update_cover(pmap)

    def open_with(self, entry: object) -> None:
        id_ = self.data.get('id', None)
        if id_ is not None:
            self.open_cover_with.emit(id_, entry)

    def choose_open_with(self) -> None:
        from calibre.gui2.open_with import choose_program

        entry = choose_program('cover_image', self)
        if entry is not None:
            self.open_with(entry)

    def copy_to_clipboard(self) -> None:
        cb = qapplication_or_fail().clipboard()
        assert cb is not None
        cb.setPixmap(self.pixmap)

    def paste_from_clipboard(self, pmap: QPixmap | None = None) -> None:
        if not isinstance(pmap, QPixmap):
            cb = qapplication_or_fail().clipboard()
            assert cb is not None
            pmap = cb.pixmap()
            if pmap.isNull() and cb.supportsSelection():
                pmap = cb.pixmap(QClipboard.Mode.Selection)
            if ismacos:  # Without this there is a crash when Qt tries to save this pixmap as JPEG data
                pmap = pmap.copy()
        if not pmap.isNull():
            self.update_cover(pmap)

    def download_cover(self) -> None:
        pmap = download_cover(self, self.data.get('id'), self.pixmap)
        if pmap is not None:
            self.update_cover(pmap)

    def save_cover(self) -> None:
        from calibre.gui2.ui import get_gui

        book_id = self.data.get('id')
        db = get_gui(fail_if_absent=True).current_db.new_api
        path = choose_save_file(
            self,
            'save-cover-from-book-details',
            _('Choose cover save location'),
            filters=[(_('JPEG images'), ['jpg', 'jpeg'])],
            all_files=False,
            initial_filename='{}.jpeg'.format(sanitize_file_name(db.field_for('title', book_id, default_value='cover'))),  # ty: ignore[no-matching-overload]
        )
        if path:
            db.copy_cover_to(book_id, path)  # ty: ignore[invalid-argument-type]

    def update_cover(self, pmap: QPixmap | None = None, cdata: bytes | None = None) -> None:
        if pmap is None:
            pmap = QPixmap()
            pmap.loadFromData(cdata)
        if pmap.isNull():
            return
        if pmap.hasAlphaChannel():
            pmap = QPixmap.fromImage(blend_image(image_from_x(pmap)))
        self.pixmap = pmap
        self.do_layout()
        self.update()
        self.update_tooltip(getattr(self.parent(), 'current_path', ''))
        if not config['disable_animations']:
            self.animation.start()
        id_ = self.data.get('id', None)
        if id_ is not None:
            self.cover_changed.emit(id_, cdata or pixmap_to_data(pmap))

    def generate_cover(self, *args: object) -> None:
        book_id = self.data.get('id')
        if book_id is None:
            return
        from calibre.gui2.ui import get_gui

        mi = get_gui(fail_if_absent=True).current_db.new_api.get_metadata(book_id)
        if not mi.has_cover or confirm(
            _('Are you sure you want to replace the cover? The existing cover will be permanently lost.'),
            'book_details_generate_cover',
        ):
            from calibre.ebooks.covers import generate_cover

            cdata = generate_cover(mi)
            self.update_cover(cdata=cdata)

    def remove_cover(self) -> None:
        if not confirm_delete(
            _('Are you sure you want to delete the cover permanently?'),
            'book-details-confirm-cover-remove',
            parent=self,
        ):
            return
        id_ = self.data.get('id', None)
        self.pixmap = self.default_pixmap
        self.do_layout()
        self.update()
        if id_ is not None:
            self.cover_removed.emit(id_)

    def update_tooltip(self, current_path: str) -> None:
        try:
            sz = self.pixmap.size()
        except Exception:
            sz = QSize(0, 0)
        self.setToolTip(
            '<p>'
            + _('Double click to open the Book details window')
            + '<br><br>'
            + _('Path')
            + ': '
            + current_path
            + '<br><br>'
            + _('Cover size: %(width)d x %(height)d pixels') % dict(width=sz.width(), height=sz.height())
        )

    # }}}


# Book Info {{{


class FormatAction(QAction):
    current_fmt: tuple[str | int, str] | None = None
    current_url: str | None = None
    data: tuple[str | None, str | None, int | None] = None, None, None  # ty: ignore[incompatible-attribute-override]


class BookInfo(HTMLDisplay):
    link_clicked = pyqtSignal(object)
    link_removal_requested = pyqtSignal(object, object)
    remove_format = pyqtSignal(int, object)
    remove_item = pyqtSignal(int, object, object)
    save_format = pyqtSignal(int, object)
    restore_format = pyqtSignal(int, object)
    compare_format = pyqtSignal(int, object)
    set_cover_format = pyqtSignal(int, object)
    copy_link = pyqtSignal(object)
    manage_category = pyqtSignal(object, object)
    open_fmt_with = pyqtSignal(int, object, object)
    edit_book = pyqtSignal(int, object)
    edit_identifiers = pyqtSignal()
    find_in_tag_browser = pyqtSignal(object, object)
    search_internet = pyqtSignal(object)
    search_requested = pyqtSignal(object, object)
    find_in_tag_browser_action: FormatAction
    remove_format_action: FormatAction
    save_format_action: FormatAction
    restore_format_action: FormatAction
    copy_link_action: FormatAction
    compare_format_action: FormatAction
    set_cover_format_action: FormatAction
    notes_resource_scheme = RESOURCE_URL_SCHEME

    def __init__(self, vertical: bool, parent: QWidget | None = None) -> None:
        HTMLDisplay.__init__(self, parent=parent, save_resources_in_document=False)
        self.vertical = vertical
        self.last_rendered_html = '', '', ''
        self.base_url_for_current_book: QUrl | None = None
        self.anchor_clicked.connect(self.link_activated)
        for x, icon in [
            ('remove_format', 'trash.png'),
            ('save_format', 'save.png'),
            ('restore_format', 'edit-undo.png'),
            ('copy_link', 'edit-copy.png'),
            ('compare_format', 'diff.png'),
            ('set_cover_format', 'default_cover.png'),
            ('find_in_tag_browser', 'search.png'),
        ]:
            ac = FormatAction(QIcon.ic(icon), '', self)
            ac.triggered.connect(getattr(self, f'{x}_triggerred'))
            setattr(self, f'{x}_action', ac)
        self.manage_action = FormatAction(self)
        self.manage_action.triggered.connect(self.manage_action_triggered)
        self.edit_identifiers_action = QAction(QIcon.ic('identifiers.png'), _('Edit identifiers for this book'), self)
        self.edit_identifiers_action.triggered.connect(self.edit_identifiers)
        self.remove_item_action = ac = FormatAction(QIcon.ic('minus.png'), '...', self)
        ac.data = (None, None, None)
        ac.triggered.connect(self.remove_item_triggered)
        self.copy_identifiers_url_action = ac = FormatAction(QIcon.ic('edit-copy.png'), _('Identifier &URL'), self)
        ac.triggered.connect(self.copy_id_url_triggerred)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setDefaultStyleSheet(css())
        if iswindows and not qapplication_or_fail().using_calibre_style:
            # workaround Qt bug that causes selected text to be invisible on
            # windows when using system theme
            bg = self.palette().color(QPalette.ColorRole.Highlight).name()
            fg = self.palette().color(QPalette.ColorRole.HighlightedText).name()
            self.setStyleSheet(f'QTextBrowser {{ selection-color: {fg}; selection-background-color: {bg}; }}')

    def change_layout(self, vertical: bool) -> None:
        if vertical != self.vertical:
            self.vertical = vertical
            if self.last_rendered_html[0]:
                html = render_parts(self.last_rendered_html[1], self.last_rendered_html[2], self.vertical)
                self.last_rendered_html = html, self.last_rendered_html[1], self.last_rendered_html[2]
                self.setHtml(html)

    def refresh_css(self) -> None:
        self.setDefaultStyleSheet(css(True))

    def remove_item_triggered(self) -> None:
        field, value, book_id = self.remove_item_action.data
        if field and confirm(_('Are you sure you want to delete <b>{}</b> from the book?').format(value), 'book_details_remove_item'):
            self.remove_item.emit(book_id, field, value)

    def context_action_triggered(self, which: str) -> None:
        f = getattr(self, f'{which}_action').current_fmt
        url = getattr(self, f'{which}_action').current_url
        if f and 'format' in which:
            book_id, fmt = f
            getattr(self, which).emit(book_id, fmt)
        if url and 'link' in which:
            getattr(self, which).emit(url)

    def remove_format_triggerred(self) -> None:
        self.context_action_triggered('remove_format')

    def save_format_triggerred(self) -> None:
        self.context_action_triggered('save_format')

    def restore_format_triggerred(self) -> None:
        self.context_action_triggered('restore_format')

    def compare_format_triggerred(self) -> None:
        self.context_action_triggered('compare_format')

    def set_cover_format_triggerred(self) -> None:
        self.context_action_triggered('set_cover_format')

    def copy_link_triggerred(self) -> None:
        self.context_action_triggered('copy_link')

    def copy_id_url_triggerred(self) -> None:
        if self.copy_identifiers_url_action.current_url:
            self.copy_link.emit(self.copy_identifiers_url_action.current_url)

    def find_in_tag_browser_triggerred(self) -> None:
        if self.find_in_tag_browser_action.current_fmt:
            self.find_in_tag_browser.emit(*self.find_in_tag_browser_action.current_fmt)

    def manage_action_triggered(self) -> None:
        if self.manage_action.current_fmt:
            self.manage_category.emit(*self.manage_action.current_fmt)

    def link_activated(self, link: QUrl) -> None:
        if str(link.scheme()) in ('http', 'https'):
            return safe_open_url(link)
        url = str(link.toString(NO_URL_FORMATTING))
        self.link_clicked.emit(url)

    def show_data(self, mi: Metadata) -> None:
        html, table, comments = self.last_rendered_html = render_html(mi, self.vertical, self.parent())
        path = getattr(mi, 'path', None)
        self.base_url_for_current_book = QUrl.fromLocalFile(os.path.join(path, 'metadata.opf')) if path else None
        set_html(mi, html, self)

    def get_base_qurl(self) -> QUrl | None:
        return self.base_url_for_current_book

    def process_external_css(self, css: str) -> str:
        return resolve_colors(css)

    def mouseDoubleClickEvent(self, e: QMouseEvent | None) -> None:
        assert e is not None
        v = self.viewport()
        assert v is not None
        if v.rect().contains(self.mapFromGlobal(e.globalPosition().toPoint())):
            e.ignore()
        else:
            return HTMLDisplay.mouseDoubleClickEvent(self, e)

    def contextMenuEvent(self, e: QContextMenuEvent | None) -> None:
        assert e is not None
        details_context_menu_event(self, e, self, True)

    def open_with(self, book_id: int, fmt: str, entry: object) -> None:
        self.open_fmt_with.emit(book_id, fmt, entry)

    def choose_open_with(self, book_id: int, fmt: str) -> None:
        from calibre.gui2.open_with import choose_program

        entry = choose_program(fmt, self)
        if entry is not None:
            self.open_with(book_id, fmt, entry)

    def edit_fmt(self, book_id: int, fmt: str) -> None:
        self.edit_book.emit(book_id, fmt)

    def reindex_fmt(self, book_id: int, fmt: str) -> None:
        from calibre.gui2.ui import get_gui

        db = get_gui(fail_if_absent=True).current_db.new_api
        if fmt:
            db.reindex_fts_book(book_id, fmt)
        else:
            db.reindex_fts_book(book_id)

    def recount_pages(self, book_id: int) -> None:
        from calibre.gui2.ui import get_gui

        db = get_gui(fail_if_absent=True).current_db.new_api
        for fmt in db.formats(book_id) or ():
            db.format_metadata(book_id, fmt, allow_cache=False, update_db=True)
        db.queue_pages_scan(book_id)
        QTimer.singleShot(100, partial(self.check_for_recount, monotonic(), db.library_id, book_id))

    def check_for_recount(self, start_time: float, library_id: str, book_id: int) -> None:
        from calibre.gui2.ui import get_gui

        db = get_gui(fail_if_absent=True).current_db.new_api
        if db.library_id != library_id or monotonic() - start_time > 10:
            return
        if db.pages_needs_scan((book_id,)):
            QTimer.singleShot(100, partial(self.check_for_recount, start_time, db.library_id, book_id))
            return
        lv = get_gui(fail_if_absent=True).library_view
        current_row = lv.currentIndex().row()
        if lv.current_id != book_id:
            current_row = -1
        lv._model.refresh_ids((book_id,), current_row)


# }}}


class DetailsLayout(QSplitter):  # {{{
    def __init__(self, vertical: bool, parent: QWidget | None) -> None:
        orientation = Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal
        super().__init__(orientation, parent)
        self.vertical = vertical
        self._children: list[QWidget] = []
        self.setContentsMargins(0, 0, 0, 0)
        self.splitterMoved.connect(self.do_splitter_moved, type=Qt.ConnectionType.QueuedConnection)
        self.resize_timer = QTimer()
        self.resize_timer.setSingleShot(True)
        self.resize_timer.setInterval(5)
        self.resize_timer.timeout.connect(self.do_resize)

    def change_layout(self, vertical: bool) -> None:
        self.vertical = vertical
        self.restore_splitter_state()

    def do_resize(self, *args: object) -> None:
        super().resizeEvent(self._resize_ev)
        self.do_layout(self.rect())

    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        if self.resize_timer.isActive():
            self.resize_timer.stop()
        self._resize_ev = a0
        self.resize_timer.start()

    def minimumSize(self) -> QSize:
        return QSize(190, 200) if self.vertical else QSize(120, 120)

    def addWidget(self, widget: QWidget | None) -> None:
        if len(self._children) > 2:
            raise ValueError('This layout can only manage two children')
        assert widget is not None
        self._children.append(widget)

    def count(self) -> int:
        return len(self._children)

    def sizeHint(self) -> QSize:
        return self.minimumSize()

    @property
    def splitter_state_pref_name(self) -> str:
        return 'book_details_widget_splitter_state_' + ('vertical' if self.vertical else 'horizontal')

    def restore_splitter_state(self) -> None:
        s = gprefs.get(self.splitter_state_pref_name)
        if s is None:
            s = gprefs.get('book_details_widget_splitter_state')
        if s is None:
            # Without this on first start the splitter is rendered over the cover
            self.setSizes([20, 80])
        else:
            self.restoreState(s)
        self.setOrientation(Qt.Orientation.Vertical if self.vertical else Qt.Orientation.Horizontal)

    def setGeometry(self, *args: int | QRect, **kwargs: object) -> None:
        # args are either a single QRect or the four ints: x, y, width, height
        super().setGeometry(*cast('tuple[QRect] | tuple[int, int, int, int]', args), **kwargs)
        self.do_layout(self.geometry())

    def do_splitter_moved(self, *args: object) -> None:
        gprefs[self.splitter_state_pref_name] = bytearray(self.saveState())
        cast('CoverView', self._children[0]).do_layout()

    def cover_height(self, r: QRect) -> int:
        if not self._children[0].isVisible():
            return 0
        mh = min(int(r.height() // 2), int(4 / 3 * r.width()) + 1)
        try:
            ph = cast('CoverView', self._children[0]).pixmap.height()
        except Exception:
            ph = 0
        if ph > 0:
            mh = min(mh, ph)
        return mh

    def cover_width(self, r: QRect) -> int:
        if not self._children[0].isVisible():
            return 0
        mw = 1 + int(3 / 4 * r.height())
        try:
            pw = cast('CoverView', self._children[0]).pixmap.width()
        except Exception:
            pw = 0
        if pw > 0:
            mw = min(mw, pw)
        return mw

    def do_layout(self, rect: QRect) -> None:
        if len(self._children) != 2:
            return
        cm = self.contentsMargins()
        left = cm.left()
        top = cm.top()
        right = cm.right()
        bottom = cm.top()
        r = rect.adjusted(+left, +top, -right, -bottom)
        x = r.x()
        y = r.y()
        cover, details = self._children
        if self.vertical:
            ch = self.cover_height(r)
            cover.setGeometry(QRect(x, y, r.width(), ch))
            y += ch + 5
            details.setGeometry(QRect(x, y, r.width(), r.height() - ch - 5))
        else:
            cw = self.cover_width(r)
            cover.setGeometry(QRect(x, y, cw, r.height()))
            x += cw + 5
            details.setGeometry(QRect(x, y, r.width() - cw - 5, r.height()))
        self.restore_splitter_state()  # only required on first call to do_layout, but ...
        cast('CoverView', cover).do_layout()


# }}}

# Drag 'n drop {{{


class DropMixin:
    files_dropped = pyqtSignal(object, object)
    remote_file_dropped = pyqtSignal(object, object)

    def __init__(self: DropMixinSelf) -> None:
        self.setAcceptDrops(True)

    def dragEnterEvent(self: DropMixinSelf, a0: QDragEnterEvent | None, /) -> None:
        assert a0 is not None
        event = a0
        md = event.mimeData()
        assert md is not None
        if dnd_has_extension(md, image_extensions() + BOOK_EXTENSIONS, allow_all_extensions=True, allow_remote=True) or dnd_has_image(md):
            event.acceptProposedAction()

    def dropEvent(self: DropMixinSelf, a0: QDropEvent | None, /) -> None:
        assert a0 is not None
        event = a0
        event.setDropAction(Qt.DropAction.CopyAction)
        md = event.mimeData()
        assert md is not None

        image_exts = set(image_extensions()) - set(tweaks['cover_drop_exclude'])
        x, y = dnd_get_image(md, image_exts)
        if x is not None:
            # We have an image, set cover
            event.accept()
            if y is None:
                # Local image
                from calibre.gui2.dialogs.book_info import BookInfo

                if isinstance(self, BookInfo):
                    self.cover.handle_image_drop(cast('QPixmap', x))
                else:
                    self.cover_view.paste_from_clipboard(cast('QPixmap', x))
                    self.update_layout()
            else:
                self.remote_file_dropped.emit(x, y)
                # We do not support setting cover *and* adding formats for
                # a remote drop, anyway, so return
                return

        # Now look for ebook files
        urls, filenames = dnd_get_files(md, BOOK_EXTENSIONS, allow_all_extensions=True, filter_exts=image_exts)
        if not urls:
            # Nothing found
            return

        if not filenames:
            # Local files
            self.files_dropped.emit(event, urls)
        else:
            # Remote files, use the first file
            self.remote_file_dropped.emit(urls[0], filenames[0])
        event.accept()

    def dragMoveEvent(self, a0: QDragMoveEvent | None, /) -> None:
        assert a0 is not None
        a0.acceptProposedAction()

    # }}}


class BookDetails(DetailsLayout, DropMixin):  # {{{
    show_book_info = pyqtSignal()
    open_containing_folder = pyqtSignal(int)
    open_data_folder = pyqtSignal(int)
    view_specific_format = pyqtSignal(int, object)
    search_requested = pyqtSignal(object, object)
    remove_specific_format = pyqtSignal(int, object)
    remove_metadata_item = pyqtSignal(int, object, object)
    save_specific_format = pyqtSignal(int, object)
    restore_specific_format = pyqtSignal(int, object)
    set_cover_from_format = pyqtSignal(int, object)
    compare_specific_format = pyqtSignal(int, object)
    copy_link = pyqtSignal(object)
    cover_changed = pyqtSignal(object, object)
    open_cover_with = pyqtSignal(object, object)
    cover_removed = pyqtSignal(object)
    view_device_book = pyqtSignal(object)
    manage_category = pyqtSignal(object, object)
    edit_identifiers = pyqtSignal()
    open_fmt_with = pyqtSignal(int, object, object)
    edit_book = pyqtSignal(int, object)
    find_in_tag_browser = pyqtSignal(object, object)

    def __init__(self, vertical: bool, parent: QWidget | None = None) -> None:
        super().__init__(vertical, parent)
        DropMixin.__init__(self)
        self.last_data = {}
        self._layout = self
        self.current_path = ''

        self.cover_view = CoverView(vertical, self)
        self.cover_view.search_internet.connect(self.search_internet)
        self.cover_view.cover_changed.connect(self.cover_changed.emit)
        self.cover_view.open_cover_with.connect(self.open_cover_with.emit)
        self.cover_view.cover_removed.connect(self.cover_removed.emit)
        self._layout.addWidget(self.cover_view)
        self.book_info = BookInfo(vertical, self)
        self._layout.addWidget(self.book_info)
        self.book_info.link_clicked.connect(self.handle_click)
        self.book_info.link_removal_requested.connect(self.remove_link)
        self.book_info.remove_format.connect(self.remove_specific_format)
        self.book_info.remove_item.connect(self.remove_metadata_item)
        self.book_info.open_fmt_with.connect(self.open_fmt_with)
        self.book_info.edit_book.connect(self.edit_book)
        self.book_info.save_format.connect(self.save_specific_format)
        self.book_info.restore_format.connect(self.restore_specific_format)
        self.book_info.set_cover_format.connect(self.set_cover_from_format)
        self.book_info.compare_format.connect(self.compare_specific_format)
        self.book_info.copy_link.connect(self.copy_link)
        self.book_info.manage_category.connect(self.manage_category)
        self.book_info.find_in_tag_browser.connect(self.find_in_tag_browser)
        self.book_info.edit_identifiers.connect(self.edit_identifiers)
        self.book_info.search_internet.connect(self.search_internet)
        self.book_info.search_requested.connect(self.search_requested)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def change_layout(self, vertical: bool) -> None:
        if vertical != self.vertical:
            super().change_layout(vertical)
            self.cover_view.change_layout(vertical)
            self.book_info.change_layout(vertical)
            self.do_layout(self.rect())

    def search_internet(self, data: InternetSearch) -> None:
        if self.last_data:
            if data.author is None:
                a = self.last_data['authors']
                assert a is not None
                url = url_for_book_search(data.where, title=cast('str', self.last_data['title']), author=a[0])  # title is always a str
            else:
                url = url_for_author_search(data.where, author=data.author)
            safe_open_url(url)

    def handle_click_from_popup(self, link: str, parent: QWidget | None = None) -> None:
        parent = parent or self
        typ = link.partition(':')[0]
        internal_data: ActionData | None = None
        if is_internal_link(link):
            internal_data = cast('ActionData | None', decode_internal_link(link))
            if internal_data is None:
                prints(f'Ignoring {typ}: link in book details that was not created by calibre', file=sys.stderr)
                return
        from calibre.gui2.ui import get_gui

        db = get_gui(fail_if_absent=True).current_db.new_api

        def search_term(field: str, val: str) -> None:
            append = ''
            mods = qapplication_or_fail().keyboardModifiers()
            if mods & Qt.KeyboardModifier.ControlModifier:
                append = 'AND' if mods & Qt.KeyboardModifier.ShiftModifier else 'OR'

            self.search_requested.emit(f'{field}:{val}' if is_boolean(field) else exact_match_search(field, val), append)

        def browse(url: str) -> None:
            if url.startswith(DATA_DIR_NAME + '/') and self.last_data.get('book_id'):
                base = get_gui(fail_if_absent=True).current_db.abspath(self.last_data['book_id'], index_is_id=True)  # ty: ignore[invalid-argument-type]
                path = os.path.join(base, url)
                qurl = QUrl.fromLocalFile(path)
            else:
                qurl = QUrl(url, QUrl.ParsingMode.TolerantMode)
            try:
                safe_open_url(qurl)
            except Exception:
                import traceback

                traceback.print_exc()

        if internal_data is None:
            browse(link)
        elif typ == 'action':
            data = internal_data
            if data.get('url') == NO_SEARCH_LINK:
                return
            dt = data['type']
            if dt == 'search':
                field = data.get('field')
                search_term(data['term'], data['value'])
            elif dt == 'cc_url':
                if data['url']:
                    browse(data['url'])
            elif dt == 'author':
                url = data['url']
                if url == 'calibre':
                    search_term('authors', data['name'])
                else:
                    browse(url)
            elif dt == 'format':
                book_id, fmt = data['book_id'], data['fmt']
                self.view_specific_format.emit(int(book_id), fmt)
            elif dt == 'identifier':
                if data['url']:
                    browse(data['url'])
            elif dt == 'path':
                self.open_containing_folder.emit(int(data['loc']))
            elif dt == 'data-path':
                self.open_data_folder.emit(int(data['loc']))
            elif dt == 'devpath':
                self.view_device_book.emit(data['loc'])
        else:
            data = internal_data
            field = data.get('field')
            # It shouldn't be possible for the field to be invalid or the
            # note not to exist, but ...
            if field and db.field_supports_notes(field):
                item_id = data['item_id']
                if item_id is not None and db.notes_for(field, item_id):
                    return self.show_notes(field, item_id, parent)

    def handle_click(self, link: str) -> None:
        self.handle_click_from_popup(link)

    def remove_link(self, field: str, item_value: str) -> None:
        from calibre.gui2.ui import get_gui

        gui = get_gui(fail_if_absent=True)
        db = gui.current_db.new_api
        db.set_link_map(field, {item_value: ''})
        m = gui.library_view._model
        current = gui.library_view.currentIndex()
        m.current_changed(current, current)
        gui.tags_view.recount()

    def show_notes(self, field: str, item_id: int, parent: QWidget | None = None) -> None:
        from calibre.gui2.dialogs.show_category_note import ShowNoteDialog
        from calibre.gui2.ui import get_gui

        ShowNoteDialog(field, item_id, get_gui(fail_if_absent=True).current_db.new_api, parent=parent or self).show()

    def mouseDoubleClickEvent(self, a0: QMouseEvent | None) -> None:
        assert a0 is not None
        a0.accept()
        self.show_book_info.emit()

    def show_data(self, data: Metadata) -> None:
        from calibre.gui2.ui import get_gui

        if getattr(data, 'book_display_info_is_from_device', False) and (gui := get_gui()) and gui.current_view is gui.library_view:
            return
        try:
            self.last_data = {'title': data.title, 'authors': data.authors, 'book_id': getattr(data, 'id', None)}
        except Exception:
            self.last_data = {}
        self.book_info.show_data(data)
        self.cover_view.show_data(data)
        self.current_path = getattr(data, 'path', '')
        self.update_layout()

    def update_layout(self) -> None:
        self.cover_view.setVisible(gprefs['bd_show_cover'])
        self._layout.do_layout(self.rect())
        self.cover_view.update_tooltip(self.current_path)

    def reset_info(self) -> None:
        self.show_data(Metadata(_('Unknown')))


if TYPE_CHECKING:
    DropMixinSelf = BookDetails | DialogBookInfo

# }}}


def find_tests() -> unittest.TestSuite:
    import unittest
    from unittest.mock import Mock, patch

    from calibre.ebooks.metadata.book.render import action, notes_action, search_action
    from calibre.utils.serialize import json_dumps
    from polyglot.binary import as_hex_unicode

    class TestBookDetailsLinks(unittest.TestCase):
        def forged_links(self) -> tuple[str, ...]:
            payload = as_hex_unicode(json_dumps({'type': 'search', 'term': 'template', 'value': 'python:evil'}))
            genuine = search_action('tags', 'x')
            signature = genuine.rpartition(':')[-1]
            return (
                f'action:{payload}',
                f'action:{payload}:',
                f'action:{payload}:{signature}',
                f'action:{payload}:\xe9\ud800',
                f'action:{payload}\ud800:{signature}',
                f'notes:{payload}:{signature}',
                f'ACTION:{payload}',
                genuine.replace('action:', 'notes:'),
                genuine[:-1],
                'action:',
                'notes:not hex',
            )

        def test_book_details_link_signing(self) -> None:
            for link in (search_action('tags', 'a:b \xe9'), action('format', book_id=1, fmt='EPUB'), notes_action(field='tags', item_id=1)):
                # links from the text browser make a round trip via QUrl
                self.assertEqual(QUrl(link).toString(NO_URL_FORMATTING), link)
                self.assertTrue(is_internal_link(link))
                self.assertIsNotNone(decode_internal_link(link))
            self.assertEqual(decode_internal_link(search_action('tags', 'a:b \xe9')), {'type': 'search', 'term': 'tags', 'value': 'a:b \xe9'})
            for link in self.forged_links():
                with self.subTest(link=link):
                    self.assertTrue(is_internal_link(link))
                    self.assertIsNone(decode_internal_link(link))
            self.assertFalse(is_internal_link('https://example.com'))

            # Forged links that are actually present in the metadata of a book
            forged = self.forged_links()[0]
            mi = Metadata('title', ['author'])
            mi.comments = f'<p><a href="{forged}">x</a></p>'
            mi.link_maps = {'authors': {'author': forged}}
            table, comments = mi_to_html(mi, field_list=[('authors', True), ('comments', True)], default_author_link='search-calibre', for_qt=True)
            links = re.findall(r'href="([^"]+)"', table + ''.join(comments))
            self.assertEqual([decode_internal_link(x) is not None for x in links], [True, False, False])

        def test_book_details_forged_link_click(self) -> None:
            panel = Mock(last_data={})
            app = Mock()
            app.keyboardModifiers.return_value = Qt.KeyboardModifier.NoModifier

            def click(link: str) -> None:
                BookDetails.handle_click_from_popup(panel, link)

            with (
                patch('calibre.gui2.ui.get_gui'),
                patch(f'{__name__}.qapplication_or_fail', return_value=app),
                patch(f'{__name__}.safe_open_url') as open_url,
                patch(f'{__name__}.prints'),
            ):
                for link in self.forged_links():
                    with self.subTest(link=link):
                        click(link)
                        self.assertFalse(panel.mock_calls)
                        open_url.assert_not_called()
                click(search_action('tags', 'x'))
                panel.search_requested.emit.assert_called_once_with('tags:"=x"', '')
                click(notes_action(field='tags', value='x', item_id=3))
                panel.show_notes.assert_called_once_with('tags', 3, panel)
                click('https://example.com')
                open_url.assert_called_once_with(QUrl('https://example.com'))

        def test_book_details_forged_link_menu(self) -> None:
            def menu_data(link: str) -> tuple[bool, bool, bool]:
                view = Mock()
                view.anchorAt.return_value = link
                with (
                    patch('calibre.gui2.ui.get_gui'),
                    patch(f'{__name__}.QMenu') as menu,
                    patch(f'{__name__}.QIcon'),
                    patch(f'{__name__}.create_copy_links'),
                    patch(f'{__name__}.create_search_internet_menu') as sim,
                    patch(f'{__name__}.add_item_specific_entries', return_value=False) as item,
                    patch(f'{__name__}.add_notes_context_menu_actions') as notes,
                    patch(f'{__name__}.add_link_submenu') as external,
                ):
                    menu.return_value.actions.return_value = sim.return_value.actions.return_value = ()
                    details_context_menu_event(view, Mock(), Mock())
                return item.called, notes.called, external.called

            for link in self.forged_links():
                with self.subTest(link=link):
                    self.assertEqual(menu_data(link), (False, False, False))
            self.assertEqual(menu_data(search_action('tags', 'x')), (True, False, False))
            self.assertEqual(menu_data(notes_action(field='tags', value='x', item_id=3)), (False, True, False))
            self.assertEqual(menu_data('https://example.com'), (False, False, True))

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestBookDetailsLinks)
