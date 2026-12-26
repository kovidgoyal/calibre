#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

from collections import Counter
from contextlib import suppress
from functools import partial
from typing import TYPE_CHECKING

from qt.core import (
    QAbstractItemView,
    QAction,
    QDialog,
    QDialogButtonBox,
    QIcon,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QSize,
    Qt,
    QToolButton,
    QTransform,
    QVBoxLayout,
    pyqtSignal,
)

from calibre.gui2 import qapplication_or_fail
from calibre.gui2.actions import InterfaceAction, show_menu_under_widget
from calibre.library.field_metadata import category_icon_map
from calibre.utils.icu import primary_sort_key
from calibre.utils.localization import _

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from qt.core import QObject

    from calibre.db.cache import Cache
    from calibre.db.legacy import LibraryDatabase

SORT_HIDDEN_PREF = 'sort-action-hidden-fields'


def hidden_fields(db: LibraryDatabase | Cache) -> frozenset[str]:
    return frozenset(db.new_api.pref(SORT_HIDDEN_PREF, default=()) or ())


def get_sorted_fields(db: LibraryDatabase | Cache) -> list[tuple[str, str]]:
    fm = db.field_metadata
    name_map = [(v, k) for k, v in fm.ui_sortable_field_keys().items()]
    counts = Counter(name for name, _ in name_map)
    name_map = [(f'{name} [{key}]' if counts[name] > 1 else name, key) for name, key in name_map]
    return sorted(name_map, key=lambda x: primary_sort_key(x[0]))


class SortAction(QAction):
    sort_requested = pyqtSignal(object, object)

    def __init__(self, text: str, key: str, ascending: bool | None, parent: QObject | None) -> None:
        QAction.__init__(self, text, parent)
        self.key, self.ascending = key, ascending
        self.triggered.connect(self)
        ic = category_icon_map['custom:'] if self.key.startswith('#') else category_icon_map.get(key)
        if ic:
            self.setIcon(QIcon.ic(ic))

    def __call__(self) -> None:
        self.sort_requested.emit(self.key, self.ascending)


class SortByAction(InterfaceAction):
    name = 'Sort By'
    action_spec = (_('Sort by'), 'sort.png', _('Sort the list of books'), None)
    action_type = 'current'
    popup_type = QToolButton.ToolButtonPopupMode.InstantPopup
    action_add_menu = True
    dont_add_to = frozenset(('context-menu-cover-browser',))

    def genesis(self) -> None:
        self.sorted_icon = QIcon.ic('ok.png')
        self.menu = m = self.qaction.menu()
        assert m is not None
        m.aboutToShow.connect(self.about_to_show_menu)
        # self.qaction.triggered.connect(self.show_menu)

        # Create a "hidden" menu that can have a shortcut. This also lets us
        # manually show the menu instead of letting Qt do it to work around a
        # problem where Qt can show the menu on the wrong screen.
        self.hidden_menu = QMenu()
        self.shortcut_action = self.create_menu_action(
            menu=self.hidden_menu,
            unique_name=_('Sort by'),
            text=_('Show the Sort by menu'),
            icon=None,
            shortcut='Ctrl+F5',
            triggered=self.show_menu,
        )

        def c(attr: str, title: str, tooltip: str, callback: Callable[[], object], keys: str | Sequence[str] = ()) -> QAction:
            ac = self.create_action(spec=(title, None, tooltip, keys), attr=attr)
            ac.triggered.connect(callback)
            self.gui.addAction(ac)
            return ac

        self.reverse_action = c(
            'reverse_sort_action',
            _('Reverse current sort'),
            _('Reverse the current sort order'),
            self.reverse_sort,
            'shift+f5',
        )
        self.reapply_action = c('reapply_sort_action', _('Re-apply current sort'), _('Re-apply the current sort'), self.reapply_sort, 'f5')

    def about_to_show_menu(self) -> None:
        self.update_menu()

    def show_menu(self) -> None:
        m = self.qaction.menu()
        assert m is not None
        show_menu_under_widget(self.gui, m, self.qaction, self.name)

    def reverse_sort(self) -> None:
        view = self.gui.current_view()
        assert view is not None
        view.reverse_sort()

    def reapply_sort(self) -> None:
        view = self.gui.current_view()
        assert view is not None
        view.resort()

    def location_selected(self, loc: str) -> None:
        enabled = loc == 'library'
        self.qaction.setEnabled(enabled)
        self.menuless_qaction.setEnabled(enabled)

    def library_changed(self, db: LibraryDatabase) -> None:
        self.update_menu()

    def initialization_complete(self) -> None:
        self.update_menu()

    def get_sorted_fields(self) -> list[tuple[str, str]]:
        return get_sorted_fields(self.gui.current_db)

    def update_menu(self, menu: QMenu | None = None) -> None:
        if menu is None:
            menu = self.qaction.menu()
        assert menu is not None
        for action in menu.actions():
            if isinstance(action, SortAction):
                action.sort_requested.disconnect()
                with suppress(TypeError):
                    action.toggled.disconnect()

        menu.clear()
        m = self.gui.library_view.model()
        db = self.gui.current_db

        # Use these actions so we get the shortcut(s) displayed
        menu.addAction(self.reapply_action)
        menu.addAction(self.reverse_action)
        menu.addSeparator()

        # Add saved sorts to the menu
        saved_sorts = db.new_api.pref('saved_multisort_specs', {})
        if saved_sorts:
            for name in sorted(saved_sorts.keys(), key=primary_sort_key):
                menu.addAction(name, partial(self.named_sort_selected, saved_sorts[name]))
            menu.addSeparator()

        # Note the current sort column so it can be specially handled below
        try:
            sort_col = m.sorted_on[0]
        except TypeError:
            sort_col = 'date'

        # The operations to choose which columns to display and to create saved sorts
        ac = menu.addAction(_('Select sortable columns'))
        assert ac is not None
        ac.triggered.connect(self.select_sortable_columns)
        menu.addAction(_('Sort on multiple columns'), self.choose_multisort)
        menu.addSeparator()

        # Add the columns to the menu
        hidden = hidden_fields(self.gui.current_db)

        for name, key in self.get_sorted_fields():
            if key == 'ondevice' and self.gui.device_connected is None:
                continue
            if key in hidden:
                continue
            sac = SortAction(name, key, None, menu)
            if key == sort_col:
                sac.setIcon(self.sorted_icon)
            sac.sort_requested.connect(self.sort_requested)
            menu.addAction(sac)

    def select_sortable_columns(self) -> None:
        db = self.gui.current_db
        hidden = hidden_fields(db)
        items = QListWidget()
        items.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
        for display_name, key in self.get_sorted_fields():
            i = QListWidgetItem(display_name, items)
            i.setData(Qt.ItemDataRole.UserRole, key)
            i.setSelected(key not in hidden)
        d = QDialog(self.gui)
        l = QVBoxLayout(d)
        l.addWidget(items)
        d.setWindowTitle(_('Select sortable columns'))
        bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(d.accept)
        bb.rejected.connect(d.reject)
        l.addWidget(bb)
        d.resize(d.sizeHint() + QSize(50, 100))
        if d.exec() == QDialog.DialogCode.Accepted:
            hidden = []
            for x in range(items.count()):
                i = items.item(x)
                assert i is not None
                if not i.isSelected():
                    hidden.append(i.data(Qt.ItemDataRole.UserRole))
            db.new_api.set_pref(SORT_HIDDEN_PREF, tuple(hidden))
            self.update_menu()

    def named_sort_selected(self, sort_spec: Sequence[tuple[str, bool]]) -> None:
        self.gui.library_view.multisort(sort_spec)

    def choose_multisort(self) -> None:
        from calibre.gui2.dialogs.multisort import ChooseMultiSort

        d = ChooseMultiSort(self.gui.current_db, parent=self.gui, is_device_connected=self.gui.device_connected)
        if d.exec() == QDialog.DialogCode.Accepted:
            self.gui.library_view.multisort(d.current_sort_spec)
            self.update_menu()

    def sort_requested(self, key: str, ascending: bool | None) -> None:
        if ascending is None:
            self.gui.library_view.intelligent_sort(key, True)
        else:
            self.gui.library_view.sort_by_named_field(key, ascending)


