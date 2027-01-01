#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import os
import re
import traceback
from collections import defaultdict
from contextlib import suppress
from functools import partial
from math import ceil
from typing import TYPE_CHECKING, cast

from qt.core import (
    QAbstractItemView,
    QApplication,
    QBrush,
    QColor,
    QDialog,
    QDrag,
    QFont,
    QIcon,
    QLinearGradient,
    QMenu,
    QModelIndex,
    QPalette,
    QPen,
    QPoint,
    QPointF,
    QRect,
    QSize,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
    Qt,
    QTimer,
    QTreeView,
    QWidget,
    pyqtSignal,
)

from calibre import sanitize_file_name
from calibre.constants import config_dir
from calibre.ebooks.metadata import rating_to_stars
from calibre.gui2 import (
    FunctionDispatcher,
    choose_files,
    config,
    empty_index,
    error_dialog,
    gprefs,
    qapplication_or_fail,
    question_dialog,
    rating_font,
    safe_open_url,
)
from calibre.gui2.complete2 import EditWithComplete
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.dialogs.edit_category_notes import EditNoteDialog
from calibre.gui2.tag_browser import save_themed_icon
from calibre.gui2.tag_browser.model import (
    COUNT_ROLE,
    DRAG_IMAGE_ROLE,
    TAG_SEARCH_STATES,
    TEMPLATE_ICON_INDICATOR,
    TagsModel,
    TagTreeItem,
    rename_only_in_vl_question,
)
from calibre.gui2.widgets import EnLineEdit
from calibre.utils.icu import sort_key
from calibre.utils.localization import _
from calibre.utils.serialize import json_loads
from calibre.utils.themed_icons import escape_theme_suffix

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from qt.core import QAction, QDragMoveEvent, QKeyEvent, QMouseEvent, QPainter

    from calibre.db.categories import Tag
    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.tag_browser.model import StateMap, UserCategories
    from calibre.gui2.tag_browser.ui import AlterTagBrowser

    # (is expanded, named path to the node), see TagsModel.named_path_for_index()
    type ExpansionState = tuple[bool, list[str]]


class TagDelegate(QStyledItemDelegate):  # {{{
    def __init__(self, tags_view: TagsView) -> None:
        QStyledItemDelegate.__init__(self, tags_view)
        self.old_look = False
        self.rating_pat = re.compile(rf'[{rating_to_stars(3, True)}]')
        self.rating_font = QFont(rating_font())
        self.tags_view = tags_view
        self.links_icon = QIcon.ic('external-link.png')
        self.notes_icon = QIcon.ic('notes.png')
        self.blank_icon = QIcon()

    def draw_average_rating(self, item: TagTreeItem, style: QStyle, painter: QPainter, option: QStyleOptionViewItem, widget: QWidget | None) -> None:
        rating = item.average_rating
        if rating is None:
            return
        r = style.subElementRect(QStyle.SubElement.SE_ItemViewItemDecoration, option, widget)
        icon = option.icon
        painter.save()
        nr = r.adjusted(0, 0, 0, 0)
        nr.setBottom(r.bottom() - int(r.height() * (rating / 5.0)))
        painter.setClipRect(nr)
        bg = option.palette.window()
        if self.old_look:
            bg = option.palette.alternateBase() if option.features & QStyleOptionViewItem.ViewItemFeature.Alternate else option.palette.base()
        painter.fillRect(r, bg)
        proxy = style.proxy()
        assert proxy is not None
        proxy.drawPrimitive(QStyle.PrimitiveElement.PE_PanelItemViewItem, option, painter, widget)
        painter.setOpacity(0.3)
        icon.paint(painter, r, option.decorationAlignment, QIcon.Mode.Normal, QIcon.State.On)
        painter.restore()

    def draw_icon(self, style: QStyle, painter: QPainter, option: QStyleOptionViewItem, widget: QWidget | None) -> None:
        r = style.subElementRect(QStyle.SubElement.SE_ItemViewItemDecoration, option, widget)
        icon = option.icon
        icon.paint(painter, r, option.decorationAlignment, QIcon.Mode.Normal, QIcon.State.On)

    def text_color(self, hover: QStyle.StateFlag, palette: QPalette) -> QColor:
        if qapplication_or_fail().is_dark_theme and hover:
            return QColor(Qt.GlobalColor.black)
        return palette.color(QPalette.ColorRole.WindowText)

    def draw_text(self, style: QStyle, painter: QPainter, option: QStyleOptionViewItem, widget: QWidget | None, index: QModelIndex, item: TagTreeItem) -> None:
        tr = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, option, widget)
        text = index.data(Qt.ItemDataRole.DisplayRole)
        flags = Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft | Qt.TextFlag.TextSingleLine
        lr = QRect(tr)
        lr.setRight(lr.right() * 2)
        text_rec = painter.boundingRect(lr, flags, text)
        hover = option.state & QStyle.StateFlag.State_MouseOver
        is_search = item.type == TagTreeItem.TAG and item.tag.category == 'search'
        pen = painter.pen()
        pen.setColor(self.text_color(hover, option.palette))
        painter.setPen(pen)

        def render_count() -> None:
            if not is_search and (hover or gprefs['tag_browser_show_counts']):
                count = str(index.data(COUNT_ROLE))
                width = painter.fontMetrics().boundingRect(count).width()
                r = QRect(tr)
                dr = 1 if widget is None else widget.devicePixelRatioF()
                r.setRight(r.right() - 1), r.setLeft(r.right() - width - ceil(4 * dr))
                painter.drawText(r, Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine, count)
                tr.setRight(r.left() - 1)
            else:
                tr.setRight(tr.right() - 1)

        if item.type == TagTreeItem.TAG:
            category = item.tag.category
            assert category is not None
            name = item.tag.original_name
            tv = self.tags_view
            m = tv._model
            positions = {'links': (-1, -1), 'notes': (-1, -1)}

            # The icons fits in a rectangle height/2 + 4 x height/2 + 4. This
            # ensures they are a 'pleasant' size compared to the text.
            icon_width = int(tr.height() / 2) + 4

            def render_link_icon() -> None:
                icon = self.links_icon if m.item_has_link(category, name) else self.blank_icon
                r = QRect(tr)
                r.setRight(r.right() - 1)
                r.setLeft(r.right() - icon_width)
                positions['links'] = (r.left(), r.left() + r.width())
                icon.paint(painter, r, option.decorationAlignment, QIcon.Mode.Normal, QIcon.State.On)
                tr.setRight(r.left() - 1)

            def render_note_icon() -> None:
                icon = self.notes_icon if m.item_has_note(category, name) else self.blank_icon
                r = QRect(tr)
                r.setRight(r.right() - 1)
                r.setLeft(r.right() - icon_width)
                positions['notes'] = (r.left(), r.left() + r.width())
                icon.paint(painter, r, option.decorationAlignment, QIcon.Mode.Normal, QIcon.State.On)
                tr.setRight(r.left() - 1)

            if gprefs['icons_on_right_in_tag_browser']:
                # Icons go far right, in columns after the counts
                show_note_icon = gprefs['show_notes_in_tag_browser'] and m.category_has_notes(category)
                show_link_icon = gprefs['show_links_in_tag_browser'] and m.category_has_links(category)
                if show_link_icon:
                    render_link_icon()
                if show_note_icon:
                    render_note_icon()
                render_count()
            else:
                # Icons go after the text to the left of the counts, not in columns
                show_note_icon = gprefs['show_notes_in_tag_browser'] and m.item_has_note(category, name)
                show_link_icon = gprefs['show_links_in_tag_browser'] and m.item_has_link(category, name)

                render_count()
                # The link icon has a margin of 1 px on each side. Account for
                # this when computing the width of the icons. If you change the
                # order of the icons then you must change this calculation
                w = (int(show_link_icon) * (icon_width + 2)) + (int(show_note_icon) * icon_width)
                # Leave a 5 px margin between the text and the icon.
                tr.setWidth(min(tr.width(), text_rec.width() + 5 + w))
                if show_link_icon:
                    render_link_icon()
                if show_note_icon:
                    render_note_icon()
            tv.category_button_positions[category][name] = positions
        else:
            render_count()

        is_rating = item.type == TagTreeItem.TAG and not self.rating_pat.sub('', text)
        if is_rating:
            painter.setFont(self.rating_font)
        if text_rec.width() > tr.width():
            g = QLinearGradient(QPointF(tr.topLeft()), QPointF(tr.topRight()))
            c = pen.color()
            g.setColorAt(0, c), g.setColorAt(0.8, c)
            c = QColor(c)
            c.setAlpha(0)
            g.setColorAt(1, c)
            pen = QPen()
            pen.setBrush(QBrush(g))
            painter.setPen(pen)
        painter.drawText(tr, flags, text)

    def paint(self, painter: QPainter | None, option: QStyleOptionViewItem, index: QModelIndex) -> None:
        QStyledItemDelegate.paint(self, painter, option, empty_index)
        assert painter is not None
        widget = self.parent()
        assert widget is None or isinstance(widget, QWidget)
        style = widget.style() if isinstance(widget, QWidget) else qapplication_or_fail().style()
        assert style is not None
        self.initStyleOption(option, index)
        item = index.data(Qt.ItemDataRole.UserRole)
        self.draw_icon(style, painter, option, widget)
        painter.save()
        self.draw_text(style, painter, option, widget, index, item)
        painter.restore()
        if item.boxed:
            r = style.subElementRect(QStyle.SubElement.SE_ItemViewItemFocusRect, option, widget)
            painter.drawLine(r.bottomLeft(), r.bottomRight())
        if item.type == TagTreeItem.TAG and item.tag.state == 0 and config['show_avg_rating']:
            self.draw_average_rating(item, style, painter, option, widget)

    def createEditor(self, parent: QWidget | None, option: QStyleOptionViewItem, index: QModelIndex) -> QWidget:
        item = self.tags_view._model.get_node(index)
        if not item.ignore_vl:
            if item.use_vl is None:
                if self.tags_view._model.get_in_vl():
                    item.use_vl = rename_only_in_vl_question(self.tags_view)
                else:
                    item.use_vl = False
            elif not item.use_vl and self.tags_view._model.get_in_vl():
                item.use_vl = not question_dialog(
                    self.tags_view,
                    _('Rename in Virtual library'),
                    '<p>'
                    + _('A Virtual library is active but you are renaming the item in all books in your library. Is this really what you want to do?')
                    + '</p>',
                    yes_text=_('Yes, apply in entire library'),
                    no_text=_('No, apply only in Virtual library'),
                    skip_dialog_name='tag_item_rename_in_entire_library',
                )
        key, completion_data = '', None
        if item.type == TagTreeItem.CATEGORY:
            key = item.category_key
        elif item.type == TagTreeItem.TAG:
            key = getattr(item.tag, 'category', '')
        if key:
            from calibre.gui2.ui import get_gui

            with suppress(Exception):
                completion_data = get_gui(fail_if_absent=True).current_db.new_api.all_field_names(key)
        if completion_data:
            editor = EditWithComplete(parent)
            editor.set_separator(None)
            editor.update_items_cache(completion_data)
        else:
            editor = EnLineEdit(parent)
        return editor


