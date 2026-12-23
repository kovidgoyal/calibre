#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import copy
from contextlib import contextmanager
from functools import partial
from typing import TYPE_CHECKING, cast

from qt.core import (
    QAbstractItemView,
    QAction,
    QApplication,
    QColor,
    QDialog,
    QDialogButtonBox,
    QFrame,
    QIcon,
    QLabel,
    QMenu,
    QSize,
    QStyledItemDelegate,
    Qt,
    QTableWidgetItem,
    QTimer,
    pyqtSignal,
    sip,
)

from calibre import sanitize_file_name
from calibre.constants import builtin_colors_dark
from calibre.db.write import split_item_name
from calibre.gui2 import choose_files, choose_save_file, error_dialog, gprefs, qapplication_or_fail, question_dialog
from calibre.gui2.actions.show_quickview import get_quickview_action_plugin
from calibre.gui2.complete2 import EditWithComplete
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.dialogs.tag_list_editor_table_widget import TleTableWidget
from calibre.gui2.dialogs.tag_list_editor_ui import Ui_TagListEditor
from calibre.gui2.widgets import EnLineEdit
from calibre.utils.config import prefs
from calibre.utils.icu import capitalize, contains, primary_contains, primary_startswith
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import upper as icu_upper
from calibre.utils.localization import _
from calibre.utils.search_query_parser import exact_match_search
from calibre.utils.titlecase import titlecase

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable
    from typing import TypedDict
    from unittest import TestSuite

    from qt.core import QModelIndex, QObject, QPoint, QResizeEvent, QStyleOptionViewItem, QTableWidget, QWidget

    from calibre.db.cache import Cache
    from calibre.ebooks.metadata.book.base import FieldMetadataDict
    from calibre.gui2.tag_browser.ui import CategoryItems

    class TagInfo(TypedDict):
        key: int
        count: int
        cur_name: str
        is_deleted: bool


QT_HIDDEN_CLEAR_ACTION = '_q_qlineeditclearaction'


class NameTableWidgetItem(QTableWidgetItem):
    def __init__(self, sort_key: Callable[[str], bytes]) -> None:
        QTableWidgetItem.__init__(self)
        self.initial_value = ''
        self.current_value = ''
        self.is_deleted = False
        self.is_placeholder = False
        self.sort_key = sort_key

    def data(self, role: int) -> object:
        if role == Qt.ItemDataRole.DisplayRole:
            if self.is_deleted:
                return ''
            return self.current_value
        elif role == Qt.ItemDataRole.EditRole:
            return self.current_value
        else:
            return QTableWidgetItem.data(self, role)

    def set_is_deleted(self, to_what: bool) -> None:
        if to_what:
            self.setIcon(QIcon.cached_icon('trash.png'))
        else:
            self.setIcon(QIcon.cached_icon(''))
            self.current_value = self.initial_value
        self.is_deleted = to_what

    def setData(self, role: int, value: object) -> None:
        if role == Qt.ItemDataRole.EditRole:
            self.current_value = cast('str', value)  # the edit role value is always text
        QTableWidgetItem.setData(self, role, value)

    def set_initial_text(self, txt: str) -> None:
        self.initial_value = txt

    def initial_text(self) -> str:
        return self.initial_value

    def text_is_modified(self) -> bool:
        return not self.is_deleted and self.current_value != self.initial_value

    def text(self) -> str:
        return self.current_value

    def setText(self, atext: str | None) -> None:
        self.is_placeholder = False
        self.current_value = cast('str', atext)  # never called with None
        QTableWidgetItem.setText(self, atext)

    # Before this method is called, signals should be blocked for the
    # table containing this item
    def set_placeholder(self, txt: str) -> None:
        self.text_before_placeholder = self.current_value
        self.setText(txt)
        self.is_placeholder = True

    # Before this method is called, signals should be blocked for the
    # table containing this item
    def reset_placeholder(self) -> None:
        if self.is_placeholder:
            self.setText(self.text_before_placeholder)

    def __ge__(self, other: QTableWidgetItem) -> bool:
        return self.sort_key(str(self.text())) >= self.sort_key(str(other.text()))

    def __lt__(self, other: QTableWidgetItem) -> bool:
        return self.sort_key(str(self.text())) < self.sort_key(str(other.text()))


class CountTableWidgetItem(QTableWidgetItem):
    def __init__(self, count: int) -> None:
        QTableWidgetItem.__init__(self, str(count))
        self.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self._count = count

    def __ge__(self, other: QTableWidgetItem) -> bool:
        return self._count >= getattr(other, '_count')

    def __lt__(self, other: QTableWidgetItem) -> bool:
        return self._count < getattr(other, '_count')


class NotesTableWidgetItem(QTableWidgetItem):
    # These define the sort order for notes columns
    EMPTY = 0
    UNCHANGED = 1
    EDITED = 2
    DELETED = 3

    def __init__(self) -> None:
        QTableWidgetItem.__init__(self, '')
        self.set_sort_val(self.EMPTY)

    def set_sort_val(self, val: int) -> None:
        self._sort_val = val

    def __ge__(self, other: QTableWidgetItem) -> bool:
        return self._sort_val >= getattr(other, '_sort_val')

    def __lt__(self, other: QTableWidgetItem) -> bool:
        return self._sort_val < getattr(other, '_sort_val')


