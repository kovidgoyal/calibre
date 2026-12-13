#!/usr/bin/env python
# License: GPLv3 Copyright: 2023, Kovid Goyal <kovid at kovidgoyal.net>

import os
import posixpath
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from math import ceil
from typing import TYPE_CHECKING

from qt.core import (
    QAbstractItemView,
    QAbstractListModel,
    QComboBox,
    QCursor,
    QDialogButtonBox,
    QDropEvent,
    QHBoxLayout,
    QIcon,
    QItemSelection,
    QItemSelectionModel,
    QLabel,
    QLineEdit,
    QListView,
    QMenu,
    QPushButton,
    QRect,
    QSize,
    QStyle,
    QStyledItemDelegate,
    Qt,
    QTextDocument,
    QTimer,
    QVBoxLayout,
    pyqtSignal,
    sip,
)

from calibre import human_readable, prepare_string_for_xml
from calibre.constants import ismacos
from calibre.db.constants import DATA_DIR_NAME, DATA_FILE_PATTERN
from calibre.gui2 import choose_files, error_dialog, file_icon_provider, gprefs, open_local_file, question_dialog
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.open_with import choose_program, edit_programs, populate_menu, run_program
from calibre.gui2.widgets2 import Dialog
from calibre.utils.date import local_tz
from calibre.utils.icu import primary_sort_key
from calibre.utils.localization import _
from calibre_extensions.progress_indicator import set_no_activate_on_click

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Sequence

    from _typeshed import SupportsRichComparison
    from qt.core import QAbstractItemModel, QKeyEvent, QModelIndex, QObject, QPainter, QPoint, QStyleOptionViewItem, QWidget

    from calibre.db.cache import Cache, ExtraFile
    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.open_with import Entry

NAME_ROLE = Qt.ItemDataRole.UserRole


class Delegate(QStyledItemDelegate):
    rename_requested = pyqtSignal(int, str)
    doc_size = None

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, QLineEdit)
        newname = editor.text()
        oldname = index.data(NAME_ROLE) or ''
        if newname != oldname:
            self.rename_requested.emit(index.row(), newname)

    def setEditorData(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, QLineEdit)
        name = index.data(NAME_ROLE) or ''
        # We do this because Qt calls selectAll() unconditionally on the
        # editor, and we want only a part of the file name to be selected
        QTimer.singleShot(0, partial(self.set_editor_data, name, editor))

    def set_editor_data(self, name: str, editor: QLineEdit) -> None:
        if sip.isdeleted(editor):
            return
        editor.setText(name)
        ext_pos = name.rfind('.')
        slash_pos = name.rfind(os.sep)
        if slash_pos == -1 and ext_pos > 0:
            editor.setSelection(0, ext_pos)
        elif ext_pos > -1 and slash_pos > -1 and ext_pos > slash_pos + 1:
            editor.setSelection(slash_pos + 1, ext_pos - slash_pos - 1)
        else:
            editor.selectAll()

    def doc_for_index(self, index: QModelIndex) -> QTextDocument:
        d = QTextDocument()
        d.setDocumentMargin(0)
        lines = (index.data(Qt.ItemDataRole.DisplayRole) or ' \n ').splitlines()
        d.setHtml(f'<b>{prepare_string_for_xml(lines[0])}</b><br><small>{prepare_string_for_xml(lines[1])}')
        return d

    def sizeHint(self, option: QStyleOptionViewItem, index: QModelIndex) -> QSize:
        ans = super().sizeHint(option, index)
        if self.doc_size is None:
            d = self.doc_for_index(index)
            self.doc_size = d.size()
        ans.setHeight(max(int(ceil(self.doc_size.height()) + 2), ans.height()))
        return ans

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        assert painter is not None
        painter.save()
        painter.setClipRect(option.rect)
        if option.state & QStyle.StateFlag.State_Selected:
            painter.fillRect(option.rect, option.palette.highlight())
        dec = index.data(Qt.ItemDataRole.DecorationRole)
        sz = QSize(option.rect.height(), option.rect.height())
        r = option.rect
        ir = QRect(r.topLeft(), sz)
        dec.paint(painter, ir)
        r.adjust(ir.width(), 0, 0, 0)
        d = self.doc_for_index(index)
        extra = int(r.height() - d.size().height()) // 2
        if extra > 0:
            r.adjust(0, extra, 0, 0)
        painter.translate(r.topLeft())
        d.drawContents(painter)
        painter.restore()


