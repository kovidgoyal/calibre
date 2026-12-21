#!/usr/bin/env python
# License: GPLv3 Copyright: 2025, Kovid Goyal <kovid@kovidgoyal.net>

import copy
import os
import sys
import traceback
from functools import partial
from typing import TYPE_CHECKING, cast

from qt.core import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLayout,
    QLineEdit,
    QMenu,
    QSize,
    QStyledItemDelegate,
    Qt,
    QTableWidgetItem,
    QToolButton,
    QWidget,
)

from calibre import sanitize_file_name
from calibre.constants import config_dir
from calibre.db.categories import hierarchy_components
from calibre.db.constants import TEMPLATE_ICON_INDICATOR
from calibre.gui2 import choose_files, error_dialog, gprefs, themed_icon_from_path
from calibre.gui2.dialogs.tag_list_editor import block_signals
from calibre.gui2.dialogs.template_dialog import TemplateDialog
from calibre.gui2.library.delegates import DelegateCB
from calibre.gui2.preferences import LazyConfigWidgetBase
from calibre.gui2.preferences.look_feel_tabs.tb_icon_rules_ui import Ui_Form
from calibre.gui2.tag_browser import save_themed_icon
from calibre.utils.formatter import EvalFormatter
from calibre.utils.icu import sort_key
from calibre.utils.localization import _
from calibre.utils.themed_icons import remove_themed_icon_files, themed_icon_paths

if TYPE_CHECKING:
    from collections.abc import Collection, Mapping

    from qt.core import QAbstractItemModel, QKeyEvent, QModelIndex, QPoint, QResizeEvent, QStyleOptionViewItem, QTableWidget, pyqtBoundSignal

    from calibre.gui2.ui import Main
    from calibre.library.field_metadata import FieldMetadata

DELETED_COLUMN = 0
CATEGORY_COLUMN = 1
VALUE_COLUMN = 2
ICON_MODIFIED_COLUMN = 3
ICON_COLUMN = 4
FOR_CHILDREN_MODIFIED_COLUMN = 5
FOR_CHILDREN_COLUMN = 6
HEADER_SECTION_COUNT = 7

TEMPLATE_DISPLAY_STRING = '{' + _('template') + '}'


class StateTableWidgetItem(QTableWidgetItem):
    def __init__(self, txt: str) -> None:
        super().__init__(txt)
        self.setIcon(QIcon.cached_icon('blank.png'))
        self.setFlags(Qt.ItemFlag.ItemIsEnabled)

    def setText(self, atext: str | None) -> None:
        if atext == 'deleted':
            super().setText(_('Deleted'))
            self.setIcon(QIcon.cached_icon('trash.png'))
        elif atext == 'new':
            super().setText(_('New'))
            self.setIcon(QIcon.cached_icon('plus.png'))
        elif atext == 'modified':
            super().setText(_('Modified'))
            self.setIcon(QIcon.cached_icon('modified.png'))
        else:
            super().setText('')
            self.setIcon(QIcon.cached_icon('blank.png'))