class NotesUtilities:
    def __init__(self, table: QTableWidget | None, category: str, item_id_getter: Callable[[QTableWidgetItem], int]) -> None:
        self.table = table
        self.modified_notes: dict[int, str] = {}
        self.category = category
        self.item_id_getter = item_id_getter

    def is_note_modified(self, item_id: int) -> bool:
        return item_id in self.modified_notes

    def get_db(self) -> Cache:
        from calibre.gui2.ui import get_gui

        return get_gui(fail_if_absent=True).current_db.new_api

    def original_note(self, item_id: int) -> str:
        # Must be an exported note, as import_note() cannot restore images from the raw document
        if item_id in self.modified_notes:
            return self.modified_notes[item_id]
        db = self.get_db()
        return db.export_note(self.category, item_id) if db.notes_for(self.category, item_id) else ''

    def restore_all_notes(self) -> None:
        # should only be called from reject()
        db = self.get_db()
        for item_id, before in self.modified_notes.items():
            if before:
                db.import_note(self.category, item_id, before.encode('utf-8'), path_is_data=True)
            else:
                db.set_notes_for(self.category, item_id, '')
        self.modified_notes.clear()

    def set_icon(self, item: QTableWidgetItem, id_: int, has_value: bool) -> None:
        assert isinstance(item, NotesTableWidgetItem)
        table = self.table
        assert table is not None
        with block_signals(table):
            if id_ not in self.modified_notes:
                if not has_value:
                    item.setIcon(QIcon.cached_icon(''))
                    item.set_sort_val(NotesTableWidgetItem.EMPTY)
                else:
                    item.setIcon(QIcon.cached_icon('notes.png'))
                    item.set_sort_val(NotesTableWidgetItem.UNCHANGED)
            elif has_value:
                item.setIcon(QIcon.cached_icon('modified.png'))
                item.set_sort_val(NotesTableWidgetItem.EDITED)
            elif not bool(self.modified_notes[id_]):
                item.setIcon(QIcon.cached_icon(''))
                item.set_sort_val(NotesTableWidgetItem.EMPTY)
            else:
                item.setIcon(QIcon.cached_icon('trash.png'))
                item.set_sort_val(NotesTableWidgetItem.DELETED)
        table.cellChanged.emit(item.row(), item.column())
        table.itemChanged.emit(item)

    def edit_note(self, item: QTableWidgetItem) -> None:
        item_id = self.item_id_getter(item)
        from calibre.gui2.dialogs.edit_category_notes import EditNoteDialog

        db = self.get_db()
        before = self.original_note(item_id)
        d = EditNoteDialog(self.category, item_id, db, parent=self.table)
        if d.exec() == QDialog.DialogCode.Accepted:
            after = db.notes_for(self.category, item_id)
            self.modified_notes[item_id] = before
            self.set_icon(item, item_id, bool(after))

    def undo_note_edit(self, item: QTableWidgetItem) -> None:
        item_id = self.item_id_getter(item)
        before = self.modified_notes.pop(item_id, None)
        db = self.get_db()
        if before is not None:
            if before:
                db.import_note(self.category, item_id, before.encode('utf-8'), path_is_data=True)
            else:
                db.set_notes_for(self.category, item_id, '')
        self.set_icon(item, item_id, bool(before))

    def delete_note(self, item: QTableWidgetItem) -> None:
        item_id = self.item_id_getter(item)
        db = self.get_db()
        self.modified_notes[item_id] = self.original_note(item_id)
        db.set_notes_for(self.category, item_id, '')
        self.set_icon(item, item_id, False)

    def do_export(self, item: QTableWidgetItem, item_name: str) -> None:
        item_id = self.item_id_getter(item)
        dest = choose_save_file(
            self.table,
            'save-exported-note',
            _('Export note to a file'),
            filters=[(_('HTML files'), ['html'])],
            initial_filename=f'{sanitize_file_name(item_name)}.html',
            all_files=False,
        )
        if dest:
            html = self.get_db().export_note(self.category, item_id)
            with open(dest, 'wb') as f:
                f.write(html.encode('utf-8'))

    def do_import(self, item: QTableWidgetItem) -> None:
        src = choose_files(
            self.table,
            'load-imported-note',
            _('Import note from a file'),
            filters=[(_('HTML files'), ['html'])],
            all_files=False,
            select_only_single_file=True,
        )
        if src:
            item_id = self.item_id_getter(item)
            db = self.get_db()
            self.modified_notes[item_id] = self.original_note(item_id)
            db.import_note(self.category, item_id, src[0])
            after = db.notes_for(self.category, item_id)
            self.set_icon(item, item_id, bool(after))

    def context_menu(self, menu: QMenu, item: QTableWidgetItem, item_name: str) -> None:
        m = menu
        item_id = self.item_id_getter(item)
        from calibre.gui2.ui import get_gui

        db = get_gui(fail_if_absent=True).current_db.new_api
        has_note = bool(db.notes_for(self.category, item_id))
        table = self.table
        assert table is not None

        ac = m.addAction(QIcon.cached_icon('edit-undo.png'), _('Undo'))
        assert ac is not None
        ac.setEnabled(item_id in self.modified_notes)
        ac.triggered.connect(partial(self.undo_note_edit, item))

        ac = m.addAction(QIcon.cached_icon('edit_input.png'), _('Edit note') if has_note else _('Create note'))
        assert ac is not None
        ac.triggered.connect(partial(table.editItem, item))

        ac = m.addAction(QIcon.cached_icon('trash.png'), _('Delete note'))
        assert ac is not None
        ac.setEnabled(has_note)
        ac.triggered.connect(partial(self.delete_note, item))

        ac = m.addAction(QIcon.cached_icon('forward.png'), _('Export note to a file'))
        assert ac is not None
        ac.setEnabled(has_note)
        ac.triggered.connect(partial(self.do_export, item, item_name))

        ac = m.addAction(QIcon.cached_icon('back.png'), _('Import note from a file'))
        assert ac is not None
        ac.triggered.connect(partial(self.do_import, item))


VALUE_COLUMN = 0
COUNT_COLUMN = 1
WAS_COLUMN = 2
LINK_COLUMN = 3
NOTES_COLUMN = 4


