#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import json
from functools import partial
from typing import TYPE_CHECKING, cast

from qt.core import QListWidgetItem, QModelIndex, Qt

from calibre.db.categories import DEFAULT_HIERARCHY_SEPARATOR, HIERARCHY_SEPARATORS, hierarchy_separators_from_pref
from calibre.gui2 import choose_files, choose_save_file, error_dialog, gprefs
from calibre.gui2.preferences import LazyConfigWidgetBase
from calibre.gui2.preferences.look_feel_tabs import DisplayedFields
from calibre.gui2.preferences.look_feel_tabs.tb_hierarchy_ui import Ui_Form
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping, Sequence
    from types import EllipsisType

    from qt.core import QIcon, QObject

    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.ui import Main


class TBHierarchicalFields(DisplayedFields):
    # The code in this class depends on the fact that the tag browser is
    # initialized before this class is instantiated.

    cant_make_hierarical = {'authors', 'publisher', 'formats', 'news', 'identifiers', 'languages', 'rating'}

    def __init__(self, db: LibraryDatabase, parent: QObject | None = None, category_icons: Mapping[str, QIcon] | None = None) -> None:
        DisplayedFields.__init__(self, db, parent, category_icons=category_icons)
        # Maps the keys of categories to their separator, if not the default
        self.separators: dict[str, str] = {}
        from calibre.gui2.ui import get_gui

        self.gui = get_gui(fail_if_absent=True)

    def initialize(self, use_defaults: bool = False, pref_data_override: Iterable[Sequence[object]] | None = None) -> None:
        from calibre.gui2.tag_browser.model import TagsModel

        tv = self.gui.tags_view
        model = tv.model()
        assert isinstance(model, TagsModel)
        cats = [k for k in model.categories.keys() if (not k.startswith('@') and k not in self.cant_make_hierarical)]
        ans = []
        separators: dict[str, str] = {}
        if use_defaults:
            ans = [[k, False] for k in cats]
            self.changed = True
        elif pref_data_override:
            # Exported lists have entries of the form [key, is_hierarchical]
            # followed by the separator if it isn't the default
            ph: dict[str, bool] = {}
            for entry in pref_data_override:
                if not isinstance(entry, (list, tuple)) or len(entry) < 2 or not isinstance(entry[0], str):
                    raise ValueError(_('Invalid entry in the list: {}').format(entry))
                ph[entry[0]] = bool(entry[1])
                if len(entry) > 2 and isinstance(entry[2], str):
                    separators[entry[0]] = entry[2]
            ans = [[k, ph.get(k, False)] for k in cats]
            separators = hierarchy_separators_from_pref(separators)
            self.changed = True
        else:
            hier_cats = cast('Collection[str]', self.db.new_api.pref('categories_using_hierarchy') or ())
            for key in cats:
                ans.append([key, key in hier_cats])
            separators = hierarchy_separators_from_pref(self.db.new_api.pref('categories_hierarchy_separators'))
        self.beginResetModel()
        self.fields = ans
        self.separators = separators
        self.endResetModel()

    def separator(self, row: int) -> str:
        return self.separators.get(cast('str', self.fields[row][0]), DEFAULT_HIERARCHY_SEPARATOR)

    def set_separator(self, row: int, sep: str) -> None:
        if sep not in HIERARCHY_SEPARATORS or sep == self.separator(row):
            return
        key = cast('str', self.fields[row][0])
        if sep == DEFAULT_HIERARCHY_SEPARATOR:
            self.separators.pop(key, None)
        else:
            self.separators[key] = sep
        self.changed = True
        idx = self.index(row)
        self.dataChanged.emit(idx, idx)

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> object:
        ans = DisplayedFields.data(self, index, role)
        if role == Qt.ItemDataRole.DisplayRole and isinstance(ans, str) and self.fields[index.row()][1]:
            ans = _('{0}, levels separated as in: {1}').format(ans, separator_example(self.separator(index.row())))
        return ans

    def exported_fields(self) -> list[list[object]]:
        ans: list[list[object]] = []
        for i, (key, is_hierarchical) in enumerate(self.fields):
            entry: list[object] = [key, is_hierarchical]
            if (sep := self.separator(i)) != DEFAULT_HIERARCHY_SEPARATOR:
                entry.append(sep)
            ans.append(entry)
        return ans

    def commit(self) -> None:
        if self.changed:
            hierarchical = [cast('str', k) for k, v in self.fields if v]
            # Only remember the separators of the hierarchical categories
            separators = {k: v for k, v in self.separators.items() if k in hierarchical}
            # Use the Cache API, so that the cached search results that depend
            # on these preferences are cleared
            self.db.new_api.set_pref('categories_hierarchy_separators', separators)
            self.db.new_api.set_pref('categories_using_hierarchy', hierarchical)