class Files(QAbstractListModel):
    def __init__(self, db: Cache, book_id: int, parent: QObject | None = None) -> None:
        self.db = db
        self.book_id = book_id
        super().__init__(parent=parent)
        self.fi = file_icon_provider()
        self.files: list[ExtraFile] = []
        self.sort_key: Callable[[ExtraFile], SupportsRichComparison] = self.file_sort_key
        self.sort_reverse = False

    def refresh(self) -> None:
        self.modelAboutToBeReset.emit()
        self.files = sorted(
            self.db.list_extra_files(self.book_id, pattern=DATA_FILE_PATTERN),
            key=self.sort_key,
            reverse=self.sort_reverse,
        )
        self.modelReset.emit()

    def file_sort_key(self, ef: ExtraFile) -> bytes:
        return primary_sort_key(ef.relpath)

    def date_sort_key(self, ef: ExtraFile) -> float:
        return ef.stat_result.st_mtime

    def size_sort_key(self, ef: ExtraFile) -> int:
        return ef.stat_result.st_size

    def resort(self, which: int) -> None:
        k, reverse = self.file_sort_key, False
        if which == 1:
            k, reverse = self.date_sort_key, True
        elif which == 2:
            k, reverse = self.size_sort_key, True
        self.sort_key, self.sort_reverse = k, reverse
        self.refresh()

    def rowCount(self, parent: QModelIndex | None = None) -> int:
        return len(self.files)

    def file_display_name(self, rownum: int) -> str:
        ef = self.files[rownum]
        name = ef.relpath.split('/', 1)[1]
        return name.replace('/', os.sep)

    def item_at(self, rownum: int) -> ExtraFile:
        return self.files[rownum]

    def rownum_for_relpath(self, relpath: str) -> int:
        for i, e in enumerate(self.files):
            if e.relpath == relpath:
                return i
        return -1

    def data(self, index: QModelIndex, role: int | None = None) -> object:
        row = index.row()
        if row >= len(self.files):
            return None
        if role == Qt.ItemDataRole.DisplayRole:
            name = self.file_display_name(row)
            e = self.item_at(row)
            date = datetime.fromtimestamp(e.stat_result.st_mtime, tz=local_tz)
            l2 = human_readable(e.stat_result.st_size) + date.strftime(' [%Y/%m/%d]')
            return name + '\n' + l2
        if role == Qt.ItemDataRole.DecorationRole:
            ef = self.files[row]
            fmt = ef.relpath.rpartition('.')[-1].lower()
            return self.fi.icon_from_ext(fmt)
        if role == NAME_ROLE:
            return self.file_display_name(row)
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        return Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsEditable


class ListView(QListView):
    files_dropped = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def is_drop_event_ok(self, ev: QDropEvent) -> bool:
        if ev.proposedAction() in (Qt.DropAction.CopyAction, Qt.DropAction.MoveAction, Qt.DropAction.TargetMoveAction):
            md = ev.mimeData()
            assert md is not None
            if md.hasUrls():
                for url in md.urls():
                    if url.isLocalFile() and os.access(url.toLocalFile(), os.R_OK):
                        return True
        return False

    def dragEnterEvent(self, e: QDropEvent | None = None) -> None:
        if e is not None and self.is_drop_event_ok(e):
            e.accept()

    def dragMoveEvent(self, e: QDropEvent | None = None) -> None:
        if e is not None:
            e.accept()

    def dropEvent(self, e: QDropEvent | None) -> None:
        assert e is not None
        files = []
        if self.is_drop_event_ok(e):
            md = e.mimeData()
            assert md is not None
            for url in md.urls():
                if url.isLocalFile() and os.access(url.toLocalFile(), os.R_OK):
                    files.append(url.toLocalFile())
        if files:
            self.files_dropped.emit(files)