class EditColumnDelegate(QStyledItemDelegate):
    editing_finished = pyqtSignal(int)
    editing_started = pyqtSignal(int)

    def __init__(
        self,
        table: QTableWidget,
        check_for_deleted_items: Callable[..., bool],
        category: str | None,
        notes_utilities: NotesUtilities,
        item_id_getter: Callable[[QTableWidgetItem], int],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(table)
        self.table = table
        self.completion_data: Iterable[str] | None = None
        self.check_for_deleted_items = check_for_deleted_items
        self.category = category
        self.notes_utilities = notes_utilities
        self.item_id_getter = item_id_getter

    def set_completion_data(self, data: Iterable[str] | None) -> None:
        self.completion_data = data

    def createEditor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget | None:
        if index.column() == VALUE_COLUMN:
            if self.check_for_deleted_items(show_error=True):
                return None
            self.editing_started.emit(index.row())
            self.item = self.table.itemFromIndex(index)
            if self.completion_data:
                editor = EditWithComplete(parent)
                editor.set_separator(None)
                editor.update_items_cache(self.completion_data)
            else:
                editor = EnLineEdit(parent)
            return editor
        if index.column() == NOTES_COLUMN:
            notes_item = self.table.itemFromIndex(index)
            assert notes_item is not None
            self.notes_utilities.edit_note(notes_item)
            return None
        self.editing_started.emit(index.row())
        editor = EnLineEdit(parent)
        editor.setClearButtonEnabled(True)
        return editor

    def destroyEditor(self, editor: QWidget | None, index: QModelIndex) -> None:
        self.editing_finished.emit(index.row())
        super().destroyEditor(editor, index)


@contextmanager
def block_signals(widget: QObject) -> Generator[None]:
    old = widget.blockSignals(True)
    try:
        yield
    finally:
        widget.blockSignals(old)


class TagListEditor(QDialog, Ui_TagListEditor):
    def __init__(
        self,
        window: QWidget | None,
        cat_name: str | None,
        tag_to_match: str | None,
        get_book_ids: Callable[[str | None], CategoryItems | None],
        sorter: Callable[[str], bytes],
        ttm_is_first_letter: bool = False,
        category: str | None = None,
        fm: FieldMetadataDict | None = None,
        link_map: dict[str, str] | None = None,
    ) -> None:
        QDialog.__init__(self, window)
        Ui_TagListEditor.__init__(self)
        self.table_column_widths = None
        self.setupUi(self)

        from calibre.gui2.ui import get_gui

        self.supports_notes = bool(category and get_gui(fail_if_absent=True).current_db.new_api.field_supports_notes(category))
        self.search_box.setMinimumContentsLength(25)
        if category is not None:
            item_map = get_gui(fail_if_absent=True).current_db.new_api.get_item_name_map(category)
            assert link_map is not None
            self.original_links = {item_map[k]: v for k, v in link_map.items() if k in item_map}
            self.current_links = copy.copy(self.original_links)
        else:
            self.original_links = {}
            self.current_links = {}

        # Put the category name into the title bar
        self.category_name = cat_name
        self.category = category
        self.is_multiple = fm['is_multiple'] if fm else None
        self.setWindowTitle(_('Manage {}').format(cat_name))
        # Remove help icon on title bar
        icon = self.windowIcon()
        self.setWindowFlags(self.windowFlags() & (~Qt.WindowType.WindowContextHelpButtonHint))
        self.setWindowIcon(icon)

        # initialization
        self.to_rename = {}
        self.to_delete = set()
        self.all_tags = {}
        self.original_names = {}
        self.links = {}
        # Notes are only used when there is a category
        self.notes_utilities = NotesUtilities(None, cast('str', self.category), self.get_item_id)

        self.ordered_tags = []
        self.sorter = sorter
        self.get_book_ids = get_book_ids
        self.text_before_editing = ''

        self.sort_names = ('name', 'count', 'was', 'link', 'notes')
        self.last_sorted_by = 'name'
        self.name_order = self.count_order = self.was_order = self.link_order = self.notes_order = 0

        if prefs['case_sensitive']:
            self.string_contains = contains
        else:
            self.string_contains = self.case_insensitive_compare

        self.delete_button.clicked.connect(self.delete_tags)
        self.rename_button.clicked.connect(self.edit_button_clicked)
        self.undo_button.clicked.connect(self.undo_edit)

        ok_btn = self.buttonBox.button(QDialogButtonBox.StandardButton.Ok)
        assert ok_btn is not None
        ok_btn.setText(_('&OK'))
        cancel_btn = self.buttonBox.button(QDialogButtonBox.StandardButton.Cancel)
        assert cancel_btn is not None
        cancel_btn.setText(_('&Cancel'))
        self.buttonBox.accepted.connect(self.handle_accepted)
        self.buttonBox.rejected.connect(self.handle_rejected)

        self.search_box.initialize(f'tag_list_search_box_{cat_name}')
        le = self.search_box.lineEdit()
        assert le is not None
        ac = le.findChild(QAction, QT_HIDDEN_CLEAR_ACTION)
        if ac is not None:
            ac.triggered.connect(self.clear_search)
        self.search_box.textChanged.connect(self.search_text_changed)
        self.search_button.clicked.connect(partial(self.do_search, inverted=False))
        self.search_button.setDefault(True)
        self.search_inverted_button.clicked.connect(partial(self.do_search, inverted=True))

        self.filter_box.initialize(f'tag_list_filter_box_{cat_name}')
        le = self.filter_box.lineEdit()
        assert le is not None
        ac = le.findChild(QAction, QT_HIDDEN_CLEAR_ACTION)
        if ac is not None:
            ac.triggered.connect(self.clear_filter)
        le.returnPressed.connect(self.do_filter)
        self.filter_button.clicked.connect(partial(self.do_filter, inverted=False))
        self.filter_inverted_button.clicked.connect(partial(self.do_filter, inverted=True))
        self.filter_inverted = False
        self.show_button_layout.setSpacing(0)
        self.show_button_layout.setContentsMargins(0, 0, 0, 0)
        self.apply_all_checkbox.setContentsMargins(0, 0, 0, 0)
        self.apply_all_checkbox.setChecked(True)
        self.apply_vl_checkbox.toggled.connect(self.vl_box_changed)
        self.apply_selection_checkbox.setContentsMargins(0, 0, 0, 0)
        self.apply_selection_checkbox.toggled.connect(self.apply_selection_box_changed)

        self.is_enumerated = False
        if fm:
            if fm['datatype'] == 'enumeration':
                self.is_enumerated = True
                # enumeration columns always have enum_values
                self.enum_permitted_values = cast('list[str]', fm.get('display', {}).get('enum_values', None))
        # Add the data
        self.search_item_row = -1
        self.table = None
        self.fill_in_table(None, tag_to_match, ttm_is_first_letter)

    def sizeHint(self) -> QSize:
        return super().sizeHint() + QSize(150, 100)

    def link_context_menu(self, menu: QMenu, item: QTableWidgetItem) -> None:
        m = menu
        table = self.table
        assert table is not None
        col_zero_item = table.item(item.row(), VALUE_COLUMN)
        assert isinstance(col_zero_item, NameTableWidgetItem)
        is_deleted = bool(col_zero_item.is_deleted)
        item_id = self.get_item_id(item)

        ca = m.addAction(_('Copy'))
        assert ca is not None
        ca.triggered.connect(partial(self.copy_to_clipboard, item))
        ca.setIcon(QIcon.cached_icon('edit-copy.png'))
        ca.setEnabled(not is_deleted)

        ca = m.addAction(_('Paste'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('edit-paste.png'))
        ca.triggered.connect(partial(self.paste_from_clipboard, item))
        ca.setEnabled(not is_deleted)

        ca = m.addAction(_('Undo'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('edit-undo.png'))
        ca.triggered.connect(partial(self.undo_link_edit, item, item_id))
        ca.setEnabled(not is_deleted and self.link_is_edited(item_id))

        ca = m.addAction(_('Edit'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('edit_input.png'))
        ca.triggered.connect(partial(table.editItem, item))
        ca.setEnabled(not is_deleted)

        ca = m.addAction(_('Delete link'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('trash.png'))

        def delete_link_text(item: QTableWidgetItem) -> None:
            item.setText('')

        ca.triggered.connect(partial(delete_link_text, item))
        ca.setEnabled(not is_deleted)

    def value_context_menu(self, menu: QMenu, item: QTableWidgetItem) -> None:
        assert isinstance(item, NameTableWidgetItem)
        m = menu
        table = self.table
        assert table is not None
        table.setCurrentItem(item)

        ca = m.addAction(_('Copy'))
        assert ca is not None
        ca.triggered.connect(partial(self.copy_to_clipboard, item))
        ca.setIcon(QIcon.cached_icon('edit-copy.png'))
        ca.setEnabled(not item.is_deleted)

        ca = m.addAction(_('Paste'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('edit-paste.png'))
        ca.triggered.connect(partial(self.paste_from_clipboard, item))
        ca.setEnabled(not item.is_deleted)

        ca = m.addAction(_('Undo'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('edit-undo.png'))
        if item.is_deleted:
            ca.triggered.connect(self.undo_edit)
        else:
            ca.triggered.connect(partial(self.undo_value_edit, item, self.get_item_id(item)))
        ca.setEnabled(item.is_deleted or item.text() != self.original_names[self.get_item_id(item)])

        ca = m.addAction(_('Edit'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('edit_input.png'))
        ca.triggered.connect(self.edit_button_clicked)
        ca.setEnabled(not item.is_deleted)

        ca = m.addAction(_('Delete'))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('trash.png'))
        ca.triggered.connect(self.delete_tags)
        item_name = str(item.text())
        ca.setEnabled(not item.is_deleted)

        ca = m.addAction(_('Search for {}').format(item_name))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('search.png'))
        ca.triggered.connect(partial(self.set_search_text, item_name))
        item_name = str(item.text())
        ca.setEnabled(not item.is_deleted)

        ca = m.addAction(_('Filter by {}').format(item_name))
        assert ca is not None
        ca.setIcon(QIcon.cached_icon('filter.png'))
        ca.triggered.connect(partial(self.set_filter_text, item_name))
        ca.setEnabled(not item.is_deleted)

        if self.category is not None:
            ca = m.addAction(_('Search the library for {0}').format(item_name))
            assert ca is not None
            ca.setIcon(QIcon.cached_icon('lt.png'))
            ca.triggered.connect(partial(self.search_for_books, item))
            ca.setEnabled(not item.is_deleted)

        if table.state() == QAbstractItemView.State.EditingState:
            m.addSeparator()
            case_menu = QMenu(_('Change case'))
            case_menu.setIcon(QIcon.cached_icon('font_size_larger.png'))
            action_upper_case = case_menu.addAction(_('Upper case'))
            action_lower_case = case_menu.addAction(_('Lower case'))
            action_swap_case = case_menu.addAction(_('Swap case'))
            action_title_case = case_menu.addAction(_('Title case'))
            action_capitalize = case_menu.addAction(_('Capitalize'))
            assert action_upper_case is not None
            assert action_lower_case is not None
            assert action_swap_case is not None
            assert action_title_case is not None
            assert action_capitalize is not None
            action_upper_case.triggered.connect(partial(self.do_case, icu_upper))
            action_lower_case.triggered.connect(partial(self.do_case, icu_lower))
            action_swap_case.triggered.connect(partial(self.do_case, self.swap_case))
            action_title_case.triggered.connect(partial(self.do_case, titlecase))
            action_capitalize.triggered.connect(partial(self.do_case, capitalize))
            m.addMenu(case_menu)

    def show_context_menu(self, point: QPoint) -> None:
        table = self.table
        assert table is not None
        item = table.itemAt(point)
        if item is None or item.column() in (WAS_COLUMN, COUNT_COLUMN):
            return
        m = QMenu()
        if item.column() == NOTES_COLUMN:
            notes_item = table.item(item.row(), VALUE_COLUMN)
            assert notes_item is not None
            self.notes_utilities.context_menu(m, item, notes_item.text())
        elif item.column() == VALUE_COLUMN:
            self.value_context_menu(m, item)
        elif item.column() == LINK_COLUMN:
            self.link_context_menu(m, item)
        vp = table.viewport()
        assert vp is not None
        m.exec(vp.mapToGlobal(point))

    def search_for_books(self, item: QTableWidgetItem) -> None:
        from calibre.gui2.ui import get_gui

        assert self.category is not None  # the action is only shown when there is a category
        get_gui(fail_if_absent=True).search.set_search_string(exact_match_search(self.category, str(item.text())))

        qv = get_quickview_action_plugin()
        if qv:
            view = get_gui(fail_if_absent=True).library_view
            rows = view.selectionModel().selectedRows()
            if len(rows) > 0 and self.category is not None:
                current_row = rows[0].row()
                current_col = view.column_map.index(self.category)
                vm = view.model()
                assert vm is not None
                index = vm.index(current_row, current_col)
                qv.change_quickview_column(index, show=False)

    def copy_to_clipboard(self, item: QTableWidgetItem) -> None:
        cb = QApplication.clipboard()
        assert cb is not None
        cb.setText(str(item.text()))

    def paste_from_clipboard(self, item: QTableWidgetItem) -> None:
        cb = QApplication.clipboard()
        assert cb is not None
        item.setText(cb.text())

    def case_insensitive_compare(self, l: str, r: str) -> bool:
        if prefs['use_primary_find_in_search']:
            return primary_contains(l, r)
        return contains(l.lower(), r.lower())

    def do_case(self, func: Callable[[str], str]) -> None:
        table = self.table
        assert table is not None
        items = table.selectedItems()
        # block signals to avoid the "edit one changes all" behavior
        with block_signals(table):
            for item in items:
                item.setText(func(str(item.text())))

    def swap_case(self, txt: str) -> str:
        return txt.swapcase()

    def vl_box_changed(self) -> None:
        self.search_item_row = -1
        self.fill_in_table(None, None, False)

    def apply_selection_box_changed(self) -> None:
        self.search_item_row = -1
        self.fill_in_table(None, None, False)

    def selection_to_apply(self) -> str | None:
        if self.apply_selection_checkbox.isChecked():
            return 'selection'
        if self.apply_vl_checkbox.isChecked():
            return 'virtual_library'
        return None

    def do_search(self, inverted: bool = False) -> None:
        self.not_found_label.setVisible(False)
        find_text = str(self.search_box.currentText())
        if not find_text:
            return
        table = self.table
        assert table is not None
        for _x in range(table.rowCount()):
            r = self.search_item_row = (self.search_item_row + 1) % table.rowCount()
            r_item = table.item(r, VALUE_COLUMN)
            assert r_item is not None
            if self.string_contains(find_text, r_item.text()) != inverted:
                table.setCurrentItem(r_item)
                table.setFocus(Qt.FocusReason.OtherFocusReason)
                return
        # Nothing found. Pop up the little dialog for 1.5 seconds
        self.not_found_label.setVisible(True)
        self.not_found_label_timer.start(1500)

    def search_text_changed(self) -> None:
        self.search_item_row = -1

    def clear_search(self) -> None:
        self.search_item_row = -1
        self.search_box.setText('')

    def set_search_text(self, txt: str) -> None:
        self.search_box.setText(txt)
        self.do_search()

    def create_table(self) -> None:
        # For some reason we must recreate the table if we change the row count.
        # If we don't then the old items remain even if replaced by setItem().
        # I'm not sure if this is standard Qt behavior or behavior triggered by
        # something in this class, but replacing the table fixes it.
        self.table_column_widths = gprefs.get('tag_list_editor_table_widths', None)
        if self.table is not None:
            self.save_geometry()
            self.central_layout.removeWidget(self.table)
            sip.delete(self.table)
        self.table = TleTableWidget(self)
        self.central_layout.addWidget(self.table)

        self.table.setAlternatingRowColors(True)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)

        hh = self.table.horizontalHeader()
        assert hh is not None
        hh.sectionResized.connect(self.table_column_resized)
        hh.setSectionsClickable(True)
        self.table.setSortingEnabled(True)
        hh.sectionClicked.connect(self.record_sort)
        hh.setSortIndicatorShown(True)

        vh = self.table.verticalHeader()
        assert vh is not None
        vh.setDefaultSectionSize(gprefs.get('general_category_editor_row_height', vh.defaultSectionSize()))
        vh.sectionResized.connect(self.row_height_changed)

        self.table.setColumnCount(5)

        self.notes_utilities.table = self.table
        self.edit_delegate = EditColumnDelegate(self.table, self.check_for_deleted_items, self.category, self.notes_utilities, self.get_item_id)
        self.edit_delegate.editing_finished.connect(self.stop_editing)
        self.edit_delegate.editing_started.connect(self.start_editing)
        self.table.setItemDelegateForColumn(VALUE_COLUMN, self.edit_delegate)
        self.table.setItemDelegateForColumn(LINK_COLUMN, self.edit_delegate)
        self.table.setItemDelegateForColumn(NOTES_COLUMN, self.edit_delegate)

        self.table.delete_pressed.connect(self.delete_pressed)
        self.table.itemDoubleClicked.connect(self.edit_item)
        self.table.itemChanged.connect(self.finish_editing)
        self.table.itemSelectionChanged.connect(self.selection_changed)

        l = QLabel(self.table)
        self.not_found_label = l
        l.setFrameStyle(QFrame.Shape.StyledPanel)
        l.setAutoFillBackground(True)
        l.setText(_('No matches found'))
        l.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        l.resize(l.sizeHint())
        l.move(10, 0)
        l.setVisible(False)
        self.not_found_label_timer = QTimer()
        self.not_found_label_timer.setSingleShot(True)
        self.not_found_label_timer.timeout.connect(self.not_found_label_timer_event, type=Qt.ConnectionType.QueuedConnection)

        self.table.setEditTriggers(QAbstractItemView.EditTrigger.EditKeyPressed)

        self.restore_geometry(gprefs, 'tag_list_editor_dialog_geometry')
        if self.table_column_widths is not None:
            for col, width in enumerate(self.table_column_widths):
                self.table.setColumnWidth(col, width)

        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self.show_context_menu)

    def get_item_id(self, item: QTableWidgetItem) -> int:
        table = self.table
        assert table is not None
        tbl_item = table.item(item.row(), VALUE_COLUMN)
        assert tbl_item is not None
        return int(tbl_item.data(Qt.ItemDataRole.UserRole))

    def row_height_changed(self, row: int, old: int, new: int) -> None:
        table = self.table
        assert table is not None
        vh = table.verticalHeader()
        assert vh is not None
        vh.setDefaultSectionSize(new)

    def link_is_edited(self, item_id: int) -> bool:
        return self.current_links.get(item_id, None) != self.original_links.get(item_id)

    def set_link_icon(self, id_: int, item: QTableWidgetItem) -> None:
        table = self.table
        assert table is not None
        with block_signals(table):
            if self.link_is_edited(id_):
                item.setIcon(QIcon.cached_icon('modified.png'))
            else:
                item.setIcon(QIcon.cached_icon(''))

    def fill_in_table(self, tags: list[str] | None, tag_to_match: str | None, ttm_is_first_letter: bool) -> None:
        self.create_table()
        table = self.table
        assert table is not None

        data = self.get_book_ids(self.selection_to_apply())
        assert data is not None  # the category is always present
        self.all_tags: dict[str, TagInfo] = {}
        filter_text = icu_lower(str(self.filter_box.text()))
        for k, v, count in data:
            if not filter_text or self.string_contains(filter_text, icu_lower(v)) != self.filter_inverted:
                # Item ids for the categories edited here are always ints
                self.all_tags[v] = {'key': cast('int', k), 'count': count, 'cur_name': v, 'is_deleted': k in self.to_delete}
                self.original_names[k] = v
        if self.is_enumerated:
            self.edit_delegate.set_completion_data(self.enum_permitted_values)
        else:
            self.edit_delegate.set_completion_data(self.original_names.values())

        self.ordered_tags = sorted(self.all_tags.keys(), key=self.sorter)
        if tags is None:
            tags = self.ordered_tags

        select_item = None
        tooltips = (  # must be in the same order as the columns in the table
            _('Name of the item'),
            _('Count of books with this item'),
            _('Value of the item before it was edited'),
            _('The link (URL) associated with this item'),
            _('Whether the item has a note. The icon changes if the note was created or edited'),
        )
        with block_signals(table):
            self.name_col = QTableWidgetItem(self.category_name)
            table.setHorizontalHeaderItem(VALUE_COLUMN, self.name_col)
            self.count_col = QTableWidgetItem(_('Count'))
            table.setHorizontalHeaderItem(1, self.count_col)
            self.was_col = QTableWidgetItem(_('Was'))
            table.setHorizontalHeaderItem(2, self.was_col)
            self.link_col = QTableWidgetItem(_('Link'))
            table.setHorizontalHeaderItem(LINK_COLUMN, self.link_col)
            if self.supports_notes:
                self.notes_col = QTableWidgetItem(_('Notes'))
                table.setHorizontalHeaderItem(4, self.notes_col)
            for i, tt in enumerate(tooltips):
                header_item = table.horizontalHeaderItem(i)
                assert header_item is not None
                header_item.setToolTip(tt)

            table.setRowCount(len(tags))
            if self.supports_notes:
                from calibre.gui2.ui import get_gui

                all_items_that_have_notes = get_gui(fail_if_absent=True).current_db.new_api.get_all_items_that_have_notes(self.category)
            for row, tag in enumerate(tags):
                item = NameTableWidgetItem(self.sorter)
                is_deleted = self.all_tags[tag]['is_deleted']
                item.set_is_deleted(is_deleted)
                id_ = self.all_tags[tag]['key']
                item.setData(Qt.ItemDataRole.UserRole, id_)
                item.set_initial_text(tag)
                if id_ in self.to_rename:
                    item.setText(self.to_rename[id_])
                else:
                    item.setText(tag)
                if self.is_enumerated and str(item.text()) not in self.enum_permitted_values:
                    item.setBackground(QColor(builtin_colors_dark['red'] if qapplication_or_fail().is_dark_theme else '#FF2400'))
                    item.setToolTip('<p>' + _("This is not one of this column's permitted values ({0})").format(', '.join(self.enum_permitted_values)) + '</p>')
                item.setFlags(item.flags() | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable)
                table.setItem(row, VALUE_COLUMN, item)
                if select_item is None:
                    if ttm_is_first_letter:
                        if primary_startswith(tag, tag_to_match):
                            select_item = item
                    elif tag == tag_to_match:
                        select_item = item
                if item.text_is_modified():
                    item.setIcon(QIcon.cached_icon('modified.png'))

                item = CountTableWidgetItem(self.all_tags[tag]['count'])
                item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                table.setItem(row, COUNT_COLUMN, item)

                item = QTableWidgetItem()
                item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                if id_ in self.to_rename or id_ in self.to_delete:
                    item.setData(Qt.ItemDataRole.DisplayRole, tag)
                table.setItem(row, WAS_COLUMN, item)

                item = QTableWidgetItem()
                if self.original_links is None:
                    item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                    item.setText(_('no links available'))
                else:
                    if is_deleted:
                        item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                    else:
                        item.setFlags(item.flags() | (Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                        self.set_link_icon(id_, item)
                    item.setText(self.current_links.get(id_, ''))
                table.setItem(row, LINK_COLUMN, item)

                if self.supports_notes:
                    item = NotesTableWidgetItem()
                    self.notes_utilities.set_icon(item, id_, id_ in all_items_that_have_notes)
                    if is_deleted:
                        item.setFlags(item.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                    else:
                        item.setFlags(item.flags() | (Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                    table.setItem(row, NOTES_COLUMN, item)

            # re-sort the table
            column = self.sort_names.index(self.last_sorted_by)
            sort_order = getattr(self, self.last_sorted_by + '_order')
            table.sortByColumn(column, Qt.SortOrder(sort_order))

            if select_item is not None:
                table.setCurrentItem(select_item)
                table.setFocus(Qt.FocusReason.OtherFocusReason)
                self.start_find_pos = select_item.row()
            else:
                table.setCurrentCell(0, 0)
                self.search_box.setFocus()
                self.start_find_pos = -1
        table.setFocus(Qt.FocusReason.OtherFocusReason)

    def not_found_label_timer_event(self) -> None:
        self.not_found_label.setVisible(False)

    def clear_filter(self) -> None:
        self.filter_box.setText('')
        self.do_filter()

    def set_filter_text(self, txt: str) -> None:
        self.filter_box.setText(txt)
        self.do_filter()

    def do_filter(self, inverted: bool = False) -> None:
        self.filter_inverted = inverted
        self.fill_in_table(None, None, False)

    def table_column_resized(self, *args: object) -> None:
        self.table_column_widths = []
        table = self.table
        assert table is not None
        for c in range(table.columnCount()):
            self.table_column_widths.append(table.columnWidth(c))

    def resizeEvent(self, a0: QResizeEvent | None = None) -> None:
        QDialog.resizeEvent(self, a0)
        table = self.table
        assert table is not None
        if self.table_column_widths is not None:
            for c, w in enumerate(self.table_column_widths):
                table.setColumnWidth(c, w)
        else:
            # the vertical scroll bar might not be rendered, so might not yet
            # have a width. Assume 25. Not a problem because user-changed column
            # widths will be remembered
            vh = table.verticalHeader()
            assert vh is not None
            w = table.width() - 25 - vh.width()
            w //= table.columnCount()
            for c in range(table.columnCount()):
                table.setColumnWidth(c, w)

    def start_editing(self, on_row: int) -> None:
        table = self.table
        assert table is not None
        cur_item = table.currentItem()
        assert cur_item is not None
        current_column = cur_item.column()
        # We don't support editing multiple link or notes rows at the same time.
        # Use the current cell.
        if current_column != VALUE_COLUMN:
            table.setCurrentItem(table.item(on_row, current_column))
        items = table.selectedItems()
        with block_signals(table):
            table.setSortingEnabled(False)
            for item in items:
                if not isinstance(item, NameTableWidgetItem):
                    continue
                if item.row() != on_row:
                    item.set_placeholder(_('Editing...'))
                else:
                    self.text_before_editing = item.text()

    def stop_editing(self, on_row: int) -> None:
        # This works because the link and notes fields doesn't support editing
        # on multiple lines, so the on_row check will always be false.
        table = self.table
        assert table is not None
        items = table.selectedItems()
        with block_signals(table):
            for item in items:
                if isinstance(item, NameTableWidgetItem) and item.row() != on_row and item.is_placeholder:
                    item.reset_placeholder()
            table.setSortingEnabled(True)

    def finish_editing(self, edited_item: QTableWidgetItem) -> None:
        table = self.table
        assert table is not None
        if edited_item.column() == LINK_COLUMN:
            id_ = self.get_item_id(edited_item)
            txt = edited_item.text()
            if txt:
                self.current_links[id_] = txt
            else:
                self.current_links.pop(id_, None)
            self.set_link_icon(id_, edited_item)
            return

        if edited_item.column() == NOTES_COLUMN:
            # Done elsewhere
            return

        # Item value column
        if not split_item_name(edited_item.text(), self.is_multiple):
            error_dialog(self, _('Item is blank'), _('An item cannot be set to nothing. Delete it instead.'), show=True)
            with block_signals(table):
                edited_item.setText(self.text_before_editing)
            return
        new_text = str(edited_item.text())
        if self.is_enumerated and new_text not in self.enum_permitted_values:
            error_dialog(
                self,
                _('Item is not a permitted value'),
                '<p>'
                + _('This column has a fixed set of permitted values. The entered text must be one of ({0}).').format(', '.join(self.enum_permitted_values))
                + '</p>',
                show=True,
            )
            with block_signals(table):
                edited_item.setText(self.text_before_editing)
            return

        items = table.selectedItems()
        with block_signals(table):
            for item in items:
                if not isinstance(item, NameTableWidgetItem):
                    continue
                id_ = self.get_item_id(item)
                self.to_rename[id_] = new_text
                orig = table.item(item.row(), WAS_COLUMN)
                assert orig is not None
                item.setText(new_text)
                if item.text_is_modified():
                    item.setIcon(QIcon.cached_icon('modified.png'))
                    orig.setData(Qt.ItemDataRole.DisplayRole, item.initial_text())
                else:
                    item.setIcon(QIcon.cached_icon(''))
                    orig.setData(Qt.ItemDataRole.DisplayRole, '')

    def undo_link_edit(self, item: QTableWidgetItem | None, item_id: int) -> None:
        if item_id in self.original_links:
            link_txt = self.current_links[item_id] = self.original_links[item_id]
        else:
            self.current_links.pop(item_id, None)
            link_txt = ''
        table = self.table
        assert table is not None
        assert item is not None
        link_item = table.item(item.row(), LINK_COLUMN)
        assert link_item is not None
        link_item.setFlags(link_item.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsSelectable)
        link_item.setText(link_txt)
        link_item.setIcon(QIcon.cached_icon(''))

    def undo_value_edit(self, item: QTableWidgetItem, item_id: int) -> None:
        assert isinstance(item, NameTableWidgetItem)
        table = self.table
        assert table is not None
        with block_signals(table):
            item.setText(item.initial_text())
            self.to_rename.pop(item_id, None)
            row = item.row()
            was_item = table.item(row, WAS_COLUMN)
            assert was_item is not None
            was_item.setData(Qt.ItemDataRole.DisplayRole, '')
            item.setIcon(QIcon.cached_icon('modified.png') if item.text_is_modified() else QIcon.cached_icon(''))

    def undo_edit(self) -> None:
        table = self.table
        assert table is not None
        col_zero_items = (table.item(item.row(), VALUE_COLUMN) for item in table.selectedItems())
        if not col_zero_items:  # ty: ignore[redundant-condition]
            error_dialog(self, _('No item selected'), _('You must select one item from the list of available items.')).exec()
            return

        if not confirm(_('Do you really want to undo all your changes on selected rows?'), 'tag_list_editor_undo'):
            return
        with block_signals(table):
            for col_zero_item in col_zero_items:
                assert isinstance(col_zero_item, NameTableWidgetItem)
                id_ = self.get_item_id(col_zero_item)
                row = col_zero_item.row()

                # item value column
                self.undo_value_edit(col_zero_item, id_)
                col_zero_item.set_is_deleted(False)
                self.to_delete.discard(id_)

                # Link column
                self.undo_link_edit(table.item(row, LINK_COLUMN), id_)
                # Notes column
                notes_item = table.item(row, NOTES_COLUMN)
                assert notes_item is not None
                notes_item.setFlags(notes_item.flags() | Qt.ItemFlag.ItemIsEditable | Qt.ItemFlag.ItemIsSelectable)
                if id_ in self.notes_utilities.modified_notes:
                    self.notes_utilities.undo_note_edit(notes_item)
                    notes_item.setIcon(QIcon.cached_icon(''))

    def selection_changed(self) -> None:
        table = self.table
        assert table is not None
        if table.currentIndex().isValid():
            col = table.currentIndex().column()
            with block_signals(table):
                if col != VALUE_COLUMN:
                    table.setCurrentIndex(table.currentIndex())
                else:
                    for itm in (item for item in table.selectedItems() if item.column() != col):
                        itm.setSelected(False)

    def check_for_deleted_items(self, show_error: bool = False) -> bool:
        table = self.table
        assert table is not None
        for col_zero_item in (table.item(item.row(), VALUE_COLUMN) for item in table.selectedItems()):
            assert isinstance(col_zero_item, NameTableWidgetItem)
            if col_zero_item.is_deleted:
                if show_error:
                    error_dialog(
                        self,
                        _('Selection contains deleted items'),
                        '<p>' + _('The selection contains deleted items. You must undelete them before editing.') + '<br>',
                        show=True,
                    )
                return True
        return False

    def edit_button_clicked(self) -> None:
        table = self.table
        assert table is not None
        self.edit_item(table.currentItem())

    def edit_item(self, item: QTableWidgetItem | None) -> None:
        if item is None:
            error_dialog(self, _('No item selected'), _('You must select one item from the list of available items.')).exec()
            return
        if self.check_for_deleted_items():
            if not question_dialog(
                self,
                _('Undelete items?'),
                '<p>' + _('Items must be undeleted to continue. Do you want to do this?') + '<br>',
            ):
                return
        table = self.table
        assert table is not None
        with block_signals(table):
            for col_zero_item in (table.item(item.row(), VALUE_COLUMN) for item in table.selectedItems()):
                assert isinstance(col_zero_item, NameTableWidgetItem)
                # undelete any deleted items
                if col_zero_item.is_deleted:
                    col_zero_item.set_is_deleted(False)
                    self.to_delete.discard(self.get_item_id(col_zero_item))
                    orig = table.item(col_zero_item.row(), WAS_COLUMN)
                    assert orig is not None
                    orig.setData(Qt.ItemDataRole.DisplayRole, '')
        table.editItem(item)

    def delete_pressed(self) -> None:
        table = self.table
        assert table is not None
        if table.currentColumn() == VALUE_COLUMN:
            self.delete_tags()
            return
        if not confirm(
            '<p>' + _('Are you sure you want to delete the selected links?') + '<br>',
            'tag_list_editor_link_delete',
        ):
            return
        for item in table.selectedItems():
            item.setText('')

    def delete_tags(self) -> None:
        # This check works because we ensure that the selection is in only one column
        table = self.table
        assert table is not None
        cur_item = table.currentItem()
        assert cur_item is not None
        if cur_item.column() != VALUE_COLUMN:
            return
        # We know the selected items are in column zero
        deletes = table.selectedItems()
        if not deletes:
            error_dialog(self, _('No items selected'), _('You must select at least one item from the list.')).exec()
            return
        to_del = []
        for item in deletes:
            assert isinstance(item, NameTableWidgetItem)
            if not item.is_deleted:
                to_del.append(item)

        if to_del:
            ct = ', '.join([str(item.text()) for item in to_del])
            if not confirm(
                '<p>' + _('Are you sure you want to delete the following items?') + '<br>' + ct,
                'tag_list_editor_delete',
            ):
                return

        row = table.row(deletes[0])
        with block_signals(table):
            for item in deletes:
                assert isinstance(item, NameTableWidgetItem)
                id_ = self.get_item_id(item)
                self.to_delete.add(id_)
                item.set_is_deleted(True)
                row = item.row()
                orig = table.item(row, WAS_COLUMN)
                assert orig is not None
                orig.setData(Qt.ItemDataRole.DisplayRole, item.initial_text())
                link = table.item(row, LINK_COLUMN)
                assert link is not None
                link.setFlags(link.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
                note = table.item(row, NOTES_COLUMN)
                assert note is not None
                note.setFlags(link.flags() & ~(Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable))
        if row >= table.rowCount():
            row = table.rowCount() - 1
        if row >= 0:
            table.scrollToItem(table.item(row, VALUE_COLUMN))

    def record_sort(self, section: int) -> None:
        # Note what sort was done so we can redo it when the table is rebuilt
        sort_name = self.sort_names[section]
        sort_order_attr = sort_name + '_order'
        setattr(self, sort_order_attr, 1 - getattr(self, sort_order_attr))
        self.last_sorted_by = sort_name

    def save_geometry(self, prefs: object = None, name: object = None) -> None:
        table = self.table
        assert table is not None
        vh = table.verticalHeader()
        assert vh is not None
        gprefs['general_category_editor_row_height'] = vh.defaultSectionSize()
        gprefs['tag_list_editor_table_widths'] = self.table_column_widths
        super().save_geometry(gprefs, 'tag_list_editor_dialog_geometry')

    def handle_accepted(self) -> None:
        # Use original_names rather than all_tags so that items hidden by the
        # filter are included, otherwise edits to their links are lost
        for item_id, orig_name in self.original_names.items():
            if item_id in self.to_delete:
                continue
            name = self.to_rename.get(item_id, orig_name)
            self.links[name] = self.current_links.get(item_id, '')
        self.save_geometry()

    def handle_rejected(self) -> None:
        self.notes_utilities.restore_all_notes()
        self.save_geometry()


def find_tests() -> TestSuite:
    import os
    import unittest
    from unittest.mock import patch

    from calibre.db.tests.base import BaseTest
    from calibre.utils.resources import get_image_path

    class TestNotesUtilities(BaseTest):
        def test_restoring_notes_with_images(self) -> None:
            db = self.init_cache(self.library_path)
            item_id = min(db.all_field_ids('authors'))
            src = os.path.join(self.mkdtemp(), 'note.html')
            with open(src, 'w') as f:
                f.write('<p>imported</p>')

            class Notes(NotesUtilities):
                def get_db(self) -> Cache:
                    return db

                def set_icon(self, item: QTableWidgetItem, id_: int, has_value: bool) -> None:
                    pass  # creating icons needs a QApplication

            def note() -> tuple[bool, frozenset[str]]:
                return 'original' in db.notes_for('authors', item_id), db.notes_resources_used_by('authors', item_id)

            item = QTableWidgetItem()
            image = db.add_notes_resource(get_image_path('lt.png', data=True), 'lt.png')
            doc = f'<p>original<img src="calres://{image.replace(":", "/", 1)}"></p>'
            for actions in (('delete_note',), ('do_import',), ('do_import', 'delete_note'), ('delete_note', 'do_import')):
                for restore in (lambda notes: notes.undo_note_edit(item), lambda notes: notes.restore_all_notes()):
                    with self.subTest(actions=actions):
                        db.set_notes_for('authors', item_id, doc, resource_hashes=(image,))
                        notes = Notes(None, 'authors', lambda item: item_id)
                        with patch('calibre.gui2.dialogs.tag_list_editor.choose_files', return_value=(src,)):
                            for action in actions:
                                getattr(notes, action)(item)
                        self.assertEqual(note(), (False, frozenset()))
                        restore(notes)
                        self.assertEqual(note(), (True, frozenset({image})))

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestNotesUtilities)
