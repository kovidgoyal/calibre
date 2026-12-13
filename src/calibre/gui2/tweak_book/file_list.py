#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os
import posixpath
import sys
import textwrap
from collections import Counter, OrderedDict, defaultdict
from functools import lru_cache, partial
from typing import TYPE_CHECKING, NotRequired, TypedDict, cast

from qt.core import (
    QAbstractItemView,
    QCheckBox,
    QColor,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QFont,
    QFormLayout,
    QGridLayout,
    QIcon,
    QInputDialog,
    QItemSelectionModel,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QPainter,
    QPen,
    QPixmap,
    QPoint,
    QRadioButton,
    QRect,
    QScrollArea,
    QSize,
    QSpinBox,
    QStyle,
    QStyledItemDelegate,
    Qt,
    QTimer,
    QTreeView,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
    sip,
)

from calibre import human_readable, sanitize_file_name
from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES
from calibre.ebooks.oeb.polish.cover import get_cover_page_name, get_raster_cover_name, is_raster_image
from calibre.ebooks.oeb.polish.css import add_stylesheet_links
from calibre.ebooks.oeb.polish.replace import get_recommended_folders, get_spine_order_for_all_files
from calibre.ebooks.oeb.polish.utils import OEB_FONTS, guess_type
from calibre.gui2 import (
    choose_dir,
    choose_files,
    choose_save_file,
    elided_text,
    error_dialog,
    make_view_use_window_background,
    qapplication_or_fail,
    question_dialog,
)
from calibre.gui2.tweak_book import CONTAINER_DND_MIMETYPE, current_container, editors, tprefs
from calibre.gui2.tweak_book.editor import syntax_from_mime
from calibre.gui2.tweak_book.templates import template_for
from calibre.gui2.widgets import draw_size
from calibre.startup import connect_lambda
from calibre.utils.fonts.utils import get_font_names
from calibre.utils.icu import numeric_sort_key
from calibre.utils.localization import _, ngettext, pgettext
from calibre_extensions.progress_indicator import set_no_activate_on_click
from polyglot.binary import as_hex_unicode

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator

    from qt.core import QAbstractItemModel, QAction, QDropEvent, QEvent, QKeyEvent, QMimeData, QModelIndex, QPaintEvent, QStyleOptionViewItem, pyqtBoundSignal

    from calibre.ebooks.oeb.polish.container import Container
    from calibre.gui2.open_with import Entry

    class BulkRenameSettings(TypedDict):
        prefix: str | None
        start: int | None
        spine_order: NotRequired[bool]

    class FileListState(TypedDict, total=False):
        pos: int
        expanded: set[str]
        selected: set[str]


FILE_COPY_MIME = 'application/calibre-edit-book-files'
TOP_ICON_SIZE = 24
NAME_ROLE = Qt.ItemDataRole.UserRole
CATEGORY_ROLE = NAME_ROLE + 1
LINEAR_ROLE = CATEGORY_ROLE + 1
MIME_ROLE = LINEAR_ROLE + 1
TEMP_NAME_ROLE = MIME_ROLE + 1
NBSP = '\xa0'
PREVIEW_MAX_SIZE = 250  # max logical px for either dimension of the image preview popup
PREVIEW_GAP = 6  # px gap between dock panel edge and preview popup