def flipped_icon(icon: QIcon) -> QIcon:
    sizes = icon.availableSizes() or [QSize(128, 128)]
    t = QTransform().scale(1, -1)
    ans = QIcon()
    for sz in sizes:
        pm = icon.pixmap(sz)
        if not pm.isNull():
            ans.addPixmap(pm.transformed(t, Qt.TransformationMode.SmoothTransformation))
    return ans if not ans.isNull() else icon


class ReverseSortAction(InterfaceAction):
    name = 'Reverse Sort'
    action_spec = (_('Reverse sort'), 'auto_author_sort.png', _('Reverse the current sort order'), None)
    action_type = 'current'
    search_bar_icon_only = True
    dont_add_to = frozenset(('context-menu-cover-browser',))

    def genesis(self) -> None:
        self.load_icons()
        self.qaction.triggered.connect(self.reverse_sort)
        qapplication_or_fail().palette_changed.connect(self.palette_changed)

    def load_icons(self) -> None:
        self.desc_icon = QIcon.ic('auto_author_sort.png')
        # A flipped copy does not follow theme changes, so it has to be re-created on palette change
        self.asc_icon = flipped_icon(self.desc_icon)

    def palette_changed(self) -> None:
        self.load_icons()
        self.update_state()

    def reverse_sort(self) -> None:
        view = self.gui.current_view()
        assert view is not None
        view.reverse_sort()

    def location_selected(self, loc: str) -> None:
        enabled = loc == 'library'
        self.qaction.setEnabled(enabled)
        self.menuless_qaction.setEnabled(enabled)
        if enabled:
            self.update_state()

    def library_changed(self, db: LibraryDatabase) -> None:
        self.update_state()

    def initialization_complete(self) -> None:
        m = self.gui.library_view.model()
        assert m is not None
        m.sorting_done.connect(self.update_state)
        self.update_state()

    def update_state(self, *args: object) -> None:
        lv = getattr(self.gui, 'library_view', None)
        if lv is None:
            return
        m = lv.model()
        if m is None:
            return
        db = self.gui.current_db
        try:
            sort_col, ascending = m.sorted_on
        except AttributeError, TypeError:
            sort_col, ascending = 'date', False
        self.qaction.setIcon(self.asc_icon if ascending else self.desc_icon)
        col_name = sort_col
        if db is not None:
            fm = db.field_metadata.get(sort_col)
            if fm and fm.get('name'):
                col_name = fm['name']
        direction = _('ascending') if ascending else _('descending')
        self.qaction.setToolTip(_('Reverse the current sort order (currently: {col}, {direction})').format(col=col_name, direction=direction))