class DataFilesManager(Dialog):
    def __init__(self, db: LibraryDatabase | Cache, book_id: int, parent: QWidget | None = None, num_left: int = 0) -> None:
        self.db = db.new_api
        self.num_left = num_left
        self.book_title = title = self.db.field_for('title', book_id) or _('Unknown')
        self.book_id = book_id
        super().__init__(
            _('Manage data files for {}').format(title),
            'manage-data-files-xx',
            parent=parent,
            default_buttons=QDialogButtonBox.StandardButton.Close,
        )

    def sizeHint(self) -> QSize:
        return QSize(400, 500)

    def setup_ui(self) -> None:
        self.l = l = QVBoxLayout(self)

        self.sbla = la = QLabel(_('&Sort by:'))
        self.sort_by = sb = QComboBox(self)
        sb.addItems((_('Name'), _('Recency'), _('Size')))
        sb.setCurrentIndex(gprefs.get('manage_data_files_last_sort_idx', 0))
        sb.currentIndexChanged.connect(self.sort_changed)
        sb.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        la.setBuddy(sb)
        h = QHBoxLayout()
        l.addLayout(h)
        h.addWidget(la), h.addWidget(sb)

        self.delegate = d = Delegate(self)
        d.rename_requested.connect(self.rename_requested, type=Qt.ConnectionType.QueuedConnection)
        self.fview = v = ListView(self)
        v.files_dropped.connect(self.do_add_files)
        v.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        v.customContextMenuRequested.connect(self.context_menu)
        set_no_activate_on_click(v)
        v.activated.connect(self.activated)
        v.setItemDelegate(d)
        l.addWidget(v)
        self.files = Files(self.db.new_api, self.book_id, parent=v)
        self.files.resort(self.sort_by.currentIndex())
        v.setModel(self.files)
        v.setEditTriggers(QAbstractItemView.EditTrigger.AnyKeyPressed | QAbstractItemView.EditTrigger.EditKeyPressed)
        v.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        if self.files.rowCount():
            v.setCurrentIndex(self.files.index(0))
        sm = v.selectionModel()
        assert sm is not None
        sm.currentChanged.connect(self.current_changed)

        self.current_label = la = QLabel(self)
        la.setWordWrap(True)
        la.setTextFormat(Qt.TextFormat.PlainText)
        self.clah = h = QHBoxLayout()
        l.addLayout(h)
        h.addWidget(la, stretch=100)
        h.addSpacing(4)
        self.open_with_label = la = QLabel('<a style="text-decoration:none" href="open_with://current">{}</a>'.format(_('Open with')))
        la.setOpenExternalLinks(False)
        la.setTextFormat(Qt.TextFormat.RichText)
        la.linkActivated.connect(self.open_with, type=Qt.ConnectionType.QueuedConnection)
        la.setVisible(False)
        h.addWidget(la)

        l.addWidget(self.bb)
        self.add_button = b = QPushButton(QIcon.ic('plus.png'), _('&Add files'), self)
        b.clicked.connect(self.add_files)
        self.bb.addButton(b, QDialogButtonBox.ButtonRole.ActionRole)
        self.remove_button = b = QPushButton(QIcon.ic('minus.png'), _('&Remove files'), self)
        b.clicked.connect(self.remove_files)
        if ismacos:
            trash = _('Trash bin')
        else:
            trash = _('Recycle bin')
        b.setToolTip(_('Move all selected files to the system {trash}.\nThey can be restored from there if needed').format(trash=trash))
        self.bb.addButton(b, QDialogButtonBox.ButtonRole.ActionRole)
        if self.num_left > 0:
            b = QPushButton(_('Cancel remaining books'), self)
            self.bb.addButton(b, QDialogButtonBox.ButtonRole.RejectRole)
            b.clicked.connect(self.cancel_remaining)

        self.current_changed()
        self.resize(self.sizeHint())
        self.fview.setFocus(Qt.FocusReason.OtherFocusReason)

    def cancel_remaining(self) -> None:
        self.num_left = 0
        self.reject()

    def context_menu(self, pos: QPoint) -> None:
        m = QMenu(self)
        idx = self.fview.indexAt(pos)
        if not idx.isValid():
            return
        e = self.files.item_at(idx.row())
        rename_ac = m.addAction(QIcon.ic('modified.png'), _('Rename this file'))
        assert rename_ac is not None
        rename_ac.triggered.connect(lambda: self.fview.edit(idx))
        om = self.open_with_menu(e.file_path)
        if len(om.actions()) == 1:
            m.addActions(om.actions())
        else:
            m.addMenu(om)

        m.exec(self.fview.mapToGlobal(pos))

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        if a0.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            return
        return super().keyPressEvent(a0)

    def sort_changed(self) -> None:
        idx = max(0, self.sort_by.currentIndex())
        gprefs.set('manage_data_files_last_sort_idx', idx)
        with self.preserve_state():
            self.files.resort(idx)

    def current_changed(self) -> None:
        idx = self.fview.currentIndex()
        txt = ''
        if idx.isValid():
            txt = self.files.file_display_name(idx.row())
        txt = prepare_string_for_xml(txt)
        if txt:
            self.current_label.setText(txt)
            self.open_with_label.setVisible(True)
        else:
            self.current_label.setText('\xa0')
            self.open_with_label.setVisible(False)

    def open_with_menu(self, file_path: str) -> QMenu:
        m = QMenu(_('Open with...'), parent=self)
        fmt = file_path.rpartition('.')[-1].lower()
        populate_menu(m, lambda ac, entry: ac.triggered.connect(partial(self.do_open_with, file_path, entry)), fmt)
        if len(m.actions()) == 0:
            m.addAction(_('Open %s file with...') % fmt.upper(), partial(self.choose_open_with, file_path, fmt))
        else:
            m.addSeparator()
            m.addAction(_('Add other application for %s files...') % fmt.upper(), partial(self.choose_open_with, file_path, fmt))
            m.addAction(_('Edit Open with applications...'), partial(edit_programs, fmt, self))
        return m

    def choose_open_with(self, file_path: str, fmt: str) -> None:
        entry = choose_program(fmt, self)
        if entry is not None:
            self.do_open_with(file_path, entry)

    def do_open_with(self, path: str, entry: Entry) -> None:
        run_program(entry, path, self)

    def open_with(self) -> None:
        idx = self.fview.currentIndex()
        if not idx.isValid():
            return
        e = self.files.item_at(idx.row())
        m = self.open_with_menu(e.file_path)
        m.exec(QCursor.pos())

    @property
    def current_item(self) -> ExtraFile | None:
        ci = self.fview.currentIndex()
        try:
            return self.files.item_at(ci.row())
        except Exception:
            return None

    @contextmanager
    def preserve_state(self) -> Generator[None]:
        selected = set()
        vs = self.fview.verticalScrollBar()
        assert vs is not None
        pos = vs.value()
        sel_model = self.fview.selectionModel()
        assert sel_model is not None
        for idx in sel_model.selectedRows():
            e = self.files.item_at(idx.row())
            selected.add(e.relpath)
        current = self.current_item
        try:
            yield
        finally:
            sm = self.fview.selectionModel()
            assert sm is not None
            sm.clearSelection()
            current_idx = None
            s = QItemSelection()
            for i in range(self.files.rowCount()):
                e = self.files.item_at(i)
                if current is not None and e.relpath == current.relpath:
                    current_idx = i
                if e.relpath in selected:
                    ii = self.files.index(i)
                    s.select(ii, ii)
            if current_idx is not None and current is not None:
                flags = QItemSelectionModel.SelectionFlag.Current
                if current.relpath in selected:
                    flags |= QItemSelectionModel.SelectionFlag.Select
                sm.setCurrentIndex(self.files.index(current_idx), flags)
            sm.select(s, QItemSelectionModel.SelectionFlag.SelectCurrent)
            self.current_changed()
            vs.setValue(pos)

    def add_files(self) -> None:
        files = choose_files(self, 'choose-data-files-to-add', _('Choose files to add'))
        if not files:
            return
        self.do_add_files(files)

    def do_add_files(self, files: Sequence[str]) -> None:
        q = self.db.are_paths_inside_book_dir(self.book_id, files, DATA_DIR_NAME)
        if q:
            error_dialog(
                self,
                _('Cannot add'),
                _("Cannot add these data files to the book because they are already in the book's data files folder"),
                show=True,
                det_msg='\n'.join(q),
            )
            return

        m = {f'{DATA_DIR_NAME}/{os.path.basename(x)}': x for x in files}
        if len(m) < len(files):
            dups = (k for k, v in Counter(map(os.path.basename, files)).items() if v > 1)
            error_dialog(
                self,
                _('Cannot add'),
                _('Cannot add multiple files with the same name:') + '\n' + '\n'.join(sorted(dups)),
                show=True,
            )
            return
        added = self.db.add_extra_files(self.book_id, m, replace=False, auto_rename=False)
        collisions = [k for k, v in added.items() if not v]
        if collisions:
            if question_dialog(
                self,
                _('Replace existing files?'),
                _('The following files already exist as data files in the book. Replace them?') + '\n' + '\n'.join(x.partition('/')[2] for x in collisions),
            ):
                self.db.add_extra_files(self.book_id, {k: m[k] for k in collisions}, replace=True, auto_rename=False)
        with self.preserve_state():
            self.files.refresh()

    def remove_files(self) -> None:
        files = []
        sel_model = self.fview.selectionModel()
        assert sel_model is not None
        for idx in sel_model.selectedRows():
            files.append(self.files.item_at(idx.row()))
        if not files:
            error_dialog(self, _('Cannot delete'), _('No files selected to remove'), show=True)
            return
        if len(files) == 1:
            msg = _('Send the file "{}" to the Recycle Bin?').format(files[0].relpath.replace('/', os.sep))
        else:
            msg = _('Send the {} selected files to the Recycle Bin?').format(len(files))
        if not confirm(msg, 'manage-data-files-confirm-delete'):
            return
        errors = self.db.remove_extra_files(self.book_id, (f.relpath for f in files), permanent=False)
        with self.preserve_state():
            self.files.refresh()
        if errors:
            error_dialog(
                self,
                _('Failed to remove'),
                _('Could not send the following files to the Recycle Bin:') + '\n' + '\n'.join(x.partition('/')[2] for x in errors),
                det_msg='\n'.join(f'{k}: {v}' for k, v in errors.items()),
                show=True,
            )

    def rename_requested(self, idx: int, new_name: str) -> None:
        e = self.files.item_at(idx)
        newrelpath = posixpath.normpath(posixpath.join(DATA_DIR_NAME, new_name.replace(os.sep, '/')))
        if not newrelpath.startswith(DATA_DIR_NAME + '/'):
            error_dialog(self, _('Invalid name'), _('"{}" is not a valid file name').format(new_name), show=True)
            return
        if e.relpath not in self.db.rename_extra_files(self.book_id, {e.relpath: newrelpath}, replace=False):
            if not question_dialog(
                self,
                _('Replace existing file?'),
                _('Another data file with the name "{}" already exists. Replace it?').format(new_name),
            ):
                return
            if e.relpath not in self.db.rename_extra_files(self.book_id, {e.relpath: newrelpath}, replace=True):
                return
        with self.preserve_state():
            self.files.refresh()
        row = self.files.rownum_for_relpath(newrelpath)
        if row > -1:
            qidx = self.files.index(row)
            self.fview.setCurrentIndex(qidx)
            fview_sel_model = self.fview.selectionModel()
            assert fview_sel_model is not None
            fview_sel_model.select(qidx, QItemSelectionModel.SelectionFlag.SelectCurrent)
            self.fview.scrollTo(qidx)

    def activated(self, idx: QModelIndex) -> None:
        e = self.files.item_at(idx.row())
        open_local_file(e.file_path)


if __name__ == '__main__':
    from calibre.gui2 import Application
    from calibre.library import db as di

    app = Application([])
    dfm = DataFilesManager(di(os.path.expanduser('~/test library')), 1893)
    dfm.exec()