class CategoryTableWidgetItem(QTableWidgetItem):
    def __init__(self, lookup_name: str, category_icons: Mapping[str, QIcon], field_metadata: FieldMetadata, table: QTableWidget) -> None:
        super().__init__('')
        self._table = table
        self._category_icons = category_icons
        self._field_metadata = field_metadata
        self._is_deleted = False
        self._is_new = False
        self._original_in_library = lookup_name in self._field_metadata
        self.setText(lookup_name)

    def setText(self, atext: str | None) -> None:
        assert atext is not None
        self._lookup_name = atext
        if in_library := (self._lookup_name in self._field_metadata):
            txt = f"{self._field_metadata[self._lookup_name]['name']} ({self._lookup_name})"
        else:
            txt = f"{atext} ({_('Not in library')})"
        super().setText(txt)
        self.setToolTip(txt)
        if in_library:
            self.setIcon(self._category_icons.get(self._lookup_name) or QIcon.cached_icon('column.png'))
        else:
            self.setIcon(QIcon.cached_icon('dialog_error.png'))
        self.setFlags(self.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self._txt = txt

    @property
    def is_deleted(self) -> bool:
        return self._is_deleted

    @is_deleted.setter
    def is_deleted(self, to_what: bool) -> None:
        self._is_deleted = to_what
        self._set_icon()

    def _set_icon(self) -> None:
        deleted_item = self._table.item(self.row(), DELETED_COLUMN)
        assert deleted_item is not None
        if self._is_deleted:
            deleted_item.setText('deleted')
        elif self.is_new:
            deleted_item.setText('new')
        else:
            deleted_item.setText('')

    @property
    def is_new(self) -> bool:
        return self._is_new

    @is_new.setter
    def is_new(self, to_what: bool) -> None:
        self._is_new = to_what
        self._set_icon()

    @property
    def lookup_name(self) -> str:
        return self._lookup_name

    def undo(self) -> None:
        self.is_deleted = False


class ValueTableWidgetItem(QTableWidgetItem):
    def __init__(self, txt: str, table: QTableWidget, all_values: Collection[str]) -> None:
        self._table = table
        self._is_template = is_template = txt == TEMPLATE_ICON_INDICATOR
        self._original_name = txt
        self._all_values = all_values
        super().__init__(TEMPLATE_DISPLAY_STRING if is_template else txt)
        self.setFlags(self.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.set_icon(txt)

    @property
    def is_template(self) -> bool:
        return self._is_template

    @property
    def is_deleted(self) -> bool:
        item = self._table.item(self.row(), CATEGORY_COLUMN)
        assert isinstance(item, CategoryTableWidgetItem)
        return item.is_deleted

    @property
    def original_name(self) -> str:
        return self._original_name

    def set_icon(self, txt: str) -> None:
        if not self._is_template and txt not in self._all_values:
            icon = 'dialog_error.png'
            self.setToolTip(_("The value {} doesn't exist in the library").format(txt))
        else:
            icon = 'debug.png' if self._is_template else 'blank.png'
            self.setToolTip(txt)
        self.setIcon(QIcon.cached_icon(icon))


class IconFileTableWidgetItem(QTableWidgetItem):
    def __init__(self, icon_file: str, value_text: str, table: QTableWidget) -> None:
        super().__init__(icon_file)
        self._new_icon: str | None = None
        self._table = table
        self._is_modified = False
        self.setToolTip(icon_file)
        if value_text == TEMPLATE_ICON_INDICATOR:
            icon = QIcon.cached_icon('blank.png')
        else:
            p = os.path.join(config_dir, 'tb_icons', icon_file)
            if themed_icon_paths(p).primary:
                icon = themed_icon_from_path(p)
            else:
                icon = QIcon.cached_icon('dialog_error.png')
                self.setToolTip(icon_file + '\n' + _("This icon file doesn't exist"))
        self.setIcon(icon)
        self._original_icon = icon

    @property
    def new_icon(self) -> str | None:
        return self._new_icon

    @new_icon.setter
    def new_icon(self, to_what: str) -> None:
        # to_what is the path to the new icon file. Any light/dark theme
        # variants of it are used as well.
        self.setIcon(themed_icon_from_path(to_what))
        self._new_icon = to_what
        self.is_modified = True

    @property
    def is_modified(self) -> bool:
        return self._is_modified

    @is_modified.setter
    def is_modified(self, to_what: bool) -> None:
        self._is_modified = to_what
        del_item = self._table.item(self.row(), ICON_MODIFIED_COLUMN)
        assert del_item is not None
        del_item.setText('modified' if to_what else '')

    def set_text(self, txt: str) -> None:
        self.setText(txt)
        self.setToolTip(txt)

    def undo(self) -> None:
        self.is_modified = False
        self.setIcon(self._original_icon)


class IconColumnDelegate(QStyledItemDelegate):
    def __init__(self, parent: TbIconRulesTab, table: QTableWidget, changed_signal: pyqtBoundSignal) -> None:
        super().__init__(parent)
        self._parent = parent
        self._table = table
        self._changed_signal = changed_signal

    def createEditor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        row = index.row()
        value_item = self._table.item(row, VALUE_COLUMN)
        assert isinstance(value_item, ValueTableWidgetItem)
        icon_item = self._table.item(row, ICON_COLUMN)
        assert isinstance(icon_item, IconFileTableWidgetItem)
        category_item = self._table.item(row, CATEGORY_COLUMN)
        assert isinstance(category_item, CategoryTableWidgetItem)
        if value_item.is_template:
            v = {
                'title': 'Template Rule',
                'category': category_item.text(),
                'value': 'abcd',
                'count': str(5),
                'avg_rating': str(2.5),
            }
            d = TemplateDialog(
                parent=self._parent,
                text=icon_item.text(),
                mi=v,
                doing_emblem=True,
                formatter=EvalFormatter,
                icon_dir='tb_icons/template_icons',
            )
            if d.exec() == QDialog.DialogCode.Accepted:
                icon_item.set_text(d.rule[-1])
                icon_item.is_modified = True
                self._changed_signal.emit()
            return

        path = choose_files(
            cast('QWidget | None', self.parent()),
            'choose_category_icon',
            _('Change icon for: %s') % value_item.text(),
            filters=[('Images', ['png', 'gif', 'jpg', 'jpeg'])],
            all_files=False,
            select_only_single_file=True,
        )
        if not path:
            return
        icon_item.new_icon = path[0]
        if not icon_item.text():
            category = category_item.lookup_name
            txt = value_item.text()
            db = self._parent.gui.current_db.new_api
            icon_item.set_text(f'icon_{sanitize_file_name(category)}@@{sanitize_file_name(txt)}_{db.get_item_id(category, txt)}.png')
        self._changed_signal.emit()
        self._parent.check_button_state(icon_item)


class ChildrenTableWidgetItem(QTableWidgetItem):
    def __init__(self, value: bool | None, item_value: str, table: QTableWidget) -> None:
        super().__init__('')
        self._is_modified = False
        self._original_value = self._value = value
        self._item_value = item_value
        self._table = table
        self._set_text_and_icon(value)

    def _set_text_and_icon(self, value: bool | None) -> None:
        if self._item_value == TEMPLATE_ICON_INDICATOR:
            txt = ''
        else:
            txt = _('Yes') if value else _('No')
            if value is None:
                icon = QIcon()
            elif value:
                icon = QIcon.cached_icon('ok.png')
            else:
                icon = QIcon.cached_icon('list_remove.png')
            self.setIcon(icon)
        self.setText(txt)
        self._value = value

    @property
    def original_value(self) -> bool | None:
        return self._original_value

    @property
    def value(self) -> bool | None:
        return self._value

    @property
    def is_modified(self) -> bool:
        return self._is_modified

    @is_modified.setter
    def is_modified(self, to_what: bool) -> None:
        del_item = self._table.item(self.row(), FOR_CHILDREN_MODIFIED_COLUMN)
        assert del_item is not None
        del_item.setText('modified' if to_what else '')
        self._is_modified = to_what

    def set_value(self, val: bool) -> None:
        self._set_text_and_icon(val)
        self.is_modified = val != self.original_value

    def undo(self) -> None:
        self.is_modified = False
        self._set_text_and_icon(self._original_value)


class ChildrenColumnDelegate(QStyledItemDelegate):
    def __init__(self, parent: TbIconRulesTab, table: QTableWidget, changed_signal: pyqtBoundSignal) -> None:
        super().__init__(parent)
        self._parent = parent
        self._table = table
        self._changed_signal = changed_signal

    def createEditor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> DelegateCB | None:
        item = self._table.item(index.row(), VALUE_COLUMN)
        assert isinstance(item, ValueTableWidgetItem)
        if item.is_template:
            return None
        editor = DelegateCB(parent)
        items = [
            _('Yes'),
            _('No'),
        ]
        icons = ['ok.png', 'list_remove.png']
        self.longest_text = ''
        for icon, text in zip(icons, items):
            editor.addItem(QIcon.cached_icon(icon), text)
        return editor

    def setModelData(self, editor: QWidget | None, model: QAbstractItemModel | None, index: QModelIndex) -> None:
        assert isinstance(editor, QComboBox)
        val = {0: True, 1: False}[editor.currentIndex()]
        item = self._table.item(index.row(), index.column())
        assert isinstance(item, ChildrenTableWidgetItem)
        item.set_value(val)
        self._parent.check_button_state(item)
        self._changed_signal.emit()

    def setEditorData(self, editor: QWidget | None, index: QModelIndex) -> None:
        assert isinstance(editor, QComboBox)
        item = self._table.item(index.row(), index.column())
        assert isinstance(item, ChildrenTableWidgetItem)
        val = item.original_value
        val = 0 if val else 1
        editor.setCurrentIndex(val)


class AddItemDialog(QDialog):
    def __init__(self, parent: TbIconRulesTab) -> None:
        super().__init__(parent)
        self._owner = parent
        self.pref_name = 'tb_icons_add_item_dialog'
        self.restore_geometry(gprefs, self.pref_name + '-geometry')
        self.setWindowTitle(_('Add icon rule'))
        self.icon: str | None = None

        gl = QGridLayout()
        self.setLayout(gl)

        b = self.category_box = QComboBox()
        b.setEditable(False)
        items = sorted(parent.all_values, key=sort_key)
        b.addItems(items)
        row = self.add_row(gl, 0, 'category', b)

        b = self.value_box = QComboBox()
        b.setEditable(False)
        row = self.add_row(gl, row, 'value', b)

        l = QHBoxLayout()
        b = self.icon_box = QLineEdit()
        b.setReadOnly(True)
        l.addWidget(b)
        self.icon_widget = QLabel()
        self.icon_widget.setPixmap(QIcon.ic('blank.png').pixmap(QSize(16, 16)))
        l.addWidget(self.icon_widget)
        tb = self.icon_chooser = QToolButton()
        tb.setIcon(QIcon.cached_icon('icon_choose.png'))
        tb.setEnabled(False)
        tb.clicked.connect(self.choose_icon)
        l.addWidget(tb)
        row = self.add_row(gl, row, 'icon name', l, is_layout=True)

        b = self.child_box = QComboBox()
        b.setEditable(False)
        items = (_('No'), _('Yes'))
        icons = ('list_remove.png', 'ok.png')
        for icon, text in zip(icons, items):
            b.addItem(QIcon.cached_icon(icon), text)
        row = self.add_row(gl, row, 'for children', b)

        self.bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        row = self.add_row(gl, row, '', self.bb)

        self.bb.accepted.connect(self.accept)
        self.bb.rejected.connect(self.reject)
        self.category_box.currentIndexChanged.connect(self.category_box_changed)
        self.value_box.currentIndexChanged.connect(self.value_box_changed)
        self.category_box_changed(0)

    def add_row(self, gl: QGridLayout, row: int, col0: str, col1: QWidget | QLayout, is_layout: bool = False) -> int:
        gl.addWidget(QLabel(col0), row, 0)
        if is_layout:
            assert isinstance(col1, QLayout)
            gl.addLayout(col1, row, 1)
        else:
            assert isinstance(col1, QWidget)
            gl.addWidget(col1, row, 1)
        return row + 1

    def category_box_changed(self, to_what: int) -> None:
        txt = self.category_box.currentText()
        item_values = sorted(self._owner.all_values[txt], key=sort_key)
        self.value_box.blockSignals(True)
        self.value_box.clear()
        self.value_box.addItem(TEMPLATE_DISPLAY_STRING)
        self.value_box.addItems(item_values)
        self.value_box.blockSignals(False)
        self.value_box_changed(0)

    def value_box_changed(self, to_what: int) -> None:
        if to_what == 0:
            self.icon_box.setText('')  # Don't do templates here
            self.icon_chooser.setEnabled(False)
        else:
            category = self.category_box.currentText()
            item = self.value_box.currentText()
            self.icon_box.setText(f'icon_{sanitize_file_name(category)}@@{sanitize_file_name(item)}_{self._owner.db.get_item_id(category, item)}.png')
            self.icon_chooser.setEnabled(True)

    def choose_icon(self) -> None:
        path = choose_files(
            self.parentWidget(),
            'choose_category_icon',
            _('Change icon for: %s') % self.value_box.currentText(),
            filters=[('Images', ['png', 'gif', 'jpg', 'jpeg'])],
            all_files=False,
            select_only_single_file=True,
        )
        if not path:
            self.icon = None
            return
        self.icon = path[0]
        h = self.icon_box.height() - 1
        self.icon_widget.setPixmap(themed_icon_from_path(self.icon).pixmap(QSize(h, h)))

    def accept(self) -> None:
        self.save_geometry(gprefs, self.pref_name + '-geometry')
        super().accept()

    def reject(self) -> None:
        self.save_geometry(gprefs, self.pref_name + '-geometry')
        super().reject()


class TbIconRulesTab(LazyConfigWidgetBase, Ui_Form):
    table_column_widths: list[int] | None
    section_order: list[int]
    last_section_sorted: int
    all_values: dict[str, set[str]]
    category_icons: Mapping[str, QIcon]
    field_metadata: FieldMetadata

    def genesis(self, gui: Main) -> None:
        self.gui = gui
        self.db = gui.current_db.new_api
        r = self.register
        r('tag_browser_show_category_icons', gprefs)
        r('tag_browser_show_value_icons', gprefs)

        self.show_only_current_library.setChecked(gprefs.get('tag_browser_rules_show_only_current_library', False))

        self.rules_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        self.rules_table.setColumnCount(HEADER_SECTION_COUNT)
        self.rules_table.setHorizontalHeaderLabels((
            '',
            _('Category'),
            _('Value'),
            '',
            _('Icon file or template'),
            '',
            _('For children'),
        ))
        self.rules_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.rules_table.customContextMenuRequested.connect(self.show_context_menu)
        self.rules_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)

        self.rules_table.itemClicked.connect(self.check_button_state)
        self.rules_table.itemChanged.connect(self.check_button_state)

        # Make the minimum section size smaller so the icon column icons don't
        # have a lot of space on the right
        hdr = self.rules_table.horizontalHeader()
        assert hdr is not None
        hdr.setMinimumSectionSize(20)

        for i in range(HEADER_SECTION_COUNT):
            item = self.rules_table.horizontalHeaderItem(i)
            assert item is not None
            if i == DELETED_COLUMN:
                item.setIcon(QIcon.cached_icon('trash.png'))
                item.setToolTip(_('This icon shows in the row if the rule is deleted'))
            elif i == CATEGORY_COLUMN:
                item.setToolTip(_('The name of the category. Select a cell in this column to delete a row.'))
            elif i == VALUE_COLUMN:
                item.setToolTip(
                    '<p>'
                    + _(
                        'The value in the category the rule is applied to. '
                        "If the value doesn't exist in the library then an "
                        "error icon is shown, in which case you can edit the "
                        "cell to pick the correct value."
                    )
                )
            elif i == ICON_MODIFIED_COLUMN:
                item.setIcon(QIcon.cached_icon('modified.png'))
                item.setToolTip(_('This icon shows in the row if the icon or template is modified.'))
            elif i == ICON_COLUMN:
                item.setToolTip(_('The file name of the icon or the text of the template.'))
            elif i == FOR_CHILDREN_MODIFIED_COLUMN:
                item.setIcon(QIcon.cached_icon('modified.png'))
                item.setToolTip(_('This icon shows in the row if the "for children" setting is modified.'))
            elif i == FOR_CHILDREN_COLUMN:
                item.setToolTip(_('Indicates whether the rule applies to child values.'))

        # Capture clicks on the horizontal header to sort the table columns
        hh = self.rules_table.horizontalHeader()
        assert hh is not None
        hh.sectionResized.connect(self.table_column_resized)
        hh.setSectionsClickable(True)
        hh.sectionClicked.connect(self.do_sort)
        hh.setSortIndicatorShown(True)

        self.delete_button.clicked.connect(self.delete_rule)
        self.delete_button.setEnabled(False)
        self.edit_button.clicked.connect(self.edit_column)
        self.undo_button.clicked.connect(self.undo_changes)
        self.add_button.clicked.connect(self.add_rule)
        self.show_only_current_library.stateChanged.connect(self.change_filter_library)

        self.tb_icon_rules_groupbox.setContentsMargins(0, 0, 0, 0)
        self.tb_icon_rules_gridlayout.setContentsMargins(2, 2, 2, 2)

        try:
            self.table_column_widths = gprefs.get('tag_browser_rules_dialog_table_widths', None)
        except Exception:
            pass

    def lazy_initialize(self) -> None:
        self.rules_table.setItemDelegateForColumn(ICON_COLUMN, IconColumnDelegate(self, self.rules_table, self.changed_signal))
        self.rules_table.setItemDelegateForColumn(FOR_CHILDREN_COLUMN, ChildrenColumnDelegate(self, self.rules_table, self.changed_signal))

        self.populate_content()
        self.section_order = [0, 1, 1, 0, 0, 0, 0]
        self.last_section_sorted = 0
        self.do_sort(VALUE_COLUMN)
        self.do_sort(CATEGORY_COLUMN)
        self.changed_signal.connect(self.something_changed)

    def populate_content(self) -> None:
        self.field_metadata = field_metadata = self.gui.current_db.field_metadata
        from calibre.gui2.tag_browser.model import TagsModel

        tv_model = self.gui.tags_view.model()
        assert isinstance(tv_model, TagsModel)
        self.category_icons = tv_model.category_custom_icons
        is_hierarchical_category = tv_model.is_key_a_hierarchical_category
        only_current_library = self.show_only_current_library.isChecked()

        row = 0
        t = self.rules_table
        t.clearContents()
        # Get all the possible categories and their values
        cats = self.gui.current_db.new_api.get_categories()
        # Remove categories that can't have icons.
        cats.pop('formats', None)
        cats.pop('search', None)
        for cat in tuple(c for c in cats if c.startswith('@')):  # user categories
            cats.pop(cat, None)

        self.all_values = all_values = {cat: {t.name for t in cats[cat]} for cat in cats.keys()}
        for category, vdict in gprefs['tags_browser_value_icons'].items():
            if category in field_metadata:
                if category not in all_values:  # can this happen? Perhaps because of GIGO
                    all_values[category] = set()
                if is_hierarchical_category(category):
                    # Add the parents of hierarchical values, which have no
                    # books of their own
                    sep = tv_model.hierarchy_separator(category)
                    for value in set(all_values[category]):
                        components = hierarchy_components(value, sep)
                        for i in range(1, len(components)):
                            all_values[category].add(sep.join(components[:i]))
            elif only_current_library:
                continue
            else:
                all_values[category] = set()
            with block_signals(self.rules_table):
                for item_value in vdict:
                    if only_current_library and item_value != TEMPLATE_ICON_INDICATOR and item_value not in all_values[category]:
                        continue
                    self.add_table_row(row, category, item_value, vdict[item_value][0], vdict[item_value][1])
                    row += 1

    def add_table_row(self, row: int, category: str, item_value: str, icon_name: str, for_children: bool | None) -> None:
        t = self.rules_table
        t.setRowCount(row + 1)

        t.setItem(row, DELETED_COLUMN, StateTableWidgetItem(''))
        t.setItem(row, CATEGORY_COLUMN, CategoryTableWidgetItem(category, self.category_icons, self.field_metadata, t))
        t.setItem(row, ICON_MODIFIED_COLUMN, StateTableWidgetItem(''))
        t.setItem(row, VALUE_COLUMN, ValueTableWidgetItem(item_value, t, self.all_values[category]))
        t.setItem(row, ICON_COLUMN, IconFileTableWidgetItem(icon_name, item_value, t))
        t.setItem(row, FOR_CHILDREN_MODIFIED_COLUMN, StateTableWidgetItem(''))
        item = ChildrenTableWidgetItem(for_children, item_value, t)
        t.setItem(row, FOR_CHILDREN_COLUMN, item)

    def add_rule(self) -> None:
        d = AddItemDialog(self)
        if d.exec() == QDialog.DialogCode.Accepted:
            category = d.category_box.currentText()
            value = TEMPLATE_ICON_INDICATOR if d.value_box.currentIndex() == 0 else d.value_box.currentText()
            icon_name = d.icon_box.text()
            for_children = d.child_box.currentIndex() == 1
            pref = gprefs['tags_browser_value_icons']
            if category not in pref or value not in pref[category]:
                # New rule
                row = self.rules_table.rowCount()
                self.add_table_row(row, category, value, icon_name, for_children)
                if d.icon is not None:
                    icon_item = self.rules_table.item(row, ICON_COLUMN)
                    assert isinstance(icon_item, IconFileTableWidgetItem)
                    icon_item.new_icon = d.icon
                    icon_item.is_modified = True
                category_item = self.rules_table.item(row, CATEGORY_COLUMN)
                assert isinstance(category_item, CategoryTableWidgetItem)
                category_item.is_new = True
            else:
                # Edit the rule already in the table
                rt = self.rules_table
                for i in range(rt.rowCount()):
                    cat_cell = rt.item(i, CATEGORY_COLUMN)
                    assert cat_cell is not None
                    assert isinstance(cat_cell, CategoryTableWidgetItem)
                    if cat_cell.lookup_name == category:
                        val_cell = rt.item(i, VALUE_COLUMN)
                        assert val_cell is not None
                        assert isinstance(val_cell, ValueTableWidgetItem)
                        if val_cell.original_name == value:
                            if d.icon is not None:
                                icon_item = rt.item(i, ICON_COLUMN)
                                assert icon_item is not None
                                assert isinstance(icon_item, IconFileTableWidgetItem)
                                icon_item.new_icon = d.icon
                            child_cell = rt.item(i, FOR_CHILDREN_COLUMN)
                            assert child_cell is not None
                            assert isinstance(child_cell, ChildrenTableWidgetItem)
                            child_cell.set_value(for_children)
                            break
            self.changed_signal.emit()

    def something_changed(self) -> None:
        self.show_only_current_library.setEnabled(False)

    def show_context_menu(self, point: QPoint) -> None:
        item = self.rules_table.itemAt(point)
        if item is None:
            return
        column = item.column()
        if column in (DELETED_COLUMN, ICON_MODIFIED_COLUMN, FOR_CHILDREN_MODIFIED_COLUMN):
            return
        m = QMenu(self)
        if column == CATEGORY_COLUMN:
            assert isinstance(item, CategoryTableWidgetItem)
            ac = m.addAction(_('Delete this rule'), partial(self.context_menu_handler, 'delete', item))
            assert ac is not None
            ac.setEnabled(not item.is_deleted)
            ac = m.addAction(_('Undo delete'), partial(self.context_menu_handler, 'undo_delete', item))
            assert ac is not None
            ac.setEnabled(item.is_deleted)
        elif column in (ICON_COLUMN, FOR_CHILDREN_COLUMN):
            assert isinstance(item, (IconFileTableWidgetItem, ChildrenTableWidgetItem))
            ac = m.addAction(_('Modify this value'), partial(self.context_menu_handler, 'modify', item))
            assert ac is not None
            ac.setEnabled(not item.is_modified)
            ac = m.addAction(_('Undo modification'), partial(self.context_menu_handler, 'undo_modification', item))
            assert ac is not None
            ac.setEnabled(item.is_modified)
        m.addSeparator()
        m.addAction(_('Copy'), partial(self.context_menu_handler, 'copy', item))
        vp = self.rules_table.viewport()
        assert vp is not None
        m.exec(vp.mapToGlobal(point))

    def context_menu_handler(self, action: str, item: QTableWidgetItem) -> None:
        if action == 'copy':
            cb = QApplication.clipboard()
            assert cb is not None
            cb.setText(item.text())
            return
        if action == 'delete':
            self.delete_rule()
        elif action == 'undo_delete':
            self.undo_delete()
        elif action == 'modify':
            self.edit_column()
        elif action == 'undo_modification':
            self.undo_modification()
        self.changed_signal.emit()

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        if a0.key() == Qt.Key.Key_Delete:
            self.delete_rule()
            a0.accept()
            return
        return super().keyPressEvent(a0)

    def check_button_state(self, item: QTableWidgetItem | None) -> None:
        if item is None:
            item = self.rules_table.currentItem()
        assert item is not None
        self.delete_button.setEnabled(False)
        self.edit_button.setEnabled(False)
        self.undo_button.setEnabled(False)
        column = item.column()
        self.delete_button.setEnabled(column == CATEGORY_COLUMN)
        if column == CATEGORY_COLUMN:
            assert isinstance(item, CategoryTableWidgetItem)
            if item.is_deleted:
                self.undo_button.setEnabled(True)
        if column in (ICON_COLUMN, FOR_CHILDREN_COLUMN):
            assert isinstance(item, (IconFileTableWidgetItem, ChildrenTableWidgetItem))
            if item.is_modified:
                self.undo_button.setEnabled(True)
            self.edit_button.setEnabled(True)

    def change_filter_library(self, state: int) -> None:
        gprefs['tag_browser_rules_show_only_current_library'] = self.show_only_current_library.isChecked()
        self.populate_content()
        self.rules_table.sortByColumn(self.last_section_sorted, Qt.SortOrder(self.section_order[self.last_section_sorted]))

    def undo_changes(self) -> None:
        idx = self.rules_table.currentIndex()
        if idx.isValid():
            column = idx.column()
            if column == CATEGORY_COLUMN:
                self.undo_delete()
            elif column in (ICON_COLUMN, FOR_CHILDREN_COLUMN):
                self.undo_modification()

    def edit_column(self) -> None:
        idx = self.rules_table.currentIndex()
        if idx.isValid():
            column = idx.column()
            if column in (ICON_COLUMN, FOR_CHILDREN_COLUMN):
                self.rules_table.edit(idx)
            self.check_button_state(None)  # Here to make buttons enabled/disabled

    def delete_rule(self) -> None:
        idx = self.rules_table.currentIndex()
        if idx.isValid() and idx.column() == CATEGORY_COLUMN:
            item = self.rules_table.item(idx.row(), idx.column())
            assert isinstance(item, CategoryTableWidgetItem)
            item.is_deleted = True
            self.changed_signal.emit()
            self.check_button_state(item)

    def undo_delete(self) -> None:
        idx = self.rules_table.currentIndex()
        if idx.isValid():
            item = self.rules_table.item(idx.row(), CATEGORY_COLUMN)
            assert item is not None
            assert isinstance(item, CategoryTableWidgetItem)
            item.undo()
            self.changed_signal.emit()
            self.check_button_state(item)

    def undo_modification(self) -> None:
        idx = self.rules_table.currentIndex()
        if idx.isValid():
            item = self.rules_table.item(idx.row(), idx.column())
            assert item is not None
            assert isinstance(item, (IconFileTableWidgetItem, ChildrenTableWidgetItem))
            item.undo()
            self.changed_signal.emit()
            self.check_button_state(item)

    def table_column_resized(self, col: int, old: int, new: int) -> None:
        self.table_column_widths = []
        for c in range(self.rules_table.columnCount()):
            self.table_column_widths.append(self.rules_table.columnWidth(c))
        gprefs['tag_browser_rules_dialog_table_widths'] = self.table_column_widths

    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        super().resizeEvent(a0)
        if self.table_column_widths is not None:
            for c, w in enumerate(self.table_column_widths):
                self.rules_table.setColumnWidth(c, w)
        else:
            # Calculate a reasonable initial sizing. The vertical scroll bar
            # might not be rendered, so might not yet have a width, assume 25.
            # Assume that a button is 60 wide. Assume that the 3 icon columns
            # are 25 wide. None of this really matters because user-changed
            # column widths will be remembered.
            self.table_column_widths = []
            vh = self.rules_table.verticalHeader()
            assert vh is not None
            w = self.tb_icon_rules_groupbox.width() - (4 * 25) - 60 - vh.width()
            w //= self.rules_table.columnCount() - 3
            for c in range(self.rules_table.columnCount()):
                if c in (DELETED_COLUMN, ICON_MODIFIED_COLUMN, FOR_CHILDREN_MODIFIED_COLUMN):
                    self.rules_table.setColumnWidth(c, 20)
                else:
                    self.rules_table.setColumnWidth(c, w)
                self.table_column_widths.append(self.rules_table.columnWidth(c))
        gprefs['tag_browser_rules_dialog_table_widths'] = self.table_column_widths

    def do_sort(self, section: int) -> None:

        order = 1 - self.section_order[section]
        self.section_order[section] = order
        self.last_section_sorted = section
        self.rules_table.sortByColumn(section, Qt.SortOrder(order))

    def restore_defaults(self, *args: object) -> None:
        LazyConfigWidgetBase.restore_defaults(self)

    def commit(self, *args: object) -> bool:
        tbvip = copy.deepcopy(gprefs['tags_browser_value_icons'])

        for r in range(self.rules_table.rowCount()):
            cat_item = self.rules_table.item(r, CATEGORY_COLUMN)
            assert cat_item is not None
            assert isinstance(cat_item, CategoryTableWidgetItem)
            value_item = self.rules_table.item(r, VALUE_COLUMN)
            assert value_item is not None
            assert isinstance(value_item, ValueTableWidgetItem)
            icon_item = self.rules_table.item(r, ICON_COLUMN)
            assert icon_item is not None
            assert isinstance(icon_item, IconFileTableWidgetItem)
            child_item = self.rules_table.item(r, FOR_CHILDREN_COLUMN)
            assert child_item is not None
            assert isinstance(child_item, ChildrenTableWidgetItem)
            value_text = value_item.original_name

            if cat_item.is_deleted:
                if not value_item.is_template:
                    # Need to delete the icon file to clean up
                    icon_file = icon_item.text()
                    path = os.path.join(config_dir, 'tb_icons', icon_file)
                    for failed_path, err in remove_themed_icon_files(path):
                        print(f'Failed to remove the Tag browser icon file {failed_path} with error: {err}', file=sys.stderr)
                tbvip[cat_item.lookup_name].pop(value_text, None)
                continue

            if cat_item.is_new:
                if cat_item.lookup_name not in tbvip:
                    tbvip[cat_item.lookup_name] = {}
                tbvip[cat_item.lookup_name][value_text] = (icon_item.text(), child_item.value)

            d = list(tbvip[cat_item.lookup_name][value_text])
            if icon_item.is_modified:
                if value_item.is_template:
                    d[0] = icon_item.text()
                    tbvip[cat_item.lookup_name][TEMPLATE_ICON_INDICATOR] = d
                elif icon_item.new_icon is not None:
                    try:
                        save_themed_icon(icon_item.new_icon, os.path.join(config_dir, 'tb_icons'), icon_item.text())
                    except Exception as err:
                        error_dialog(
                            self,
                            _('Failed to set icon'),
                            _('Could not use the icon file {0} with error: {1}').format(icon_item.new_icon, err),
                            det_msg=traceback.format_exc(),
                            show=True,
                        )
                        if cat_item.is_new:
                            # Don't create a rule for an icon that doesn't exist
                            tbvip[cat_item.lookup_name].pop(value_text, None)
                            continue

            if child_item.is_modified:
                d[1] = child_item.value
                tbvip[cat_item.lookup_name][value_text] = d

        # Remove categories with no rules
        for category in list(tbvip.keys()):
            if len(tbvip[category]) == 0:
                tbvip.pop(category, None)
        gprefs['tags_browser_value_icons'] = tbvip
        return LazyConfigWidgetBase.commit(self)
