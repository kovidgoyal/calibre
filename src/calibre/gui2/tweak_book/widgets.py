#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import os
import re
import textwrap
import unicodedata
from collections import OrderedDict
from math import ceil
from typing import TYPE_CHECKING, cast, overload

from lxml import etree
from qt.core import (
    QAbstractItemView,
    QAbstractListModel,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QEvent,
    QFormLayout,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHelpEvent,
    QIcon,
    QInputDialog,
    QItemSelectionModel,
    QKeyEvent,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QModelIndex,
    QPainter,
    QPalette,
    QPixmap,
    QPlainTextEdit,
    QPoint,
    QPushButton,
    QRect,
    QSize,
    QSizePolicy,
    QSplitter,
    QStaticText,
    QStyle,
    QStyledItemDelegate,
    Qt,
    QTextCursor,
    QTextDocument,
    QTextOption,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre import human_readable, prepare_string_for_xml
from calibre.constants import iswindows
from calibre.ebooks.oeb.polish.cover import get_raster_cover_name
from calibre.ebooks.oeb.polish.toc import ensure_container_has_nav, get_guide_landmarks, get_nav_landmarks, set_landmarks
from calibre.ebooks.oeb.polish.upgrade import guide_epubtype_map
from calibre.ebooks.oeb.polish.utils import guess_type, lead_text
from calibre.gui2 import choose_files, choose_images, choose_save_file, error_dialog, info_dialog, qapplication_or_fail
from calibre.gui2.complete2 import EditWithComplete
from calibre.gui2.tweak_book import current_container, tprefs
from calibre.gui2.widgets2 import PARAGRAPH_SEPARATOR, HistoryComboBox, to_plain_text
from calibre.gui2.widgets2 import Dialog as BaseDialog
from calibre.startup import connect_lambda
from calibre.utils.icu import numeric_sort_key, primary_contains, primary_sort_key, sort_key
from calibre.utils.localization import _
from calibre.utils.matcher import DEFAULT_LEVEL1, DEFAULT_LEVEL2, DEFAULT_LEVEL3, Matcher, get_char

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator, Mapping, Sequence

    from qt.core import QContextMenuEvent, QMimeData, QMouseEvent, QObject, QPaintEvent, QStyleOptionViewItem

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.ebooks.oeb.polish.toc import NavEntry

    class FilterableNamesView[M: (NamesModel, AnchorsModel)](QListView):
        "The list view created by create_filterable_names_list()"

        def model(self) -> M: ...
        def selectionModel(self) -> QItemSelectionModel: ...


ROOT = QModelIndex()


class Dialog(BaseDialog):
    def __init__(self, title: str, name: str, parent: QWidget | None = None) -> None:
        BaseDialog.__init__(self, title, name, parent=parent, prefs=tprefs)


class InsertTag(Dialog):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, _('Choose tag name'), 'insert-tag', parent=parent)

    def setup_ui(self) -> None:
        from calibre.ebooks.constants import html5_tags

        self.l = l = QVBoxLayout(self)
        self.setLayout(l)

        self.la = la = QLabel(_('Specify the name of the &tag to insert:'))
        l.addWidget(la)

        self.tag_input = ti = EditWithComplete(self)
        ti.set_separator(None)
        ti.all_items = html5_tags | frozenset(tprefs['insert_tag_mru'])
        la.setBuddy(ti)
        l.addWidget(ti)
        l.addWidget(self.bb)
        ti.setFocus(Qt.FocusReason.OtherFocusReason)

    @property
    def tag(self) -> str:
        return str(self.tag_input.text()).strip()

    @classmethod
    def test(cls) -> None:
        d = cls()
        if d.exec() == QDialog.DialogCode.Accepted:
            print(d.tag)


# }}}


