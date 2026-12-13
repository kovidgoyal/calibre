#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

from typing import TYPE_CHECKING

from lxml import etree
from lxml.etree import tostring
from qt.core import QCheckBox, QComboBox, QFont, QHBoxLayout, QIcon, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget, pyqtSignal

from calibre import prepare_string_for_xml
from calibre.gui2 import error_dialog
from calibre.gui2.tweak_book import current_container, editors, tprefs
from calibre.gui2.tweak_book.search import InvalidRegex, get_search_regex, initialize_search_request
from calibre.gui2.widgets import BusyCursor
from calibre.gui2.widgets2 import HistoryComboBox
from calibre.startup import connect_lambda
from calibre.utils.icu import utf16_length
from calibre.utils.localization import _
from polyglot.builtins import error_message

if TYPE_CHECKING:
    import unittest
    from collections.abc import Callable, Iterable, Sequence

    from calibre.gui2.dialogs.message_box import MessageBox
    from calibre.gui2.tweak_book import EditorType
    from calibre.gui2.tweak_book.editor.text import RegexPattern
    from calibre.gui2.tweak_book.search import SearchableNames, SearchState

# UI {{{


class ModeBox(QComboBox):
    def __init__(self, parent: QWidget | None) -> None:
        QComboBox.__init__(self, parent)
        self.addItems([_('Normal'), _('Regex')])
        self.setToolTip(
            '<style>dd {margin-bottom: 1.5ex}</style>'
            + _(
                '''Select how the search expression is interpreted
            <dl>
            <dt><b>Normal</b></dt>
            <dd>The search expression is treated as normal text, calibre will look for the exact text.</dd>
            <dt><b>Regex</b></dt>
            <dd>The search expression is interpreted as a regular expression. See the User Manual for more help on using regular expressions.</dd>
            </dl>'''
            )
        )

    @property
    def mode(self) -> str:
        return ('normal', 'regex')[self.currentIndex()]

    @mode.setter
    def mode(self, val: str) -> None:
        self.setCurrentIndex({'regex': 1}.get(val, 0))


class WhereBox(QComboBox):
    def __init__(self, parent: QWidget | None, emphasize: bool = False) -> None:
        QComboBox.__init__(self)
        self.addItems([_('Current file'), _('All text files'), _('Selected files'), _('Open files')])
        self.setToolTip(
            '<style>dd {margin-bottom: 1.5ex}</style>'
            + _(
                '''
            Where to search/replace:
            <dl>
            <dt><b>Current file</b></dt>
            <dd>Search only inside the currently opened file</dd>
            <dt><b>All text files</b></dt>
            <dd>Search in all text (HTML) files</dd>
            <dt><b>Selected files</b></dt>
            <dd>Search in the files currently selected in the File browser</dd>
            <dt><b>Open files</b></dt>
            <dd>Search in the files currently open in the editor</dd>
            </dl>'''
            )
        )
        self.emphasize = emphasize
        self.ofont = QFont(self.font())
        if emphasize:
            f = self.emph_font = QFont(self.ofont)
            f.setBold(True), f.setItalic(True)
            self.setFont(f)

    @property
    def where(self) -> str:
        wm = {0: 'current', 1: 'text', 2: 'selected', 3: 'open'}
        return wm[self.currentIndex()]

    @where.setter
    def where(self, val: str) -> None:
        wm = {0: 'current', 1: 'text', 2: 'selected', 3: 'open'}
        self.setCurrentIndex({v: k for k, v in wm.items()}[val])

    def showPopup(self) -> None:
        # We do it like this so that the popup uses a normal font
        if self.emphasize:
            self.setFont(self.ofont)
        QComboBox.showPopup(self)

    def hidePopup(self) -> None:
        if self.emphasize:
            self.setFont(self.emph_font)
        QComboBox.hidePopup(self)