def separator_example(sep: str) -> str:
    # The levels of an example name, used to show the separators to the user
    return sep.join(('A', 'B', 'C'))


class TbHierarchyTab(LazyConfigWidgetBase, Ui_Form):
    def genesis(self, gui: Main) -> None:
        self.gui = gui
        self.tb_search_order_up_button.clicked.connect(self.move_tb_search_up)
        self.tb_search_order_down_button.clicked.connect(self.move_tb_search_down)
        self.tb_search_order.set_movement_functions(self.move_tb_search_up, self.move_tb_search_down)
        self.tb_search_order_reset_button.clicked.connect(self.reset_tb_search_order)

    def lazy_initialize(self) -> None:
        self.fill_tb_search_order_box()

        from calibre.gui2.tag_browser.model import TagsModel

        tv_model = self.gui.tags_view.model()
        assert isinstance(tv_model, TagsModel)
        self.tb_hierarchical_cats_model = TBHierarchicalFields(
            self.gui.current_db,
            self.tb_hierarchical_cats,
            category_icons=tv_model.category_custom_icons,
        )
        self.tb_hierarchical_cats_model.dataChanged.connect(self.changed_signal)
        self.tb_hierarchical_cats.setModel(self.tb_hierarchical_cats_model)
        self.tb_hierarchy_reset_layout_button.clicked.connect(partial(self.reset_layout, model=self.tb_hierarchical_cats_model))
        self.tb_hierarchy_export_layout_button.clicked.connect(partial(self.export_layout, model=self.tb_hierarchical_cats_model))
        self.tb_hierarchy_import_layout_button.clicked.connect(partial(self.import_layout, model=self.tb_hierarchical_cats_model))
        self.tb_hierarchical_cats_model.initialize()
        for sep in HIERARCHY_SEPARATORS:
            self.tb_hierarchy_separator.addItem(separator_example(sep), sep)
        sm = self.tb_hierarchical_cats.selectionModel()
        assert sm is not None
        sm.currentChanged.connect(self.update_separator_box)
        self.tb_hierarchical_cats_model.dataChanged.connect(self.update_separator_box)
        self.tb_hierarchical_cats_model.modelReset.connect(self.update_separator_box)
        self.tb_hierarchy_separator.currentIndexChanged.connect(self.separator_changed)
        self.update_separator_box()

    def update_separator_box(self, *args: object) -> None:
        # Show the separator of the current category, only allowing it to be
        # changed for hierarchical categories
        idx = self.tb_hierarchical_cats.currentIndex()
        model = self.tb_hierarchical_cats_model
        row = idx.row() if idx.isValid() and idx.row() < len(model.fields) else -1
        enabled = row > -1 and bool(model.fields[row][1])
        sep = model.separator(row) if row > -1 else DEFAULT_HIERARCHY_SEPARATOR
        box = self.tb_hierarchy_separator
        box.blockSignals(True)
        box.setCurrentIndex(max(0, box.findData(sep)))
        box.blockSignals(False)
        box.setEnabled(enabled)
        self.tb_hierarchy_separator_label.setEnabled(enabled)

    def separator_changed(self, *args: object) -> None:
        idx = self.tb_hierarchical_cats.currentIndex()
        sep = self.tb_hierarchy_separator.currentData()
        if idx.isValid() and isinstance(sep, str):
            self.tb_hierarchical_cats_model.set_separator(idx.row(), sep)

    def fill_tb_search_order_box(self) -> None:
        # The tb_search_order is a directed graph of nodes with an arc to the next
        # node in the sequence. Node 0 (zero) is the start node with the last node
        # arcing back to node 0. This code linearizes the graph

        choices = [
            (1, _('Search for books containing the current item')),
            (2, _('Search for books containing the current item or its children')),
            (3, _('Search for books not containing the current item')),
            (4, _('Search for books not containing the current item or its children')),
        ]
        from calibre.gui2.tag_browser.model import TagsModel

        tv_model = self.gui.tags_view.model()
        assert isinstance(tv_model, TagsModel)
        icon_map = tv_model.icon_state_map

        order = gprefs.get('tb_search_order')
        self.tb_search_order.clear()
        node = 0
        while True:
            v = order[str(node)]
            if v == 0:
                break
            item = QListWidgetItem(icon_map[v], choices[v - 1][1])
            item.setData(Qt.ItemDataRole.UserRole, choices[v - 1][0])
            self.tb_search_order.addItem(item)
            node = v

    def move_tb_search_up(self, *args: object, **kwargs: object) -> None:
        idx = self.tb_search_order.currentRow()
        if idx <= 0:
            return
        item = self.tb_search_order.takeItem(idx)
        self.tb_search_order.insertItem(idx - 1, item)
        self.tb_search_order.setCurrentRow(idx - 1)
        self.changed_signal.emit()

    def move_tb_search_down(self, *args: object, **kwargs: object) -> None:
        idx = self.tb_search_order.currentRow()
        if idx < 0 or idx == 3:
            return
        item = self.tb_search_order.takeItem(idx)
        self.tb_search_order.insertItem(idx + 1, item)
        self.tb_search_order.setCurrentRow(idx + 1)
        self.changed_signal.emit()

    def tb_search_order_commit(self) -> None:
        t = {}
        # Walk the items in the list box building the (node -> node) graph of
        # the option order
        node = 0
        for i in range(4):
            item = self.tb_search_order.item(i)
            assert item is not None
            v = item.data(Qt.ItemDataRole.UserRole)
            # JSON dumps converts integer keys to strings, so do it explicitly
            t[str(node)] = v
            node = v
        # Add the arc from the last node back to node 0
        t[str(node)] = 0
        gprefs.set('tb_search_order', t)

    def reset_tb_search_order(self) -> None:
        gprefs.set('tb_search_order', gprefs.defaults['tb_search_order'])
        self.fill_tb_search_order_box()
        self.changed_signal.emit()

    def reset_layout(self, model: TBHierarchicalFields | None = None) -> None:
        assert model is not None
        model.initialize(use_defaults=True)
        self.changed_signal.emit()

    def export_layout(self, model: TBHierarchicalFields | None = None) -> None:
        assert model is not None
        filename = choose_save_file(self, 'em_import_export_field_list', _('Save column list to file'), filters=[(_('Column list'), ['json'])])
        if filename:
            try:
                with open(filename, 'w') as f:
                    json.dump(model.exported_fields(), f, indent=1)
            except Exception as err:
                error_dialog(self, _('Export field layout'), _('<p>Could not write field list. Error:<br>%s') % err, show=True)

    def import_layout(self, model: TBHierarchicalFields | None = None) -> None:
        assert model is not None
        filename = choose_files(self, 'em_import_export_field_list', _('Load column list from file'), filters=[(_('Column list'), ['json'])])
        if filename:
            try:
                with open(filename[0]) as f:
                    fields = json.load(f)
                model.initialize(pref_data_override=fields)
                self.changed_signal.emit()
            except Exception as err:
                error_dialog(self, _('Import layout'), _('<p>Could not read field list. Error:<br>%s') % err, show=True)

    def restore_defaults(self, *args: object) -> None:
        LazyConfigWidgetBase.restore_defaults(self)
        self.tb_hierarchical_cats_model.restore_defaults()
        self.reset_tb_search_order()

    def commit(self, *args: object) -> bool:
        self.tb_search_order_commit()
        self.tb_hierarchical_cats_model.commit()
        return LazyConfigWidgetBase.commit(self)