class ManageTagList(Dialog):  # {{{
    _tag_re = re.compile(r'[a-zA-Z0-9:-]+')

    def __init__(self, parent: QWidget | None = None) -> None:
        self._entries: list[str] = list(tprefs['insert_tag_mru'])
        self._collapsed_tags = set(tprefs.get('manage_tag_list_collapsed_tags', []))
        Dialog.__init__(self, _('Manage tag list'), 'manage-insert-tag-listx', parent=parent)

    def open_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        expand_action = menu.addAction('Expand All')
        assert expand_action is not None
        expand_action.triggered.connect(self.tree.expandAll)
        collapse_action = menu.addAction('Collapse All')
        assert collapse_action is not None
        collapse_action.triggered.connect(self.tree.collapseAll)
        tree_vp = self.tree.viewport()
        assert tree_vp is not None
        menu.exec(tree_vp.mapToGlobal(position))

    def sizeHint(self) -> QSize:
        return QSize(400, 500)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)

        self.tree = t = QTreeWidget(self)
        t.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        t.customContextMenuRequested.connect(self.open_menu)
        t.setHeaderHidden(True)
        t.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        l.addWidget(t)

        bh = QHBoxLayout()
        self.add_button = ab = QPushButton(QIcon.ic('plus.png'), _('&Add'))
        ab.clicked.connect(self._add_entry)
        bh.addWidget(ab)

        self.edit_button = eb = QPushButton(QIcon.ic('modified.png'), _('&Edit'))
        eb.clicked.connect(self._edit_entry)
        bh.addWidget(eb)

        self.remove_button = rb = QPushButton(QIcon.ic('minus.png'), _('&Remove'))
        rb.clicked.connect(self._remove_entry)
        bh.addWidget(rb)

        bh.addStretch()
        l.addLayout(bh)
        l.addWidget(self.bb)

        t.itemSelectionChanged.connect(self._update_button_states)
        self._populate_tree()
        self._update_button_states()

    def _tag_name(self, entry: str) -> str:
        m = self._tag_re.match(entry)
        return m.group() if m else entry

    def _populate_tree(self) -> None:
        self._save_expanded_state()
        self.tree.clear()
        groups = {}
        for entry in self._entries:
            tag_name = self._tag_name(entry)
            groups.setdefault(tag_name, []).append(entry)
        for tag_name in sorted(groups, key=primary_sort_key):
            parent_item = QTreeWidgetItem([tag_name])
            parent_item.setFlags(parent_item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            for entry in sorted(groups[tag_name], key=primary_sort_key):
                child = QTreeWidgetItem([entry])
                child.setData(0, Qt.ItemDataRole.UserRole, entry)
                parent_item.addChild(child)
            self.tree.addTopLevelItem(parent_item)
            parent_item.setExpanded(tag_name not in self._collapsed_tags)
        self._update_button_states()

    def _current_entry(self) -> str | None:
        item = self.tree.currentItem()
        if item is None:
            return None
        return item.data(0, Qt.ItemDataRole.UserRole)

    def _update_button_states(self) -> None:
        has_entry = self._current_entry() is not None
        self.edit_button.setEnabled(has_entry)
        self.remove_button.setEnabled(has_entry)

    def _add_entry(self) -> None:
        name, ok = QInputDialog.getText(self, _('Add tag'), _('Enter the tag to add (may include attributes, for example: div class="chapter"):'))
        if ok:
            name = name.strip()
            if not name:
                return
            if name in self._entries:
                error_dialog(self, _('Already exists'), _('The entry {!r} already exists in the list.').format(name), show=True)
                return
            self._entries.insert(0, name)
            self._populate_tree()

    def _edit_entry(self) -> None:
        old_entry = self._current_entry()
        if old_entry is None:
            return
        name, ok = QInputDialog.getText(self, _('Edit tag'), _('Edit the tag:'), text=old_entry)
        if ok:
            name = name.strip()
            if not name or name == old_entry:
                return
            if name in self._entries:
                error_dialog(self, _('Already exists'), _('The entry {!r} already exists in the list.').format(name), show=True)
                return
            idx = self._entries.index(old_entry)
            self._entries[idx] = name
            self._populate_tree()

    def _remove_entry(self) -> None:
        entry = self._current_entry()
        if entry is None:
            return
        try:
            self._entries.remove(entry)
        except ValueError:
            pass
        self._populate_tree()

    def _save_expanded_state(self) -> None:
        root = self.tree.invisibleRootItem()
        assert root is not None
        for i in range(root.childCount()):
            item = root.child(i)
            assert item is not None
            if item.isExpanded():
                self._collapsed_tags.discard(item.text(0))
            else:
                self._collapsed_tags.add(item.text(0))
        tprefs['manage_tag_list_collapsed_tags'] = list(self._collapsed_tags)

    def accept(self) -> None:
        self._save_expanded_state()
        tprefs['insert_tag_mru'] = self._entries
        super().accept()

    def reject(self) -> None:
        self._save_expanded_state()
        super().reject()


# }}}


class RationalizeFolders(Dialog):  # {{{
    TYPE_MAP = (
        ('text', _('Text (HTML) files')),
        ('style', _('Style (CSS) files')),
        ('image', _('Images')),
        ('font', _('Fonts')),
        ('audio', _('Audio')),
        ('video', _('Video')),
        ('opf', _('OPF file (metadata)')),
        ('toc', _('Table of contents file (NCX)')),
    )

    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, _('Arrange in folders'), 'rationalize-folders', parent=parent)

    def setup_ui(self) -> None:
        self.l = l = QGridLayout()
        self.setLayout(l)

        self.la = la = QLabel(
            _('Arrange the files in this book into sub-folders based on their types. If you leave a folder blank, the files will be placed in the root.')
        )
        la.setWordWrap(True)
        l.addWidget(la, 0, 0, 1, -1)

        folders = tprefs['folders_for_types']
        for i, (typ, text) in enumerate(self.TYPE_MAP):
            la = QLabel('&' + text)
            setattr(self, f'{typ}_label', la)
            le = QLineEdit(self)
            setattr(self, f'{typ}_folder', le)
            val = folders.get(typ, '')
            if val and not val.endswith('/'):
                val += '/'
            le.setText(val)
            la.setBuddy(le)
            l.addWidget(la, i + 1, 0)
            l.addWidget(le, i + 1, 1)
        self.la2 = la = QLabel(_('Note that this will only arrange files inside the book, it will not affect how they are displayed in the File browser'))
        la.setWordWrap(True)
        l.addWidget(la, i + 2, 0, 1, -1)
        l.addWidget(self.bb, i + 3, 0, 1, -1)

    @property
    def folder_map(self) -> dict[str, str]:
        ans = {}
        for typ, x in self.TYPE_MAP:
            val = str(getattr(self, f'{typ}_folder').text()).strip().strip('/')
            ans[typ] = val
        return ans

    def accept(self) -> None:
        tprefs['folders_for_types'] = self.folder_map
        return Dialog.accept(self)


# }}}


class MultiSplit(Dialog):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, _('Specify locations to split at'), 'multisplit-xpath', parent=parent)

    def setup_ui(self) -> None:
        from calibre.gui2.convert.xpath_wizard import XPathEdit

        self.l = l = QVBoxLayout(self)
        self.setLayout(l)

        self.la = la = QLabel(
            _('Specify the locations to split at, using an XPath expression (click the wizard button for help with generating XPath expressions).')
        )
        la.setWordWrap(True)
        l.addWidget(la)

        self._xpath = xp = XPathEdit(self)
        xp.set_msg(_('&XPath expression:'))
        xp.setObjectName('editor-multisplit-xpath-edit')
        l.addWidget(xp)
        l.addWidget(self.bb)

    def accept(self) -> None:
        if not self._xpath.check():
            error_dialog(self, _('Invalid XPath expression'), _('The XPath expression %s is invalid.') % self.xpath)
            return
        return Dialog.accept(self)

    @property
    def xpath(self) -> str:
        return self._xpath.xpath


# }}}


class ImportForeign(Dialog):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        Dialog.__init__(self, _('Choose file to import'), 'import-foreign', parent=parent)

    def sizeHint(self) -> QSize:
        ans = Dialog.sizeHint(self)
        ans.setWidth(ans.width() + 200)
        return ans

    def setup_ui(self) -> None:
        self.l = l = QFormLayout(self)
        l.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.setLayout(l)

        la = self.la = QLabel(
            _(
                'You can import an HTML or DOCX file directly as an EPUB and edit it. The EPUB'
                ' will be generated with minimal changes from the source, unlike doing a full'
                ' conversion in calibre.'
            )
        )
        la.setWordWrap(True)
        l.addRow(la)

        self.h1 = h1 = QHBoxLayout()
        self.src = src = QLineEdit(self)
        src.setPlaceholderText(_('Choose the file to import'))
        h1.addWidget(src)
        self.b1 = b = QToolButton(self)
        b.setIcon(QIcon.ic('document_open.png'))
        b.setText(_('Choose file'))
        h1.addWidget(b)
        l.addRow(_('Source file:'), h1)
        b.clicked.connect(self.choose_source)
        b.setFocus(Qt.FocusReason.OtherFocusReason)

        self.h2 = h1 = QHBoxLayout()
        self.dest = src = QLineEdit(self)
        src.setPlaceholderText(_('Choose the location for the newly created EPUB'))
        h1.addWidget(src)
        self.b2 = b = QToolButton(self)
        b.setIcon(QIcon.ic('document_open.png'))
        b.setText(_('Choose file'))
        h1.addWidget(b)
        l.addRow(_('Destination file:'), h1)
        b.clicked.connect(self.choose_destination)

        l.addRow(self.bb)

    def choose_source(self) -> None:
        from calibre.ebooks.oeb.polish.import_book import IMPORTABLE

        path = choose_files(
            self,
            'edit-book-choose-file-to-import',
            _('Choose file'),
            filters=[(_('Importable files'), list(IMPORTABLE))],
            select_only_single_file=True,
        )
        if path:
            self.set_src(path[0])

    def set_src(self, path: str) -> None:
        self.src.setText(path)
        self.dest.setText(self.data[1])

    def choose_destination(self) -> None:
        path = choose_save_file(
            self,
            'edit-book-destination-for-generated-epub',
            _('Choose destination'),
            filters=[(_('EPUB files'), ['epub'])],
            all_files=False,
        )
        if path:
            if not path.lower().endswith('.epub'):
                path += '.epub'
            self.dest.setText(path)

    def accept(self) -> None:
        if not str(self.src.text()):
            error_dialog(self, _('Need document'), _('You must specify the source file that will be imported.'), show=True)
            return
        Dialog.accept(self)

    @property
    def data(self) -> tuple[str, str]:
        src = str(self.src.text()).strip()
        dest = str(self.dest.text()).strip()
        if not dest:
            dest = src.rpartition('.')[0] + '.epub'
        return src, dest