class TextSearch(QWidget):
    find_text = pyqtSignal(object)

    def __init__(self, ui: QWidget | None) -> None:
        QWidget.__init__(self, ui)
        self.l = l = QVBoxLayout(self)
        self.la = la = QLabel(_('&Find:'))
        self.find_widget = ft = HistoryComboBox(self)
        ft.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        ft.initialize('tweak_book_text_search_history')
        la.setBuddy(ft)
        ft.textActivated.connect(self.search_activated)
        self.h = h = QHBoxLayout()
        h.addWidget(la), h.addWidget(ft), l.addLayout(h)

        self.h2 = h = QHBoxLayout()
        l.addLayout(h)

        self.mode = m = ModeBox(self)
        h.addWidget(m)
        self.where_box = wb = WhereBox(self)
        h.addWidget(wb)
        self.next_button = b = QToolButton(self)
        b.setIcon(QIcon.ic('arrow-down.png')), b.setText(_('&Next'))
        b.setToolTip(_('Find next match'))
        h.addWidget(b)
        connect_lambda(b.clicked, self, lambda self: self.do_search())
        self.prev_button = b = QToolButton(self)
        b.setIcon(QIcon.ic('arrow-up.png')), b.setText(_('&Previous'))
        b.setToolTip(_('Find previous match'))
        h.addWidget(b)
        connect_lambda(b.clicked, self, lambda self: self.do_search('up'))

        self.h3 = h = QHBoxLayout()
        l.addLayout(h)
        self.cs = cs = QCheckBox(_('&Case sensitive'))
        h.addWidget(cs)
        self.da = da = QCheckBox(_('&Dot all'))
        da.setToolTip('<p>' + _("Make the '.' special character match any character at all, including a newline"))
        h.addWidget(da)

        state = tprefs.get('text_search_widget_state')
        self.state = state or {}

    @property
    def state(self) -> SearchState:
        return {
            'mode': self.mode.mode,
            'where': self.where_box.where,
            'case_sensitive': self.cs.isChecked(),
            'dot_all': self.da.isChecked(),
        }

    @state.setter
    def state(self, val: SearchState) -> None:
        self.mode.mode = val.get('mode', 'normal')
        self.where_box.where = val.get('where', 'current')
        self.cs.setChecked(bool(val.get('case_sensitive')))
        self.da.setChecked(bool(val.get('dot_all', True)))

    def save_state(self) -> None:
        tprefs['text_search_widget_state'] = self.state

    def do_search(self, direction: str = 'down') -> None:
        state = self.state
        state['find'] = self.find_widget.text()
        state['direction'] = direction
        self.find_text.emit(state)

    def search_activated(self) -> None:
        self.do_search()


# }}}


def file_matches_pattern(fname: str, pat: RegexPattern) -> bool:
    root = current_container().parsed(fname)
    if isinstance(root, etree._Element):
        raw = tostring(root, method='text', encoding='unicode', with_tail=True)
    else:
        raw = current_container().raw_data(fname)
        assert isinstance(raw, str)
    return pat.search(raw) is not None


def run_text_search(
    search: SearchState,
    current_editor: EditorType | None,
    current_editor_name: str | None,
    searchable_names: SearchableNames,
    gui_parent: QWidget | None,
    show_editor: Callable[[str], object],
    edit_file: Callable[[str, str | None], object],
) -> bool | int | MessageBox:
    try:
        pat = get_search_regex(search)
    except InvalidRegex as e:
        return error_dialog(
            gui_parent,
            _('Invalid regex'),
            '<p>' + _('The regular expression you entered is invalid: <pre>{0}</pre>With error: {1}').format(prepare_string_for_xml(e.regex), error_message(e)),
            show=True,
        )
    editor, where, files, do_all, marked = initialize_search_request(search, 'count', current_editor, current_editor_name, searchable_names)
    with BusyCursor():
        if editor is not None and editor.has_line_numbers:  # only text editors can be searched for text
            if editor.find_text(pat):
                return True
            if not files and editor.find_text(pat, wrap=True):
                return True
        for fname, syntax in files.items():
            ed = editors.get(fname, None)
            if ed is not None:
                if ed.find_text(pat, complete=True):
                    show_editor(fname)
                    return True
            elif file_matches_pattern(fname, pat):
                edit_file(fname, syntax)
                if editors[fname].find_text(pat, complete=True):
                    return True

    msg = '<p>' + _('No matches were found for %s') % ('<pre style="font-style:italic">' + prepare_string_for_xml(search['find']) + '</pre>')
    return error_dialog(gui_parent, _('Not found'), msg, show=True)