# }}}


class TagsView(QTreeView):  # {{{
    refresh_required = pyqtSignal()
    tags_marked = pyqtSignal(object)
    edit_user_category = pyqtSignal(object)
    delete_user_category = pyqtSignal(object)
    del_item_from_user_cat = pyqtSignal(object, object, object)
    add_item_to_user_cat = pyqtSignal(object, object, object)
    add_subcategory = pyqtSignal(object)
    tags_list_edit = pyqtSignal(object, object, object)
    saved_search_edit = pyqtSignal(object)
    rebuild_saved_searches = pyqtSignal()
    author_sort_edit = pyqtSignal(object, object, object, object, object)
    tag_item_renamed = pyqtSignal()
    search_item_renamed = pyqtSignal()
    drag_drop_finished = pyqtSignal(object)
    restriction_error = pyqtSignal(object)
    tag_item_delete = pyqtSignal(object, object, object, object, object)
    tag_identifier_delete = pyqtSignal(object, object)
    apply_tag_to_selected = pyqtSignal(object, object, object)
    edit_enum_values = pyqtSignal(object, object, object)

    def __init__(self, parent: QWidget | None = None) -> None:
        QTreeView.__init__(self, parent=None)
        self.possible_drag_start: QPoint | None = None
        self.setProperty('frame_for_focus', True)
        self.setMouseTracking(True)
        self.alter_tb: AlterTagBrowser | None = None
        self.disable_recounting = False
        self.setUniformRowHeights(True)
        self.setIconSize(QSize(20, 20))
        self.setTabKeyNavigation(True)
        self.setAnimated(True)
        self.setHeaderHidden(True)
        self.setItemDelegate(TagDelegate(tags_view=self))
        self.made_connections = False
        self.setAcceptDrops(True)
        self.setDragEnabled(True)
        self.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self.setDropIndicatorShown(True)
        self.setAutoExpandDelay(500)
        self.pane_is_visible = False
        self.current_expansion: ExpansionState | None = None
        self.pending_expansion: ExpansionState | None = None
        self.search_icon = QIcon.ic('search.png')
        self.search_copy_icon = QIcon.ic('search_copy_saved.png')
        self.user_category_icon = QIcon.ic('tb_folder.png')
        self.edit_metadata_icon = QIcon.ic('edit_input.png')
        self.delete_icon = QIcon.ic('list_remove.png')
        self.rename_icon = QIcon.ic('edit-undo.png')
        self.plus_icon = QIcon.ic('plus.png')
        self.minus_icon = QIcon.ic('minus.png')

        # Dict for recording the positions of the fake buttons for category tag
        # lines. It is recorded per category because we can't guarantee the
        # order that items are painted. The numbers get updated whenever an item
        # is painted, which deals with resizing.
        self.category_button_positions: defaultdict[str, dict[str, dict[str, tuple[int, int]]]] = defaultdict(dict)

        self._model = TagsModel(self)
        self._model.search_item_renamed.connect(self.search_item_renamed)
        self._model.refresh_required.connect(self.refresh_required, type=Qt.ConnectionType.QueuedConnection)
        self._model.tag_item_renamed.connect(self.tag_item_renamed)
        self._model.restriction_error.connect(self.restriction_error)
        self._model.user_categories_edited.connect(self.user_categories_edited, type=Qt.ConnectionType.QueuedConnection)
        self._model.drag_drop_finished.connect(self.drag_drop_finished)
        self._model.convert_requested.connect(self.convert_requested)
        self.set_look_and_feel(first=True)
        qapplication_or_fail().palette_changed.connect(self.set_style_sheet, type=Qt.ConnectionType.QueuedConnection)
        self.marked_change_listener = FunctionDispatcher(self.recount_on_mark_change)

    def convert_requested(self, book_ids: list[int], to_fmt: str) -> None:
        from calibre.gui2.ui import get_gui

        get_gui(fail_if_absent=True).iactions['Convert Books'].convert_ebooks_to_format(book_ids, to_fmt)

    def set_style_sheet(self) -> None:
        stylish_tb = '''
                QTreeView {
                    background-color: palette(window);
                    color: palette(window-text);
                    border: none;
                }
        '''
        self.setStyleSheet(
            '''
                QTreeView::item {
                    border: 1px solid transparent;
                    padding-top:PADex;
                    padding-bottom:PADex;
                }

        '''.replace('PAD', str(gprefs['tag_browser_item_padding']))
            + ('' if gprefs['tag_browser_old_look'] else stylish_tb)
            + qapplication_or_fail().palette_manager.tree_view_hover_style()
        )
        self.setProperty('hovered_item_is_highlighted', True)

    def set_look_and_feel(self, first: bool = False) -> None:
        self.set_style_sheet()
        self.setAlternatingRowColors(gprefs['tag_browser_old_look'])
        d = self.itemDelegate()
        assert isinstance(d, TagDelegate)
        d.old_look = gprefs['tag_browser_old_look']

        if gprefs['tag_browser_allow_keyboard_focus']:
            self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        else:
            self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        # Ensure the TB doesn't keep the focus it might already have. When this
        # method is first called during GUI initialization not everything is
        # set up, in which case don't try to change the focus.
        # Note: this process has the side effect of moving the focus to the
        # library view whenever a look & feel preference is changed.
        if not first:
            try:
                from calibre.gui2.ui import get_gui

                get_gui(fail_if_absent=True).shift_esc()
            except Exception:
                traceback.print_exc()

    @property
    def hidden_categories(self) -> set[str]:
        return self._model.hidden_categories

    @property
    def db(self) -> LibraryDatabase:
        db = self._model.db
        assert db is not None
        return db

    @property
    def collapse_model(self) -> str:
        return self._model.collapse_model

    def set_pane_is_visible(self, to_what: bool) -> None:
        pv = self.pane_is_visible
        self.pane_is_visible = to_what
        if to_what and not pv:
            self.recount()

    def get_state(self) -> tuple[list[str], StateMap]:
        state_map: StateMap = {}
        expanded_categories: list[str] = []
        hide_empty_categories = self._model.prefs['tag_browser_hide_empty_categories']
        crmap = self._model.category_row_map()
        for category in self._model.category_nodes:
            if category.category_key in self.hidden_categories or (hide_empty_categories and len(category.child_tags()) == 0):
                continue
            row = crmap.get(category.category_key)
            if row is not None:
                index = self._model.index(row, 0, QModelIndex())
                if self.isExpanded(index):
                    expanded_categories.append(category.category_key)
            states = [c.tag.state for c in category.child_tags()]
            names = [(c.tag.name, c.tag.category) for c in category.child_tags()]
            state_map[category.category_key] = dict(zip(names, states))
        return expanded_categories, state_map

    def reread_collapse_parameters(self) -> None:
        self._model.reread_collapse_model(self.get_state()[1])

    def set_database(self, db: LibraryDatabase, alter_tb: AlterTagBrowser) -> None:
        # Building the tree is slow in a large library, so a hidden pane does
        # not build it. recount() builds it when the pane is shown.
        self.pending_expansion = None
        self._model.set_database(db, build_tree=self.pane_is_visible)
        self.alter_tb = alter_tb
        self.setModel(self._model)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        pop = self.db.CATEGORY_SORTS.index(config['sort_tags_by'])
        sort_menu: QMenu | None = self.alter_tb.m.named_action('sort_menu').menu()
        assert sort_menu is not None
        sort_menu.actions()[pop].setChecked(True)
        try:
            match_pop = self.db.MATCH_TYPE.index(config['match_tags_type'])
        except ValueError:
            match_pop = 0
        self.alter_tb.match_menu.actions()[match_pop].setChecked(True)
        if not self.made_connections:
            self.clicked.connect(self.toggle_on_mouse_click)
            self.customContextMenuRequested.connect(self.show_context_menu)
            self.refresh_required.connect(self.recount_if_categories_changed, type=Qt.ConnectionType.QueuedConnection)
            sort_menu.triggered.connect(self.sort_changed)
            self.alter_tb.match_menu.triggered.connect(self.match_changed)
            self.made_connections = True
        self.refresh_signal_processed = True
        db.add_listener(self.database_changed)
        self.expanded.connect(self.item_expanded)
        self.collapsed.connect(self.item_collapsed)
        self.collapsed.connect(self.collapse_node_and_children)
        db.data.add_marked_listener(self.marked_change_listener)

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        assert event is not None

        def on_last_visible_item(dex: QModelIndex, check_children: bool) -> bool:
            model = self._model
            if model.get_node(dex) == model.root_item:
                # Got to root. There can't be any more children to show
                return True
            if check_children and self.isExpanded(dex):
                # We are on a node with expanded children so there is a node to go to.
                # We don't check children if we are moving up the parent hierarchy
                return False
            parent = model.parent(dex)
            if dex.row() < model.rowCount(parent) - 1:
                # Node has more nodes after it
                return False
            # Last node. Check the parent for further to see if there are more nodes
            return on_last_visible_item(parent, False)

        # I don't see how current_index can ever be not valid, but ...
        if self.currentIndex().isValid():
            key = event.key()
            if gprefs['tag_browser_allow_keyboard_focus']:
                if key == Qt.Key.Key_Return and self.state() != QAbstractItemView.State.EditingState:
                    self.toggle_current_index()
                    return
                # Check if we are moving the focus and we are at the beginning or the
                # end of the list. The goal is to prevent moving focus away from the
                # tag browser.
                if key == Qt.Key.Key_Tab:
                    if not on_last_visible_item(self.currentIndex(), True):
                        QTreeView.keyPressEvent(self, event)
                    return
                if key == Qt.Key.Key_Backtab:
                    if self._model.get_node(self.currentIndex()) != self._model.root_item.children[0]:
                        QTreeView.keyPressEvent(self, event)
                    return
            # If this is an edit request, mark the node to request whether to use VLs
            # As far as I can tell, F2 is used across all platforms
            if key == Qt.Key.Key_F2:
                node = self._model.get_node(self.currentIndex())
                if node.type == TagTreeItem.TAG:
                    # Saved search nodes don't use the VL test/dialog
                    node.use_vl = None
                    node.ignore_vl = node.tag.category == 'search'
                else:
                    # Don't open the editor for non-editable items
                    if not node.category_key.startswith('@') or node.is_gst:
                        return
                    # Category nodes don't use the VL test/dialog
                    node.use_vl = False
                    node.ignore_vl = True
        QTreeView.keyPressEvent(self, event)

    def database_changed(self, event: str, ids: Iterable[int]) -> None:
        if self.refresh_signal_processed:
            self.refresh_signal_processed = False
            self.refresh_required.emit()

    def user_categories_edited(self, user_cats: UserCategories, nkey: str) -> None:
        state_map = self.get_state()[1]
        self.db.new_api.set_pref('user_categories', user_cats)
        self._model.rebuild_node_tree(state_map=state_map)
        p = self._model.find_category_node('@' + nkey)
        self.show_item_at_path(p)

    @property
    def match_all(self) -> AlterTagBrowser | bool | None:
        return self.alter_tb and self.alter_tb.match_menu.actions()[1].isChecked()

    def sort_changed(self, action: QAction) -> None:
        alter_tb = self.alter_tb
        assert alter_tb is not None
        sort_menu = alter_tb.m.named_action('sort_menu').menu()
        assert sort_menu is not None
        for i, ac in enumerate(sort_menu.actions()):
            if ac is action:
                config.set('sort_tags_by', self.db.CATEGORY_SORTS[i])
                self.recount()
                break

    def match_changed(self, action: QAction) -> None:
        try:
            alter_tb = self.alter_tb
            assert alter_tb is not None
            for i, ac in enumerate(alter_tb.match_menu.actions()):
                if ac is action:
                    config.set('match_tags_type', self.db.MATCH_TYPE[i])
        except Exception:
            pass

    def mousePressEvent(self, e: QMouseEvent | None) -> None:
        assert e is not None
        if e.buttons() & Qt.MouseButton.LeftButton:
            # Record the press point for processing during the clicked signal
            self.mouse_clicked_point = e.pos()
            # Only remember a possible drag start if the item is drag enabled
            dex = self.indexAt(e.pos())
            if self._model.flags(dex) & Qt.ItemFlag.ItemIsDragEnabled:
                self.possible_drag_start = e.pos()
            else:
                self.possible_drag_start = None
        return QTreeView.mousePressEvent(self, e)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        assert event is not None
        dex = self.indexAt(event.pos())
        if dex.isValid():
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.unsetCursor()
        if not event.buttons() & Qt.MouseButton.LeftButton:
            return
        if not dex.isValid():
            QTreeView.mouseMoveEvent(self, event)
            return
        # don't start drag/drop until the mouse has moved a bit.
        if self.possible_drag_start is None or (event.pos() - self.possible_drag_start).manhattanLength() < QApplication.startDragDistance():
            QTreeView.mouseMoveEvent(self, event)
            return

        if not self._model.flags(dex) & Qt.ItemFlag.ItemIsDragEnabled:
            QTreeView.mouseMoveEvent(self, event)
            return
        md = self._model.mimeData([dex])
        pixmap = dex.data(DRAG_IMAGE_ROLE).pixmap(self.iconSize())
        drag = QDrag(self)
        drag.setPixmap(pixmap)
        drag.setMimeData(md)
        if self._model.is_in_user_category(dex) or self._model.is_index_on_a_hierarchical_category(dex):
            '''
            Things break if we specify MoveAction as the default, which is
            what we want for drag on hierarchical categories. Dragging user
            categories stops working. Don't know why. To avoid the problem
            we fix the action in dragMoveEvent.
            '''
            drag.exec(Qt.DropAction.CopyAction | Qt.DropAction.MoveAction, Qt.DropAction.CopyAction)
        else:
            drag.exec(Qt.DropAction.CopyAction)

    def mouseDoubleClickEvent(self, e: QMouseEvent | None) -> None:
        # swallow these to avoid toggling and editing at the same time
        pass

    @property
    def search_string(self) -> str:
        tokens = self._model.tokens()
        joiner = ' and ' if self.match_all else ' or '
        return joiner.join(tokens)

    def click_in_button_range(self, val: int, category: str, item_name: str, kind: str) -> bool | None:
        range_tuple = self.category_button_positions[category].get(item_name, {}).get(kind)
        return range_tuple and range_tuple[0] <= val <= range_tuple[1]

    def toggle_current_index(self) -> None:
        ci = self.currentIndex()
        if ci.isValid():
            self.toggle(ci)

    def toggle_on_mouse_click(self, index: QModelIndex) -> None:
        # Check if one of the link or note icons was clicked. If so, deal with
        # it here and don't do the real toggle
        t = self._model.data(index, Qt.ItemDataRole.UserRole)
        assert isinstance(t, TagTreeItem)
        if t.type == TagTreeItem.TAG:
            _model_db = self._model.db
            assert _model_db is not None
            db = _model_db.new_api
            category = t.tag.category
            assert category is not None
            orig_name = t.tag.original_name
            x = self.mouse_clicked_point.x()
            if self.click_in_button_range(x, category, orig_name, 'notes'):
                from calibre.gui2.dialogs.show_category_note import ShowNoteDialog

                item_id = db.get_item_id(category, orig_name, case_sensitive=True)
                if item_id is not None and db.notes_for(category, item_id):
                    ShowNoteDialog(category, item_id, db, parent=self).show()
                    return
            if self.click_in_button_range(x, category, orig_name, 'links'):
                link = db.get_link_map(category).get(orig_name)
                if link:
                    safe_open_url(link)
                    return
        self._toggle(index, None)

    def toggle(self, index: QModelIndex) -> None:
        self._toggle(index, None)

    def _toggle(self, index: QModelIndex, set_to: int | None) -> None:
        """
        set_to: if None, advance the state. Otherwise must be one of the values
        in TAG_SEARCH_STATES
        """
        exclusive = QApplication.keyboardModifiers() not in (
            Qt.KeyboardModifier.ControlModifier,
            Qt.KeyboardModifier.ShiftModifier,
        )
        if self._model.toggle(index, exclusive, set_to=set_to):
            # Reset the focus back to TB if it has it before the toggle
            # Must ask this question before starting the search because
            # it changes the focus
            has_focus = self.hasFocus()
            self.tags_marked.emit(self.search_string)
            if has_focus and gprefs['tag_browser_allow_keyboard_focus']:
                # Reset the focus to the TB. Use the singleshot in case
                # some of searching is done using queued signals.
                QTimer.singleShot(0, self.set_focus)

    def set_focus(self) -> None:
        self.setFocus()

    def conditional_clear(self, search_string: str) -> None:
        if search_string != self.search_string:
            self.clear()

    def context_menu_handler(
        self,
        action: str | None = None,
        category: str | None = None,
        key: str | None = None,
        # A QModelIndex, a TagTreeItem or an item id or name, depending on the action
        index: QModelIndex | TagTreeItem | int | str | None = None,
        search_state: int | None = None,
        is_first_letter: bool = False,
        ignore_vl: bool = False,
        # The item id, the list of categories not to collapse, the icon rule
        # (file name, applies to children) or what icons to clear, depending on the action
        extra: int | list[str] | tuple[str | None, bool | None] | str | None = None,
    ) -> None:
        """
        action: a string specifying the operation
        category: the human readable label for the category
        key: the lookup name for the category
        index: the index of the item, if there is one.
        """
        if not action:
            return
        from calibre.gui2.ui import get_gui

        try:
            if action == 'edit_note':
                assert category is not None and isinstance(extra, int)
                if EditNoteDialog(category, extra, self.db).exec() == QDialog.DialogCode.Accepted:
                    get_gui(fail_if_absent=True).do_field_item_value_changed()
                return
            if action == 'dont_collapse_category':
                assert isinstance(extra, list) and key is not None
                if key not in extra:
                    extra.append(key)
                self.db.prefs.set('tag_browser_dont_collapse', extra)
                self.recount()
                return
            if action == 'collapse_category':
                assert isinstance(extra, list)
                if key in extra:
                    extra.remove(key)
                self.db.prefs.set('tag_browser_dont_collapse', extra)
                self.recount()
                return

            # category is None if the user asked to specify a template
            # index is None if the user clicked on a category (top level) node
            # extra is a tuple: (icon_file_name: string or None, children: True or False)
            def make_icon_name(key: str, index: QModelIndex | None, item_id: int | str | None) -> tuple[str | None, str]:
                icon_file_name = 'icon_' + sanitize_file_name(key)
                if index is not None:
                    item_val = self._model.get_node(index).tag.original_name
                    icon_file_name = f'{icon_file_name}@@{sanitize_file_name(item_val)}_{item_id}'
                else:
                    item_val = None
                icon_file_name = escape_theme_suffix(icon_file_name) + '.png'
                return item_val, icon_file_name

            if action == 'set_icon':
                assert key is not None
                assert index is None or isinstance(index, QModelIndex)
                if category is None:
                    if index is not None:
                        node = self._model.get_node(index)
                        current_item = node.tag.original_name
                        count = node.item_count
                        avg_rating = node.average_rating
                        if avg_rating is None:
                            avg_rating = ''
                    else:
                        current_item = _('No value available')
                        count = ''
                        avg_rating = ''
                    template = self._model.value_icons.get(key, {}).get(TEMPLATE_ICON_INDICATOR, ('', False))[0]
                    from calibre.gui2.dialogs.template_dialog import TemplateDialog
                    from calibre.utils.formatter import EvalFormatter

                    v = {'title': key, 'category': key, 'value': current_item, 'count': count, 'avg_rating': avg_rating}
                    d = TemplateDialog(
                        parent=self,
                        text=template,
                        mi=v,
                        doing_emblem=True,
                        # fm=None, color_field=None, icon_field_key=None,
                        # icon_rule_kind=None,  text_is_placeholder=False,
                        # dialog_is_st_editor=False,
                        # global_vars=None, all_functions=None, builtin_functions=None,
                        # python_context_object=None, dialog_number=None,
                        formatter=EvalFormatter,
                        icon_dir='tb_icons/template_icons',
                    )
                    if d.exec() == QDialog.DialogCode.Accepted:
                        self._model.set_value_icon(key, TEMPLATE_ICON_INDICATOR, d.template_rule_text, False)
                        self.recount()
                    return
                assert extra is None or isinstance(extra, tuple)
                icon_file_name, for_children = extra if extra is not None else (None, None)
                item_val, desired_file_name = make_icon_name(key, index, None if index is None else self._model.get_node(index).tag.id)
                if icon_file_name is None:
                    # User wants to specify a specific icon
                    icon_file_name = desired_file_name
                    path = choose_files(
                        self,
                        'choose_category_icon',
                        _('Change icon for: %s') % key,
                        filters=[('Images', ['png', 'gif', 'jpg', 'jpeg'])],
                        all_files=False,
                        select_only_single_file=True,
                    )
                    if not path:
                        return
                    try:
                        save_themed_icon(path[0], os.path.join(config_dir, 'tb_icons'), icon_file_name)
                    except Exception as err:
                        error_dialog(
                            self,
                            _('Failed to set icon'),
                            _('Could not use the icon file {0} with error: {1}').format(path[0], err),
                            det_msg=traceback.format_exc(),
                            show=True,
                        )
                        return
                else:
                    # Already have an icon. User wants to change whether it applies to children
                    icon_file_name = desired_file_name
                if index is None:  # category icon
                    self._model.set_custom_category_icon(key, str(icon_file_name))
                else:  # value icon
                    assert item_val is not None
                    self._model.set_value_icon(key, item_val, icon_file_name, bool(for_children))
                self.recount()
                return
            if action == 'clear_icon':
                assert key is not None
                assert index is None or isinstance(index, QModelIndex)
                if extra == 'all':
                    if not confirm(
                        _('<b>All</b> the value icons for the category "{}" will be <b>permanently deleted</b>. Are you sure?').format(category),
                        'clear_category_all_value_icons',
                        parent=get_gui(),
                    ):
                        return
                    self._model.remove_all_value_icons(key, keep_template=True)
                elif extra == 'value':
                    if index is not None:
                        val, icon_name = make_icon_name(key, index, self._model.get_node(index).tag.id)
                        assert val is not None
                        if not confirm(
                            _('The icon for the value "{0}" of the "{1}" category will be <b>permanently deleted</b>. Are you sure?').format(val, category),
                            'clear_category_value_icon_single',
                            parent=get_gui(),
                        ):
                            return
                        self._model.remove_value_icon(key, val, icon_name)
                    else:
                        if not confirm(
                            _('The template to choose the default value icons for the category "{}" will be <b>permanently deleted</b>. Are you sure?').format(
                                category
                            ),
                            'clear_category_value_icon_template',
                            parent=get_gui(),
                        ):
                            return
                        self._model.remove_value_icon(key, TEMPLATE_ICON_INDICATOR, None)
                else:
                    if not confirm(
                        _('The icon for the category "{}" will be <b>permanently deleted</b>. Are you sure?').format(category),
                        'clear_category_icon',
                        parent=get_gui(),
                    ):
                        return
                    self._model.set_custom_category_icon(key, None)
                self.recount()
                return

            if action == 'edit_item_no_vl':
                assert isinstance(index, QModelIndex)
                item = self._model.get_node(index)
                item.use_vl = False
                item.ignore_vl = ignore_vl
                self.edit(index)
                return
            if action == 'edit_item_in_vl':
                assert isinstance(index, QModelIndex)
                item = self._model.get_node(index)
                item.use_vl = True
                item.ignore_vl = ignore_vl
                self.edit(index)
                return
            if action == 'delete_item_in_vl':
                assert isinstance(index, TagTreeItem)
                tag = index.tag
                id_ = tag.id if tag.is_editable else None
                children = index.child_tags()
                self.tag_item_delete.emit(key, id_, tag.original_name, self._model.get_book_ids_to_use(), children)
                return
            if action == 'delete_item_no_vl':
                assert isinstance(index, TagTreeItem)
                tag = index.tag
                id_ = tag.id if tag.is_editable else None
                children = index.child_tags()
                self.tag_item_delete.emit(key, id_, tag.original_name, None, children)
                return
            if action == 'delete_identifier':
                assert isinstance(index, TagTreeItem)
                self.tag_identifier_delete.emit(index.tag.name, False)
                return
            if action == 'delete_identifier_in_vl':
                assert isinstance(index, TagTreeItem)
                self.tag_identifier_delete.emit(index.tag.name, True)
                return
            if action == 'open_editor':
                self.tags_list_edit.emit(category, key, is_first_letter)
                return
            if action == 'manage_categories':
                self.edit_user_category.emit(category)
                return
            if action == 'search':
                assert isinstance(index, QModelIndex)
                self._toggle(index, set_to=search_state)
                return
            if action == 'raw_search':
                assert key is not None
                get_gui(fail_if_absent=True).get_saved_search_text(search_name=key)
                return
            if action == 'add_to_category':
                assert isinstance(index, TagTreeItem)
                tag = index.tag
                if len(index.children) > 0:
                    for c in index.all_children():
                        self.add_item_to_user_cat.emit(category, c.tag.original_name, c.tag.category)
                self.add_item_to_user_cat.emit(category, tag.original_name, tag.category)
                return
            if action == 'add_subcategory':
                self.add_subcategory.emit(key)
                return
            if action == 'search_category':
                assert isinstance(index, QModelIndex)
                self._toggle(index, set_to=search_state)
                return
            if action == 'delete_user_category':
                self.delete_user_category.emit(key)
                return
            if action == 'delete_search':
                if not question_dialog(
                    self,
                    title=_('Delete Saved search'),
                    msg='<p>' + _('Delete the saved search: {}?').format(key),
                    skip_dialog_name='tb_delete_saved_search',
                    skip_dialog_msg=_('Show this confirmation again'),
                ):
                    return
                db = self._model.db
                assert db is not None
                db.saved_search_delete(key)
                self.rebuild_saved_searches.emit()
                return
            if action == 'delete_item_from_user_category':
                assert isinstance(index, TagTreeItem)
                tag = index.tag
                if len(index.children) > 0:
                    for c in index.children:
                        self.del_item_from_user_cat.emit(key, c.tag.original_name, c.tag.category)
                self.del_item_from_user_cat.emit(key, tag.original_name, tag.category)
                return
            if action == 'manage_searches':
                self.saved_search_edit.emit(category)
                return
            if action == 'edit_authors':
                self.author_sort_edit.emit(self, index, False, False, is_first_letter)
                return
            if action == 'edit_author_sort':
                self.author_sort_edit.emit(self, index, True, False, is_first_letter)
                return
            if action == 'edit_author_link':
                self.author_sort_edit.emit(self, index, False, True, False)
                return
            if action == 'remove_format':
                get_gui(fail_if_absent=True).iactions['Remove Books'].remove_format_from_selected_books(key)
                return
            if action == 'edit_open_with_apps':
                from calibre.gui2.open_with import edit_programs

                assert key is not None
                edit_programs(key, self)
                return
            if action == 'add_open_with_apps':
                from calibre.gui2.open_with import choose_program

                assert key is not None
                choose_program(key, self)
                return

            reset_filter_categories = True
            if action == 'hide':
                assert category is not None
                self.hidden_categories.add(category)
            elif action == 'show':
                self.hidden_categories.discard(category)
            elif action == 'categorization':
                changed = self.collapse_model != category
                self._model.collapse_model = category
                if changed:
                    reset_filter_categories = False
                    gprefs['tags_browser_partition_method'] = category
            elif action == 'defaults':
                self.hidden_categories.clear()
            elif action == 'add_tag':
                assert isinstance(index, QModelIndex)
                item = self._model.get_node(index)
                if item is not None:
                    self.apply_to_selected_books(item)
                return
            elif action == 'remove_tag':
                assert isinstance(index, QModelIndex)
                item = self._model.get_node(index)
                if item is not None:
                    self.apply_to_selected_books(item, True)
                return
            elif action == 'edit_enum':
                self.edit_enum_values.emit(self, self.db, key)
                return
            self.db.new_api.set_pref('tag_browser_hidden_categories', sorted(self.hidden_categories))
            if reset_filter_categories:
                self._model.set_categories_filter(None)
            self._model.rebuild_node_tree()
        except Exception:
            traceback.print_exc()
            return

    def apply_to_selected_books(self, item: TagTreeItem, remove: bool = False) -> None:
        if item.type != item.TAG:
            return
        tag = item.tag
        if not tag.category or not tag.original_name:
            return
        self.apply_tag_to_selected.emit(tag.category, tag.original_name, remove)

    def show_context_menu(self, point: QPoint) -> bool:
        def display_name(tag: Tag) -> str:
            ans = tag.name
            if tag.category == 'search':
                n = tag.name
                if len(n) > 45:
                    n = n[:45] + '...'
                ans = n
            elif tag.is_hierarchical and not tag.is_editable:
                ans = tag.original_name
            if ans:
                ans = ans.replace('&', '&&')
            return ans

        index = self.indexAt(point)
        self.context_menu = QMenu(self)
        added_show_hidden_categories = False
        key = None

        def add_show_hidden_categories() -> None:
            nonlocal added_show_hidden_categories
            if self.hidden_categories and not added_show_hidden_categories:
                added_show_hidden_categories = True
                m = self.context_menu.addMenu(_('Show category'))
                assert m is not None
                m.setIcon(QIcon.ic('plus.png'))
                # The search category can disappear from field_metadata. Perhaps
                # other dynamic categories can as well. The implication is that
                # dynamic categories are being removed, but how that would
                # happen is a mystery. I suspect a plugin is operating on the
                # "real" field_metadata instead of a copy, thereby changing the
                # dict used by the rest of calibre.
                #
                # As it can happen, to avoid key errors check that a category
                # exists before offering to unhide it.
                for col in sorted(
                    (c for c in self.hidden_categories if c in self.db.field_metadata),
                    key=lambda x: sort_key(self.db.field_metadata[x]['name']),
                ):
                    # Get the prefix for any user categories. The UC name is the same as
                    # the key but without the '@'
                    name = self.db.field_metadata[col]['name']
                    assert name is not None
                    name = name.partition('.')[0] if col.startswith('@') else name
                    ac = m.addAction(name, partial(self.context_menu_handler, action='show', category=col))
                    ic = self._model.category_custom_icons.get(col)
                    if ic is not None:
                        assert ac is not None
                        ac.setIcon(ic if isinstance(ic, QIcon) else QIcon.ic(ic))
                m.addSeparator()
                _all_ac = m.addAction(_('All categories'), partial(self.context_menu_handler, action='defaults'))
                assert _all_ac is not None
                _all_ac.setIcon(QIcon.ic('plusplus.png'))

        search_submenu = None
        if index.isValid():
            item = index.data(Qt.ItemDataRole.UserRole)
            tag = None
            tag_item = item

            if item.type == TagTreeItem.TAG:
                tag = item.tag
                while item.type != TagTreeItem.CATEGORY:
                    item = item.parent

            if item.type == TagTreeItem.CATEGORY:
                if not item.category_key.startswith('@'):
                    while item.parent != self._model.root_item:
                        item = item.parent
                category = str(item.name or '')
                key = item.category_key
                # Verify that we are working with a field that we know something about
                if key not in self.db.field_metadata:
                    return True
                fm = self.db.field_metadata[key]

                # Did the user click on a leaf node?
                if tag:
                    # If the user right-clicked on an editable item, then offer
                    # the possibility of renaming that item.
                    if fm['datatype'] != 'composite' and (tag.is_editable or tag.is_hierarchical) and key != 'search':
                        # Add the 'rename' items to both interior and leaf nodes
                        # Ratings are numbers, so they cannot be renamed
                        if fm['datatype'] not in ('enumeration', 'rating'):
                            if self._model.get_in_vl():
                                self.context_menu.addAction(
                                    self.rename_icon,
                                    _('Rename %s in Virtual library') % display_name(tag),
                                    partial(self.context_menu_handler, action='edit_item_in_vl', index=index, category=key),
                                )
                            self.context_menu.addAction(
                                self.rename_icon,
                                _('Rename %s') % display_name(tag),
                                partial(self.context_menu_handler, action='edit_item_no_vl', index=index, category=key),
                            )
                        _fmdb = self._model.db
                        assert _fmdb is not None
                        if key in ('tags', 'series', 'publisher') or _fmdb.field_metadata.is_custom_field(key):
                            if self._model.get_in_vl():
                                self.context_menu.addAction(
                                    self.delete_icon,
                                    _('Delete %s in Virtual library') % display_name(tag),
                                    partial(self.context_menu_handler, action='delete_item_in_vl', key=key, index=tag_item),
                                )

                            self.context_menu.addAction(
                                self.delete_icon,
                                _('Delete %s') % display_name(tag),
                                partial(self.context_menu_handler, action='delete_item_no_vl', key=key, index=tag_item),
                            )
                    if tag.is_editable:
                        if key == 'authors':
                            _sort_ac = self.context_menu.addAction(
                                _('Edit sort for %s') % display_name(tag),
                                partial(self.context_menu_handler, action='edit_author_sort', index=tag.id),
                            )
                            assert _sort_ac is not None
                            _sort_ac.setIcon(QIcon.ic('auto_author_sort.png'))
                            _link_ac = self.context_menu.addAction(
                                _('Edit link for %s') % display_name(tag),
                                partial(self.context_menu_handler, action='edit_author_link', index=tag.id),
                            )
                            assert _link_ac is not None
                            _link_ac.setIcon(QIcon.ic('insert-link.png'))
                        elif fm['datatype'] != 'rating' and self.db.new_api.has_link_map(key):
                            self.context_menu.addAction(
                                _('Edit link for %s') % display_name(tag),
                                partial(
                                    self.context_menu_handler,
                                    action='open_editor',
                                    category=tag.original_name if tag else None,
                                    key=key,
                                ),
                            )

                        if self.db.new_api.field_supports_notes(key):
                            item_id = self.db.new_api.get_item_id(tag.category, tag.original_name, case_sensitive=True)
                            has_note = self._model.item_has_note(key, tag.original_name)
                            self.context_menu.addAction(
                                self.edit_metadata_icon,
                                (_('Edit note for %s') if has_note else _('Create note for %s')) % display_name(tag),
                                partial(
                                    self.context_menu_handler,
                                    action='edit_note',
                                    index=index,
                                    extra=item_id,
                                    category=tag.category,
                                ),
                            )

                        # is_editable is also overloaded to mean 'can be added
                        # to a User category'
                        m = QMenu(_('Add %s to User category') % display_name(tag), self.context_menu)
                        m.setIcon(self.user_category_icon)
                        added = [False]

                        def add_node_tree(tree_dict: Mapping[str, Mapping], m: QMenu, path: list[str]) -> None:
                            p = path[:]
                            for k in sorted(tree_dict.keys(), key=sort_key):
                                p.append(k)
                                n = k.removeprefix('@')
                                m.addAction(
                                    self.user_category_icon,
                                    n,
                                    partial(
                                        self.context_menu_handler,
                                        'add_to_category',
                                        category='.'.join(p),
                                        index=tag_item,
                                    ),
                                )
                                added[0] = True
                                if len(tree_dict[k]):
                                    tm = m.addMenu(self.user_category_icon, _('Children of %s') % n)
                                    assert tm is not None
                                    add_node_tree(tree_dict[k], tm, p)
                                p.pop()

                        add_node_tree(self._model.user_category_node_tree, m, [])
                        if added[0]:
                            self.context_menu.addMenu(m)

                        # is_editable also means the tag can be applied/removed
                        # from selected books
                        if fm['datatype'] != 'rating':
                            m = self.context_menu.addMenu(self.edit_metadata_icon, _('Add/remove %s to selected books') % display_name(tag))
                            assert m is not None
                            m.addAction(
                                self.plus_icon,
                                _('Add %s to selected books') % display_name(tag),
                                partial(self.context_menu_handler, action='add_tag', index=index),
                            )
                            m.addAction(
                                self.minus_icon,
                                _('Remove %s from selected books') % display_name(tag),
                                partial(self.context_menu_handler, action='remove_tag', index=index),
                            )
                    elif key == 'search' and tag.is_searchable:
                        self.context_menu.addAction(
                            self.rename_icon,
                            _('Rename %s') % display_name(tag),
                            partial(self.context_menu_handler, action='edit_item_no_vl', index=index, ignore_vl=True),
                        )
                        self.context_menu.addAction(
                            self.delete_icon,
                            _('Delete Saved search %s') % display_name(tag),
                            partial(self.context_menu_handler, action='delete_search', key=tag.original_name),
                        )
                    elif key == 'identifiers':
                        if self._model.get_in_vl():
                            self.context_menu.addAction(
                                self.delete_icon,
                                _('Delete %s in Virtual Library') % display_name(tag),
                                partial(self.context_menu_handler, action='delete_identifier_in_vl', key=key, index=tag_item),
                            )
                        else:
                            self.context_menu.addAction(
                                self.delete_icon,
                                _('Delete %s') % display_name(tag),
                                partial(self.context_menu_handler, action='delete_identifier', key=key, index=tag_item),
                            )

                    if key.startswith('@') and not item.is_gst:
                        self.context_menu.addAction(
                            self.user_category_icon,
                            _('Remove {item} from category: {cat}').format(item=display_name(tag), cat=item.py_name),
                            partial(
                                self.context_menu_handler,
                                action='delete_item_from_user_category',
                                key=key,
                                index=tag_item,
                            ),
                        )
                    if tag.is_searchable:
                        # Add the search for value items. All leaf nodes are searchable
                        self.context_menu.addSeparator()
                        search_submenu = self.context_menu.addMenu(_('Search for'))
                        assert search_submenu is not None
                        search_submenu.setIcon(QIcon.ic('search.png'))
                        search_submenu.addAction(
                            self.search_icon,
                            f'{display_name(tag)}',
                            partial(
                                self.context_menu_handler,
                                action='search',
                                search_state=TAG_SEARCH_STATES['mark_plus'],
                                index=index,
                            ),
                        )
                        add_child_search = tag.is_hierarchical == '5state' and len(tag_item.children)
                        if add_child_search:
                            search_submenu.addAction(
                                self.search_icon,
                                _('%s and its children') % display_name(tag),
                                partial(
                                    self.context_menu_handler,
                                    action='search',
                                    search_state=TAG_SEARCH_STATES['mark_plusplus'],
                                    index=index,
                                ),
                            )
                        search_submenu.addAction(
                            self.search_icon,
                            _('Everything but %s') % display_name(tag),
                            partial(
                                self.context_menu_handler,
                                action='search',
                                search_state=TAG_SEARCH_STATES['mark_minus'],
                                index=index,
                            ),
                        )
                        if add_child_search:
                            search_submenu.addAction(
                                self.search_icon,
                                _('Everything but %s and its children') % display_name(tag),
                                partial(
                                    self.context_menu_handler,
                                    action='search',
                                    search_state=TAG_SEARCH_STATES['mark_minusminus'],
                                    index=index,
                                ),
                            )
                        if key == 'search':
                            search_submenu.addAction(
                                self.search_copy_icon,
                                _('The saved search expression'),
                                partial(self.context_menu_handler, action='raw_search', key=tag.original_name),
                            )
                    self.context_menu.addSeparator()
                elif key.startswith('@') and not item.is_gst:
                    if item.can_be_edited:
                        self.context_menu.addAction(
                            self.rename_icon,
                            _('Rename %s') % item.py_name.replace('&', '&&'),
                            partial(self.context_menu_handler, action='edit_item_no_vl', index=index, ignore_vl=True),
                        )
                    self.context_menu.addAction(
                        self.user_category_icon,
                        _('Add sub-category to %s') % item.py_name.replace('&', '&&'),
                        partial(self.context_menu_handler, action='add_subcategory', key=key),
                    )
                    self.context_menu.addAction(
                        self.delete_icon,
                        _('Delete User category %s') % item.py_name.replace('&', '&&'),
                        partial(self.context_menu_handler, action='delete_user_category', key=key),
                    )
                    self.context_menu.addSeparator()
                # Add searches for temporary first letter nodes
                if self._model.collapse_model == 'first letter' and tag_item.temporary and not key.startswith('@'):
                    self.context_menu.addSeparator()
                    search_submenu = self.context_menu.addMenu(_('Search for'))
                    assert search_submenu is not None
                    search_submenu.setIcon(QIcon.ic('search.png'))
                    search_submenu.addAction(
                        self.search_icon,
                        f'{display_name(tag_item.tag)}',
                        partial(
                            self.context_menu_handler,
                            action='search',
                            search_state=TAG_SEARCH_STATES['mark_plus'],
                            index=index,
                        ),
                    )
                    search_submenu.addAction(
                        self.search_icon,
                        _('Everything but %s') % display_name(tag_item.tag),
                        partial(
                            self.context_menu_handler,
                            action='search',
                            search_state=TAG_SEARCH_STATES['mark_minus'],
                            index=index,
                        ),
                    )
                # search by category. Some categories are not searchable, such
                # as search and news
                if item.tag.is_searchable:
                    if search_submenu is None:
                        search_submenu = self.context_menu.addMenu(_('Search for'))
                        assert search_submenu is not None
                        search_submenu.setIcon(QIcon.ic('search.png'))
                        self.context_menu.addSeparator()
                    else:
                        search_submenu.addSeparator()
                    assert search_submenu is not None
                    search_submenu.addAction(
                        self.search_icon,
                        _('Books in category %s') % category,
                        partial(
                            self.context_menu_handler,
                            action='search_category',
                            index=self._model.createIndex(item.row(), 0, item),
                            search_state=TAG_SEARCH_STATES['mark_plus'],
                        ),
                    )
                    search_submenu.addAction(
                        self.search_icon,
                        _('Books not in category %s') % category,
                        partial(
                            self.context_menu_handler,
                            action='search_category',
                            index=self._model.createIndex(item.row(), 0, item),
                            search_state=TAG_SEARCH_STATES['mark_minus'],
                        ),
                    )

                # Offer specific editors for tags/series/publishers/saved searches
                self.context_menu.addSeparator()
                if key in ['tags', 'publisher', 'series'] or (fm['is_custom'] and fm['datatype'] not in ('composite', 'rating')):
                    if tag_item.type == TagTreeItem.CATEGORY and tag_item.temporary:
                        ac = self.context_menu.addAction(
                            _('Manage %s') % category,
                            partial(
                                self.context_menu_handler,
                                action='open_editor',
                                category=tag_item.name,
                                key=key,
                                is_first_letter=True,
                            ),
                        )
                    else:
                        ac = self.context_menu.addAction(
                            _('Manage %s') % category,
                            partial(
                                self.context_menu_handler,
                                action='open_editor',
                                category=tag.original_name if tag else None,
                                key=key,
                            ),
                        )
                    assert ac is not None
                    ic = self._model.category_custom_icons.get(key)
                    if ic is not None:
                        ac.setIcon(QIcon.ic(ic))
                    if fm['datatype'] == 'enumeration':
                        self.context_menu.addAction(
                            _('Edit permissible values for %s') % category,
                            partial(self.context_menu_handler, action='edit_enum', key=key),
                        )
                elif key == 'authors':
                    if tag_item.type == TagTreeItem.CATEGORY:
                        if tag_item.temporary:
                            ac = self.context_menu.addAction(
                                _('Manage %s') % category,
                                partial(
                                    self.context_menu_handler,
                                    action='edit_authors',
                                    index=tag_item.name,
                                    is_first_letter=True,
                                ),
                            )
                        else:
                            ac = self.context_menu.addAction(_('Manage %s') % category, partial(self.context_menu_handler, action='edit_authors'))
                    else:
                        assert tag is not None
                        ac = self.context_menu.addAction(
                            _('Manage %s') % category,
                            partial(self.context_menu_handler, action='edit_authors', index=tag.id),
                        )
                    assert ac is not None
                    ic = self._model.category_custom_icons.get(key)
                    if ic:
                        ac.setIcon(QIcon.ic(ic))
                elif key == 'search':
                    self.context_menu.addAction(
                        _('Manage Saved searches'),
                        partial(self.context_menu_handler, action='manage_searches', category=tag.name if tag else None),
                    )
                elif key == 'formats' and tag is not None:
                    self.context_menu.addAction(
                        _('Remove the {} format from selected books').format(tag.name),
                        partial(self.context_menu_handler, action='remove_format', key=tag.name),
                    )
                    self.context_menu.addSeparator()
                    self.context_menu.addAction(
                        _('Add other application for %s files') % format(tag.name.upper()),
                        partial(self.context_menu_handler, action='add_open_with_apps', key=tag.name),
                    )
                    self.context_menu.addAction(
                        _('Edit Open with applications for {} files').format(tag.name),
                        partial(self.context_menu_handler, action='edit_open_with_apps', key=tag.name),
                    )

                # Hide/Show/Restore categories
                self.context_menu.addSeparator()
                # Because of the strange way hierarchy works in user categories
                # where child nodes actually exist we must limit hiding to top-
                # level categories, which will hide that category and children
                if not key.startswith('@') or '.' not in key:
                    _hide_ac = self.context_menu.addAction(
                        _('Hide category %s') % category.replace('&', '&&'),
                        partial(self.context_menu_handler, action='hide', category=key),
                    )
                    assert _hide_ac is not None
                    _hide_ac.setIcon(QIcon.ic('minus.png'))
                add_show_hidden_categories()

                cm = self.context_menu
                cm.addSeparator()
                if tag is None:
                    acategory = category.replace('&', '&&')
                    sm = cm.addAction(
                        _('Change {} category icon').format(acategory),
                        partial(self.context_menu_handler, action='set_icon', key=key, category=category),
                    )
                    assert sm is not None
                    sm.setIcon(QIcon.ic('icon_choose.png'))
                    sm = cm.addAction(
                        _('Restore {} category default icon').format(acategory),
                        partial(self.context_menu_handler, action='clear_icon', key=key, category=category),
                    )
                    assert sm is not None
                    sm.setIcon(QIcon.ic('edit-clear.png'))
                    if key == 'search' and 'search' in self.db.new_api.pref('categories_using_hierarchy', ()):
                        sm = cm.addAction(
                            _('Change Saved searches folder icon'),
                            partial(
                                self.context_menu_handler,
                                action='set_icon',
                                key='search_folder',
                                category=_('Saved searches folder'),
                            ),
                        )
                        assert sm is not None
                        sm.setIcon(QIcon.ic('icon_choose.png'))
                        sm = cm.addAction(
                            _('Restore Saved searches folder default icon'),
                            partial(
                                self.context_menu_handler,
                                action='clear_icon',
                                key='search_folder',
                                category=_('Saved searches folder'),
                            ),
                        )
                        assert sm is not None
                        sm.setIcon(QIcon.ic('edit-clear.png'))
                if key not in ('search', 'formats') and not key.startswith('@'):

                    def get_rule_data(tag: Tag | None, key: str) -> tuple[str | None, str | None, bool | None]:
                        if tag is None:
                            return None, None, None
                        name = tag.original_name
                        cat_rules = self._model.value_icons.get(key, {})
                        icon_name, for_child = cat_rules.get(name, (None, None))
                        return name, icon_name, for_child

                    name, icon_name, for_child = get_rule_data(tag, key)
                    for_name = (name or _('this value')).replace('&', '&&')
                    im = cm.addMenu(_('Manage icon for {}').format(for_name))
                    assert im is not None
                    if name is not None:
                        im.addSection(_('Current value: {}').format(name))
                    else:
                        im.addSection(_('No value available'))
                    ma = im.addAction(
                        _('Choose an icon for {} but not its children').format(for_name),
                        partial(
                            self.context_menu_handler,
                            action='set_icon',
                            key=key,
                            index=index,
                            category=category,
                            extra=(None, False),
                        ),
                    )
                    assert ma is not None
                    ma.setEnabled(name is not None)
                    ma = im.addAction(
                        _('Choose an icon for {} and its children').format(for_name),
                        partial(
                            self.context_menu_handler,
                            action='set_icon',
                            key=key,
                            index=index,
                            category=category,
                            extra=(None, True),
                        ),
                    )
                    assert ma is not None
                    ma.setEnabled(name is not None)
                    im.addSeparator()
                    ma = im.addAction(
                        _('Use the existing icon for {} but not its children').format(for_name),
                        partial(
                            self.context_menu_handler,
                            action='set_icon',
                            key=key,
                            index=index,
                            category=category,
                            extra=(icon_name, False),
                        ),
                    )
                    assert ma is not None
                    ma.setEnabled(icon_name is not None and bool(for_child))
                    ma = im.addAction(
                        _('Use the existing icon for {} and its children').format(for_name),
                        partial(
                            self.context_menu_handler,
                            action='set_icon',
                            key=key,
                            index=index,
                            category=category,
                            extra=(icon_name, True),
                        ),
                    )
                    assert ma is not None
                    ma.setEnabled(icon_name is not None and not for_child)
                    ma = im.addAction(
                        _('Use the default icon for {}').format(for_name),
                        partial(
                            self.context_menu_handler,
                            action='clear_icon',
                            key=key,
                            index=index,
                            category=category,
                            extra='value',
                        ),
                    )
                    assert ma is not None
                    ma.setEnabled(name is not None and icon_name is not None)
                    im.addSeparator()
                    ma = im.addAction(
                        _('Reset all value icons to the default icon'),
                        partial(
                            self.context_menu_handler,
                            action='clear_icon',
                            key=key,
                            index=None,
                            category=category,
                            extra='all',
                        ),
                    )
                    im.addSection(_('Defaults'))
                    im.addAction(
                        _('Use/edit a template to choose the default value icon'),
                        partial(
                            self.context_menu_handler,
                            action='set_icon',
                            key=key,
                            index=index,
                            category=None,
                            extra=(None, None),
                        ),
                    )
                    ma = im.addAction(
                        _('Use the category icon for the default value icon'),
                        partial(
                            self.context_menu_handler,
                            action='clear_icon',
                            key=key,
                            index=None,
                            category=category,
                            extra='value',
                        ),
                    )
                    assert ma is not None
                    ma.setEnabled(self._model.value_icons.get(key, {}).get(TEMPLATE_ICON_INDICATOR) is not None)
                    im.addSeparator()
                # Always show the User categories editor
                self.context_menu.addSeparator()
                if key.startswith('@') and key[1:] in self.db.new_api.pref('user_categories', {}).keys():
                    self.context_menu.addAction(
                        self.user_category_icon,
                        _('Manage User categories'),
                        partial(self.context_menu_handler, action='manage_categories', category=key[1:]),
                    )
                else:
                    self.context_menu.addAction(
                        self.user_category_icon,
                        _('Manage User categories'),
                        partial(self.context_menu_handler, action='manage_categories', category=None),
                    )
        if self.hidden_categories:
            if not self.context_menu.isEmpty():
                self.context_menu.addSeparator()
            add_show_hidden_categories()

        if key is not None:
            # partitioning. If partitioning is active, provide a way to turn it on or
            # off for this category.
            if gprefs['tags_browser_partition_method'] != 'disable':
                m = self.context_menu
                p = cast('list[str]', self.db.prefs.get('tag_browser_dont_collapse', gprefs['tag_browser_dont_collapse']))
                # Use the prefix for a user category. The
                if key.startswith('@'):
                    k = key.partition('.')[0]
                    cat = k[1:]
                else:
                    k = key
                    cat = category
                if k in p:
                    a = m.addAction(
                        _('Sub-categorize {}').format(cat),
                        partial(self.context_menu_handler, action='collapse_category', category=cat, key=k, extra=p),
                    )
                else:
                    a = m.addAction(
                        _("Don't sub-categorize {}").format(cat),
                        partial(self.context_menu_handler, action='dont_collapse_category', category=cat, key=k, extra=p),
                    )
                assert a is not None
                a.setIcon(QIcon.ic('config.png'))

            # Add expand menu items
            self.context_menu.addSeparator()
            m = self.context_menu.addMenu(_('Expand or collapse'))
            assert m is not None
            try:
                node_name = self._model.get_node(index).tag.name
            except AttributeError:
                pass
            else:
                if self.has_children(index) and not self.isExpanded(index):
                    m.addAction(self.plus_icon, _('Expand {0}').format(node_name), partial(self.expand, index))
                if self.has_unexpanded_children(index):
                    m.addAction(
                        self.plus_icon,
                        _('Expand {0} and its children').format(node_name),
                        partial(self.expand_node_and_children, index),
                    )

            # Add menu items to collapse parent nodes
            idx = index
            paths = []
            while True:
                # First walk up the node tree getting the displayed names of
                # expanded parent nodes
                node = self._model.get_node(idx)
                if node.type == TagTreeItem.ROOT:
                    break
                if self.has_children(idx) and self.isExpanded(idx):
                    # leaf nodes don't have children so can't be expanded.
                    # Also the leaf node might be collapsed
                    paths.append((node.tag.name, idx))
                idx = self._model.parent(idx)
            for p in paths:
                # Now add the menu items
                m.addAction(self.minus_icon, _('Collapse {0}').format(p[0]), partial(self.collapse_node, p[1]))
            m.addAction(self.minus_icon, _('Collapse all'), self.collapseAll)

        # Ask plugins if they have any actions to add to the context menu
        from calibre.gui2.ui import get_gui

        first = True
        for ac in get_gui(fail_if_absent=True).iactions.values():
            try:
                for context_action in ac.tag_browser_context_action(index):
                    if first:
                        self.context_menu.addSeparator()
                        first = False
                    self.context_menu.addAction(context_action)
            except Exception:
                import traceback

                traceback.print_exc()

        if not self.context_menu.isEmpty():
            self.context_menu.popup(self.mapToGlobal(point))
        return True

    def has_children(self, idx: QModelIndex) -> bool:
        model = self.model()
        assert model is not None
        return model.rowCount(idx) > 0

    def collapse_node_and_children(self, idx: QModelIndex) -> None:
        self.collapse(idx)
        model = self.model()
        assert model is not None
        for r in range(model.rowCount(idx)):
            self.collapse_node_and_children(model.index(r, 0, idx))

    def collapse_node(self, idx: QModelIndex) -> None:
        if not idx.isValid():
            return
        self.collapse_node_and_children(idx)
        self.setCurrentIndex(idx)
        self.scrollTo(idx)

    def expand_node_and_children(self, index: QModelIndex) -> None:
        if not index.isValid():
            return
        self.expand(index)
        model = self.model()
        assert model is not None
        for r in range(model.rowCount(index)):
            self.expand_node_and_children(model.index(r, 0, index))

    def has_unexpanded_children(self, index: QModelIndex) -> bool:
        if not index.isValid():
            return False
        for r in range(self._model.rowCount(index)):
            dex = self._model.index(r, 0, index)
            if self._model.rowCount(dex) > 0:
                if not self.isExpanded(dex):
                    return True
                return self.has_unexpanded_children(dex)
        return False

    def dragMoveEvent(self, event: QDragMoveEvent | None) -> None:
        QTreeView.dragMoveEvent(self, event)
        self.setDropIndicatorShown(False)
        assert event is not None
        index = self.indexAt(event.position().toPoint())
        if not index.isValid():
            return
        mime_data = event.mimeData()
        assert mime_data is not None
        src_is_tb = mime_data.hasFormat('application/calibre+from_tag_browser')
        item = index.data(Qt.ItemDataRole.UserRole)
        if item.type == TagTreeItem.ROOT:
            return

        if src_is_tb:
            src_json = json_loads(bytes(mime_data.data('application/calibre+from_tag_browser')))
            if len(src_json) > 1:
                # Should never have multiple mimedata from the tag browser
                return
        if src_is_tb:
            src_md = src_json[0]
            src_item = self._model.get_node(self._model.index_for_path(src_md[5]))
            # Check if this is an intra-hierarchical-category drag/drop
            if (
                src_item.type == TagTreeItem.TAG
                and src_item.tag.category == item.tag.category
                and not item.temporary
                and self._model.is_key_a_hierarchical_category(src_item.tag.category)
            ):
                event.setDropAction(Qt.DropAction.MoveAction)
                self.setDropIndicatorShown(True)
                return
        # We aren't dropping an item on its own category. Check if the dest is
        # not a user category and can be dropped on. This covers drops from the
        # booklist. It is OK to drop onto virtual nodes
        if item.type == TagTreeItem.TAG and self._model.flags(index) & Qt.ItemFlag.ItemIsDropEnabled:
            event.setDropAction(Qt.DropAction.CopyAction)
            self.setDropIndicatorShown(not src_is_tb)
            return
        # Now see if we are on a user category and the source can be dropped there
        if item.type == TagTreeItem.CATEGORY and not item.is_gst:
            fm_dest = self.db.metadata_for_field(item.category_key)
            assert fm_dest is not None
            if fm_dest['kind'] == 'user':
                if src_is_tb:
                    # src_md and src_item are initialized above
                    if event.dropAction() == Qt.DropAction.MoveAction:
                        # can move only from user categories
                        if src_md[0] == TagTreeItem.TAG and (not src_md[1].startswith('@') or src_md[2]):
                            return
                    # can't copy virtual nodes into a user category
                    if src_item.tag.is_editable:
                        self.setDropIndicatorShown(True)
                    return
                md = mime_data
                # Check for drag to user category from the book list. Can handle
                # only non-multiple columns, except for some unknown reason authors
                if hasattr(md, 'column_name'):
                    fm_src = self.db.metadata_for_field(md.column_name)
                    assert fm_src is not None
                    if md.column_name in ['authors', 'publisher', 'series'] or (
                        fm_src['is_custom']
                        and (
                            (fm_src['datatype'] in ['series', 'text', 'enumeration'] and not fm_src['is_multiple'])
                            or (fm_src['datatype'] == 'composite' and fm_src['display'].get('make_category', False))
                        )
                    ):
                        self.setDropIndicatorShown(True)

    def clear(self) -> None:
        self._model.clear_state()

    def is_visible(self, idx: QModelIndex) -> bool:
        item = idx.data(Qt.ItemDataRole.UserRole)
        if getattr(item, 'type', None) == TagTreeItem.TAG:
            idx = idx.parent()
        return self.isExpanded(idx)

    def recount_on_mark_change(self, *args: object) -> None:
        # Let other marked listeners run before we do the recount
        QTimer.singleShot(0, self.recount)

    def skip_recount(self) -> bool:
        """
        True if nothing the Tag browser displays can have changed since the tree
        was last built, so that rebuilding it would be a no-op.
        """
        if not self._model.categories_unchanged_since_last_build():
            return False
        # Re-arm database_changed(), which only emits refresh_required once per
        # processed refresh. recount() does this for us when we do recount.
        self.refresh_signal_processed = True
        return True

    def recount_if_categories_changed(self) -> None:
        """
        Used for the queued refresh after a database change. The change may
        already have been handled by a recount triggered synchronously, for
        example by the book count changing, in which case nothing displayed
        can have changed since the tree was built.
        """
        if self.skip_recount():
            return
        self.recount()

    def recount_after_metadata_edit(self) -> None:
        """
        Recount unless nothing that the Tag browser displays can have changed
        since it was last built, for example after editing only titles or
        comments.
        """
        if self.skip_recount():
            return
        self.recount_with_position_based_index()

    def recount_with_position_based_index(self) -> None:
        self._model.use_position_based_index_on_next_recount = True
        self.recount()

    def recount(self, *args: object) -> None:
        """
        Rebuild the category tree, expand any categories that were expanded,
        reset the search states, and reselect the current node.
        """
        if self.disable_recounting or not self.pane_is_visible:
            return
        self.refresh_signal_processed = True
        ci = self.currentIndex()
        if not ci.isValid():
            ci = self.indexAt(QPoint(10, 10))
        item_is_expanded = ci.isValid() and self.isExpanded(ci)
        use_pos = self._model.use_position_based_index_on_next_recount
        self._model.use_position_based_index_on_next_recount = False
        if use_pos:
            path = self._model.path_for_index(ci) if self.is_visible(ci) else None
        else:
            path = self._model.named_path_for_index(ci) if self.is_visible(ci) else None
        expanded_categories, state_map = self.get_state()
        self._model.rebuild_node_tree(state_map=state_map)
        if self.pending_expansion is not None:
            self.restore_expansion(self.pending_expansion)
            return
        self.blockSignals(True)
        for category in expanded_categories:
            idx = self._model.index_for_category(category)
            if idx is not None and idx.isValid():
                self.expand(idx)
        if path is not None:
            if use_pos:
                self.show_item_at_path(cast('list[int]', path))
            else:
                index = self._model.index_for_named_path(cast('list[str]', path))

                if index.isValid():
                    self.show_item_at_index(index)
                    if not item_is_expanded:
                        # show_item_at_index() will expand the target node.
                        # Collapse it if it wasn't expanded before the recount.
                        self.collapse(index)
        self.blockSignals(False)

    def show_item_at_path(
        self, path: Sequence[int] | None, box: bool = False, position: QAbstractItemView.ScrollHint = QAbstractItemView.ScrollHint.PositionAtCenter
    ) -> None:
        """
        Scroll the browser and open categories to show the item referenced by
        path. If possible, the item is placed in the center. If box=True, a
        box is drawn around the item.
        """
        if path:
            self.show_item_at_index(self._model.index_for_path(path), box=box, position=position)

    def expand_parent(self, idx: QModelIndex) -> None:
        # Needed otherwise Qt sometimes segfaults if the node is buried in a
        # collapsed, off screen hierarchy. To be safe, we expand from the
        # outermost in
        p = self._model.parent(idx)
        if p.isValid():
            self.expand_parent(p)
        self.expand(idx)

    def show_item_at_index(
        self, idx: QModelIndex, box: bool = False, position: QAbstractItemView.ScrollHint = QAbstractItemView.ScrollHint.PositionAtCenter
    ) -> None:
        if idx.isValid() and idx.data(Qt.ItemDataRole.UserRole) is not self._model.root_item:
            self.expand_parent(idx)
            self.setCurrentIndex(idx)
            self.scrollTo(idx, position)
            if box:
                self._model.set_boxed(idx)

    def item_expanded(self, idx: QModelIndex) -> None:
        """
        Called by the expanded signal
        """
        self.setCurrentIndex(idx)
        self.current_expansion = (self.isExpanded(idx), self._model.named_path_for_index(idx))

    def item_collapsed(self, idx: QModelIndex) -> None:
        """
        Called by the collapsed signal
        """
        self.current_expansion = (self.isExpanded(idx), self._model.named_path_for_index(idx))

    def currentChanged(self, current: QModelIndex, previous: QModelIndex) -> None:
        self.current_expansion = (self.isExpanded(current), self._model.named_path_for_index(current))
        super().currentChanged(current, previous)

    def restore_expansion(self, expansion: ExpansionState | None) -> None:

        if not self.pane_is_visible:
            # Restored by recount() when the pane is shown. Until then it is the
            # current expansion, so that it is saved again on shutdown.
            self.pending_expansion = self.current_expansion = expansion
            return
        self.pending_expansion = None
        self.current_expansion = None
        if expansion is not None and len(expansion) == 2:
            idx = self._model.index_for_named_path(expansion[1])
            if idx.isValid():
                self.show_item_at_index(idx)
                if not expansion[0]:
                    self.collapse(idx)


# }}}