class ImagePreviewPopup(QWidget):
    """Frameless tooltip-style popup that shows an image file preview with resolution overlay."""

    def __init__(self) -> None:
        QWidget.__init__(self, None, Qt.WindowType.ToolTip)
        self._pixmap = QPixmap()
        self._img_w = 0
        self._img_h = 0

    def show_for(self, pixmap: QPixmap, screen_pos: QPoint) -> None:
        self._pixmap = pixmap
        self._img_w = pixmap.width()
        self._img_h = pixmap.height()
        if pixmap.isNull() or self._img_w <= 0 or self._img_h <= 0:
            self.hide()
            return
        dpr = max(1.0, pixmap.devicePixelRatio())
        lw = self._img_w / dpr
        lh = self._img_h / dpr
        scale = min(PREVIEW_MAX_SIZE / lw, PREVIEW_MAX_SIZE / lh, 1.0)
        self.resize(max(1, int(lw * scale)), max(1, int(lh * scale)))
        self.move(screen_pos)
        self.update()
        self.show()
        self.raise_()

    def paintEvent(self, a0: QPaintEvent | None) -> None:
        if self._pixmap.isNull():
            return
        p = QPainter(self)
        p.setRenderHints(QPainter.RenderHint.Antialiasing | QPainter.RenderHint.SmoothPixmapTransform)
        cw, ch = self.width(), self.height()
        dpr = self._pixmap.devicePixelRatio()
        scaled = self._pixmap.scaled(
            int(cw * dpr),
            int(ch * dpr),
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        pw = int(scaled.width() / dpr)
        ph = int(scaled.height() / dpr)
        target = QRect((cw - pw) // 2, (ch - ph) // 2, pw, ph)
        p.drawPixmap(target, scaled)
        pen = QPen(QColor(0, 0, 0, 180))
        pen.setWidth(1)
        p.setPen(pen)
        p.drawRect(QRect(0, 0, cw - 1, ch - 1))
        if pw >= 64 and ph >= 64:
            draw_size(p, target, self._img_w, self._img_h)


@lru_cache(maxsize=2)
def category_defs() -> tuple[tuple[str, str, str], ...]:
    return (
        ('text', _('Text'), _('Chapter-')),
        ('styles', _('Styles'), _('Style-')),
        ('images', _('Images'), _('Image-')),
        ('fonts', _('Fonts'), _('Font-')),
        ('misc', pgettext('edit book file type', 'Miscellaneous'), _('Misc-')),
    )


def name_is_ok(name: str, show_error: Callable[[str], bool]) -> bool:
    if not name or not name.strip():
        return show_error('') and False
    ext = name.rpartition('.')[-1]
    if not ext or ext == name:
        return show_error(_('The file name must have an extension')) and False
    norm = name.replace('\\', '/')
    parts = name.split('/')
    for x in parts:
        if sanitize_file_name(x) != x:
            return show_error(_('The file name contains invalid characters')) and False
    if current_container().has_name(norm):
        return show_error(_('This file name already exists in the book')) and False
    show_error('')
    return True


def get_bulk_rename_settings(
    parent: QWidget | None,
    number: int,
    msg: str | None = None,
    sanitize: Callable[[str], str] = sanitize_file_name,
    leading_zeros: bool = True,
    prefix: str | None = None,
    category: str = 'text',
    allow_spine_order: bool = False,
) -> BulkRenameSettings:  # {{{
    d = QDialog(parent)
    d.setWindowTitle(_('Bulk rename items'))
    l = QFormLayout(d)
    d.setLayout(l)
    p = QLineEdit(d)
    default_prefix = {k: v for k, __, v in category_defs()}.get(category, _('Chapter-'))
    previous = tprefs.get('file-list-bulk-rename-prefix', {})
    prefix = prefix or previous.get(category, default_prefix)
    p.setText(prefix)
    p.selectAll()
    la = QLabel(msg or _('All selected files will be renamed to the prefix followed by a number'))
    l.addRow(la)
    l.addRow(_('&Prefix:'), p)
    spinbox = QSpinBox(d)
    spinbox.setMinimum(0), spinbox.setValue(1), spinbox.setMaximum(10000)
    l.addRow(_('Starting &number:'), spinbox)
    spine_order_cb = None
    if allow_spine_order:
        spine_order_cb = QCheckBox(_('Rename files according to their book order'))
        spine_order_cb.setToolTip(
            textwrap.fill(_('Rename the selected files according to the order they appear in the book, instead of the order they appear in the File browser.'))
        )
        l.addRow(spine_order_cb)
    bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
    bb.accepted.connect(d.accept), bb.rejected.connect(d.reject)
    l.addRow(bb)
    ans: BulkRenameSettings = {'prefix': None, 'start': None}

    if d.exec() == QDialog.DialogCode.Accepted:
        prefix = sanitize(str(p.text()))
        previous[category] = prefix
        tprefs.set('file-list-bulk-rename-prefix', previous)
        num = spinbox.value()
        fmt = '%d'
        if leading_zeros:
            largest = num + number - 1
            fmt = f'%0{len(str(largest))}d'
        ans['prefix'] = prefix.replace('%', '%%') + fmt
        ans['start'] = num
        if allow_spine_order and spine_order_cb is not None:
            ans['spine_order'] = spine_order_cb.isChecked()
    return ans


# }}}


class ItemDelegate(QStyledItemDelegate):  # {{{
    rename_requested = pyqtSignal(object, object, object)

    def setEditorData(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, QLineEdit)
        name = str(index.data(NAME_ROLE) or '')
        # We do this because Qt calls selectAll() unconditionally on the
        # editor, and we want only a part of the file name to be selected
        QTimer.singleShot(0, partial(self.set_editor_data, name, editor))

    def set_editor_data(self, name: str, editor: QLineEdit) -> None:
        if sip.isdeleted(editor):
            return
        editor.setText(name)
        ext_pos = name.rfind('.')
        slash_pos = name.rfind('/')
        if slash_pos == -1 and ext_pos > 0:
            editor.setSelection(0, ext_pos)
        elif ext_pos > -1 and slash_pos > -1 and ext_pos > slash_pos + 1:
            editor.setSelection(slash_pos + 1, ext_pos - slash_pos - 1)
        else:
            editor.selectAll()

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, QLineEdit)
        newname = str(editor.text())
        oldname = str(index.data(NAME_ROLE) or '')
        if newname != oldname:
            self.rename_requested.emit(index, oldname, newname)

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        ans = QStyledItemDelegate.sizeHint(self, option, index)
        top_level = not index.parent().isValid()
        ans += QSize(0, 20 if top_level else 10)
        return ans

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        assert painter is not None
        top_level = not index.parent().isValid()
        hover = option.state & QStyle.StateFlag.State_MouseOver
        cc = current_container()

        def safe_size(index: QModelIndex) -> int:
            try:
                return cc.filesize(str(index.data(NAME_ROLE) or ''))
            except OSError:
                return 0

        if hover:
            if top_level:
                m = index.model()
                assert m is not None
                count = m.rowCount(index)
                total_size = human_readable(sum(safe_size(m.index(r, 0, index)) for r in range(count)))
                suffix = f'{NBSP}{count}@{total_size}'
            else:
                suffix = NBSP + human_readable(safe_size(index))
            br = painter.boundingRect(option.rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, suffix)
        if top_level and index.row() > 0:
            option.rect.adjust(0, 5, 0, 0)
            painter.drawLine(option.rect.topLeft(), option.rect.topRight())
            option.rect.adjust(0, 1, 0, 0)
        if hover:
            option.rect.adjust(0, 0, -br.width(), 0)
        QStyledItemDelegate.paint(self, painter, option, index)
        if hover:
            option.rect.adjust(0, 0, br.width(), 0)
            painter.drawText(option.rect, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, suffix)


# }}}


class OpenWithHandler:  # {{{
    def add_open_with_actions(self, menu: QMenu, file_name: str) -> None:
        from calibre.gui2.open_with import edit_programs, populate_menu

        fmt = file_name.rpartition('.')[-1].lower()
        if not fmt:
            return
        m = QMenu(_('Open %s with...') % file_name)

        def connect_action(ac: QAction, entry: Entry) -> None:
            connect_lambda(ac.triggered, self, lambda self: self.open_with(file_name, fmt, entry))

        populate_menu(m, connect_action, fmt)
        if len(m.actions()) == 0:
            menu.addAction(_('Open %s with...') % file_name, partial(self.choose_open_with, file_name, fmt))
        else:
            m.addSeparator()
            m.addAction(_('Add other application for %s files...') % fmt.upper(), partial(self.choose_open_with, file_name, fmt))
            m.addAction(_('Edit Open with applications...'), partial(edit_programs, fmt, cast('QWidget', self)))
            menu.addMenu(m)
            setattr(menu, 'ow', m)

    def choose_open_with(self, file_name: str, fmt: str) -> None:
        from calibre.gui2.open_with import choose_program

        entry = choose_program(fmt, cast('QWidget', self))
        if entry is not None:
            self.open_with(file_name, fmt, entry)

    def open_with(self, file_name: str, fmt: str, entry: Entry) -> None:
        raise NotImplementedError()


# }}}


class FileList(QTreeWidget, OpenWithHandler):
    delete_requested = pyqtSignal(object, object)
    reorder_spine = pyqtSignal(object)
    rename_requested = pyqtSignal(object, object)
    bulk_rename_requested = pyqtSignal(object)
    edit_file = pyqtSignal(object, object, object)
    merge_requested = pyqtSignal(object, object, object)
    mark_requested = pyqtSignal(object, object)
    export_requested = pyqtSignal(object, object)
    replace_requested = pyqtSignal(object, object, object, object)
    link_stylesheets_requested = pyqtSignal(object, object, object)
    initiate_file_copy = pyqtSignal(object)
    initiate_file_paste = pyqtSignal()
    open_file_with = pyqtSignal(object, object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        QTreeWidget.__init__(self, parent)
        self.pending_renames = {}
        make_view_use_window_background(self)
        self.categories = {}
        self.ordered_selected_indexes = False
        set_no_activate_on_click(self)
        self.current_edited_name = None
        self.delegate = ItemDelegate(self)
        self.delegate.rename_requested.connect(self.possible_rename_requested, type=Qt.ConnectionType.QueuedConnection)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setItemDelegate(self.delegate)
        self.setIconSize(QSize(16, 16))
        header = self.header()
        assert header is not None
        header.close()
        self.setDragEnabled(True)
        self.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        viewport = self.viewport()
        assert viewport is not None
        viewport.setAcceptDrops(True)
        self.setDropIndicatorShown(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        self.setAutoScroll(True)
        self.setAutoScrollMargin(TOP_ICON_SIZE * 2)
        self.setDefaultDropAction(Qt.DropAction.MoveAction)
        self.setAutoExpandDelay(1000)
        self.setAnimated(True)
        self.setMouseTracking(True)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self.show_context_menu)
        self.root = self.invisibleRootItem()
        self.emblem_cache = {}
        self.rendered_emblem_cache = {}
        self.font_name_cache = {}
        self.top_level_pixmap_cache = {
            name: QIcon.ic(icon).pixmap(TOP_ICON_SIZE, TOP_ICON_SIZE)
            for name, icon in {
                'text': 'keyboard-prefs.png',
                'styles': 'lookfeel.png',
                'fonts': 'font.png',
                'misc': 'mimetypes/dir.png',
                'images': 'view-image.png',
            }.items()
        }
        self.itemActivated.connect(self.item_double_clicked)
        self._image_preview = ImagePreviewPopup()
        self._preview_item_name = None
        self._preview_pixmap_cache = {}
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.timeout.connect(self._show_preview_now)
        self.entered.connect(self._on_item_entered)
        self.viewportEntered.connect(self._hide_preview)

    def possible_rename_requested(self, index: QModelIndex, old: str, new: str) -> None:
        if old != new:
            self.pending_renames[old] = new
            QTimer.singleShot(10, self.dispatch_pending_renames)
            item = self.itemFromIndex(index)
            assert item is not None
            item.setData(0, TEMP_NAME_ROLE, item.text(0))
            item.setText(0, new)

    def restore_temp_names(self) -> None:
        for item in self.all_files:
            q = item.data(0, TEMP_NAME_ROLE)
            if q:
                item.setText(0, q)
                item.setData(0, TEMP_NAME_ROLE, None)

    def dispatch_pending_renames(self) -> None:
        if self.pending_renames:
            if self.state() != QAbstractItemView.State.EditingState:
                pr, self.pending_renames = self.pending_renames, {}
                if len(pr) == 1:
                    old, new = tuple(pr.items())[0]
                    self.rename_requested.emit(old, new)
                else:
                    ur = {}
                    seen_vals = {c.data(0, NAME_ROLE) or '' for c in self.all_files}
                    for k, v in pr.items():
                        if v not in seen_vals:
                            seen_vals.add(v)
                            ur[k] = v
                    self.bulk_rename_requested.emit(ur)
            else:
                QTimer.singleShot(10, self.dispatch_pending_renames)

    def mimeTypes(self) -> list[str]:
        ans = QTreeWidget.mimeTypes(self)
        ans.append(CONTAINER_DND_MIMETYPE)
        return ans

    def mimeData(self, items: Iterable[QTreeWidgetItem]) -> QMimeData | None:
        ans = QTreeWidget.mimeData(self, items)
        assert ans is not None
        names = (idx.data(0, NAME_ROLE) for idx in items if idx.data(0, MIME_ROLE))
        ans.setData(CONTAINER_DND_MIMETYPE, '\n'.join(filter(None, names)).encode('utf-8'))
        return ans

    def dropMimeData(self, parent: QTreeWidgetItem | None, index: int, data: QMimeData | None, action: Qt.DropAction) -> bool:
        if not parent or data is None or not data.hasFormat(CONTAINER_DND_MIMETYPE):
            return False
        names = bytes(data.data(CONTAINER_DND_MIMETYPE)).decode('utf-8').splitlines()
        if not names:
            return False
        category = parent.data(0, CATEGORY_ROLE)
        if category is None:
            self.handle_reorder_drop(parent, index, names)
        elif category == 'text':
            self.handle_merge_drop(parent, names)
        return False  # we have to return false to prevent Qt's internal machinery from re-ordering nodes

    def handle_merge_drop(self, target_node: QTreeWidgetItem, names: list[str]) -> None:
        category_node = target_node.parent()
        current_order = {category_node.child(i).data(0, NAME_ROLE): i for i in range(category_node.childCount())}
        names = sorted(names, key=lambda x: current_order.get(x, -1))
        target_name = target_node.data(0, NAME_ROLE)
        if len(names) == 1:
            msg = _('Merge the file {0} into the file {1}?').format(elided_text(names[0]), elided_text(target_name))
        else:
            msg = _('Merge the {0} selected files into the file {1}?').format(len(names), elided_text(target_name))
        if question_dialog(self, _('Merge files'), msg, skip_dialog_name='edit-book-merge-on-drop'):
            names.append(target_name)
            names = sorted(names, key=lambda x: current_order.get(x, -1))
            self.merge_requested.emit(target_node.data(0, CATEGORY_ROLE), names, target_name)

    def handle_reorder_drop(self, category_node: QTreeWidgetItem, idx: int, names: list[str]) -> None:
        current_order = tuple(category_node.child(i).data(0, NAME_ROLE) for i in range(category_node.childCount()))
        linear_map = {category_node.child(i).data(0, NAME_ROLE): category_node.child(i).data(0, LINEAR_ROLE) for i in range(category_node.childCount())}
        order_map = {name: i for i, name in enumerate(current_order)}
        try:
            insert_before = current_order[idx]
        except IndexError:
            insert_before = None
        names = sorted(names, key=lambda x: order_map.get(x, -1))
        moved_names = frozenset(names)
        new_names = [n for n in current_order if n not in moved_names]
        try:
            insertion_point = len(new_names) if insert_before is None else new_names.index(insert_before)
        except ValueError:
            return
        new_names = new_names[:insertion_point] + names + new_names[insertion_point:]
        order = [[name, linear_map[name]] for name in new_names]
        self.request_reorder(order)

    def request_reorder(self, order: list[list[str | bool]]) -> None:
        # Ensure that all non-linear items are at the end, by making any non-linear
        # items not at the end, linear
        for i, (name, linear) in tuple(enumerate(order)):
            if not linear and i < len(order) - 1 and order[i + 1][1]:
                order[i][1] = True
        self.reorder_spine.emit(order)

    def dropEvent(self, event: QDropEvent | None) -> None:
        # the dropEvent() implementation of QTreeWidget handles InternalMoves
        # internally and is not suitable for us. QTreeView::dropEvent calls
        # dropMimeData() where we handle the drop
        QTreeView.dropEvent(self, event)

    @property
    def current_name(self) -> str:
        ci = self.currentItem()
        if ci is not None:
            return str(ci.data(0, NAME_ROLE) or '')
        return ''

    def get_state(self) -> FileListState:
        vsb = self.verticalScrollBar()
        assert vsb is not None
        s: FileListState = {'pos': vsb.value()}
        s['expanded'] = {c for c, item in self.categories.items() if item.isExpanded()}
        s['selected'] = {str(i.data(0, NAME_ROLE) or '') for i in self.selectedItems()}
        return s

    def set_state(self, state: FileListState) -> None:
        for category, item in self.categories.items():
            item.setExpanded(category in state['expanded'])
        vsb = self.verticalScrollBar()
        assert vsb is not None
        vsb.setValue(state['pos'])
        for parent in self.categories.values():
            for c in (parent.child(i) for i in range(parent.childCount())):
                name = str(c.data(0, NAME_ROLE) or '')
                if name in state['selected']:
                    c.setSelected(True)

    def item_from_name(self, name: str) -> QTreeWidgetItem | None:
        for parent in self.categories.values():
            for c in (parent.child(i) for i in range(parent.childCount())):
                q = str(c.data(0, NAME_ROLE) or '')
                if q == name:
                    return c

    def select_name(self, name: str, set_as_current_index: bool = False) -> None:
        for c in self.all_files:
            q = str(c.data(0, NAME_ROLE) or '')
            c.setSelected(q == name)
            if q == name:
                self.scrollToItem(c)
                if set_as_current_index:
                    self.setCurrentItem(c)

    def select_names(self, names: Collection[str], current_name: str | None = None) -> None:
        for c in self.all_files:
            q = str(c.data(0, NAME_ROLE) or '')
            c.setSelected(q in names)
            if q == current_name:
                self.scrollToItem(c)
                s = self.selectionModel()
                assert s is not None
                s.setCurrentIndex(self.indexFromItem(c), QItemSelectionModel.SelectionFlag.NoUpdate)

    def mark_name_as_current(self, name: str) -> None:
        current = self.item_from_name(name)
        if current is not None:
            if self.current_edited_name is not None:
                ci = self.item_from_name(self.current_edited_name)
                if ci is not None:
                    ci.setData(0, Qt.ItemDataRole.FontRole, None)
            self.current_edited_name = name
            self.mark_item_as_current(current)

    def mark_item_as_current(self, item: QTreeWidgetItem) -> None:
        font = QFont(self.font())
        font.setItalic(True)
        font.setBold(True)
        item.setData(0, Qt.ItemDataRole.FontRole, font)

    def clear_currently_edited_name(self) -> None:
        if self.current_edited_name:
            ci = self.item_from_name(self.current_edited_name)
            if ci is not None:
                ci.setData(0, Qt.ItemDataRole.FontRole, None)
        self.current_edited_name = None

    def build(self, container: Container | None, preserve_state: bool = True) -> None:
        if container is None:
            return
        self._hide_preview()
        self._preview_pixmap_cache.clear()
        if preserve_state:
            state = self.get_state()
        self.clear()
        self.root = self.invisibleRootItem()
        assert self.root is not None
        self.root.setFlags(Qt.ItemFlag.ItemIsDragEnabled)
        self.categories = {}
        for category, text, __ in category_defs():
            self.categories[category] = i = QTreeWidgetItem(self.root, 0)
            i.setText(0, text)
            i.setData(0, Qt.ItemDataRole.DecorationRole, self.top_level_pixmap_cache[category])
            f = i.font(0)
            f.setBold(True)
            i.setFont(0, f)
            i.setData(0, NAME_ROLE, category)
            flags = Qt.ItemFlag.ItemIsEnabled
            if category == 'text':
                flags |= Qt.ItemFlag.ItemIsDropEnabled
            i.setFlags(flags)

        processed, seen = {}, {}

        cover_page_name = get_cover_page_name(container)
        cover_image_name = get_raster_cover_name(container)
        manifested_names = set()
        for names in container.manifest_type_map.values():
            manifested_names |= set(names)

        def get_category(name: str, mt: str) -> str:
            category = 'misc'
            if mt.startswith('image/'):
                category = 'images'
            elif mt in OEB_FONTS:
                category = 'fonts'
            elif mt in OEB_STYLES:
                category = 'styles'
            elif mt in OEB_DOCS:
                category = 'text'
            ext = name.rpartition('.')[-1].lower()
            if ext in {'ttf', 'otf', 'woff', 'woff2'}:
                # Probably wrong mimetype in the OPF
                category = 'fonts'
            return category

        def set_display_name(name: str, item: QTreeWidgetItem) -> None:
            if tprefs['file_list_shows_full_pathname']:
                text = name
            else:
                if name in processed:
                    # We have an exact duplicate (can happen if there are
                    # duplicates in the spine)
                    item.setText(0, processed[name].text(0))
                    item.setText(1, processed[name].text(1))
                    return

                parts = name.split('/')
                text = parts.pop()
                while text in seen and parts:
                    text = parts.pop() + '/' + text

            seen[text] = item
            item.setText(0, text)
            item.setText(1, as_hex_unicode(numeric_sort_key(text)))

        def render_emblems(item: QTreeWidgetItem, emblems: Iterable[str]) -> None:
            emblems = tuple(emblems)
            if not emblems:
                return
            icon = self.rendered_emblem_cache.get(emblems, None)
            if icon is None:
                pixmaps = []
                for emblem in emblems:
                    pm = self.emblem_cache.get(emblem, None)
                    if pm is None:
                        pm = self.emblem_cache[emblem] = QIcon.ic(emblem).pixmap(self.iconSize())
                    pixmaps.append(pm)
                num = len(pixmaps)
                w, h = pixmaps[0].width(), pixmaps[0].height()
                if num == 1:
                    icon = self.rendered_emblem_cache[emblems] = QIcon(pixmaps[0])
                else:
                    canvas = QPixmap((num * w) + ((num - 1) * 2), h)
                    canvas.setDevicePixelRatio(pixmaps[0].devicePixelRatio())
                    canvas.fill(Qt.GlobalColor.transparent)
                    painter = QPainter(canvas)
                    for i, pm in enumerate(pixmaps):
                        painter.drawPixmap(int(i * (w + 2) / canvas.devicePixelRatio()), 0, pm)
                    painter.end()
                    icon = self.rendered_emblem_cache[emblems] = canvas
            item.setData(0, Qt.ItemDataRole.DecorationRole, icon)

        cannot_be_renamed = container.names_that_must_not_be_changed
        ncx_mime = guess_type('a.ncx')
        nav_items = frozenset(container.manifest_items_with_property('nav'))

        def create_item(name: str, linear: bool | None = None) -> QTreeWidgetItem:
            imt = container.mime_map.get(name, guess_type(name))
            icat = get_category(name, imt)
            category = 'text' if linear is not None else ({'text': 'misc'}.get(icat, icat))
            item = QTreeWidgetItem(self.categories['text' if linear is not None else category], 1)
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
            if category == 'text':
                flags |= Qt.ItemFlag.ItemIsDragEnabled | Qt.ItemFlag.ItemIsDropEnabled
            if name not in cannot_be_renamed:
                flags |= Qt.ItemFlag.ItemIsEditable
            item.setFlags(flags)
            item.setStatusTip(0, _('Full path: ') + name)
            item.setData(0, NAME_ROLE, name)
            item.setData(0, CATEGORY_ROLE, category)
            item.setData(0, LINEAR_ROLE, bool(linear))
            item.setData(0, MIME_ROLE, imt)

            set_display_name(name, item)
            tooltips = []
            emblems = []
            if name in {cover_page_name, cover_image_name}:
                emblems.append('default_cover.png')
                tooltips.append(_('This file is the cover %s for this book') % (_('image') if name == cover_image_name else _('page')))
            if name in container.opf_name:
                emblems.append('metadata.png')
                tooltips.append(_('This file contains all the metadata and book structure information'))
            if imt == ncx_mime or name in nav_items:
                emblems.append('toc.png')
                tooltips.append(_('This file contains the metadata table of contents'))
            if name not in manifested_names and not container.ok_to_be_unmanifested(name):
                emblems.append('dialog_question.png')
                tooltips.append(_('This file is not listed in the book manifest'))
            if linear is False:
                emblems.append('arrow-down.png')
                tooltips.append(_('This file is marked as non-linear in the spine\nDrag it to the top to make it linear'))
            if linear is None and icat == 'text':
                # Text item outside spine
                emblems.append('dialog_warning.png')
                tooltips.append(_('This file is a text file that is not referenced in the spine'))
            if category == 'text' and name in processed:
                # Duplicate entry in spine
                emblems.append('dialog_error.png')
                tooltips.append(_('This file occurs more than once in the spine'))
            if category == 'fonts' and name.rpartition('.')[-1].lower() in ('ttf', 'otf'):
                fname = self.get_font_family_name(name)
                if fname:
                    tooltips.append(fname)
                else:
                    emblems.append('dialog_error.png')
                    tooltips.append(_('Not a valid font'))

            render_emblems(item, emblems)
            if tooltips:
                item.setData(0, Qt.ItemDataRole.ToolTipRole, '\n'.join(tooltips))
            return item

        for name, linear in container.spine_names:
            processed[name] = create_item(name, linear=linear)

        for name in container.name_path_map:
            if name in processed:
                continue
            processed[name] = create_item(name)

        for name, c in self.categories.items():
            c.setExpanded(True)
            if name != 'text':
                c.sortChildren(1, Qt.SortOrder.AscendingOrder)

        if preserve_state:
            self.set_state(state)

        if self.current_edited_name:
            item = self.item_from_name(self.current_edited_name)
            if item is not None:
                self.mark_item_as_current(item)

    def get_font_family_name(self, name: str) -> str | None:
        try:
            with current_container().open(name) as f:
                f.seek(0, os.SEEK_END)
                sz = f.tell()
        except Exception:
            sz = 0
        key = name, sz
        if key not in self.font_name_cache:
            raw = current_container().raw_data(name, decode=False)
            try:
                ans = get_font_names(raw)[-1]
            except Exception:
                ans = None
            self.font_name_cache[key] = ans
        return self.font_name_cache[key]

    def select_all_in_category(self, cname: str) -> None:
        parent = self.categories[cname]
        for c in (parent.child(i) for i in range(parent.childCount())):
            c.setSelected(True)

    def deselect_all_in_category(self, cname: str) -> None:
        parent = self.categories[cname]
        for c in (parent.child(i) for i in range(parent.childCount())):
            c.setSelected(False)

    def show_context_menu(self, point: QPoint) -> None:
        item = self.itemAt(point)
        if item is None:
            return
        if item in self.categories.values():
            m = self.build_category_context_menu(item)
        else:
            m = self.build_item_context_menu(item)
        if m is not None and len(list(m.actions())) > 0:
            m.popup(self.mapToGlobal(point))

    def build_category_context_menu(self, item: QTreeWidgetItem) -> QMenu:
        m = QMenu(self)
        cn = str(item.data(0, NAME_ROLE) or '')
        if cn:
            name = item.data(0, Qt.ItemDataRole.DisplayRole)
            m.addAction(_('Select all {} files').format(name), partial(self.select_all_in_category, cn))
            m.addAction(_('De-select all {} files').format(name), partial(self.deselect_all_in_category, cn))
        return m

    def build_item_context_menu(self, item: QTreeWidgetItem) -> QMenu:
        m = QMenu(self)
        sel = self.selectedItems()
        num = len(sel)
        container = current_container()
        ci = self.currentItem()
        if ci is not None:
            cn = str(ci.data(0, NAME_ROLE) or '')
            mt = str(ci.data(0, MIME_ROLE) or '')
            cat = str(ci.data(0, CATEGORY_ROLE) or '')
            n = elided_text(cn.rpartition('/')[-1])
            m.addAction(QIcon.ic('save.png'), _('Export %s') % n, partial(self.export, cn))
            if cn not in container.names_that_must_not_be_changed and cn not in container.names_that_must_not_be_removed and mt not in OEB_FONTS:
                m.addAction(_('Replace %s with file...') % n, partial(self.replace, cn))
            if num > 1:
                m.addAction(QIcon.ic('save.png'), _('Export all %d selected files') % num, self.export_selected)
            if cn not in container.names_that_must_not_be_changed:
                self.add_open_with_actions(m, cn)

            m.addSeparator()

            m.addAction(QIcon.ic('modified.png'), _('&Rename %s') % n, self.edit_current_item)
            if is_raster_image(mt):
                m.addAction(QIcon.ic('default_cover.png'), _('Mark %s as cover image') % n, partial(self.mark_as_cover, cn))
            elif current_container().SUPPORTS_TITLEPAGES and mt in OEB_DOCS and cat == 'text':
                m.addAction(QIcon.ic('default_cover.png'), _('Mark %s as cover page') % n, partial(self.mark_as_titlepage, cn))
            if mt in OEB_DOCS and cat in ('text', 'misc') and current_container().opf_version_parsed.major > 2:
                m.addAction(QIcon.ic('toc.png'), _('Mark %s as Table of Contents') % n, partial(self.mark_as_nav, cn))
            m.addSeparator()

        if num > 0:
            m.addSeparator()
            if num > 1:
                m.addAction(QIcon.ic('modified.png'), _('&Bulk rename the selected files'), self.request_bulk_rename)
            m.addAction(
                QIcon.ic('modified.png'),
                _('Change the file extensions for the selected files'),
                self.request_change_ext,
            )
            m.addAction(
                QIcon.ic('trash.png'),
                ngettext('&Delete the selected file', '&Delete the {} selected files', num).format(num),
                self.request_delete,
            )
            m.addAction(
                QIcon.ic('edit-copy.png'),
                ngettext(
                    '&Copy the selected file to another editor instance',
                    '&Copy the {} selected files to another editor instance',
                    num,
                ).format(num),
                self.copy_selected_files,
            )
            m.addSeparator()
        _cb = qapplication_or_fail().clipboard()
        assert _cb is not None
        md = _cb.mimeData()
        assert md is not None
        if md.hasUrls() and md.hasFormat(FILE_COPY_MIME):
            import json

            name_map = json.loads(bytes(md.data(FILE_COPY_MIME)))
            m.addAction(
                ngettext(
                    _('Paste file from other editor instance'),
                    _('Paste {} files from other editor instance'),
                    len(name_map),
                ).format(len(name_map)),
                self.paste_from_other_instance,
            )

        selected_map = defaultdict(list)
        for item in sel:
            selected_map[str(item.data(0, CATEGORY_ROLE) or '')].append(str(item.data(0, NAME_ROLE) or ''))

        for items in selected_map.values():
            items.sort(key=self.index_of_name)

        if selected_map['text']:
            m.addAction(
                QIcon.ic('format-text-color.png'),
                _('Link &stylesheets...'),
                partial(self.link_stylesheets, selected_map['text']),
            )

        if len(selected_map['text']) > 1:
            m.addAction(
                QIcon.ic('merge.png'),
                _('&Merge selected text files'),
                partial(self.start_merge, 'text', selected_map['text']),
            )
        if len(selected_map['styles']) > 1:
            m.addAction(
                QIcon.ic('merge.png'),
                _('&Merge selected style files'),
                partial(self.start_merge, 'styles', selected_map['styles']),
            )
        return m

    def choose_open_with(self, file_name: str, fmt: str) -> None:
        from calibre.gui2.open_with import choose_program

        entry = choose_program(fmt, self)
        if entry is not None:
            self.open_with(file_name, fmt, entry)

    def open_with(self, file_name: str, fmt: str, entry: Entry) -> None:
        self.open_file_with.emit(file_name, fmt, entry)

    def index_of_name(self, name: str) -> tuple[str | None, int]:
        for category, parent in self.categories.items():
            for i in range(parent.childCount()):
                item = parent.child(i)
                if str(item.data(0, NAME_ROLE) or '') == name:
                    return category, i
        return (None, -1)

    def merge_files(self) -> None:
        sel = self.selectedItems()
        selected_map = defaultdict(list)
        for item in sel:
            selected_map[str(item.data(0, CATEGORY_ROLE) or '')].append(str(item.data(0, NAME_ROLE) or ''))

        for items in selected_map.values():
            items.sort(key=self.index_of_name)
        if len(selected_map['text']) > 1:
            self.start_merge('text', selected_map['text'])
        elif len(selected_map['styles']) > 1:
            self.start_merge('styles', selected_map['styles'])
        else:
            error_dialog(
                self,
                _('Cannot merge'),
                _('No files selected. Select two or more HTML files or two or more CSS files in the Files browser before trying to merge'),
                show=True,
            )

    def start_merge(self, category: str, names: list[str]) -> None:
        d = MergeDialog(names, self)
        if d.exec() == QDialog.DialogCode.Accepted and d.ans:
            self.merge_requested.emit(category, names, d.ans)

    def edit_current_item(self) -> None:
        if not current_container().SUPPORTS_FILENAMES:
            error_dialog(
                self,
                _('Cannot rename'),
                _(
                    '%s books do not support file renaming as they do not use file names'
                    ' internally. The filenames you see are automatically generated from the'
                    ' internal structures of the original file.'
                )
                % current_container().book_type.upper(),
                show=True,
            )
            return
        if self.currentItem() is not None:
            self.editItem(self.currentItem())

    def mark_as_cover(self, name: str) -> None:
        self.mark_requested.emit(name, 'cover')

    def mark_as_titlepage(self, name: str) -> None:
        first = str(self.categories['text'].child(0).data(0, NAME_ROLE) or '') == name
        move_to_start = False
        if not first:
            move_to_start = question_dialog(
                self,
                _('Not first item'),
                _('%s is not the first text item. You should only mark the first text item as cover. Do you want to make it the first item?')
                % elided_text(name),
                skip_dialog_name='edit-book-mark-as-titlepage-move-confirm',
                skip_dialog_skip_precheck=False,
            )
        self.mark_requested.emit(name, f'titlepage:{move_to_start!r}')

    def mark_as_nav(self, name: str) -> None:
        self.mark_requested.emit(name, 'nav')

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        assert event is not None
        k = event.key()
        mods = event.modifiers() & (
            Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.MetaModifier
        )
        if k in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            event.accept()
            self.request_delete()
        elif mods == (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier):
            m = self.categories['text'].childCount()
            amt = {
                Qt.Key.Key_Up: -1,
                Qt.Key.Key_Down: 1,
                Qt.Key.Key_Home: -m,
                Qt.Key.Key_End: m,
                Qt.Key.Key_Left: -m,
                Qt.Key.Key_Right: m,
            }.get(k)
            if amt is not None:
                event.accept()
                self.move_selected_text_items(amt)
            else:
                return QTreeWidget.keyPressEvent(self, event)
        else:
            return QTreeWidget.keyPressEvent(self, event)

    def request_rename_common(self) -> list[str] | None:
        if not current_container().SUPPORTS_FILENAMES:
            error_dialog(
                self,
                _('Cannot rename'),
                _(
                    '%s books do not support file renaming as they do not use file names'
                    ' internally. The filenames you see are automatically generated from the'
                    ' internal structures of the original file.'
                )
                % current_container().book_type.upper(),
                show=True,
            )
            return
        names = {str(item.data(0, NAME_ROLE) or '') for item in self.selectedItems()}
        bad = names & current_container().names_that_must_not_be_changed
        if bad:
            error_dialog(
                self,
                _('Cannot rename'),
                _('The file(s) %s cannot be renamed.') % ('<b>{}</b>'.format(', '.join(bad))),
                show=True,
            )
            return
        names = sorted(names, key=self.index_of_name)
        return names

    def request_bulk_rename(self) -> None:
        names = self.request_rename_common()
        if names is not None:
            categories = Counter(str(item.data(0, CATEGORY_ROLE) or '') for item in self.selectedItems())
            settings = get_bulk_rename_settings(self, len(names), category=categories.most_common(1)[0][0], allow_spine_order=True)
            fmt, num = settings['prefix'], settings['start']
            if fmt is not None and num is not None:

                def change_name(name: str, num: int) -> str:
                    parts = name.split('/')
                    base, ext = parts[-1].rpartition('.')[0::2]
                    parts[-1] = (fmt % num) + '.' + ext
                    return '/'.join(parts)

                if settings['spine_order']:
                    order_map = get_spine_order_for_all_files(current_container())
                    select_map = {n: i for i, n in enumerate(names)}

                    def key(n: str) -> tuple[int, int]:
                        return order_map.get(n, (sys.maxsize, select_map[n]))

                    name_map = {n: change_name(n, num + i) for i, n in enumerate(sorted(names, key=key))}
                else:
                    name_map = {n: change_name(n, num + i) for i, n in enumerate(names)}
                self.bulk_rename_requested.emit(name_map)

    def request_change_ext(self) -> None:
        names = self.request_rename_common()
        if names is not None:
            text, ok = QInputDialog.getText(self, _('Rename files'), _('New file extension:'))
            if ok and text:
                ext = text.lstrip('.')

                def change_name(name: str) -> str:
                    base = posixpath.splitext(name)[0]
                    return base + '.' + ext

                name_map = {n: change_name(n) for n in names}
                self.bulk_rename_requested.emit(name_map)

    @property
    def selected_names(self) -> set[str]:
        ans = {str(item.data(0, NAME_ROLE) or '') for item in self.selectedItems()}
        ans.discard('')
        return ans

    @property
    def selected_names_in_order(self) -> Iterator[str]:
        root = self.invisibleRootItem()
        assert root is not None
        for i in range(root.childCount()):
            category_item = root.child(i)
            assert category_item is not None
            for j in range(category_item.childCount()):
                child = category_item.child(j)
                assert child is not None
                if child.isSelected():
                    name = child.data(0, NAME_ROLE)
                    if name:
                        yield name

    def move_selected_text_items(self, amt: int) -> bool:
        parent = self.categories['text']
        children = tuple(parent.child(i) for i in range(parent.childCount()))
        selected_names = tuple(c.data(0, NAME_ROLE) for c in children if c.isSelected())
        if not selected_names or amt == 0:
            return False
        current_order = tuple(c.data(0, NAME_ROLE) for c in children)
        linear_map = {c.data(0, NAME_ROLE): c.data(0, LINEAR_ROLE) for c in children}
        order_map = {name: i for i, name in enumerate(current_order)}
        new_order = list(current_order)
        changed = False
        items = reversed(selected_names) if amt > 0 else selected_names
        if amt < 0:
            items = selected_names
            delta = max(amt, -order_map[selected_names[0]])
        else:
            items = reversed(selected_names)
            delta = min(amt, len(children) - 1 - order_map[selected_names[-1]])
        for name in items:
            i = order_map[name]
            new_i = min(max(0, i + delta), len(current_order) - 1)
            if new_i != i:
                changed = True
                del new_order[i]
                new_order.insert(new_i, name)
        if changed:
            self.request_reorder([[n, linear_map[n]] for n in new_order])
        return changed

    def copy_selected_files(self) -> None:
        self.initiate_file_copy.emit(tuple(self.selected_names_in_order))

    def paste_from_other_instance(self) -> None:
        self.initiate_file_paste.emit()

    def request_delete(self) -> int | None:
        names = self.selected_names
        bad = names & current_container().names_that_must_not_be_removed
        if bad:
            return error_dialog(
                self,
                _('Cannot delete'),
                _('The file(s) %s cannot be deleted.') % ('<b>{}</b>'.format(', '.join(bad))),
                show=True,
            )

        text = self.categories['text']
        children = (text.child(i) for i in range(text.childCount()))
        spine_removals = [(str(item.data(0, NAME_ROLE) or ''), item.isSelected()) for item in children]
        other_removals = {str(item.data(0, NAME_ROLE) or '') for item in self.selectedItems() if str(item.data(0, CATEGORY_ROLE) or '') != 'text'}
        self.delete_requested.emit(spine_removals, other_removals)

    def delete_done(self, spine_removals: Iterable[tuple[str, bool]], other_removals: Collection[str]) -> None:
        removals = []
        for i, (name, remove) in enumerate(spine_removals):
            if remove:
                removals.append(self.categories['text'].child(i))
        for category, parent in self.categories.items():
            if category != 'text':
                for i in range(parent.childCount()):
                    child = parent.child(i)
                    if str(child.data(0, NAME_ROLE) or '') in other_removals:
                        removals.append(child)

        # The sorting by index is necessary otherwise Qt crashes with recursive
        # repaint detected message
        for c in sorted(removals, key=lambda x: x.parent().indexOfChild(x), reverse=True):
            sip.delete(c)

        # A bug in the raster paint engine on linux causes a crash if the scrollbar
        # is at the bottom and the delete happens to cause the scrollbar to
        # update
        b = self.verticalScrollBar()
        assert b is not None
        if b.value() == b.maximum():
            b.setValue(b.minimum())
            QTimer.singleShot(0, lambda: b.setValue(b.maximum()))

    def __enter__(self) -> None:
        self.ordered_selected_indexes = True

    def __exit__(self, *args: object) -> None:
        self.ordered_selected_indexes = False

    def selectedIndexes(self) -> list[QModelIndex]:
        ans = QTreeWidget.selectedIndexes(self)
        if self.ordered_selected_indexes:
            ans = sorted(ans, key=lambda idx: idx.row())
        return ans

    def item_double_clicked(self, item: QTreeWidgetItem, column: int) -> None:
        category = str(item.data(0, CATEGORY_ROLE) or '')
        if category:
            self._request_edit(item)

    def _request_edit(self, item: QTreeWidgetItem) -> None:
        category = str(item.data(0, CATEGORY_ROLE) or '')
        mime = str(item.data(0, MIME_ROLE) or '')
        name = str(item.data(0, NAME_ROLE) or '')
        syntax = {'text': 'html', 'styles': 'css'}.get(category, None)
        self.edit_file.emit(name, syntax, mime)

    def request_edit(self, name: str) -> None:
        item = self.item_from_name(name)
        if item is not None:
            self._request_edit(item)
        else:
            error_dialog(self, _('Cannot edit'), _('No item with the name %s was found') % name, show=True)

    def edit_next_file(self, currently_editing: str | None = None, backwards: bool = False) -> bool:
        category = self.categories['text']
        seen_current = False
        items = (category.child(i) for i in range(category.childCount()))
        if backwards:
            items = reversed(tuple(items))
        for item in items:
            name = str(item.data(0, NAME_ROLE) or '')
            if seen_current:
                self._request_edit(item)
                return True
            if currently_editing == name:
                seen_current = True
        return False

    @property
    def all_files(self) -> Iterator[QTreeWidgetItem]:
        return (category.child(i) for category in self.categories.values() for i in range(category.childCount()))

    @property
    def searchable_names(self) -> dict[str, OrderedDict[str, str | None]]:
        ans: dict[str, OrderedDict[str, str | None]] = {'text': OrderedDict(), 'styles': OrderedDict(), 'selected': OrderedDict(), 'open': OrderedDict()}
        for item in self.all_files:
            category = str(item.data(0, CATEGORY_ROLE) or '')
            mime = str(item.data(0, MIME_ROLE) or '')
            name = str(item.data(0, NAME_ROLE) or '')
            ok = category in {'text', 'styles'}
            if ok:
                ans[category][name] = syntax_from_mime(name, mime)
            if not ok:
                if category == 'misc':
                    ok = mime in {guess_type('a.' + x) for x in ('opf', 'ncx', 'txt', 'xml')}
                elif category == 'images':
                    ok = mime == guess_type('a.svg')
            if ok:
                cats = []
                if item.isSelected():
                    cats.append('selected')
                if name in editors:
                    cats.append('open')
                for cat in cats:
                    ans[cat][name] = syntax_from_mime(name, mime)
        return ans

    def export(self, name: str) -> None:
        path = choose_save_file(
            self,
            'tweak_book_export_file',
            _('Choose location'),
            filters=[(_('Files'), [name.rpartition('.')[-1].lower()])],
            all_files=False,
            initial_filename=name.rsplit('/', 1)[-1],
        )
        if path:
            self.export_requested.emit(name, path)

    def export_selected(self) -> None:
        names = self.selected_names
        if not names:
            return
        path = choose_dir(self, 'tweak_book_export_selected', _('Choose location'))
        if path:
            self.export_requested.emit(names, path)

    def replace(self, name: str) -> None:
        c = current_container()
        mt = c.mime_map[name]
        oext = name.rpartition('.')[-1].lower()
        filters = [oext]
        fname = _('Files')
        if mt in OEB_DOCS:
            fname = _('HTML files')
            filters = 'html htm xhtm xhtml shtml'.split()
        elif is_raster_image(mt):
            fname = _('Images')
            filters = 'jpeg jpg gif png'.split()
        path = choose_files(self, 'tweak_book_import_file', _('Choose file'), filters=[(fname, filters)], select_only_single_file=True)
        if not path:
            return
        path = path[0]
        ext = path.rpartition('.')[-1].lower()
        force_mt = None
        if mt in OEB_DOCS:
            force_mt = c.guess_type('a.html')
        nname = os.path.basename(path)
        nname, ext = nname.rpartition('.')[0::2]
        nname = nname + '.' + ext.lower()
        self.replace_requested.emit(name, path, nname, force_mt)

    def link_stylesheets(self, names: list[str]) -> int | None:
        s = self.categories['styles']
        sheets = [str(s.child(i).data(0, NAME_ROLE) or '') for i in range(s.childCount())]
        if not sheets:
            return error_dialog(
                self,
                _('No stylesheets'),
                _('This book currently has no stylesheets. You must first create a stylesheet before linking it.'),
                show=True,
            )
        d = QDialog(self)
        l = QVBoxLayout(d)
        d.setLayout(l)
        d.setWindowTitle(_('Choose stylesheets'))
        la = QLabel(_('Choose the stylesheets to link. Drag and drop to re-arrange'))

        la.setWordWrap(True)
        l.addWidget(la)
        s = QListWidget(d)
        l.addWidget(s)
        s.setDragEnabled(True)
        s.setDropIndicatorShown(True)
        s.setDragDropMode(QAbstractItemView.DragDropMode.InternalMove)
        s.setAutoScroll(True)
        s.setDefaultDropAction(Qt.DropAction.MoveAction)
        for name in sheets:
            i = QListWidgetItem(name, s)
            flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsDragEnabled | Qt.ItemFlag.ItemIsSelectable
            i.setFlags(flags)
            i.setCheckState(Qt.CheckState.Checked)
        r = QCheckBox(_('Remove existing links to stylesheets'))
        r.setChecked(tprefs['remove_existing_links_when_linking_sheets'])
        l.addWidget(r)
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept), bb.rejected.connect(d.reject)
        l.addWidget(bb)
        if d.exec() == QDialog.DialogCode.Accepted:
            tprefs['remove_existing_links_when_linking_sheets'] = r.isChecked()
            sheets = []
            for il in range(s.count()):
                item_il = s.item(il)
                assert item_il is not None
                if item_il.checkState() == Qt.CheckState.Checked:
                    sheets.append(str(item_il.text()))
            if sheets:
                self.link_stylesheets_requested.emit(names, sheets, r.isChecked())

    # --- image hover preview ---

    def leaveEvent(self, a0: QEvent | None) -> None:
        QTreeWidget.leaveEvent(self, a0)
        self._hide_preview()

    def _on_item_entered(self, index: QModelIndex) -> None:
        item = self.itemFromIndex(index)
        if item is None or str(item.data(0, CATEGORY_ROLE) or '') != 'images':
            self._hide_preview()
            return
        name = str(item.data(0, NAME_ROLE) or '')
        if not name or name == self._preview_item_name:
            return
        if not sip.isdeleted(self._image_preview):
            self._image_preview.hide()
        self._preview_item_name = name
        self._preview_timer.start(400)

    def _hide_preview(self) -> None:
        self._preview_timer.stop()
        self._preview_item_name = None
        if not sip.isdeleted(self._image_preview):
            self._image_preview.hide()

    def _show_preview_now(self) -> None:
        name = self._preview_item_name
        if not name:
            return
        item = self.item_from_name(name)
        if item is None:
            self._preview_item_name = None
            return
        pixmap = self._load_preview_pixmap(name)
        if pixmap.isNull():
            return
        pos = self._compute_preview_pos(item, pixmap)
        if pos is not None:
            self._image_preview.show_for(pixmap, pos)

    def _load_preview_pixmap(self, name: str) -> QPixmap:
        if name in self._preview_pixmap_cache:
            return self._preview_pixmap_cache[name]
        pixmap = QPixmap()
        try:
            raw = current_container().raw_data(name, decode=False)
            pixmap.loadFromData(raw)
        except Exception:
            pass
        self._preview_pixmap_cache[name] = pixmap
        return pixmap

    def _compute_preview_pos(self, item: QTreeWidgetItem, pixmap: QPixmap) -> QPoint | None:
        dpr = max(1.0, pixmap.devicePixelRatio())
        lw = pixmap.width() / dpr
        lh = pixmap.height() / dpr
        scale = min(PREVIEW_MAX_SIZE / max(lw, 1), PREVIEW_MAX_SIZE / max(lh, 1), 1.0)
        pw = max(1, int(lw * scale))
        ph = max(1, int(lh * scale))

        vp = self.viewport()
        if vp is None:
            return None
        item_rect = self.visualItemRect(item)
        item_center_screen = vp.mapToGlobal(QPoint(0, item_rect.center().y()))

        # Walk up to find the enclosing QDockWidget
        dock = self.parent()
        while dock is not None and not isinstance(dock, QDockWidget):
            dock = dock.parent()

        if dock is not None and not dock.isFloating():
            # Docked: check which side the dock is on
            mw = dock.parent()
            while mw is not None and not isinstance(mw, QMainWindow):
                mw = mw.parent()
            if mw is not None and mw.dockWidgetArea(dock) == Qt.DockWidgetArea.RightDockWidgetArea:
                x = dock.mapToGlobal(QPoint(0, 0)).x() - pw - PREVIEW_GAP
            else:
                x = dock.mapToGlobal(QPoint(dock.width(), 0)).x() + PREVIEW_GAP
        elif dock is not None:
            # Floating dock window: show to the right (or left if near screen edge)
            x = dock.frameGeometry().right() + PREVIEW_GAP
        else:
            x = vp.mapToGlobal(QPoint(vp.width(), 0)).x() + PREVIEW_GAP

        y = item_center_screen.y() - ph // 2

        screen = self.screen()
        if screen is not None:
            sg = screen.availableGeometry()
            if x + pw > sg.right():
                # Not enough space on the right; try the left side of the dock
                if dock is not None:
                    x = (dock.frameGeometry().left() if dock.isFloating() else dock.mapToGlobal(QPoint(0, 0)).x()) - pw - PREVIEW_GAP
                else:
                    x = sg.right() - pw
            x = max(sg.left(), min(x, sg.right() - pw))
            y = max(sg.top(), min(y, sg.bottom() - ph))

        return QPoint(x, y)

    # --- end image hover preview ---


class NewFileDialog(QDialog):  # {{{
    def __init__(self, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        self.l = l = QVBoxLayout()
        self.setLayout(l)
        self.la = la = QLabel(
            _(
                'Choose a name for the new (blank) file. To place the file in a'
                ' specific folder in the book, include the folder name, for example: <i>text/chapter1.html'
            )
        )
        la.setWordWrap(True)
        self.setWindowTitle(_('Choose file'))
        l.addWidget(la)
        self.name = n = QLineEdit(self)
        n.textChanged.connect(self.update_ok)
        l.addWidget(n)
        self.link_css = lc = QCheckBox(_('Automatically add style-sheet links into new HTML files'))
        lc.setChecked(tprefs['auto_link_stylesheets'])
        l.addWidget(lc)
        self.err_label = la = QLabel('')
        la.setWordWrap(True)
        l.addWidget(la)
        self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        l.addWidget(bb)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.imp_button = b = bb.addButton(_('Import resource file (image/font/etc.)'), QDialogButtonBox.ButtonRole.ActionRole)
        assert b is not None
        b.setIcon(QIcon.ic('view-image.png'))
        b.setToolTip(_('Import a file from your computer as a new file into the book.'))
        b.clicked.connect(self.import_file)

        self.ok_button = bb.button(QDialogButtonBox.StandardButton.Ok)

        self.file_data = b''
        self.using_template = False
        self.setMinimumWidth(350)

    def show_error(self, msg: str) -> bool:
        self.err_label.setText('<p style="color:red">' + msg)
        return False

    def import_file(self) -> None:
        path = choose_files(self, 'tweak-book-new-resource-file', _('Choose file'), select_only_single_file=True)
        if path:
            self.do_import_file(path[0])

    def do_import_file(self, path: str, hide_button: bool = False) -> None:
        self.link_css.setVisible(False)
        with open(path, 'rb') as f:
            self.file_data = f.read()
        name = os.path.basename(path)
        fmap = get_recommended_folders(current_container(), (name,))
        if fmap[name]:
            name = '/'.join((fmap[name], name))
        self.name.setText(name)
        self.la.setText(_('Choose a name for the imported file'))
        if hide_button:
            imp_button = self.imp_button
            assert imp_button is not None
            imp_button.setVisible(False)

    @property
    def name_is_ok(self) -> bool:
        return name_is_ok(str(self.name.text()), self.show_error)

    def update_ok(self, *args: object) -> None:
        ok_button = self.ok_button
        assert ok_button is not None
        ok_button.setEnabled(self.name_is_ok)

    def accept(self) -> None:
        if not self.name_is_ok:
            error_dialog(
                self,
                _('No name specified'),
                _('You must specify a name for the new file, with an extension, for example, chapter1.html'),
                show=True,
            )
            return
        tprefs['auto_link_stylesheets'] = self.link_css.isChecked()
        name = str(self.name.text())
        name, ext = name.rpartition('.')[0::2]
        name = (name + '.' + ext.lower()).replace('\\', '/')
        mt = guess_type(name)
        if not self.file_data:
            if mt in OEB_DOCS:
                self.file_data = template_for('html').encode('utf-8')
                if tprefs['auto_link_stylesheets']:
                    data = add_stylesheet_links(current_container(), name, self.file_data)
                    if data is not None:
                        self.file_data = data
                self.using_template = True
            elif mt in OEB_STYLES:
                self.file_data = template_for('css').encode('utf-8')
                self.using_template = True
        self.file_name = name
        QDialog.accept(self)


# }}}


class MergeDialog(QDialog):  # {{{
    def __init__(self, names: list[str], parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        self.names = names
        self.setWindowTitle(_('Choose master file'))
        self.l = l = QVBoxLayout()
        self.setLayout(l)
        self.la = la = QLabel(_('Choose the master file. All selected files will be merged into the master file:'))
        la.setWordWrap(True)
        l.addWidget(la)
        self.sa = sa = QScrollArea(self)
        l.addWidget(sa)
        self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        l.addWidget(bb)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        self.w = w = QWidget(self)
        wl = QVBoxLayout()
        w.setLayout(wl)

        buttons = self.buttons = [QRadioButton(n) for n in names]
        buttons[0].setChecked(True)
        for i in buttons:
            wl.addWidget(i)
        sa.setWidget(w)

        self.resize(self.sizeHint() + QSize(150, 20))

    @property
    def ans(self) -> str | None:
        for n, b in zip(self.names, self.buttons):
            if b.isChecked():
                return n


# }}}


class FileListWidget(QWidget):
    if TYPE_CHECKING:
        # These methods are forwarded from self.file_list in __init__
        def delete_done(self, spine_removals: Iterable[tuple[str, bool]], other_removals: Collection[str]) -> None: ...
        def select_name(self, name: str, set_as_current_index: bool = False) -> None: ...
        def select_names(self, names: Collection[str], current_name: str | None = None) -> None: ...
        def request_edit(self, name: str) -> None: ...
        def mark_name_as_current(self, name: str) -> None: ...
        def clear_currently_edited_name(self) -> None: ...

    def __init__(self, parent: QWidget | None = None) -> None:
        QWidget.__init__(self, parent)
        self.setLayout(QGridLayout(self))
        self.file_list = FileList(self)
        layout = self.layout()
        assert layout is not None
        layout.addWidget(self.file_list)
        layout.setContentsMargins(0, 0, 0, 0)
        self.forwarded_signals = {k for k, o in vars(self.file_list.__class__).items() if isinstance(o, pyqtSignal) and '_' in k and not hasattr(self, k)}
        for x in (
            'delete_done',
            'select_name',
            'select_names',
            'request_edit',
            'mark_name_as_current',
            'clear_currently_edited_name',
        ):
            setattr(self, x, getattr(self.file_list, x))
        self.setFocusProxy(self.file_list)
        self.edit_next_file = self.file_list.edit_next_file

    def merge_completed(self, master_name: str) -> None:
        self.file_list.select_name(master_name, set_as_current_index=True)

    def build(self, container: Container | None, preserve_state: bool = True) -> None:
        self.file_list.build(container, preserve_state=preserve_state)

    def restore_temp_names(self) -> None:
        self.file_list.restore_temp_names()

    def merge_files(self) -> None:
        self.file_list.merge_files()

    @property
    def searchable_names(self) -> dict[str, OrderedDict[str, str | None]]:
        return self.file_list.searchable_names

    @property
    def current_name(self) -> str:
        return self.file_list.current_name

    def __getattr__(self, name: str) -> pyqtBoundSignal:
        if name in object.__getattribute__(self, 'forwarded_signals'):
            return getattr(self.file_list, name)
        raise AttributeError(name)