def text_chunks_in_block(text: str, position: int, boundaries: Iterable[tuple[int, bool]], in_text: bool) -> tuple[list[tuple[str, int]], bool]:
    """
    Return the chunks of text that are outside markup in the block of text
    starting at the Qt position, position. boundaries are the offsets into
    text (in Python characters) of the start/end of markup, with a flag that
    is True for starts. The returned chunk positions are in UTF-16 code units,
    as used by Qt. Also returns whether the end of the block is in text.
    """
    ans: list[tuple[str, int]] = []
    prev = 0
    has_boundaries = False
    for offset, is_start in boundaries:
        has_boundaries = True
        if in_text and offset > prev:
            ans.append((text[prev:offset], position + utf16_length(text[:prev])))
        in_text = not is_start
        prev = offset + 1
    if in_text and (not has_boundaries or prev < len(text)):
        ans.append((text[prev:] + '\n', position + utf16_length(text[:prev])))
    return ans, in_text


def clip_chunk(text: str, start: int, cstart: int, cend: int) -> tuple[str, int] | None:
    """
    Clip the chunk of text at the Qt position start to the range
    cstart to cend (inclusive). All positions are in UTF-16 code units.
    Returns None if the chunk is entirely outside the range.
    """
    from calibre.utils.grammar.document import Utf16Map

    after = start + utf16_length(text)
    if start > cend or cstart >= after:
        return None
    um = Utf16Map(text)
    extra = after - (cend + 1)
    if extra > 0:
        text = text[: um.from_utf16(after - extra - start)]
    extra = cstart - start
    if extra > 0:
        text = text[um.from_utf16(extra) :]
        start = cstart
    return text, start


def find_text_in_chunks(pat: RegexPattern, chunks: Sequence[tuple[str, int]]) -> tuple[int, int]:
    text = ''.join(x[0] for x in chunks)
    m = pat.search(text)
    if m is None:
        return -1, -1
    start, after = m.span()

    def contains(clen: int, pt: int) -> bool:
        return offset <= pt < offset + clen

    offset = 0
    start_pos = end_pos = None

    for chunk, chunk_start in chunks:
        clen = len(chunk)
        if offset + clen < start:
            offset += clen
            continue  # this chunk ends before start
        if start_pos is None:
            if contains(clen, start):
                start_pos = chunk_start + utf16_length(chunk[: start - offset])
        if start_pos is not None:
            if contains(clen, after - 1):
                end_pos = chunk_start + utf16_length(chunk[: after - offset])
                return start_pos, end_pos
        offset += clen
        if offset > after:
            break  # the next chunk starts after end
    return -1, -1


def find_tests() -> unittest.TestSuite:
    import unittest

    import regex

    class TestTextSearch(unittest.TestCase):
        def find(self, html: str, query: str) -> str:
            # Tag boundaries are the offsets of < and > in html
            boundaries = [(i, ch == '<') for i, ch in enumerate(html) if ch in '<>']
            chunks, in_text = text_chunks_in_block(html, 0, boundaries, True)
            start, end = find_text_in_chunks(regex.compile(query), chunks)
            # Positions are in UTF-16 code units
            return html.encode('utf-16-le')[start * 2 : end * 2].decode('utf-16-le')

        def test_find_text_in_chunks_with_non_bmp_chars(self) -> None:
            self.assertEqual(self.find('<p>\U0001f642XabcDEF</p>', 'abc'), 'abc')
            self.assertEqual(self.find('<p>\U0001f642Xabc</p>', 'abc'), 'abc')
            self.assertEqual(self.find('<p>\U0001f642X</p><i>a\U0001f642b</i>c', 'a\U0001f642bc'), 'a\U0001f642b</i>c')

        def test_clip_chunk_with_non_bmp_chars(self) -> None:
            text = 'a\U0001f642bc'
            self.assertEqual(clip_chunk(text, 10, 13, 13), ('b', 13))
            self.assertEqual(clip_chunk(text, 10, 11, 14), ('\U0001f642bc', 11))
            self.assertEqual(clip_chunk(text, 10, 0, 12), ('a\U0001f642', 10))
            self.assertIsNone(clip_chunk(text, 10, 15, 20))
            self.assertIsNone(clip_chunk(text, 10, 0, 9))

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestTextSearch)