# }}}

# Quick Open {{{


def make_highlighted_text(emph: str, text: str, positions: Iterable[int]) -> str:
    positions = sorted(set(positions) - {-1})
    if positions:
        parts = []
        pos = 0
        for p in positions:
            ch = get_char(text, p)
            parts.append(prepare_string_for_xml(text[pos:p]))
            parts.append(f'<span style="{emph}">{prepare_string_for_xml(ch)}</span>')
            pos = p + len(ch)
        parts.append(prepare_string_for_xml(text[pos:]))
        return ''.join(parts)
    return text


def emphasis_style() -> str:
    pal = qapplication_or_fail().palette()
    return f'color: {pal.color(QPalette.ColorRole.Link).name()}; font-weight: bold'


class Results(QWidget):
    MARGIN = 4

    item_selected = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent=parent)

        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.results: tuple[tuple[QStaticText, QStaticText, str], ...] = ()
        self.current_result = -1
        self.max_result = -1
        self.mouse_hover_result = -1
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.text_option = to = QTextOption()
        to.setWrapMode(QTextOption.WrapMode.NoWrap)
        self.divider = QStaticText('\xa0→ \xa0')
        self.divider.setTextFormat(Qt.TextFormat.PlainText)

    def item_from_y(self, y: int) -> int | None:
        if not self.results:
            return
        delta = self.results[0][0].size().height() + self.MARGIN
        maxy = self.height()
        pos = 0
        for i, r in enumerate(self.results):
            bottom = pos + delta
            if pos <= y < bottom:
                return i
                break
            pos = bottom
            if pos > min(y, maxy):
                break
        return -1

    def mouseMoveEvent(self, a0: QMouseEvent | None) -> None:
        assert a0 is not None
        y = a0.pos().y()
        prev = self.mouse_hover_result
        self.mouse_hover_result = self.item_from_y(y)
        if prev != self.mouse_hover_result:
            self.update()

    def mousePressEvent(self, a0: QMouseEvent | None) -> None:
        assert a0 is not None
        if a0.button() == 1:
            i = self.item_from_y(a0.pos().y())
            if i != -1:
                a0.accept()
                self.current_result = i
                self.update()
                self.item_selected.emit()
                return
        return QWidget.mousePressEvent(self, a0)

    def change_current(self, delta: int = 1) -> None:
        if not self.results:
            return
        nc = self.current_result + delta
        if 0 <= nc <= self.max_result:
            self.current_result = nc
            self.update()

    def __call__(self, results: Mapping[str, Sequence[int]]) -> None:
        if results:
            self.current_result = 0
            prefixes = [QStaticText(f'<b>{os.path.basename(x)}</b>') for x in results]
            [(p.setTextFormat(Qt.TextFormat.RichText), p.setTextOption(self.text_option)) for p in prefixes]
            self.maxwidth = max(ceil(x.size().width()) for x in prefixes)
            self.results = tuple((prefix, self.make_text(text, positions), text) for prefix, (text, positions) in zip(prefixes, results.items()))
        else:
            self.results = ()
            self.current_result = -1
        self.max_result = min(10, len(self.results) - 1)
        self.mouse_hover_result = -1
        self.update()

    def make_text(self, text: str, positions: Iterable[int]) -> QStaticText:
        ans = QStaticText(make_highlighted_text(emphasis_style(), text, positions))
        ans.setTextOption(self.text_option)
        ans.setTextFormat(Qt.TextFormat.RichText)
        return ans

    def paintEvent(self, a0: QPaintEvent | None) -> None:
        assert a0 is not None
        offset = QPoint(0, 0)
        p = QPainter(self)
        p.setClipRect(a0.rect())
        bottom = self.rect().bottom()

        if self.results:
            for i, (prefix, full, text) in enumerate(self.results):
                size = prefix.size()
                if offset.y() + size.height() > bottom:
                    break
                self.max_result = i
                offset.setX(0)
                if i in (self.current_result, self.mouse_hover_result):
                    p.save()
                    if i != self.current_result:
                        p.setPen(Qt.PenStyle.DotLine)
                    p.drawLine(offset, QPoint(self.width(), offset.y()))
                    p.restore()
                offset.setY(offset.y() + self.MARGIN // 2)
                p.drawStaticText(offset, prefix)
                offset.setX(self.maxwidth + 5)
                p.drawStaticText(offset, self.divider)
                offset.setX(offset.x() + ceil(self.divider.size().width()))
                p.drawStaticText(offset, full)
                offset.setY(int(offset.y() + size.height() + self.MARGIN // 2))
                if i in (self.current_result, self.mouse_hover_result):
                    offset.setX(0)
                    p.save()
                    if i != self.current_result:
                        p.setPen(Qt.PenStyle.DotLine)
                    p.drawLine(offset, QPoint(self.width(), offset.y()))
                    p.restore()
        else:
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, _('No results found'))

        p.end()

    @property
    def selected_result(self) -> str | None:
        try:
            return self.results[self.current_result][-1]
        except IndexError:
            pass


class QuickOpen(Dialog):
    def __init__(
        self,
        items: Iterable[str],
        parent: QWidget | None = None,
        title: str | None = None,
        name: str = 'quick-open',
        level1: str = DEFAULT_LEVEL1,
        level2: str = DEFAULT_LEVEL2,
        level3: str = DEFAULT_LEVEL3,
        help_text: str | None = None,
    ) -> None:
        self.matcher = Matcher(items, level1=level1, level2=level2, level3=level3)
        self.matches: tuple[str, ...] = ()
        self.selected_result: str | None = None
        self.help_text = help_text or self.default_help_text()
        Dialog.__init__(self, title or _('Choose file to edit'), name, parent=parent)

    def sizeHint(self) -> QSize:
        ans = Dialog.sizeHint(self)
        ans.setWidth(800)
        ans.setHeight(max(600, ans.height()))
        return ans

    def default_help_text(self) -> str:
        example = '<pre>{0}i{1}mages/{0}c{1}hapter1/{0}s{1}cene{0}3{1}.jpg</pre>'.format(f'<span style="{emphasis_style()}">', '</span>')
        chars = f'<pre style="{emphasis_style()}">ics3</pre>'

        return _('''<p>Quickly choose a file by typing in just a few characters from the file name into the field above.
        For example, if want to choose the file:
        {example}
        Simply type in the characters:
        {chars}
        and press Enter.''').format(example=example, chars=chars)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.setLayout(l)

        self.text = t = QLineEdit(self)
        t.textEdited.connect(self.update_matches)
        t.setClearButtonEnabled(True)
        t.setPlaceholderText(_('Search'))
        l.addWidget(t, alignment=Qt.AlignmentFlag.AlignTop)

        self.help_label = hl = QLabel(self.help_text)
        (
            hl.setContentsMargins(50, 50, 50, 50),
            hl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignHCenter),
        )
        l.addWidget(hl)
        self.results = Results(self)
        self.results.setVisible(False)
        self.results.item_selected.connect(self.accept)
        l.addWidget(self.results)

        l.addWidget(self.bb, alignment=Qt.AlignmentFlag.AlignBottom)

    def update_matches(self, text: str) -> None:
        text = str(text).strip()
        self.help_label.setVisible(False)
        self.results.setVisible(True)
        matches = self.matcher(text, limit=100)
        self.results(matches)
        self.matches = tuple(matches)

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        if a0.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            a0.accept()
            self.results.change_current(delta=-1 if a0.key() == Qt.Key.Key_Up else 1)
            return
        return Dialog.keyPressEvent(self, a0)

    def accept(self) -> None:
        self.selected_result = self.results.selected_result
        return Dialog.accept(self)

    @classmethod
    def test(cls) -> None:
        from calibre.utils.matcher import get_items_from_dir

        items = get_items_from_dir(os.getcwd(), lambda x: not x.endswith('.pyc'))
        d = cls(items)
        d.exec()
        print(d.selected_result)


# }}}

# Filterable names list {{{


class NamesDelegate(QStyledItemDelegate):
    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        ans = QStyledItemDelegate.sizeHint(self, option, index)
        ans.setHeight(ans.height() + 10)
        return ans

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        assert painter is not None
        QStyledItemDelegate.paint(self, painter, option, index)
        text, positions = index.data(Qt.ItemDataRole.UserRole)
        self.initStyleOption(option, index)
        painter.save()
        painter.setFont(option.font)
        p = option.palette
        c = QPalette.ColorRole.HighlightedText if option.state & QStyle.StateFlag.State_Selected else QPalette.ColorRole.Text
        group = QPalette.ColorGroup.Active if option.state & QStyle.StateFlag.State_Active else QPalette.ColorGroup.Inactive
        c = p.color(group, c)
        painter.setClipRect(option.rect)
        if positions is None or -1 in positions:
            painter.setPen(c)
            painter.drawText(
                option.rect,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
                text,
            )
        else:
            to = QTextOption()
            to.setWrapMode(QTextOption.WrapMode.NoWrap)
            to.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            positions = sorted(set(positions) - {-1}, reverse=True)
            text = f'<body>{make_highlighted_text(emphasis_style(), text, positions)}</body>'
            doc = QTextDocument()
            c = 'rgb({}, {}, {})'.format(*c.getRgb()[:3])
            doc.setDefaultStyleSheet(f' body {{ color: {c} }}')
            doc.setHtml(text)
            doc.setDefaultFont(option.font)
            doc.setDocumentMargin(0.0)
            doc.setDefaultTextOption(to)
            height = doc.size().height()
            painter.translate(option.rect.left(), option.rect.top() + (max(0, option.rect.height() - height) // 2))
            doc.drawContents(painter)
        painter.restore()


class NamesModel(QAbstractListModel):
    filtered = pyqtSignal(object)

    def __init__(self, names: Sequence[str], parent: QObject | None = None) -> None:
        self.items: Sequence[tuple[str, Sequence[int] | None]] = []
        QAbstractListModel.__init__(self, parent)
        self.set_names(names)

    def set_names(self, names: Sequence[str]) -> None:
        self.names = names
        self.matcher = Matcher(names)
        self.filter('')

    def rowCount(self, parent: QModelIndex = ROOT) -> int:
        return len(self.items)

    def data(self, index: QModelIndex, role: int | None = None) -> object:
        if role == Qt.ItemDataRole.UserRole:
            return self.items[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return '\xa0' * 20

    def filter(self, query: str | None) -> None:
        query = str(query or '')
        self.beginResetModel()
        if not query:
            self.items = tuple((text, None) for text in self.names)
        else:
            self.items = tuple(self.matcher(query).items())
        self.endResetModel()
        self.filtered.emit(not bool(query))

    def find_name(self, name: str) -> int | None:
        for i, (text, positions) in enumerate(self.items):
            if text == name:
                return i

    def name_for_index(self, index: QModelIndex) -> str | None:
        try:
            return self.items[index.row()][0]
        except IndexError:
            pass


@overload
def create_filterable_names_list(
    names: Sequence[str], filter_text: str | None = None, parent: QWidget | None = None
) -> tuple[FilterableNamesView[NamesModel], QLineEdit]: ...
@overload
def create_filterable_names_list[M: (NamesModel, AnchorsModel)](
    names: Sequence[str], filter_text: str | None = None, parent: QWidget | None = None, *, model: type[M]
) -> tuple[FilterableNamesView[M], QLineEdit]: ...
def create_filterable_names_list(
    names: Sequence[str],
    filter_text: str | None = None,
    parent: QWidget | None = None,
    model: type[NamesModel | AnchorsModel] = NamesModel,
) -> tuple[FilterableNamesView[NamesModel] | FilterableNamesView[AnchorsModel], QLineEdit]:
    nl = QListView(parent)
    m = model(names, parent=nl)
    connect_lambda(m.filtered, nl, lambda nl, all_items: nl.scrollTo(m.index(0)))
    nl.setModel(m)
    if model is NamesModel:
        d = NamesDelegate(nl)
        nl.setItemDelegate(d)
    f = QLineEdit(parent)
    f.setPlaceholderText(filter_text or '')
    f.textEdited.connect(m.filter)
    # The model of the view is always m
    return cast('FilterableNamesView[NamesModel] | FilterableNamesView[AnchorsModel]', nl), f


# }}}

# Insert Link {{{


class AnchorsModel(QAbstractListModel):
    filtered = pyqtSignal(object)

    def __init__(self, names: Sequence[str], parent: QObject | None = None) -> None:
        self.items: list[tuple[str, str]] = []
        self.names: list[tuple[str, str]] = []
        QAbstractListModel.__init__(self, parent=parent)

    def rowCount(self, parent: QModelIndex = ROOT) -> int:
        return len(self.items)

    def data(self, index: QModelIndex, role: int | None = None) -> object:
        if role == Qt.ItemDataRole.UserRole:
            return self.items[index.row()]
        if role == Qt.ItemDataRole.DisplayRole:
            return '\n'.join(self.items[index.row()])
        if role == Qt.ItemDataRole.ToolTipRole:
            text, frag = self.items[index.row()]
            return _('Anchor: {0}\nLeading text: {1}').format(frag, text)

    def set_names(self, names: list[tuple[str, str]]) -> None:
        self.names = names
        self.filter('')

    def filter(self, query: str | None) -> None:
        query = str(query or '')
        self.beginResetModel()
        self.items = [x for x in self.names if primary_contains(query, x[0]) or primary_contains(query, x[1])]
        self.endResetModel()
        self.filtered.emit(not bool(query))


class InsertLink(Dialog):
    def __init__(self, container: Container, source_name: str, initial_text: str | None = None, parent: QWidget | None = None) -> None:
        self.container = container
        self.source_name = source_name
        self.initial_text = initial_text
        Dialog.__init__(self, _('Insert hyperlink'), 'insert-hyperlink', parent=parent)
        self.anchor_cache: dict[str, list[tuple[str, str]]] = {}

    def sizeHint(self) -> QSize:
        return QSize(800, 600)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.setLayout(l)

        self.h = h = QHBoxLayout()
        l.addLayout(h)

        names = [n for n, linear in self.container.spine_names]
        fn, f = create_filterable_names_list(names, filter_text=_('Filter files'), parent=self)
        self.file_names, self.file_names_filter = fn, f
        fn.selectionModel().selectionChanged.connect(self.selected_file_changed)
        self.fnl = fnl = QVBoxLayout()
        self.la1 = la = QLabel(_('Choose a &file to link to:'))
        la.setBuddy(fn)
        fnl.addWidget(la), fnl.addWidget(f), fnl.addWidget(fn)
        h.addLayout(fnl), h.setStretch(0, 2)

        fn, f = create_filterable_names_list([], filter_text=_('Filter locations'), parent=self, model=AnchorsModel)
        fn.setSpacing(5)
        self.anchor_names, self.anchor_names_filter = fn, f
        fn.selectionModel().selectionChanged.connect(self.update_target)
        fn.doubleClicked.connect(self.accept, type=Qt.ConnectionType.QueuedConnection)
        self.anl = fnl = QVBoxLayout()
        self.la2 = la = QLabel(_('Choose a &location (anchor) in the file:'))
        la.setBuddy(fn)
        fnl.addWidget(la), fnl.addWidget(f), fnl.addWidget(fn)
        h.addLayout(fnl), h.setStretch(1, 1)

        self.tl = tl = QFormLayout()
        tl.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.target = t = QLineEdit(self)
        t.setPlaceholderText(_('The destination (href) for the link'))
        tl.addRow(_('&Target:'), t)
        l.addLayout(tl)

        self.text_edit = t = QLineEdit(self)
        la.setBuddy(t)
        tl.addRow(_('Te&xt:'), t)
        t.setText(self.initial_text or '')
        t.setPlaceholderText(_('The (optional) text for the link'))

        self.template_edit = t = HistoryComboBox(self)
        le = t.lineEdit()
        assert le is not None
        le.setClearButtonEnabled(True)
        t.initialize('edit_book_insert_link_template_history')
        tl.addRow(_('Tem&plate:'), t)
        from calibre.gui2.tweak_book.editor.smarts.html import DEFAULT_LINK_TEMPLATE

        t.setText(tprefs.get('insert-hyperlink-template', None) or DEFAULT_LINK_TEMPLATE)
        t.setToolTip(
            '<p>'
            + _('''
            The template to use for generating the link. In addition to {0} and {1}
            you can also use {2}, {3} and {4} variables
            in the template, they will be replaced by the source filename, the destination
            filename and the anchor, respectively. The destination filename is empty
            for links within the same file.
        ''').format('_TEXT_', '_TARGET_', '_SOURCE_FILENAME_', '_DEST_FILENAME_', '_ANCHOR_')
        )

        l.addWidget(self.bb)

    def accept(self) -> None:
        from calibre.gui2.tweak_book.editor.smarts.html import DEFAULT_LINK_TEMPLATE

        t = self.template
        if t:
            if t == DEFAULT_LINK_TEMPLATE:
                t = None
            tprefs.set('insert-hyperlink-template', self.template)
        return Dialog.accept(self)

    def selected_file_changed(self, *args: object) -> None:
        rows = list(self.file_names.selectionModel().selectedRows())
        if not rows:
            self.anchor_names.model().set_names([])
        else:
            name, positions = self.file_names.model().items[rows[0].row()]
            self.populate_anchors(name)

    def populate_anchors(self, name: str) -> None:
        if name not in self.anchor_cache:
            from calibre.ebooks.oeb.base import XHTML_NS

            root = self.container.parsed(name)
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            ac = self.anchor_cache[name] = []
            for item in set(root.xpath('//*[@id]')) | set(root.xpath('//h:a[@name]', namespaces={'h': XHTML_NS})):
                frag = item.get('id', None) or item.get('name')
                if not frag:
                    continue
                text = lead_text(item, num_words=4).strip()
                ac.append((text, frag))
            ac.sort(key=lambda text_frag: numeric_sort_key(text_frag[0] or text_frag[1]))
        self.anchor_names.model().set_names(self.anchor_cache[name])
        self.update_target()

    def update_target(self) -> None:
        rows = list(self.file_names.selectionModel().selectedRows())
        if not rows:
            return
        name = self.file_names.model().items[rows[0].row()][0]
        if name == self.source_name:
            href = ''
        else:
            href = self.container.name_to_href(name, self.source_name)
        frag = ''
        rows = list(self.anchor_names.selectionModel().selectedRows())
        if rows:
            anchor = self.anchor_names.model().items[rows[0].row()][1]
            if anchor:
                frag = '#' + anchor
        href += frag
        self.target.setText(href or '#')

    @property
    def href(self) -> str:
        return str(self.target.text()).strip()

    @property
    def text(self) -> str:
        return str(self.text_edit.text()).strip()

    @property
    def template(self) -> str | None:
        return self.template_edit.text().strip() or None

    @property
    def rendered_template(self) -> str | None:
        ans = self.template
        if ans:
            target = self.href
            frag = target.partition('#')[-1]
            if target.startswith('#'):
                target = ''
            else:
                target = target.split('#', 1)[0]
                target = self.container.href_to_name(target, self.source_name)
            ans = ans.replace('_SOURCE_FILENAME_', self.source_name or '')
            ans = ans.replace('_DEST_FILENAME_', target or '')
            ans = ans.replace('_ANCHOR_', frag or '')
        return ans

    @classmethod
    def test(cls) -> None:
        import sys

        from calibre.ebooks.oeb.polish.container import get_container

        c = get_container(sys.argv[-1], tweak_mode=True)
        d = cls(c, next(c.spine_names)[0])
        if d.exec() == QDialog.DialogCode.Accepted:
            print(d.href, d.text)


# }}}


class InsertSemantics(Dialog):  # {{{
    def __init__(self, container: Container, parent: QWidget | None = None) -> None:
        self.container = container
        self.create_known_type_map()
        self.anchor_cache: dict[str, list[str]] = {}
        self.original_guide_map: dict[str | None, NavEntry] = {item['type']: item for item in get_guide_landmarks(container)}
        self.original_nav_map: dict[str | None, NavEntry] = {item['type']: item for item in get_nav_landmarks(container)}
        self.changes: dict[str, tuple[str, str | None]] = {}
        Dialog.__init__(self, _('Set semantics'), 'insert-semantics', parent=parent)

    def sizeHint(self) -> QSize:
        return QSize(800, 600)

    def create_known_type_map(self) -> None:
        def _(x: str) -> str:
            return x

        self.epubtype_guide_map = {v: k for k, v in guide_epubtype_map.items() if v}
        # notes has no EPUB 3 equivalent, but is a valid guide type
        self.epubtype_guide_map['notes'] = 'notes'
        self.known_type_map = {
            'titlepage': _('Title page'),
            'toc': _('Table of Contents'),
            'index': _('Index'),
            'glossary': _('Glossary'),
            'acknowledgments': _('Acknowledgements'),
            'bibliography': _('Bibliography'),
            'colophon': _('Colophon'),
            'cover': _('Cover'),
            'copyright-page': _('Copyright page'),
            'dedication': _('Dedication'),
            'epigraph': _('Epigraph'),
            'foreword': _('Foreword'),
            'loi': _('List of illustrations'),
            'lot': _('List of tables'),
            'notes': _('Notes'),
            'preface': _('Preface'),
            'bodymatter': _('Text'),
        }
        _ = __builtins__['_']
        type_map_help = {
            'titlepage': _('Page with title, author, publisher, etc.'),
            'cover': _('The book cover, typically a single HTML file with a cover image inside'),
            'index': _('Back-of-book style index'),
            'bodymatter': _('First "real" page of content'),
        }
        t = _
        all_types = [(k, ((f'{t(v)} ({type_map_help[k]})') if k in type_map_help else t(v))) for k, v in self.known_type_map.items()]
        all_types.sort(key=lambda x: sort_key(x[1]))
        self.all_types = OrderedDict(all_types)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.setLayout(l)

        self.tl = tl = QFormLayout()
        tl.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        self.semantic_type = QComboBox(self)
        for key, val in self.all_types.items():
            self.semantic_type.addItem(val, key)
        tl.addRow(_('Type of &semantics:'), self.semantic_type)
        self.target = t = QLineEdit(self)
        t.setClearButtonEnabled(True)
        t.setPlaceholderText(_('The destination (href) for the link'))
        tl.addRow(_('&Target:'), t)
        l.addLayout(tl)

        self.hline = hl = QFrame(self)
        hl.setFrameStyle(QFrame.Shape.HLine)
        l.addWidget(hl)

        self.h = h = QHBoxLayout()
        l.addLayout(h)

        names = [n for n, linear in self.container.spine_names]
        fn, f = create_filterable_names_list(names, filter_text=_('Filter files'), parent=self)
        self.file_names, self.file_names_filter = fn, f
        fn.selectionModel().selectionChanged.connect(self.selected_file_changed)
        self.fnl = fnl = QVBoxLayout()
        self.la1 = la = QLabel(_('Choose a &file:'))
        la.setBuddy(fn)
        fnl.addWidget(la), fnl.addWidget(f), fnl.addWidget(fn)
        h.addLayout(fnl), h.setStretch(0, 2)

        fn, f = create_filterable_names_list([], filter_text=_('Filter locations'), parent=self)
        self.anchor_names, self.anchor_names_filter = fn, f
        fn.selectionModel().selectionChanged.connect(self.update_target)
        fn.doubleClicked.connect(self.accept, type=Qt.ConnectionType.QueuedConnection)
        self.anl = fnl = QVBoxLayout()
        self.la2 = la = QLabel(_('Choose a &location (anchor) in the file:'))
        la.setBuddy(fn)
        fnl.addWidget(la), fnl.addWidget(f), fnl.addWidget(fn)
        h.addLayout(fnl), h.setStretch(1, 1)

        self.bb.addButton(QDialogButtonBox.StandardButton.Help)
        self.bb.helpRequested.connect(self.help_requested)
        l.addWidget(self.bb)
        self.semantic_type_changed()
        self.semantic_type.currentIndexChanged.connect(self.semantic_type_changed)
        self.target.textChanged.connect(self.target_text_changed)

    def help_requested(self) -> None:
        d = info_dialog(
            self,
            _('About semantics'),
            _(
                'Semantics refer to additional information about specific locations in the book.'
                ' For example, you can specify that a particular location is the dedication or the preface'
                ' or the Table of Contents and so on.\n\nFirst choose the type of semantic information, then'
                ' choose a file and optionally a location within the file to point to.\n\nThe'
                ' semantic information will be written in the <guide> section of the OPF file.'
            ),
        )
        d.resize(d.sizeHint())
        d.exec()

    def dest_for_type(self, item_type: str) -> tuple[str | None, str | None]:
        if item_type in self.changes:
            return self.changes[item_type]
        if item_type in self.original_nav_map:
            item = self.original_nav_map[item_type]
            return item['dest'], item['frag']
        item_type = self.epubtype_guide_map.get(item_type, item_type)
        if item_type in self.original_guide_map:
            item = self.original_guide_map[item_type]
            return item['dest'], item['frag']
        return None, None

    def semantic_type_changed(self) -> None:
        item_type = str(self.semantic_type.itemData(self.semantic_type.currentIndex()) or '')
        name, frag = self.dest_for_type(item_type)
        self.show_type(name, frag)

    def show_type(self, name: str | None, frag: str | None) -> None:
        self.file_names_filter.clear(), self.anchor_names_filter.clear()
        self.file_names.clearSelection(), self.anchor_names.clearSelection()
        if name is not None:
            row = self.file_names.model().find_name(name)
            if row is not None:
                sm = self.file_names.selectionModel()
                sm.select(self.file_names.model().index(row), QItemSelectionModel.SelectionFlag.ClearAndSelect)
                if frag:
                    row = self.anchor_names.model().find_name(frag)
                    if row is not None:
                        sm = self.anchor_names.selectionModel()
                        sm.select(self.anchor_names.model().index(row), QItemSelectionModel.SelectionFlag.ClearAndSelect)
        self.target.blockSignals(True)
        if name is not None:
            self.target.setText(name + (('#' + frag) if frag else ''))
        else:
            self.target.setText('')
        self.target.blockSignals(False)

    def target_text_changed(self) -> None:
        name, frag = str(self.target.text()).partition('#')[::2]
        item_type = str(self.semantic_type.itemData(self.semantic_type.currentIndex()) or '')
        if item_type:
            self.changes[item_type] = (name, frag or None)

    def selected_file_changed(self, *args: object) -> None:
        rows = list(self.file_names.selectionModel().selectedRows())
        if not rows:
            self.anchor_names.model().set_names([])
        else:
            name, positions = self.file_names.model().items[rows[0].row()]
            self.populate_anchors(name)

    def populate_anchors(self, name: str) -> None:
        if name not in self.anchor_cache:
            from calibre.ebooks.oeb.base import XHTML_NS

            root = self.container.parsed(name)
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            self.anchor_cache[name] = sorted(
                (set(root.xpath('//*/@id')) | set(root.xpath('//h:a/@name', namespaces={'h': XHTML_NS}))) - {''},
                key=primary_sort_key,
            )
        self.anchor_names.model().set_names(self.anchor_cache[name])
        self.update_target()

    def update_target(self) -> None:
        rows = list(self.file_names.selectionModel().selectedRows())
        if not rows:
            return
        name = self.file_names.model().items[rows[0].row()][0]
        href = name
        frag = ''
        rows = list(self.anchor_names.selectionModel().selectedRows())
        if rows:
            anchor = self.anchor_names.model().items[rows[0].row()][0]
            if anchor:
                frag = '#' + anchor
        href += frag
        self.target.setText(href or '#')

    def apply_changes(self, container: Container) -> None:
        from calibre.ebooks.oeb.polish.opf import get_book_language, set_guide_item
        from calibre.translations.dynamic import translate

        lang = get_book_language(container)

        def title_for_type(item_type: str) -> str:
            title = self.known_type_map.get(item_type, item_type)
            if lang:
                title = translate(lang, title)
            return title

        for item_type, (name, frag) in self.changes.items():
            guide_type = self.epubtype_guide_map.get(item_type)
            if not guide_type:
                if container.opf_version_parsed.major < 3:
                    raise KeyError(_('Cannot set {} type semantics in EPUB 2 or AZW3 books').format(item_type))
                continue
            set_guide_item(container, guide_type, title_for_type(item_type), name, frag=frag)

        if container.opf_version_parsed.major > 2:
            final = self.original_nav_map.copy()
            for item_type, (name, frag) in self.changes.items():
                final[item_type] = {
                    'dest': name,
                    'frag': frag or '',
                    'title': title_for_type(item_type),
                    'type': item_type,
                }
            tocname, root = ensure_container_has_nav(container, lang=lang)
            set_landmarks(container, root, tocname, final.values())
            container.dirty(tocname)

    @classmethod
    def test(cls) -> None:
        import sys

        from calibre.ebooks.oeb.polish.container import get_container

        c = get_container(sys.argv[-1], tweak_mode=True)
        d = cls(c)
        if d.exec() == QDialog.DialogCode.Accepted:
            import pprint

            pprint.pprint(d.changes)
            d.apply_changes(d.container)


# }}}


class FilterCSS(Dialog):  # {{{
    opt_fonts: QCheckBox
    opt_margins: QCheckBox
    opt_padding: QCheckBox
    opt_floats: QCheckBox
    opt_colors: QCheckBox

    def __init__(self, current_name: str | None = None, parent: QWidget | None = None) -> None:
        self.current_name = current_name
        Dialog.__init__(self, _('Filter style information'), 'filter-css', parent=parent)

    def setup_ui(self) -> None:
        from calibre.gui2.convert.look_and_feel_ui import Ui_Form

        f, w = Ui_Form(), QWidget()
        f.setupUi(w)
        self.l = l = QFormLayout(self)
        self.setLayout(l)

        l.addRow(QLabel(_('Select what style information you want completely removed:')))
        self.h = h = QHBoxLayout()

        for name, text in (
            ('fonts', _('&Fonts')),
            ('margins', _('&Margins')),
            ('padding', _('&Padding')),
            ('floats', _('Flo&ats')),
            ('colors', _('&Colors')),
        ):
            c = QCheckBox(text)
            setattr(self, 'opt_' + name, c)
            h.addWidget(c)
            c.setToolTip(getattr(f, 'filter_css_' + name).toolTip())
        l.addRow(h)

        self.others = o = QLineEdit(self)
        l.addRow(_('&Other CSS properties:'), o)
        o.setToolTip(f.filter_css_others.toolTip())

        if self.current_name is not None:
            self.filter_current = c = QCheckBox(_('Only filter CSS in the current file (%s)') % self.current_name)
            l.addRow(c)

        l.addRow(self.bb)

    @property
    def filter_names(self) -> tuple[str, ...]:
        if self.current_name is not None and self.filter_current.isChecked():
            return (self.current_name,)
        return ()

    @property
    def filtered_properties(self) -> set[str]:
        ans: set[str] = set()
        a = ans.add
        if self.opt_fonts.isChecked():
            a('font-family')
        if self.opt_margins.isChecked():
            a('margin')
        if self.opt_padding.isChecked():
            a('padding')
        if self.opt_floats.isChecked():
            a('float'), a('clear')
        if self.opt_colors.isChecked():
            a('color'), a('background-color')
        for x in str(self.others.text()).split(','):
            x = x.strip()
            if x:
                a(x)
        return ans

    @classmethod
    def test(cls) -> None:
        d = cls()
        if d.exec() == QDialog.DialogCode.Accepted:
            print(d.filtered_properties)


# }}}

# Add Cover {{{


class CoverView(QWidget):
    def __init__(self, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self.current_pixmap_size = QSize(0, 0)
        self.pixmap = QPixmap()
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def set_pixmap(self, data: bytes) -> None:
        self.pixmap.loadFromData(data)
        self.current_pixmap_size = self.pixmap.size()
        self.update()

    def paintEvent(self, a0: QPaintEvent | None) -> None:
        if self.pixmap.isNull():
            return
        canvas_size = self.rect()
        width = self.current_pixmap_size.width()
        extrax = canvas_size.width() - width
        extrax = max(extrax, 0)
        x = int(extrax / 2.0)
        height = self.current_pixmap_size.height()
        extray = canvas_size.height() - height
        extray = max(extray, 0)
        y = int(extray / 2.0)
        target = QRect(x, y, min(canvas_size.width(), width), min(canvas_size.height(), height))
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        p.drawPixmap(
            target,
            self.pixmap.scaled(target.size(), Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation),
        )
        p.end()

    def sizeHint(self) -> QSize:
        return QSize(300, 400)


class AddCover(Dialog):
    import_requested = pyqtSignal(object, object)

    def __init__(self, container: Container, parent: QWidget | None = None) -> None:
        self.container = container
        Dialog.__init__(self, _('Add a cover'), 'add-cover-wizard', parent)

    @property
    def image_names(self) -> Iterator[str]:
        img_types = {guess_type('a.' + x) for x in ('png', 'jpeg', 'gif')}
        for name, mt in self.container.mime_map.items():
            if mt.lower() in img_types:
                yield name

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)
        self.setLayout(l)
        self.gb = gb = QGroupBox(_('&Images in book'), self)
        self.v = v = QVBoxLayout(gb)
        gb.setLayout(v), gb.setFlat(True)
        self.names, self.names_filter = create_filterable_names_list(
            sorted(self.image_names, key=sort_key), filter_text=_('Filter the list of images'), parent=self
        )
        self.names.doubleClicked.connect(self.double_clicked, type=Qt.ConnectionType.QueuedConnection)
        self.cover_view = CoverView(self)
        l.addWidget(self.names_filter)
        v.addWidget(self.names)

        self.splitter = s = QSplitter(self)
        l.addWidget(s)
        s.addWidget(gb)
        s.addWidget(self.cover_view)

        self.h = h = QHBoxLayout()
        self.preserve = p = QCheckBox(_('Preserve aspect ratio'))
        p.setToolTip(
            textwrap.fill(
                _(
                    'If enabled the cover image you select will be embedded'
                    ' into the book in such a way that when viewed, its aspect'
                    ' ratio (ratio of width to height) will be preserved.'
                    ' This will mean blank spaces around the image if the screen'
                    ' the book is being viewed on has an aspect ratio different'
                    ' to the image.'
                )
            )
        )
        p.setChecked(tprefs['add_cover_preserve_aspect_ratio'])
        p.setVisible(self.container.book_type != 'azw3')

        def on_state_change(s: int) -> None:
            tprefs.set('add_cover_preserve_aspect_ratio', Qt.CheckState(s) == Qt.CheckState.Checked)

        p.stateChanged.connect(on_state_change)
        self.info_label = il = QLabel('\xa0')
        h.addWidget(p), h.addStretch(1), h.addWidget(il)
        l.addLayout(h)

        l.addWidget(self.bb)
        b = self.bb.addButton(_('Import &image'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.clicked.connect(self.import_image)
        b.setIcon(QIcon.ic('document_open.png'))
        self.names.setFocus(Qt.FocusReason.OtherFocusReason)
        self.names.selectionModel().currentChanged.connect(self.current_image_changed)
        cname = get_raster_cover_name(self.container)
        if cname:
            row = self.names.model().find_name(cname)
            if row is not None and row > -1:
                self.names.setCurrentIndex(self.names.model().index(row))

    def double_clicked(self) -> None:
        self.accept()

    @property
    def file_name(self) -> str | None:
        return self.names.model().name_for_index(self.names.currentIndex())

    def current_image_changed(self) -> None:
        self.info_label.setText('')
        name = self.file_name
        if name is not None:
            data = self.container.raw_data(name, decode=False)
            self.cover_view.set_pixmap(data)
            self.info_label.setText(f'{self.cover_view.pixmap.width()}x{self.cover_view.pixmap.height()}px | {human_readable(len(data))}')

    def import_image(self) -> None:
        ans = choose_images(self, 'add-cover-choose-image', _('Choose a cover image'), formats=('jpg', 'jpeg', 'png', 'gif'))
        if ans:
            from calibre.gui2.tweak_book.file_list import NewFileDialog

            d = NewFileDialog(self)
            d.do_import_file(ans[0], hide_button=True)
            if d.exec() == QDialog.DialogCode.Accepted:
                self.import_requested.emit(d.file_name, d.file_data)
                self.container = current_container()
                self.names_filter.clear()
                self.names.model().set_names(sorted(self.image_names, key=sort_key))
                i = self.names.model().find_name(d.file_name)
                assert i is not None
                self.names.setCurrentIndex(self.names.model().index(i))
                self.current_image_changed()

    @classmethod
    def test(cls) -> None:
        import sys

        from calibre.ebooks.oeb.polish.container import get_container

        c = get_container(sys.argv[-1], tweak_mode=True)
        d = cls(c)
        if d.exec() == QDialog.DialogCode.Accepted:
            pass


# }}}


class PlainTextEdit(QPlainTextEdit):  # {{{
    """A class that overrides some methods from QPlainTextEdit to fix handling
    of the nbsp unicode character and AltGr input method on windows."""

    def __init__(self, parent: QWidget | None = None, *, use_smarten_punctuation: bool = False) -> None:
        QPlainTextEdit.__init__(self, parent)
        self.use_smarten_punctuation = use_smarten_punctuation

    def toPlainText(self) -> str:
        return to_plain_text(self)

    def selected_text_from_cursor(self, cursor: QTextCursor) -> str:
        return unicodedata.normalize('NFC', str(cursor.selectedText()).replace(PARAGRAPH_SEPARATOR, '\n').rstrip('\0'))

    def paste(self) -> None:
        super().paste()

    @property
    def selected_text(self) -> str:
        return self.selected_text_from_cursor(self.textCursor())

    def createMimeDataFromSelection(self) -> QMimeData:
        ans = super().createMimeDataFromSelection()
        assert ans is not None
        for format in ans.formats():
            if format.startswith('text/'):
                val = bytes(ans.data(format)).decode()
                val = unicodedata.normalize('NFC', val.replace(PARAGRAPH_SEPARATOR, '\n').rstrip('\0'))
                ans.setData(format, val.encode())
        ans.setText(self.selected_text)  # to workaround Qt converting nbsp to plain space and other infelicities
        return ans

    def show_tooltip(self, ev: QHelpEvent) -> None:
        pass

    def override_shortcut(self, ev: QKeyEvent) -> bool | None:
        if iswindows and self.windows_ignore_altgr_shortcut(ev):
            ev.accept()
            return True

    def windows_ignore_altgr_shortcut(self, ev: QKeyEvent) -> int:
        from calibre_extensions import winutil

        s = winutil.get_async_key_state(winutil.VK_RMENU)  # VK_RMENU == R_ALT
        return s & 0x8000

    def event(self, e: QEvent | None) -> bool:
        assert e is not None
        et = e.type()
        if et == QEvent.Type.ToolTip and isinstance(e, QHelpEvent):
            self.show_tooltip(e)
            return True
        if et == QEvent.Type.ShortcutOverride and isinstance(e, QKeyEvent):
            ret = self.override_shortcut(e)
            if ret:
                return True
        return QPlainTextEdit.event(self, e)

    def mouseDoubleClickEvent(self, e: QMouseEvent | None) -> None:
        super().mouseDoubleClickEvent(e)
        c = self.textCursor()
        # Workaround for QTextCursor considering smart quotes as word
        # characters https://bugreports.qt.io/browse/QTBUG-101372
        from calibre.ebooks.metadata import quote_pairs

        opening_quotes = frozenset(quote_pairs)
        closing_quotes = frozenset(ch for chars in quote_pairs.values() for ch in chars)
        changed = False
        while True:
            q = c.selectedText()
            if not q:
                break
            left = min(c.anchor(), c.position())
            right = max(c.anchor(), c.position())
            if q[0] in opening_quotes:
                changed = True
                c.setPosition(left + 1)
                c.setPosition(right, QTextCursor.MoveMode.KeepAnchor)
            elif q[-1] in closing_quotes:
                changed = True
                c.setPosition(left)
                c.setPosition(right - 1, QTextCursor.MoveMode.KeepAnchor)
            else:
                break
        if changed:
            self.setTextCursor(c)

    def contextMenuEvent(self, e: QContextMenuEvent | None) -> None:
        assert e is not None
        m = self.createStandardContextMenu()
        assert m is not None
        if self.use_smarten_punctuation:
            m.addSeparator()
            m.addAction(_('Smarten punctuation'), self.smarten_punctuation)
        m.exec(e.globalPos())

    def smarten_punctuation(self) -> None:
        from calibre.ebooks.conversion.preprocess import smarten_punctuation

        text = self.toPlainText().strip()
        newtext = smarten_punctuation(text)
        if text != newtext:
            self.setPlainText(newtext)


# }}}

if __name__ == '__main__':
    app = QApplication([])
    AddCover.test()
