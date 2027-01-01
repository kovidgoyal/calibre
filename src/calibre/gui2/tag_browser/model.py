#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import copy
import os
import re
import sys
import traceback
from collections import OrderedDict
from typing import TYPE_CHECKING, NamedTuple, cast, overload

from qt.core import QAbstractItemModel, QFont, QIcon, QMimeData, QModelIndex, QObject, Qt, pyqtSignal

from calibre.constants import config_dir
from calibre.db.categories import DEFAULT_HIERARCHY_SEPARATOR, Tag, category_display_order, hierarchy_components, sort_authors_by_name_in_category
from calibre.db.constants import TEMPLATE_ICON_INDICATOR
from calibre.db.write import split_item_name
from calibre.ebooks.metadata import rating_to_stars
from calibre.gui2 import config, error_dialog, file_icon_provider, gprefs, question_dialog, themed_icon_from_path
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.library.field_metadata import category_icon_map
from calibre.utils.config import prefs, tweaks
from calibre.utils.formatter import EvalFormatter
from calibre.utils.icu import collation_order_for_partitioning, contains, lower, primary_contains, primary_strcmp, sort_key, strcmp
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import upper as icu_upper
from calibre.utils.localization import _
from calibre.utils.search_query_parser import escape_search_value
from calibre.utils.serialize import json_dumps, json_loads
from calibre.utils.themed_icons import escape_theme_suffix, remove_themed_icon_files, rename_themed_icon_files

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Container, Iterable, Mapping, MutableMapping, Sequence
    from types import EllipsisType
    from typing import Any, TypedDict, Unpack

    from qt.core import QWidget

    from calibre.db.categories import Version
    from calibre.db.legacy import LibraryDatabase

    # Maps a category key to the search states of its items, keyed by (name, category)
    type CategoryStateMap = dict[tuple[str, str | None], int]
    type StateMap = dict[str, CategoryStateMap]
    # The value icon rules: {category: {value: (file_name, applies_to_children)}}
    type ValueIcons = dict[str, dict[str, tuple[str, bool]]]
    # The user categories: {name: [[item name, item category, ignored], ...]}
    type UserCategories = dict[str, list[Sequence[object]]]
    # The data for an item dragged from the Tag browser: (node type, containing
    # category key, containing category is a grouped search term, full name,
    # category key, path to the node)
    type DraggedItem = tuple[int, str, bool, str, str, list[int]]

    class LibraryMimeData(QMimeData):
        # Set by the book list views on the mime data of dragged books
        column_name: str

    class TagTreeItemKwargs(TypedDict, total=False):
        data: Tag | str | None
        is_category: bool
        icon_map: Iterable[QIcon | None] | None
        parent: TagTreeItem | None
        tooltip: str | None
        category_key: str | None
        temporary: bool
        is_gst: bool


TAG_SEARCH_STATES = {'clear': 0, 'mark_plus': 1, 'mark_plusplus': 2, 'mark_minus': 3, 'mark_minusminus': 4}
DRAG_IMAGE_ROLE = Qt.ItemDataRole.UserRole + 1000
COUNT_ROLE = DRAG_IMAGE_ROLE + 1

_bf = None


def bf() -> QFont:
    global _bf
    if _bf is None:
        _bf = QFont()
        _bf.setBold(True)
    return _bf


class TagTreeItem:  # {{{
    CATEGORY = 0
    TAG = 1
    ROOT = 2
    category_custom_icons: dict[str, QIcon] = {}
    value_icons: ValueIcons = {}
    value_icon_cache: dict[str, QIcon | None] = {}
    icon_config_dir = ''
    file_icon_provider: Callable[[str | None], QIcon] | None = None
    eval_formatter = EvalFormatter()
    # True for hierarchical nodes that have no books of their own, only children
    is_folder = False

    parent: TagTreeItem | None
    children: list[TagTreeItem]
    icon: QIcon | None
    icon_state_map: list[QIcon | None]
    # Not set for the root node
    tag: Tag
    # Set only for category nodes
    name: str
    py_name: str
    category_key: str
    # Set only for tag nodes
    cached_average_rating: float | None
    cached_item_count: int | None
    # Set when renaming, None means ask the user
    use_vl: bool | None
    ignore_vl: bool

    def __init__(
        self,
        data: Tag | str | None = None,
        is_category: bool = False,
        icon_map: Iterable[QIcon | None] | None = None,
        parent: TagTreeItem | None = None,
        tooltip: str | None = None,
        category_key: str | None = None,
        temporary: bool = False,
        is_gst: bool = False,
    ) -> None:
        if self.file_icon_provider is None:
            self.file_icon_provider = TagTreeItem.file_icon_provider = file_icon_provider().icon_from_ext
        self.parent = parent
        self.children = []
        self.blank = QIcon()
        self.is_gst = is_gst
        self.icon = None
        self.boxed = False
        self.temporary = False
        self.can_be_edited = False
        self.icon_state_map = list(icon_map or ())
        if self.parent is not None:
            self.parent.append(self)

        if data is None:
            self.type = self.ROOT
        else:
            self.type = self.CATEGORY if is_category else self.TAG

        if self.type == self.CATEGORY:
            assert isinstance(data, str)
            self.name = data or ''
            self.py_name = data
            self.category_key = category_key or ''
            self.temporary = temporary
            self.tag = Tag(
                data,
                category=category_key,
                is_editable=category_key not in ['news', 'search', 'identifiers', 'languages'],
                is_searchable=category_key != 'search',
            )
        elif self.type == self.TAG:
            assert isinstance(data, Tag)
            self.tag = data
            self.cached_average_rating = None
            self.cached_item_count = None

        self.tooltip = tooltip or ''

    @property
    def name_id(self) -> str:
        if self.type == self.CATEGORY:
            return self.category_key + ':' + self.name
        elif self.type == self.TAG:
            tag = self.tag
            assert tag is not None
            return tag.original_name
        return ''

    def break_cycles(self) -> None:
        del self.parent
        del self.children

    def root_node(self) -> TagTreeItem:
        p = self
        while True:
            p_parent = p.parent
            assert p_parent is not None
            if p_parent.type == self.ROOT:
                break
            p = p_parent
        return p

    def ensure_icon(self) -> None:
        if self.icon_state_map[0] is not None:
            return
        cc = None
        if self.type == self.TAG and gprefs['tag_browser_show_value_icons']:
            tag = self.tag
            assert tag is not None
            if tag.category == 'formats':
                fmt = tag.original_name.replace('ORIGINAL_', '')
                fip = self.file_icon_provider
                assert fip is not None
                cc = fip(fmt)
            elif self.is_gst:
                cc = self.category_custom_icons.get(self.root_node().category_key, None)
            elif tag.category == 'search' and not tag.is_searchable:
                cc = self.category_custom_icons.get('search_folder', None)
            elif self.icon is None:
                node = self
                val_icon = None
                category = tag.category
                if category in self.value_icons:
                    while True:
                        node_tag = node.tag
                        assert node_tag is not None
                        val_icon = self.value_icons.get(category, {}).get(node_tag.original_name)
                        if val_icon is not None:
                            # Have an icon. Use it if value exact match or
                            # it applies to children
                            if node != self and not val_icon[1]:
                                val_icon = None
                            break
                        node_parent = node.parent
                        assert node_parent is not None
                        node = node_parent
                        if node.type != self.TAG or node.type == self.ROOT:
                            break
                    if val_icon is None and TEMPLATE_ICON_INDICATOR in self.value_icons[category]:
                        # Use the node values so that the count and rating
                        # include children in hierarchical categories
                        avg_rating = self.average_rating
                        v = {
                            'category': category,
                            'value': tag.original_name,
                            'count': self.item_count,
                            'avg_rating': '' if avg_rating is None else avg_rating,
                        }
                        from calibre.gui2.ui import get_gui

                        db = get_gui(fail_if_absent=True).current_db
                        t = self.eval_formatter.safe_format(
                            self.value_icons[category][TEMPLATE_ICON_INDICATOR][0],
                            v,
                            'VALUE_ICON_TEMPLATE_ERROR',
                            {},
                            database=db,
                        )
                        if t:
                            val_icon = (os.path.join('template_icons', t), False)
                        else:
                            val_icon = None
                if val_icon is not None:
                    cc = self.value_icon_cache.get(val_icon[0])
                    if cc is None:
                        cc = themed_icon_from_path(os.path.join(self.icon_config_dir, val_icon[0]))
                        if cc.isNull():
                            cc = self.category_custom_icons.get(tag.category, None)
                        self.value_icon_cache[val_icon[0]] = cc
                    self.icon = cc
                else:
                    cc = self.category_custom_icons.get(tag.category, None)
            else:
                cc = self.icon
        elif self.type == self.CATEGORY:
            self_parent = self.parent
            assert self_parent is not None
            if self_parent.type == self.ROOT:
                if gprefs['tag_browser_show_category_icons']:
                    cc = self.category_custom_icons.get(self.category_key, None)
            elif gprefs['tag_browser_show_value_icons']:
                cc = self.category_custom_icons.get(self.category_key, None)
        self.icon_state_map[0] = cc or QIcon()

    def __str__(self) -> str:
        if self.type == self.ROOT:
            return 'ROOT'
        if self.type == self.CATEGORY:
            return f'CATEGORY(category_key={self.category_key!r}, name={self.name!r}, num_children={len(self.children)!r}, temp={self.temporary!r})'
        tag = self.tag
        assert tag is not None
        return f'TAG(name={tag.name!r}), temp={self.temporary!r})'

    def row(self) -> int:
        if self.parent is not None:
            return self.parent.children.index(self)
        return 0

    def append(self, child: TagTreeItem) -> None:
        child.parent = self
        self.children.append(child)

    @property
    def average_rating(self) -> float | None:
        if self.type != self.TAG:
            return 0
        tag = self.tag
        assert tag is not None
        if tag.category == 'search':
            return None
        if not tag.is_hierarchical:
            return tag.avg_rating
        if not self.children:
            return tag.avg_rating  # leaf node, avg_rating is correct
        if self.cached_average_rating is None:
            raise ValueError('Must compute average rating for tag ' + tag.original_name)
        return self.cached_average_rating

    @property
    def item_count(self) -> int:
        tag = self.tag
        assert tag is not None
        if not tag.is_hierarchical or not self.children:
            return tag.count
        if self.cached_item_count is not None:
            return self.cached_item_count

        def child_item_set(node: TagTreeItem) -> set[int]:
            s = node.tag.id_set.copy()
            for child in node.children:
                s |= child_item_set(child)
            return s

        self.cached_item_count = len(child_item_set(self))
        return self.cached_item_count

    def data(self, role: int | EllipsisType) -> object:
        if role == Qt.ItemDataRole.UserRole:
            return self
        if self.type == self.TAG:
            return self.tag_data(role)
        if self.type == self.CATEGORY:
            return self.category_data(role)
        return None

    def category_data(self, role: int | EllipsisType) -> object:
        if role == Qt.ItemDataRole.DisplayRole:
            return self.py_name
        if role == Qt.ItemDataRole.EditRole:
            return self.py_name
        if role == Qt.ItemDataRole.DecorationRole:
            cat_tag = self.tag
            assert cat_tag is not None
            if not cat_tag.state:
                self.ensure_icon()
            return self.icon_state_map[cat_tag.state]
        if role == Qt.ItemDataRole.FontRole:
            return bf()
        if role == Qt.ItemDataRole.ToolTipRole:
            return self.tooltip if gprefs['tag_browser_show_tooltips'] else None
        if role == DRAG_IMAGE_ROLE:
            self.ensure_icon()
            return self.icon_state_map[0]
        if role == COUNT_ROLE:
            return len(self.child_tags())
        return None

    def tag_data(self, role: int | EllipsisType) -> object:
        tag = self.tag
        assert tag is not None
        if tag.use_sort_as_name:
            name = tag.sort
        elif not tag.is_hierarchical:
            name = tag.original_name
        else:
            name = tag.name
        if role == Qt.ItemDataRole.DisplayRole:
            return str(name)
        if role == Qt.ItemDataRole.EditRole:
            return tag.original_name
        if role == Qt.ItemDataRole.DecorationRole:
            if not tag.state:
                self.ensure_icon()
            return self.icon_state_map[tag.state]
        if role == Qt.ItemDataRole.ToolTipRole:
            if gprefs['tag_browser_show_tooltips']:
                if self.type == self.TAG and tag.category == 'search':
                    if tag.search_expression is None:
                        return _('{} is not a saved search').format(tag.original_name)
                    return f'search:{tag.original_name}\n' + _('Search expression:') + ' ' + tag.search_expression
                tt = [self.tooltip] if self.tooltip else []
                if tag.original_categories:
                    tt.append('{}:{}'.format(','.join(tag.original_categories), tag.original_name))
                else:
                    tt.append(f'{tag.category}:{tag.original_name}')
                ar = self.average_rating
                if ar:
                    tt.append(_('Average rating for books in this category: %.1f') % ar)
                elif self.type == self.TAG:
                    if ar is not None:
                        tt.append(_('Books in this category are unrated'))
                    if tag.category != 'search':
                        tt.append(_('Number of books: %s') % self.item_count)
                    from calibre.gui2.ui import get_gui

                    db = get_gui(fail_if_absent=True).current_db.new_api
                    link = None if not db.has_link_map(tag.category) else db.get_link_map(tag.category).get(tag.original_name)  # ty: ignore[invalid-argument-type]
                    if link:
                        tt.append(_('Link: %s') % link)
                return '\n'.join(tt)
            return None
        if role == DRAG_IMAGE_ROLE:
            self.ensure_icon()
            return self.icon_state_map[0]
        if role == COUNT_ROLE:
            return self.item_count
        return None

    def dump_data(self) -> str:
        fmt = '%s [count=%s%s]'
        if self.type == self.CATEGORY:
            return fmt % (self.py_name, len(self.child_tags()), '')
        tag = self.tag
        assert tag is not None
        if tag.use_sort_as_name:
            name = tag.sort
        elif not tag.is_hierarchical:
            name = tag.original_name
        else:
            name = tag.name
        count = self.item_count
        rating = self.average_rating
        if rating:
            rating = f',rating={rating:.1f}'
        return fmt % (name, count, rating or '')

    def toggle(self, set_to: int | None = None) -> None:
        """
        set_to: None => advance the state, otherwise a value from TAG_SEARCH_STATES
        """
        tag = self.tag
        assert tag is not None
        if set_to is None:
            while True:
                tag_search_order_graph = gprefs.get('tb_search_order')
                # JSON dumps converts integer keys to strings, so do it explicitly
                tag.state = tag_search_order_graph[str(tag.state)]
                if tag.state == TAG_SEARCH_STATES['mark_plus'] or tag.state == TAG_SEARCH_STATES['mark_minus']:
                    if tag.is_searchable:
                        break
                elif tag.state == TAG_SEARCH_STATES['mark_plusplus'] or tag.state == TAG_SEARCH_STATES['mark_minusminus']:
                    if tag.is_searchable and len(self.children) and tag.is_hierarchical == '5state':
                        break
                else:
                    break
        else:
            tag.state = set_to

    def all_children(self) -> list[TagTreeItem]:
        res: list[TagTreeItem] = []

        def recurse(nodes: Iterable[TagTreeItem], res: list[TagTreeItem]) -> None:
            for t in nodes:
                res.append(t)
                recurse(t.children, res)

        recurse(self.children, res)
        return res

    def child_tags(self) -> list[TagTreeItem]:
        res: list[TagTreeItem] = []

        def recurse(nodes: Iterable[TagTreeItem], res: list[TagTreeItem], depth: int) -> None:
            if depth > 100:
                return
            for t in nodes:
                if t.type != TagTreeItem.CATEGORY:
                    res.append(t)
                recurse(t.children, res, depth + 1)

        recurse(self.children, res, 1)
        return res

    # }}}


class FL_Interval(NamedTuple):
    first_chr: str
    last_chr: str
    length: int


def rename_only_in_vl_question(parent: QWidget | None) -> bool:

    return question_dialog(
        parent,
        _('Rename in Virtual library'),
        '<p>' + _('Do you want this rename to apply only to books in the current Virtual library?') + '</p>',
        yes_text=_('Yes, apply only in VL'),
        no_text=_('No, apply in entire library'),
    )


class TagsModel(QAbstractItemModel):  # {{{
    search_item_renamed = pyqtSignal()
    tag_item_renamed = pyqtSignal()
    refresh_required = pyqtSignal()
    research_required = pyqtSignal()
    restriction_error = pyqtSignal(object)
    drag_drop_finished = pyqtSignal(object)
    user_categories_edited = pyqtSignal(object, object)
    user_category_added = pyqtSignal()
    show_error_after_event_loop_tick_signal = pyqtSignal(object, object, object)
    convert_requested = pyqtSignal(object, object)

    def __init__(self, parent: QObject | None, prefs: MutableMapping[str, Any] = gprefs) -> None:
        QAbstractItemModel.__init__(self, parent)
        self.use_position_based_index_on_next_recount = False
        self.last_build_fingerprint: tuple[object, ...] | None = None
        self.prefs = prefs
        self.node_map: dict[int, TagTreeItem] = {}
        self.category_nodes: list[TagTreeItem] = []
        self.category_custom_icons: dict[str, QIcon] = {}
        self.value_icons: ValueIcons = {}
        self.value_icon_cache: dict[str, QIcon | None] = {}
        self.icon_config_dir = os.path.join(config_dir, 'tb_icons')
        for k, v in self.prefs['tags_browser_category_icons'].items():
            icon = themed_icon_from_path(os.path.join(self.icon_config_dir, v))
            if len(icon.availableSizes()) > 0:
                self.category_custom_icons[k] = icon
        self.categories_with_ratings = ['authors', 'series', 'publisher', 'tags']
        self.icon_state_map: list[QIcon | None] = [
            None,
            QIcon.ic('plus.png'),
            QIcon.ic('plusplus.png'),
            QIcon.ic('minus.png'),
            QIcon.ic('minusminus.png'),
        ]

        self.hidden_categories: set[str] = set()
        self.search_restriction: str | None = None
        self.filter_categories_by: str | None = None
        self.collapse_model = 'disable'
        self.row_map: list[str] = []
        self.categories: OrderedDict[str, str | None] = OrderedDict()
        self.hierarchical_categories: dict[str | None, bool] = {}
        self.hierarchy_separators: dict[str, str] | None = None
        self.db: LibraryDatabase | None = None
        self.tree_is_built = False
        self.root_item = self.create_node(icon_map=self.icon_state_map)
        self._build_in_progress = False
        self.reread_collapse_model({}, rebuild=False)
        self.show_error_after_event_loop_tick_signal.connect(self.on_show_error_after_event_loop_tick, type=Qt.ConnectionType.QueuedConnection)
        self.reset_notes_and_link_maps()

    @property
    def gui_parent(self) -> QWidget | None:
        # The parent is the Tag browser view, or None when used without a GUI
        return cast('QWidget | None', QObject.parent(self))

    def rename_user_category_icon(self, old_key: str, new_key: str) -> None:
        """
        This is required for user categories because the key (lookup name) changes
        on rename. We must rename the old icon to use the new key then update
        the preferences and internal tables.
        """
        old_icon = self.prefs['tags_browser_category_icons'].get(old_key, None)
        if old_icon is not None:
            old_path = os.path.join(self.icon_config_dir, old_icon)
            _, ext = os.path.splitext(old_path)
            new_icon = escape_theme_suffix(new_key) + ext
            new_path = os.path.join(self.icon_config_dir, new_icon)
            rename_themed_icon_files(old_path, new_path)
            self.set_custom_category_icon(new_key, new_icon)
            self.set_custom_category_icon(old_key, None)

    def set_value_icon(self, key: str, value: str, file_name: str, children: bool) -> None:
        """
        Add a 'rule' for an icon for a value in the tag browser as a dict entry:
            value_icons[key] = {value: (file_name, children)}

        :param key: the lookup name for the tag browser category
        :param value: the item value in the category. If the value is
                      TEMPLATE_ICON_INDICATOR then the rule applies to all items
                      that don't have a specific rule.
        :param file_name: the name of the icon file to use for this value. If
                          this is a template rule then this is the text of the template.
        :param children: for specific (non-template) rules: if True then the rule
                         is to be used for any children of the item that don't have
                         a specific rule. If False then this rule is used only for
                         the specified item.
        """
        v = self.value_icons = self.prefs['tags_browser_value_icons']
        if key not in v:
            self.value_icons[key] = {value: (file_name, children)}
        else:
            self.value_icons[key].update({value: (file_name, children)})
        self.value_icon_cache.pop(file_name, None)
        self.prefs['tags_browser_value_icons'] = self.value_icons

    def _remove_icon_file(self, file_name: str | None) -> None:
        if file_name is not None:
            for path, err in remove_themed_icon_files(os.path.join(self.icon_config_dir, file_name)):
                print(f'Failed to remove the Tag browser icon file {path} with error: {err}', file=sys.stderr)

    def remove_value_icon(self, key: str, value: str, file_name: str | None) -> None:
        self.value_icons = self.prefs['tags_browser_value_icons']
        self.value_icons.get(key, {}).pop(value, None)
        self.prefs['tags_browser_value_icons'] = self.value_icons
        self._remove_icon_file(file_name)

    def remove_all_value_icons(self, key: str, keep_template: bool = True) -> None:
        self.value_icons = self.prefs['tags_browser_value_icons']
        values = self.value_icons.pop(key, {})
        self.value_icons[key] = {}
        template = values.pop(TEMPLATE_ICON_INDICATOR, None)
        if keep_template and template is not None:
            self.value_icons[key][TEMPLATE_ICON_INDICATOR] = template
        self.prefs['tags_browser_value_icons'] = self.value_icons
        for file_name, child in values.values():
            self._remove_icon_file(file_name)

    def set_custom_category_icon(self, key: str, path: str | None) -> None:
        d = self.prefs['tags_browser_category_icons']
        if path:
            d[key] = path
            self.category_custom_icons[key] = themed_icon_from_path(os.path.join(self.icon_config_dir, path))
        else:
            self._remove_icon_file(d.pop(key, None))
            self.category_custom_icons.pop(key, None)
        self.prefs['tags_browser_category_icons'] = d

    def reread_collapse_model(self, state_map: StateMap, rebuild: bool = True) -> None:
        if self.prefs['tags_browser_collapse_at'] == 0:
            self.collapse_model = 'disable'
        else:
            self.collapse_model = self.prefs['tags_browser_partition_method']
        if rebuild and self.tree_is_built:
            self.rebuild_node_tree(state_map)

    def set_database(self, db: LibraryDatabase, hidden_categories: set[str] | None = None, build_tree: bool = True) -> None:
        """
        Use build_tree=False to not build the tree, for example because it is
        not visible. ensure_tree_built() builds it.
        """
        self.beginResetModel()
        self.value_icons = self.prefs['tags_browser_value_icons']
        hidden_cats = db.new_api.pref('tag_browser_hidden_categories', None)
        # migrate from config to db prefs
        if hidden_cats is None:
            hidden_cats = config['tag_browser_hidden_categories']
        self.hidden_categories = set()
        # strip out any non-existent field keys
        for cat in hidden_cats:
            if cat in db.field_metadata:
                self.hidden_categories.add(cat)
        db.new_api.set_pref('tag_browser_hidden_categories', sorted(self.hidden_categories))
        if hidden_categories is not None:
            self.hidden_categories = hidden_categories

        self.db = db
        # The versions of the categories of a different library say nothing
        # about whether the current sub-trees can be used again
        self.last_category_versions: dict[str, Version | None] = {}
        if build_tree:
            self._run_rebuild()
        else:
            self._clear_tree()
        self.endResetModel()

    def reset_tag_browser(self) -> None:
        self.beginResetModel()
        self.value_icon_cache = {}
        self.value_icons = self.prefs['tags_browser_value_icons']
        db = self.db
        assert db is not None
        hidden_cats = db.new_api.pref('tag_browser_hidden_categories', {})
        self.hidden_categories = set()
        # strip out any non-existent field keys
        for cat in hidden_cats:
            if cat in db.field_metadata:
                self.hidden_categories.add(cat)
        if self.tree_is_built:
            self._run_rebuild()
        self.endResetModel()

    def _cached_notes_map(self, category: str) -> tuple[Collection[object], Mapping[str, int]]:
        if self.notes_map is None:
            self.notes_map = {}
        ans = self.notes_map.get(category)
        if ans is None:
            try:
                notes_db = self.db
                assert notes_db is not None
                self.notes_map[category] = ans = (
                    notes_db.new_api.get_all_items_that_have_notes(category),
                    notes_db.new_api.get_item_name_map(category),
                )
            except Exception:
                self.notes_map[category] = ans = (frozenset(), {})
        return ans

    def _cached_link_map(self, category: str) -> dict[str, str]:
        if self.link_map is None:
            self.link_map = {}
        ans = self.link_map.get(category)
        if ans is None:
            try:
                link_db = self.db
                assert link_db is not None
                self.link_map[category] = ans = link_db.new_api.get_link_map(category)
            except Exception:
                self.link_map[category] = ans = {}
        return ans

    def category_has_notes(self, category: str) -> bool:
        return bool(self._cached_notes_map(category)[0])

    def item_has_note(self, category: str, item_name: str) -> bool:
        notes_map, item_id_map = self._cached_notes_map(category)
        return item_id_map.get(item_name) in notes_map

    def category_has_links(self, category: str) -> bool:
        return bool(self._cached_link_map(category))

    def item_has_link(self, category: str, item_name: str) -> bool:
        return item_name in self._cached_link_map(category)

    def reset_notes_and_link_maps(self) -> None:
        self.link_map: dict[str, dict[str, str]] | None
        self.notes_map: dict[str, tuple[Collection[object], Mapping[str, int]]] | None
        self.link_map = self.notes_map = None

    def rebuild_node_tree(self, state_map: StateMap | None = None) -> None:
        if state_map is None:
            state_map = {}
        if self._build_in_progress:
            print('Tag browser build already in progress')
            traceback.print_stack()
            return
        # traceback.print_stack()
        # print()
        self._build_in_progress = True
        self.beginResetModel()
        try:
            self._run_rebuild(state_map=state_map)
        finally:
            self.endResetModel()
            self._build_in_progress = False

    def _run_rebuild(self, state_map: StateMap | None = None) -> None:
        # Take the fingerprint before building, so that a write that happens in
        # another thread while we build is not counted as already displayed
        if state_map is None:
            state_map = {}
        fingerprint = self.current_build_fingerprint()
        versions, signature = self.current_category_versions(), self.subtree_signature()
        self.reset_notes_and_link_maps()
        # The sub-tree of a category whose items cannot have changed is kept
        # instead of being built again, so only the nodes that are not part of
        # the new tree have their cycles broken
        old_node_map = self.node_map
        self.reusable_subtrees: dict[str, TagTreeItem] = self.find_reusable_subtrees(versions, signature)
        # A build that fails leaves the tree partly built, so its sub-trees
        # must not be used again. The versions are recorded only on success.
        self.last_category_versions = {}
        self.node_map = {}
        self.category_nodes = []
        self.hierarchical_categories = {}
        self.hierarchy_separators = None
        self.root_item = self.create_node(icon_map=self.icon_state_map)
        try:
            self._rebuild_node_tree(state_map=state_map)
        finally:
            self.reusable_subtrees = {}
            new_node_map = self.node_map
            for node_id, node in old_node_map.items():
                if node_id not in new_node_map:
                    node.break_cycles()
            node = None  # Clear reference to node in the current frame
            old_node_map.clear()
        self.last_build_fingerprint = fingerprint
        self.last_category_versions, self.last_subtree_signature = versions, signature
        self.tree_is_built = True

    def _clear_tree(self) -> None:
        old_node_map = self.node_map
        self.node_map = {}
        self.category_nodes = []
        self.categories = OrderedDict()
        self.row_map = []
        self.hierarchical_categories = {}
        self.hierarchy_separators = None
        self.root_item = self.create_node(icon_map=self.icon_state_map)
        for node in old_node_map.values():
            node.break_cycles()
        old_node_map.clear()
        self.reset_notes_and_link_maps()
        self.last_build_fingerprint = None
        self.tree_is_built = False

    def ensure_tree_built(self) -> None:
        """
        Build the tree if it has not been built, see set_database(). Use before
        using the tree, categories or nodes from outside the Tag browser.
        """
        if not self.tree_is_built:
            self.rebuild_node_tree()

    def current_category_versions(self) -> dict[str, Version | None]:
        db = self.db
        if db is None:
            return {}
        return db.new_api.categories_cache.versions(db.field_metadata)

    def subtree_signature(self) -> tuple[object, ...] | None:
        """Everything apart from the items themselves that changes how a category sub-tree is built"""
        db = self.db
        if db is None:
            return None
        return (
            config['sort_tags_by'],
            self.collapse_model,
            self.filter_categories_by,
            self.prefs['tags_browser_collapse_at'],
            self.prefs['tags_browser_collapse_fl_at'],
            self.prefs['tag_browser_folders_first'],
            tuple(cast('Iterable[str]', db.prefs.get('tag_browser_dont_collapse', self.prefs['tag_browser_dont_collapse'])) or ()),
            tuple(self.icon_state_map),
            tuple(sorted(db.new_api.hierarchy_separators().items())),
            bool(db.data.get_base_restriction() or db.data.get_search_restriction()),
        )

    def find_reusable_subtrees(self, versions: Mapping[str, Version | None], signature: tuple[object, ...] | None) -> dict[str, TagTreeItem]:
        """
        The category nodes of the current tree whose sub-tree can be used again,
        because neither their items nor the way they are displayed can have
        changed since it was built.
        """
        ans: dict[str, TagTreeItem] = {}
        root = getattr(self, 'root_item', None)
        if root is None or signature is None or signature != getattr(self, 'last_subtree_signature', None):
            return ans
        if self.db is not None and (self.db.data.get_base_restriction() or self.db.data.get_search_restriction()):
            # The items are restricted to the books of the Virtual library, and
            # get_categories() does not cache them, so they are not tracked
            return ans
        last = getattr(self, 'last_category_versions', None) or {}
        for node in getattr(root, 'children', ()):
            key = node.category_key
            # User categories and grouped search terms take their items from
            # other categories, saved searches and news are not categories of
            # items at all, and the rating category is modified in place
            if not key or key.startswith('@') or key in ('search', 'news', 'rating'):
                continue
            version = versions.get(key)
            if version is not None and last.get(key) == version:
                ans[key] = node
        return ans

    def reuse_subtree(self, category: TagTreeItem, old: TagTreeItem, state_map: CategoryStateMap) -> None:
        """Move the sub-tree built for a category on an earlier build to its new category node"""
        category.children = old.children
        old.children = []
        node_map = self.node_map
        stack = list(category.children)
        while stack:
            node = stack.pop()
            node_map[id(node)] = node
            node.boxed = False
            # The icon rules or the preferences for showing icons can have
            # changed, so the icon is computed again using the current ones
            node.category_custom_icons = self.category_custom_icons
            node.value_icons = self.value_icons
            node.value_icon_cache = self.value_icon_cache
            node.icon_state_map[0] = node.icon = None
            tag = node.tag
            if node.type == TagTreeItem.TAG and tag is not None:
                tag.state = state_map.get((tag.name, tag.category), 0)
            stack.extend(node.children)
        for child in category.children:
            child.parent = category

    def current_build_fingerprint(self) -> tuple[object, ...] | None:
        db = self.db
        if db is None:
            return None
        base_restriction = db.data.get_base_restriction()
        search_restriction = db.data.get_search_restriction()
        # Which books a Virtual library matches can depend on any field, so
        # when one is in use a change to any field can change the item counts
        all_fields = bool(base_restriction or search_restriction)
        return (
            db.new_api.categories_cache.fingerprint(db.field_metadata, all_fields=all_fields),
            base_restriction,
            search_restriction,
            config['sort_tags_by'],
            self.collapse_model,
            self.filter_categories_by,
        )

    def categories_unchanged_since_last_build(self) -> bool:
        """True if nothing the Tag browser displays can have changed since the tree was last built"""
        fp = self.current_build_fingerprint()
        return fp is not None and fp == self.last_build_fingerprint

    def _rebuild_node_tree(self, state_map: StateMap) -> None:
        # Note that _get_category_nodes can indirectly change the
        # user_categories dict.
        data = self._get_category_nodes(config['sort_tags_by'])
        db = self.db
        assert db is not None
        gst = db.new_api.pref('grouped_search_terms', {})

        if self.category_custom_icons.get('search_folder', None) is None:
            self.category_custom_icons['search_folder'] = QIcon.ic('folder_saved_search')
        last_category_node = None
        category_node_map: dict[str, TagTreeItem] = {}
        self.user_category_node_tree: dict[str, dict] = {}

        # We build the node tree including categories that might later not be
        # displayed because their items might be in User categories. The resulting
        # nodes will be reordered later.
        for i, key in enumerate(self.categories):
            is_gst = False
            if key.startswith('@') and key[1:] in gst:
                tt = _('The grouped search term name is "{0}"').format(key)
                is_gst = True
            elif key == 'news':
                tt = ''
            else:
                cust_desc = ''
                fm = db.field_metadata[key]
                if fm['is_custom']:
                    cust_desc = fm['display'].get('description', '')
                    if cust_desc:
                        cust_desc = '\n' + _('Description:') + ' ' + cust_desc
                tt = _('The lookup/search name is "{0}"{1}').format(key, cust_desc)

            if self.category_custom_icons.get(key, None) is None:
                self.category_custom_icons[key] = QIcon.ic(
                    category_icon_map['gst']
                    if is_gst
                    else category_icon_map.get(key, (category_icon_map['user:'] if key.startswith('@') else category_icon_map['custom:']))
                )

            if key.startswith('@'):
                path_parts = key.split('.')
                path = ''
                last_category_node = self.root_item
                tree_root = self.user_category_node_tree
                for i, p in enumerate(path_parts):
                    path += p
                    if path not in category_node_map:
                        node = self.create_node(
                            parent=last_category_node,
                            data=p[1:] if i == 0 else p,
                            is_category=True,
                            is_gst=is_gst,
                            tooltip=tt if path == key else path,
                            category_key=path,
                            icon_map=self.icon_state_map,
                        )
                        last_category_node = node
                        category_node_map[path] = node
                        self.category_nodes.append(node)
                        node.can_be_edited = (not is_gst) and (i == (len(path_parts) - 1))
                        if not is_gst:
                            node.tag.is_hierarchical = '5state'
                            tree_root[p] = {}
                            tree_root = tree_root[p]
                    else:
                        last_category_node = category_node_map[path]
                        tree_root = tree_root[p]
                    path += '.'
            else:
                node = self.create_node(
                    parent=self.root_item,
                    data=self.categories[key],
                    is_category=True,
                    is_gst=False,
                    tooltip=tt,
                    category_key=key,
                    icon_map=self.icon_state_map,
                )
                category_node_map[key] = node
                last_category_node = node
                self.category_nodes.append(node)
        self._create_node_tree(data, state_map)

    def _create_node_tree(self, data: Mapping[str, list[Tag]] | None, state_map: StateMap) -> None:
        sort_by = config['sort_tags_by']

        eval_formatter = EvalFormatter()
        intermediate_nodes: dict[tuple[str, str | None], Tag] = {}
        # ids of the Tag objects created for the intermediate components of
        # hierarchical names, that is, the ones that have no books of their own
        folder_tags = set()
        folders_first = self.prefs['tag_browser_folders_first']

        if data is None:
            print('_create_node_tree: no data!')
            traceback.print_stack()
            return

        collapse = self.prefs['tags_browser_collapse_at']
        collapse_model = self.collapse_model
        if collapse == 0:
            collapse_model = 'disable'
        elif collapse_model != 'disable':
            if sort_by == 'name':
                collapse_template = tweaks['categories_collapsed_name_template']
            elif sort_by == 'rating':
                collapse_model = 'partition'
                collapse_template = tweaks['categories_collapsed_rating_template']
            else:
                collapse_model = 'partition'
                collapse_template = tweaks['categories_collapsed_popularity_template']

        def sort_folders_first(node: TagTreeItem) -> None:
            # The sort is stable, so the chosen sort order is kept among the
            # folders and among the other items. Category nodes such as
            # partitions and sub user categories are not moved.
            node.children.sort(key=lambda c: c.type == TagTreeItem.TAG and not c.is_folder)
            for c in node.children:
                if c.children:
                    sort_folders_first(c)

        def process_one_node(category: TagTreeItem, collapse_model: str, book_rating_map: Mapping[int, int], state_map: CategoryStateMap) -> None:  # {{{
            collapse_letter = None
            key = category.category_key
            is_gst = category.is_gst
            if key not in data:
                return

            # Ensure we use the prefix for any user category. Non UCs can't have
            # a period in the key so doing the partition without an if is safe
            k = key.partition('.')[0]
            # Use old pref if new one doesn't exist
            pn_db = self.db
            assert pn_db is not None
            if k in cast('Container[str]', pn_db.prefs.get('tag_browser_dont_collapse', self.prefs['tag_browser_dont_collapse'])):
                collapse_model = 'disable'

            cat_len = len(data[key])
            if cat_len <= 0:
                return

            category_child_map: dict[tuple[str, str | None], TagTreeItem] = {}
            fm = pn_db.field_metadata[key]
            clear_rating = key not in self.categories_with_ratings and not fm['is_custom'] and fm['kind'] != 'user'
            in_uc = fm['kind'] == 'user' and not is_gst
            tt = key if in_uc else None

            if collapse_model == 'first letter':
                # Build a list of 'equal' first letters by noticing changes
                # in ICU's 'ordinal' for the first letter. In this case, the
                # first letter can actually be more than one letter long.
                fl_collapse_when = self.prefs['tags_browser_collapse_fl_at']
                fl_collapse = fl_collapse_when > 1
                intervals: list[FL_Interval] = []
                cl_list: list[str | None] = [None] * len(data[key])
                last_ordnum = 0
                last_c = ' '
                last_idx = 0
                for idx, tag in enumerate(data[key]):
                    # Deal with items that don't have sorts, such as formats
                    t = tag.sort or tag.name
                    c = icu_upper(t) if t else ' '
                    ordnum, ordlen = collation_order_for_partitioning(c)
                    if last_ordnum != ordnum:
                        if fl_collapse and idx > 0:
                            intervals.append(FL_Interval(last_c, last_c, idx - last_idx))
                            last_idx = idx
                        last_c = c[0:ordlen]
                        last_ordnum = ordnum
                    cl_list[idx] = last_c
                if fl_collapse:
                    intervals.append(FL_Interval(last_c, last_c, len(cl_list) - last_idx))
                    # Combine together first letter categories that are smaller
                    # than the specified option. We choose which item to combine
                    # by the size of the items before and after, privileging making
                    # smaller categories. Loop through the intervals doing the combine
                    # until nothing changes. Multiple iterations are required because
                    # we might need to combine categories that are already combined.
                    fl_intervals_changed = True
                    null_interval = FL_Interval('', '', 100000000)
                    while fl_intervals_changed and len(intervals) > 1:
                        fl_intervals_changed = False
                        for idx, interval in enumerate(intervals):
                            if interval.length >= fl_collapse_when:
                                continue
                            prev = next_ = null_interval
                            if idx == 0:
                                next_ = intervals[idx + 1]
                            else:
                                prev = intervals[idx - 1]
                                if idx < len(intervals) - 1:
                                    next_ = intervals[idx + 1]
                            if prev.length < next_.length:
                                intervals[idx - 1] = FL_Interval(prev.first_chr, interval.last_chr, prev.length + interval.length)
                            else:
                                intervals[idx + 1] = FL_Interval(interval.first_chr, next_.last_chr, next_.length + interval.length)
                            del intervals[idx]
                            fl_intervals_changed = True
                            break
                    # Now correct the first letter list, entering either the letter
                    # or the range for each item in the category. If we ended up
                    # with only one 'first letter' category then don't combine
                    # letters and revert to basic 'by first letter'
                    if len(intervals) > 1:
                        cur_idx = 0
                        for interval in intervals:
                            first_chr, last_chr, length = interval
                            for i in range(length):
                                if first_chr == last_chr:
                                    cl_list[cur_idx] = first_chr
                                else:
                                    cl_list[cur_idx] = f'{first_chr} - {last_chr}'
                                cur_idx += 1
            top_level_component = 'z' + data[key][0].original_name

            last_idx = -collapse
            category_is_hierarchical = self.is_key_a_hierarchical_category(key)
            key_sep = self.hierarchy_separator(key)

            for idx, tag in enumerate(data[key]):
                components = None
                if clear_rating:
                    tag.avg_rating = None
                tag.state = state_map.get((tag.name, tag.category), 0)

                if collapse_model != 'disable' and cat_len > collapse:
                    if collapse_model == 'partition':
                        # Only partition at the top level. This means that we must
                        # not do a break until the outermost component changes.
                        if idx >= last_idx + collapse and not tag.original_name.startswith(top_level_component + key_sep):
                            if cat_len > idx + collapse:
                                last = idx + collapse - 1
                            else:
                                last = cat_len - 1
                            if category_is_hierarchical:
                                ct = copy.copy(data[key][last])
                                components = hierarchy_components(ct.original_name, key_sep)
                                ct.sort = ct.name = components[0]
                                d = {'last': ct}
                                # Do the first node after the last node so that
                                # the components array contains the right values
                                # to be used later
                                ct2 = copy.copy(tag)
                                components = hierarchy_components(ct2.original_name, key_sep)
                                ct2.sort = ct2.name = components[0]
                                d['first'] = ct2
                            else:
                                d = {'first': tag}
                                # Some nodes like formats and identifiers don't
                                # have sort set. Fix that so the template will work
                                if d['first'].sort is None:
                                    d['first'].sort = tag.name
                                d['last'] = data[key][last]
                                if d['last'].sort is None:
                                    d['last'].sort = data[key][last].name

                            name = eval_formatter.safe_format(collapse_template, d, '##TAG_VIEW##', None)
                            if name.startswith('##TAG_VIEW##'):
                                # Formatter threw an exception. Don't create subnode
                                node_parent = sub_cat = category
                            else:
                                sub_cat = self.create_node(
                                    parent=category,
                                    data=name,
                                    tooltip=None,
                                    temporary=True,
                                    is_category=True,
                                    is_gst=is_gst,
                                    category_key=category.category_key,
                                    icon_map=self.icon_state_map,
                                )
                                sub_cat.tag.is_searchable = False
                                node_parent = sub_cat
                            last_idx = idx  # remember where we last partitioned
                        else:
                            node_parent = sub_cat
                    else:  # by 'first letter'
                        cl = cl_list[idx]
                        if cl != collapse_letter:
                            collapse_letter = cl
                            sub_cat = self.create_node(
                                parent=category,
                                data=collapse_letter,
                                is_category=True,
                                is_gst=is_gst,
                                tooltip=None,
                                temporary=True,
                                category_key=category.category_key,
                                icon_map=self.icon_state_map,
                            )
                        node_parent = sub_cat
                else:
                    node_parent = category

                # category display order is important here. The following works
                # only if all the non-User categories are displayed before the
                # User categories
                # Items in User categories use the separator of the category
                # they come from
                tag_sep = key_sep if tag.category == key else self.hierarchy_separator(tag.category)
                if category_is_hierarchical or tag.is_hierarchical:
                    components = hierarchy_components(tag.original_name, tag_sep)
                else:
                    components = [tag.original_name]

                if (not tag.is_hierarchical) and (
                    in_uc or (fm['is_custom'] and fm['display'].get('is_names', False)) or not category_is_hierarchical or len(components) == 1
                ):
                    n = self.create_node(parent=node_parent, data=tag, tooltip=tt, is_gst=is_gst, icon_map=self.icon_state_map)
                    category_child_map[tag.name, tag.category] = n
                    if category_is_hierarchical:
                        # This item can be the parent of the following ones
                        top_level_component = components[0]
                else:
                    child_key = key if is_gst else tag.category
                    for i, comp in enumerate(components):
                        if i == 0:
                            child_map = category_child_map
                            top_level_component = comp
                        else:
                            child_map = {(t.tag.name, key if is_gst else t.tag.category): t for t in node_parent.children if t.type != TagTreeItem.CATEGORY}
                        if (comp, child_key) in child_map:
                            node_parent = child_map[(comp, child_key)]
                            t = node_parent.tag
                            if i == len(components) - 1:
                                # An item with books of its own was merged
                                # into an intermediate node
                                folder_tags.discard(id(t))
                                node_parent.is_folder = False
                            t.is_hierarchical = '5state' if tag.category != 'search' else '3state'
                            if tag.id_set is not None and t.id_set is not None:
                                t.id_set = t.id_set | tag.id_set
                            intermediate_nodes[t.original_name, child_key] = t
                        else:
                            if i < len(components) - 1:
                                original_name = tag_sep.join(components[: i + 1])
                                t = intermediate_nodes.get((original_name, child_key))
                                if t is None:
                                    t = copy.copy(tag)
                                    t.original_name = original_name
                                    t.count = 0
                                    if key != 'search':
                                        # This 'manufactured' intermediate node can
                                        # be searched, but cannot be edited.
                                        t.is_editable = False
                                    else:
                                        t.is_searchable = t.is_editable = False
                                        t.search_expression = None
                                    intermediate_nodes[original_name, child_key] = t
                                    folder_tags.add(id(t))
                            else:
                                t = tag
                                if not in_uc:
                                    t.original_name = t.name
                                intermediate_nodes[t.original_name, child_key] = t
                            t.is_hierarchical = '5state' if t.category != 'search' else '3state'
                            t.name = comp
                            node_parent = self.create_node(parent=node_parent, data=t, is_gst=is_gst, tooltip=tt, icon_map=self.icon_state_map)
                            if id(t) in folder_tags:
                                node_parent.is_folder = True
                            child_map[(comp, child_key)] = node_parent

                        # Correct the average rating for the node
                        total = count = 0
                        for book_id in t.id_set:
                            rating = book_rating_map.get(book_id, 0)
                            if rating:
                                total += rating / 2.0
                                count += 1
                        node_parent.cached_average_rating = float(total) / count if total and count else 0
            if folders_first:
                sort_folders_first(category)
            return

        # }}}

        # Build the entire node tree. Note that category_nodes is in field
        # metadata order so the User categories will be at the end
        cnt_db = self.db
        assert cnt_db is not None
        with cnt_db.new_api.safe_read_lock:  # needed as we read from book_value_map
            for category in self.category_nodes:
                old = self.reusable_subtrees.pop(category.category_key, None)
                if old is not None:
                    self.reuse_subtree(category, old, state_map.get(category.category_key, {}))
                    continue
                process_one_node(
                    category,
                    collapse_model,
                    cnt_db.new_api.fields['rating'].book_value_map,
                    state_map.get(category.category_key, {}),
                )

        # Fix up the node tree, reordering as needed and deleting undisplayed
        # nodes. First, remove empty user category subnodes if needed. This is a
        # recursive process because the hierarchical categories were combined
        # together in process_one_node (above), which also computes the child
        # count.
        if self.prefs['tag_browser_hide_empty_categories']:

            def process_uc_children(parent: TagTreeItem, depth: int) -> None:
                new_children = []
                for node in parent.children:
                    if node.type == TagTreeItem.CATEGORY:
                        # I could De Morgan's this but I think it is more
                        # understandable this way
                        if node.category_key.startswith('@') and len(node.children) == 0:
                            pass
                        else:
                            new_children.append(node)
                            process_uc_children(node, depth + 1)
                    else:
                        new_children.append(node)
                parent.children = new_children

            for node in self.root_item.children:
                if node.category_key.startswith('@'):
                    process_uc_children(node, 1)

        # Now check the standard categories and root-level user categories,
        # removing any hidden categories and if needed, empty categories
        new_children = []
        for node in self.root_item.children:
            if self.prefs['tag_browser_hide_empty_categories'] and len(node.child_tags()) == 0:
                continue
            key = node.category_key
            if key in self.row_map:
                if self.hidden_categories:
                    if key in self.hidden_categories:
                        continue
                    found = False
                    for cat in self.hidden_categories:
                        if cat.startswith('@') and key.startswith(cat + '.'):
                            found = True
                    if found:
                        continue
                new_children.append(node)
        self.root_item.children = new_children
        self.root_item.children.sort(key=lambda x: self.row_map.index(x.category_key))
        if self.set_in_tag_browser():
            self.research_required.emit()

    def set_in_tag_browser(self) -> bool:
        # If the filter isn't set then don't build the list, improving
        # performance significantly for large libraries or libraries with lots
        # of categories. This means that in_tag_browser:true with no filter will
        # return all books. This is incorrect in the rare case where the
        # category list in the tag browser doesn't contain a category like
        # authors that by definition matches all books because all books have an
        # author. If really needed the user can work around this 'error' by
        # clicking on the categories of interest with the connector set to 'or'.
        if self.filter_categories_by:
            id_set: set[int] | None = set()
            for x in (a for a in self.root_item.children if a.category_key != 'search' and not a.is_gst):
                for t in x.child_tags():
                    id_set |= t.tag.id_set
        else:
            id_set = None
        sitb_db = self.db
        assert sitb_db is not None
        changed = sitb_db.data.get_in_tag_browser() != id_set
        sitb_db.data.set_in_tag_browser(id_set)
        return changed

    def is_in_user_category(self, index: QModelIndex) -> bool:
        if not index.isValid():
            return False
        p = self.get_node(index)
        while p.type != TagTreeItem.CATEGORY:
            p_parent = p.parent
            assert p_parent is not None
            p = p_parent
        category = p.tag.category
        assert category is not None
        return category.startswith('@')

    def is_key_a_hierarchical_category(self, key: str | None) -> bool:
        result = self.hierarchical_categories.get(key)
        if result is None:
            khc_db = self.db
            assert khc_db is not None
            result = not (
                key in ['authors', 'publisher', 'news', 'formats', 'rating']
                or key not in khc_db.new_api.pref('categories_using_hierarchy', [])
                or config['sort_tags_by'] != 'name'
            )
            self.hierarchical_categories[key] = result
        return result

    def hierarchy_separator(self, key: str | None) -> str:
        "The separator between the levels of the items in the category key"
        seps = self.hierarchy_separators
        if seps is None:
            hs_db = self.db
            assert hs_db is not None
            seps = self.hierarchy_separators = hs_db.new_api.hierarchy_separators()
        return seps.get(key or '', DEFAULT_HIERARCHY_SEPARATOR)

    def is_index_on_a_hierarchical_category(self, index: QModelIndex) -> bool:
        if not index.isValid():
            return False
        p = self.get_node(index)
        return self.is_key_a_hierarchical_category(p.tag.category)

    # Drag'n Drop {{{
    def mimeTypes(self) -> list[str]:
        return ['application/calibre+from_library', 'application/calibre+from_tag_browser']

    def mimeData(self, indexes: Iterable[QModelIndex]) -> QMimeData:
        data: list[tuple[object, ...] | None] = []
        for idx in indexes:
            if idx.isValid():
                # get some useful serializable data
                node = self.get_node(idx)
                path = self.path_for_index(idx)
                if node.type == TagTreeItem.CATEGORY:
                    d = (node.type, node.py_name, node.category_key)
                else:
                    t = node.tag
                    p = node
                    while p.type != TagTreeItem.CATEGORY:
                        p_parent = p.parent
                        assert p_parent is not None
                        p = p_parent
                    d = (node.type, p.category_key, p.is_gst, t.original_name, t.category, path)
                data.append(d)
            else:
                data.append(None)
        raw = bytearray(json_dumps(data))
        ans = QMimeData()
        ans.setData('application/calibre+from_tag_browser', raw)
        return ans

    def dropMimeData(self, data: QMimeData | None, action: Qt.DropAction, row: int, column: int, parent: QModelIndex) -> bool:
        assert data is not None
        fmts = {str(x) for x in data.formats()}
        if not fmts.intersection(set(self.mimeTypes())):
            return False
        if 'application/calibre+from_library' in fmts:
            if action != Qt.DropAction.CopyAction:
                return False
            return self.do_drop_from_library(cast('LibraryMimeData', data), action, row, column, parent)
        elif 'application/calibre+from_tag_browser' in fmts:
            return self.do_drop_from_tag_browser(data, action, row, column, parent)
        return False

    def do_drop_from_tag_browser(self, md: QMimeData, action: Qt.DropAction, row: int, column: int, parent: QModelIndex) -> bool:
        if not parent.isValid():
            return False
        dest = self.get_node(parent)
        if not md.hasFormat('application/calibre+from_tag_browser'):
            return False
        data = bytes(md.data('application/calibre+from_tag_browser'))
        src = json_loads(data)
        if len(src) == 1:
            # Check to see if this is a hierarchical rename
            s = src[0]
            # This check works for both hierarchical and user categories.
            # We can drag only tag items.
            if s[0] != TagTreeItem.TAG:
                return False
            src_index = self.index_for_path(s[5])
            if src_index == parent:
                # dropped on itself
                return False
            src_item = self.get_node(src_index)
            dest_item = parent.data(Qt.ItemDataRole.UserRole)
            # Here we do the real work. If src is a tag, src == dest, and src
            # is hierarchical then we can do a rename.
            if (
                src_item.type == TagTreeItem.TAG
                and src_item.tag.category == dest_item.tag.category
                and self.is_key_a_hierarchical_category(src_item.tag.category)
            ):
                key = s[1]
                # work out the part of the source name to use in the rename
                # It isn't necessarily a simple name but might be the remaining
                # levels of the hierarchy
                sep = self.hierarchy_separator(src_item.tag.category)
                part = src_item.tag.original_name.rpartition(sep)
                src_simple_name = part[2]
                # work out the new prefix, the destination node name
                if dest.type == TagTreeItem.TAG:
                    new_name = dest_item.tag.original_name + sep + src_simple_name
                else:
                    new_name = src_simple_name
                if self.get_in_vl():
                    src_item.use_vl = rename_only_in_vl_question(self.gui_parent)
                else:
                    src_item.use_vl = False
                self.rename_item(src_item, key, new_name)
                return True
        # Should be working with a user category
        if dest.type != TagTreeItem.CATEGORY:
            return False
        return self.move_or_copy_item_to_user_category(src, dest, action)

    def move_or_copy_item_to_user_category(self, src: Iterable[DraggedItem], dest: TagTreeItem, action: Qt.DropAction) -> bool:
        """
        src is a list of tuples representing items to copy. The tuple is
        (type, containing category key, category key is global search term,
         full name, category key, path to node)
        The type must be TagTreeItem.TAG
        dest is the TagTreeItem node to receive the items
        action is Qt.DropAction.CopyAction or Qt.DropAction.MoveAction
        """

        def process_source_node(user_cats: UserCategories, src_parent: str, src_parent_is_gst: bool, is_uc: bool, dest_key: str, idx: TagTreeItem) -> bool:
            """
            Copy/move an item and all its children to the destination
            """
            copied = False
            src_name = idx.tag.original_name
            src_cat = idx.tag.category
            # delete the item if the source is a User category and action is move
            if is_uc and not src_parent_is_gst and src_parent in user_cats and action == Qt.DropAction.MoveAction:
                new_cat: list[Sequence[object]] = []
                for tup in user_cats[src_parent]:
                    if src_name == tup[0] and src_cat == tup[1]:
                        continue
                    new_cat.append(list(tup))
                user_cats[src_parent] = new_cat
            else:
                copied = True

            # Now add the item to the destination User category
            add_it = True
            if not is_uc and src_cat == 'news':
                src_cat = 'tags'
            for tup in user_cats[dest_key]:
                if src_name == tup[0] and src_cat == tup[1]:
                    add_it = False
            if add_it:
                user_cats[dest_key].append([src_name, src_cat, 0])

            for c in idx.children:
                copied = process_source_node(user_cats, src_parent, src_parent_is_gst, is_uc, dest_key, c)
            return copied

        mouc_db = self.db
        assert mouc_db is not None
        user_cats: UserCategories = mouc_db.new_api.pref('user_categories', {})
        path = None
        for s in src:
            src_parent, src_parent_is_gst = s[1:3]
            path = s[5]

            if src_parent.startswith('@'):
                is_uc = True
                src_parent = src_parent[1:]
            else:
                is_uc = False
            dest_key = dest.category_key[1:]

            if dest_key not in user_cats:
                continue

            idx = self.index_for_path(path)
            if idx.isValid():
                process_source_node(user_cats, src_parent, src_parent_is_gst, is_uc, dest_key, self.get_node(idx))

        mouc_db.new_api.set_pref('user_categories', user_cats)
        self.refresh_required.emit()
        self.user_category_added.emit()
        return True

    def do_drop_from_library(self, md: LibraryMimeData, action: Qt.DropAction, row: int, column: int, parent: QModelIndex) -> bool:
        idx = parent
        if idx.isValid():
            node = self.data(idx, Qt.ItemDataRole.UserRole)
            assert isinstance(node, TagTreeItem)
            ddfl_db = self.db
            assert ddfl_db is not None
            if node.type == TagTreeItem.TAG:
                fm = ddfl_db.metadata_for_field(node.tag.category)
                assert fm is not None
                if node.tag.category in (
                    'tags',
                    'series',
                    'authors',
                    'rating',
                    'publisher',
                    'languages',
                    'formats',
                ) or (
                    fm['is_custom']
                    and (
                        fm['datatype'] in ['text', 'rating', 'series', 'enumeration']
                        or (fm['datatype'] == 'composite' and fm['display'].get('make_category', False))
                    )
                ):
                    mime = 'application/calibre+from_library'
                    ids = list(map(int, md.data(mime).data().split()))
                    self.handle_drop(node, ids)
                    return True
            elif node.type == TagTreeItem.CATEGORY:
                fm_dest = ddfl_db.metadata_for_field(node.category_key)
                assert fm_dest is not None
                if fm_dest['kind'] == 'user':
                    fm_src = ddfl_db.metadata_for_field(md.column_name)
                    assert fm_src is not None
                    if md.column_name in ['authors', 'publisher', 'series'] or (
                        (fm_src['is_custom'] and (fm_src['datatype'] in ['series', 'text', 'enumeration'] and not fm_src['is_multiple']))
                        or (fm_src['datatype'] == 'composite' and fm_src['display'].get('make_category', False))
                    ):
                        mime = 'application/calibre+from_library'
                        ids = list(map(int, md.data(mime).data().split()))
                        self.handle_user_category_drop(node, ids, md.column_name)
                        return True
        return False

    def handle_user_category_drop(self, on_node: TagTreeItem, ids: Iterable[int], column: str) -> None:
        hucd_db = self.db
        assert hucd_db is not None
        categories = hucd_db.new_api.pref('user_categories', {})
        cat_contents = categories.get(on_node.category_key[1:], None)
        if cat_contents is None:
            return
        cat_contents = {(v, c) for v, c, ign in cat_contents}

        fm_src = hucd_db.metadata_for_field(column)
        assert fm_src is not None
        label = fm_src['label']

        for id in ids:
            if not fm_src['is_custom']:
                if label == 'authors':
                    value = hucd_db.authors(id, index_is_id=True)
                    value = [v.replace('|', ',') for v in value.split(',')]
                elif label == 'publisher':
                    value = hucd_db.publisher(id, index_is_id=True)
                elif label == 'series':
                    value = hucd_db.series(id, index_is_id=True)
            elif fm_src['datatype'] != 'composite':
                value = hucd_db.get_custom(id, label=label, index_is_id=True)
            else:
                value = hucd_db.get_property(id, loc=fm_src['rec_index'], index_is_id=True)
            if value:
                if not isinstance(value, list):
                    value = [value]
                cat_contents |= {(v, column) for v in value}

        categories[on_node.category_key[1:]] = [[v, c, 0] for v, c in cat_contents]
        hucd_db.new_api.set_pref('user_categories', categories)
        self.refresh_required.emit()
        self.user_category_added.emit()

    def handle_drop_on_format(self, fmt: str, book_ids: list[int]) -> None:
        self.convert_requested.emit(book_ids, fmt)

    def handle_drop(self, on_node: TagTreeItem, ids: list[int]) -> None:
        # print('Dropped ids:', ids, on_node.tag)
        key = on_node.tag.category
        assert key is not None
        if key == 'formats':
            self.handle_drop_on_format(on_node.tag.name, ids)
            return
        if key == 'authors' and len(ids) >= 5:
            if not confirm(
                '<p>' + _('Changing the authors for several books can take a while. Are you sure?') + '</p>',
                'tag_browser_drop_authors',
                self.gui_parent,
            ):
                return
        elif len(ids) > 15:
            if not confirm(
                '<p>' + _('Changing the metadata for that many books can take a while. Are you sure?') + '</p>',
                'tag_browser_many_changes',
                self.gui_parent,
            ):
                return

        hd_db = self.db
        assert hd_db is not None
        fm = hd_db.metadata_for_field(key)
        assert fm is not None
        is_multiple = fm['is_multiple']
        val = on_node.tag.original_name
        for id in ids:
            mi = hd_db.get_metadata(id, index_is_id=True)

            # Prepare to ignore the author, unless it is changed. Title is
            # always ignored -- see the call to set_metadata
            set_authors = False

            # Author_sort cannot change explicitly. Changing the author might
            # change it.
            mi.author_sort = None  # Never will change by itself.  # ty: ignore[invalid-assignment]

            if key == 'authors':
                mi.authors = [val]
                set_authors = True
            elif fm['datatype'] == 'rating':
                mi.set(key, len(val) * 2)
            elif fm['datatype'] == 'series':
                series_index = hd_db.new_api.get_next_series_num_for(val, field=key)
                if fm['is_custom']:
                    mi.set(key, val, extra=series_index)
                else:
                    mi.series, mi.series_index = val, series_index
            elif is_multiple:
                new_val = mi.get(key, [])
                assert isinstance(new_val, list)
                if val in new_val:
                    # Fortunately, only one field can change, so the continue
                    # won't break anything
                    continue
                new_val.append(val)
                mi.set(key, new_val)
            else:
                mi.set(key, val)
            hd_db.set_metadata(id, mi, set_title=False, set_authors=set_authors, commit=False)
        hd_db.commit()
        self.drag_drop_finished.emit(ids)

    # }}}

    def get_in_vl(self) -> str:
        giv_db = self.db
        assert giv_db is not None
        return giv_db.data.get_base_restriction() or giv_db.data.get_search_restriction()

    def get_book_ids_to_use(self) -> list[int] | None:
        gbitu_db = self.db
        assert gbitu_db is not None
        if gbitu_db.data.get_base_restriction() or gbitu_db.data.get_search_restriction():
            return gbitu_db.search('', return_matches=True, sort_results=False)
        return None

    def get_ordered_categories(self, use_defaults: bool = False, pref_data_override: Iterable[Sequence[object]] | None = None) -> list[str]:
        if use_defaults:
            tbo = []
        elif pref_data_override:
            tbo = [k for k, _ in pref_data_override]
        else:
            goc_db = self.db
            assert goc_db is not None
            tbo = goc_db.new_api.pref('tag_browser_category_order', [])
        # The first item of each entry of pref_data_override is a category key
        return category_display_order(cast('list[str]', tbo), list(self.categories.keys()))

    def _get_category_nodes(self, sort: str) -> OrderedDict[str, list[Tag]]:
        """
        Called by __init__. Do not directly call this method.
        """
        self.row_map = []
        self.categories = OrderedDict()

        gcn_db = self.db
        assert gcn_db is not None
        # We need to pass this to get_categories so it can adjust how it sorts
        # the values. The "first_letter_sort" argument is the default. It is
        # changed to False by get_categories() if the category is not collapsed
        uncollapsed_categories = cast('Container[str]', gcn_db.prefs.get('tag_browser_dont_collapse', self.prefs['tag_browser_dont_collapse']))

        # Get the categories
        try:
            # We must disable the in_tag_browser ids because we want all the
            # categories that will be filtered later. They might be restricted
            # by a VL or extra restriction.
            old_in_tb = gcn_db.data.get_in_tag_browser()
            gcn_db.data.set_in_tag_browser(None)
            data = gcn_db.new_api.get_categories(
                sort=sort,
                book_ids=self.get_book_ids_to_use(),
                first_letter_sort=(self.collapse_model == 'first letter'),
                uncollapsed_categories=uncollapsed_categories,
            )
            gcn_db.data.set_in_tag_browser(old_in_tb)
        except Exception as e:
            traceback.print_exc()
            data = gcn_db.new_api.get_categories(
                sort=sort,
                first_letter_sort=(self.collapse_model == 'first letter'),
                uncollapsed_categories=uncollapsed_categories,
            )
            self.restriction_error.emit(str(e))

        if self.filter_categories_by:
            if self.filter_categories_by.startswith('='):
                use_exact_match = True
                filter_by = self.filter_categories_by[1:]
            else:
                use_exact_match = False
                filter_by = self.filter_categories_by

            if prefs['use_primary_find_in_search']:

                def final_equals(x: str, y: str) -> bool:
                    return primary_strcmp(x, y) == 0

                def final_contains(x: str, y: str) -> bool:
                    return primary_contains(x, y)

            else:

                def final_equals(x: str, y: str) -> bool:
                    return strcmp(x, y) == 0

                def final_contains(filt: str, txt: str) -> bool:
                    return contains(filt, icu_lower(txt))

            for category in data.keys():
                if use_exact_match:
                    data[category] = [t for t in data[category] if final_equals(t.name, filter_by)]
                else:
                    data[category] = [t for t in data[category] if final_contains(filter_by, t.name)]

        # Build a dict of the keys that have data.
        # Always add user categories so that the constructed hierarchy works.
        # This means that empty categories will be displayed unless the 'hide
        # empty categories' box is checked.
        tb_categories = gcn_db.field_metadata
        for category in tb_categories:
            if category in data or category.startswith('@'):
                self.categories[category] = tb_categories[category]['name']

        # Now build the list of fields in display order. A lot of this is to
        # maintain compatibility with the tweaks.
        order_pref = gcn_db.new_api.pref('tag_browser_category_order', None)
        if order_pref is not None:
            # Keys are in order
            self.row_map = self.get_ordered_categories()
        else:
            order = tweaks.get('tag_browser_category_default_sort', 'default')
            self.row_map = list(self.categories.keys())
            if order not in ('default', 'display_name', 'lookup_name'):
                print('Tweak tag_browser_category_default_sort is not valid. Ignored')
                order = 'default'
            if order != 'default':

                def key_func(val: str) -> str:
                    if order == 'display_name':
                        name = gcn_db.field_metadata[val]['name']
                        assert name is not None
                        return icu_lower(name)
                    return icu_lower(val[1:] if val.startswith(('#', '@')) else val)

                direction = tweaks.get('tag_browser_category_default_sort_direction', 'ascending')
                if direction not in ('ascending', 'descending'):
                    print('Tweak tag_browser_category_default_sort_direction is not valid. Ignored')
                    direction = 'ascending'
                self.row_map.sort(key=key_func, reverse=direction == 'descending')
                try:
                    order = tweaks.get('tag_browser_category_order', {'*': 1})
                    if not isinstance(order, dict):
                        raise TypeError()
                except Exception:
                    print('Tweak tag_browser_category_order is not valid. Ignored')
                    order = {'*': 1000}
                defvalue = order.get('*', 1000)
                self.row_map.sort(key=lambda x: order.get(x, defvalue))
            # Migrate the tweak to the new pref. First, make sure the order is valid
            self.row_map = self.get_ordered_categories(pref_data_override=[[k, None] for k in self.row_map])
            gcn_db.new_api.set_pref('tag_browser_category_order', self.row_map)
        return data

    def set_categories_filter(self, txt: str | None) -> None:
        if txt:
            self.filter_categories_by = icu_lower(txt)
        else:
            self.filter_categories_by = None

    def get_categories_filter(self) -> str | None:
        return self.filter_categories_by

    def refresh(self, data: object = None) -> bool:
        """
        Here to trap usages of refresh in the old architecture. Can eventually
        be removed.
        """
        print('TagsModel: refresh called!')
        traceback.print_stack()
        return False

    def create_node(self, **kwargs: Unpack[TagTreeItemKwargs]) -> TagTreeItem:
        # Nodes are always created using keyword arguments, see TagTreeItem
        node = TagTreeItem(**kwargs)
        self.node_map[id(node)] = node
        node.category_custom_icons = self.category_custom_icons
        node.value_icons = self.value_icons
        node.value_icon_cache = self.value_icon_cache
        node.icon_config_dir = self.icon_config_dir
        return node

    def get_node(self, idx: QModelIndex) -> TagTreeItem:
        ans = self.node_map.get(idx.internalId(), self.root_item)
        return ans

    def createIndex(self, row: int, column: int, object: object = None) -> QModelIndex:
        idx = QAbstractItemModel.createIndex(self, row, column, id(object))
        return idx

    def category_row_map(self) -> dict[str, int]:
        return {category.category_key: row for row, category in enumerate(self.root_item.children)}

    def index_for_category(self, name: str) -> QModelIndex | None:
        for row, category in enumerate(self.root_item.children):
            if category.category_key == name:
                return self.index(row, 0, QModelIndex())

    def columnCount(self, parent: QModelIndex | EllipsisType = ...) -> int:
        return 1

    def data(self, index: QModelIndex, role: int | EllipsisType = ...) -> object:
        if not index.isValid():
            return None
        item = self.get_node(index)
        return item.data(role)

    def setData(self, index: QModelIndex, value: object, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if not index.isValid():
            return False
        # set up to reposition at the same item. We can do this except if
        # working with the last item and that item is deleted, in which case
        # we position at the parent label
        val = str(value or '').strip()

        def blank_error() -> bool:
            return self.show_error_after_event_loop_tick(_('Item is blank'), _('An item cannot be set to nothing. Delete it instead.'))

        if not val:
            return blank_error()
        item = self.get_node(index)
        sd_db = self.db
        assert sd_db is not None
        if item.type == TagTreeItem.CATEGORY and item.category_key.startswith('@'):
            if val.find('.') >= 0:
                return self.show_error_after_event_loop_tick(_('Rename User category'), _('You cannot use periods in the name when renaming User categories'))

            user_cats = sd_db.new_api.pref('user_categories', {})
            user_cat_keys_lower = [icu_lower(k) for k in user_cats]
            ckey = item.category_key[1:]
            ckey_lower = icu_lower(ckey)
            dotpos = ckey.rfind('.')
            if dotpos < 0:
                nkey = val
            else:
                nkey = ckey[: dotpos + 1] + val
            nkey_lower = icu_lower(nkey)

            if ckey == nkey:
                self.use_position_based_index_on_next_recount = True
                return True

            for c in sorted(user_cats.keys(), key=sort_key):
                if icu_lower(c).startswith(ckey_lower):
                    if len(c) == len(ckey):
                        if strcmp(ckey, nkey) != 0 and nkey_lower in user_cat_keys_lower:
                            return self.show_error_after_event_loop_tick(_('Rename User category'), _('The name %s is already used') % nkey)
                        user_cats[nkey] = user_cats[ckey]
                        self.rename_user_category_icon('@' + c, '@' + nkey)
                        del user_cats[ckey]
                    elif c[len(ckey)] == '.':
                        rest = c[len(ckey) :]
                        if strcmp(ckey, nkey) != 0 and icu_lower(nkey + rest) in user_cat_keys_lower:
                            return self.show_error_after_event_loop_tick(_('Rename User category'), _('The name %s is already used') % (nkey + rest))
                        user_cats[nkey + rest] = user_cats[ckey + rest]
                        self.rename_user_category_icon('@' + ckey + rest, '@' + nkey + rest)
                        del user_cats[ckey + rest]
            self.user_categories_edited.emit(user_cats, nkey)  # Does a refresh
            self.use_position_based_index_on_next_recount = True
            return True

        key = item.tag.category
        # make certain we know about the item's category
        if key not in sd_db.field_metadata:
            return False
        assert key is not None
        if key != 'search' and not split_item_name(val, sd_db.field_metadata[key]['is_multiple']):
            return blank_error()
        if key == 'authors':
            if val.find('&') >= 0:
                return self.show_error_after_event_loop_tick(_('Invalid author name'), _('Author names cannot contain & characters.'))
                return False
        if key == 'search':
            if val == str(item.data(role) or ''):
                return True
            if val in sd_db.saved_search_names():
                return self.show_error_after_event_loop_tick(_('Duplicate search name'), _('The saved search name %s is already used.') % val)
            if '"' in val:
                return self.show_error_after_event_loop_tick(_('Invalid search name'), _('Saved search names cannot contain " (quote) characters.'))
            self.use_position_based_index_on_next_recount = True
            sd_db.saved_search_rename(str(item.data(role) or ''), val)
            item.tag.name = val
            self.search_item_renamed.emit()  # Does a refresh
        else:
            self.rename_item(item, key, val)
        return True

    def show_error_after_event_loop_tick(self, title: str, msg: str, det_msg: str = '') -> bool:
        self.show_error_after_event_loop_tick_signal.emit(title, msg, det_msg)
        return False

    def on_show_error_after_event_loop_tick(self, title: str, msg: str, details: str) -> None:
        error_dialog(self.gui_parent, title, msg, det_msg=details, show=True)

    def rename_item(self, item: TagTreeItem, key: str, to_what: str) -> None:
        def do_one_item(lookup_key: str, an_item: TagTreeItem, original_name: str, new_name: str, restrict_to_books: list[int] | None) -> None:
            self.use_position_based_index_on_next_recount = True
            doi_db = self.db
            assert doi_db is not None
            item_id, item_category = an_item.tag.id, an_item.tag.category
            assert isinstance(item_id, int) and item_category is not None
            doi_db.new_api.rename_items(lookup_key, {item_id: new_name}, restrict_to_book_ids=restrict_to_books)
            self.tag_item_renamed.emit()
            val_icon_data = self.value_icons.get(item_category, {}).get(an_item.tag.original_name)
            if val_icon_data:
                # There is an icon for the old value. Rename it
                self.value_icons[item_category].pop(an_item.tag.original_name, None)
                self.value_icons[item_category][new_name] = val_icon_data
            an_item.tag.name = new_name
            an_item.tag.state = TAG_SEARCH_STATES['clear']
            self.use_position_based_index_on_next_recount = True
            self.add_renamed_item_to_user_categories(lookup_key, original_name, new_name)

        children = item.all_children()
        restrict_to_book_ids = self.get_book_ids_to_use() if item.use_vl else None
        if item.tag.is_editable and len(children) == 0:
            # Leaf node, just do it.
            do_one_item(key, item, item.tag.original_name, to_what, restrict_to_book_ids)
        else:
            # Middle node of a hierarchy
            search_name = item.tag.original_name
            # Clear any search icons on the original tag
            item_parent = item.parent
            assert item_parent is not None
            if item_parent.type == TagTreeItem.TAG:
                item_parent.tag.state = TAG_SEARCH_STATES['clear']
            # It might also be a leaf
            if item.tag.is_editable:
                do_one_item(key, item, item.tag.original_name, to_what, restrict_to_book_ids)
            # Now do the children
            for child_item in children:
                from calibre.utils.icu import startswith

                if child_item.tag.is_editable and startswith(child_item.tag.original_name, search_name):
                    new_name = to_what + child_item.tag.original_name[len(search_name) :]
                    do_one_item(key, child_item, child_item.tag.original_name, new_name, restrict_to_book_ids)
        self.clean_items_from_user_categories()
        self.refresh_required.emit()

    def rename_item_in_all_user_categories(self, item_name: str, item_category: str, new_name: str) -> None:
        """
        Search all User categories for items named item_name with category
        item_category and rename them to new_name. The caller must arrange to
        redisplay the tree as appropriate.
        """
        riauc_db = self.db
        assert riauc_db is not None
        user_cats = riauc_db.new_api.pref('user_categories', {})
        for k in user_cats.keys():
            ucat = {n: c for n, c, _ in user_cats[k]}
            # Check if the new name with the same category already exists. If
            # so, remove the old name because it would be a duplicate. This can
            # happen if two items in the item_category were renamed to the same
            # name.
            if ucat.get(new_name) == item_category:
                if ucat.pop(item_name, None) is not None:
                    # Only update the user_cats when something changes
                    user_cats[k] = [(n, c, 0) for n, c in ucat.items()]
            elif ucat.get(item_name) == item_category:
                # If the old name/item_category exists, rename it to the new
                # name using del/add
                del ucat[item_name]
                ucat[new_name] = item_category
                user_cats[k] = [(n, c, 0) for n, c in ucat.items()]
        riauc_db.new_api.set_pref('user_categories', user_cats)

    def delete_item_from_all_user_categories(self, item_name: str, item_category: str) -> None:
        """
        Search all User categories for items named item_name with category
        item_category and delete them. The caller must arrange to redisplay the
        tree as appropriate.
        """
        difauc_db = self.db
        assert difauc_db is not None
        user_cats = difauc_db.new_api.pref('user_categories', {})
        for cat in user_cats.keys():
            self.delete_item_from_user_category(cat, item_name, item_category, user_categories=user_cats)
        difauc_db.new_api.set_pref('user_categories', user_cats)

    def delete_item_from_user_category(self, category: str, item_name: str, item_category: str, user_categories: UserCategories | None = None) -> None:
        if user_categories is not None:
            user_cats = user_categories
        else:
            difuc_db = self.db
            assert difuc_db is not None
            user_cats = difuc_db.new_api.pref('user_categories', {})
        new_contents = []
        for tup in user_cats[category]:
            if tup[0] != item_name or tup[1] != item_category:
                new_contents.append(tup)
        user_cats[category] = new_contents
        if user_categories is None:
            difuc_db = self.db
            assert difuc_db is not None
            difuc_db.new_api.set_pref('user_categories', user_cats)

    def add_renamed_item_to_user_categories(self, lookup_key: str, original_name: str, new_name: str) -> None:
        """
        Add new_name to any user category that contains original name if new_name
        isn't already there. The original name isn't deleted. This is the first
        step when renaming user categories that might be in virtual libraries
        because when finished both names may still exist. You should call
        clean_items_from_user_categories() when done to remove any keys that no
        longer exist from all user categories. The caller must arrange to
        redisplay the tree as appropriate.
        """
        ariauc_db = self.db
        assert ariauc_db is not None
        user_cats = ariauc_db.new_api.pref('user_categories', {})
        for cat in user_cats.keys():
            found_original = False
            found_new = False
            for name, key, _x in user_cats[cat]:
                if key == lookup_key:
                    if name == original_name:
                        found_original = True
                    if name == new_name:
                        found_new = True
            if found_original and not found_new:
                user_cats[cat].append([new_name, lookup_key, 0])
        ariauc_db.new_api.set_pref('user_categories', user_cats)

    def clean_items_from_user_categories(self) -> None:
        """
        Remove any items that no longer exist from user categories. This can
        happen when renaming items in virtual libraries, where sometimes the
        old name still exists on some book not in the VL and sometimes it
        doesn't. The caller must arrange to redisplay the tree as appropriate.
        """
        ciuc_db = self.db
        assert ciuc_db is not None
        user_cats = ciuc_db.new_api.pref('user_categories', {})
        cache = ciuc_db.new_api
        all_cats: UserCategories = {}
        for cat in user_cats.keys():
            new_cat: list[Sequence[object]] = []
            for val, key, _x in user_cats[cat]:
                datatype = cache.field_metadata.get(key, {}).get('datatype')
                # datatype can be None if a column used in user categories has
                # been deleted. Remove it from the user categories
                if datatype is not None and datatype != 'composite':
                    id_ = cache.get_item_id(key, val, case_sensitive=True)
                    if id_ is not None:
                        v = cache.books_for_field(key, id_)
                        if v:
                            new_cat.append([val, key, 0])
            if new_cat:
                all_cats[cat] = new_cat
        ciuc_db.new_api.set_pref('user_categories', all_cats)

    def headerData(self, section: int, orientation: Qt.Orientation, role: int | EllipsisType = ...) -> None:
        return None

    def flags(self, index: QModelIndex, *args: object) -> Qt.ItemFlag:
        ans = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsEditable
        if index.isValid():
            node = self.data(index, Qt.ItemDataRole.UserRole)
            assert isinstance(node, TagTreeItem)
            if node.type == TagTreeItem.TAG:
                tag = node.tag
                category = tag.category
                if (tag.is_editable or tag.is_hierarchical) and category != 'search':
                    ans |= Qt.ItemFlag.ItemIsDragEnabled
                flags_db = self.db
                assert flags_db is not None
                fm = flags_db.metadata_for_field(category)
                assert fm is not None
                if fm['datatype'] == 'rating':
                    # Prevent in place editing, for example, with the F2 key
                    ans &= ~Qt.ItemFlag.ItemIsEditable
                if category in ('tags', 'series', 'authors', 'rating', 'publisher', 'languages', 'formats') or (
                    fm['is_custom'] and fm['datatype'] in ['text', 'rating', 'series', 'enumeration']
                ):
                    ans |= Qt.ItemFlag.ItemIsDropEnabled
            elif node.type != TagTreeItem.CATEGORY or node.category_key != 'formats':
                ans |= Qt.ItemFlag.ItemIsDropEnabled
        return ans

    def supportedDropActions(self) -> Qt.DropAction:
        return Qt.DropAction.CopyAction | Qt.DropAction.MoveAction

    def named_path_for_index(self, index: QModelIndex) -> list[str]:
        ans = []
        while index.isValid():
            node = self.get_node(index)
            if node is self.root_item:
                break
            ans.append(node.name_id)
            index = self.parent(index)
        return ans

    def index_for_named_path(self, named_path: list[str]) -> QModelIndex:
        parent = self.root_item
        ipath = []
        path = named_path[:]
        while path:
            q = path.pop()
            for i, c in enumerate(parent.children):
                if c.name_id == q:
                    ipath.append(i)
                    parent = c
                    break
            else:
                break
        return self.index_for_path(ipath)

    def path_for_index(self, index: QModelIndex) -> list[int]:
        ans = []
        while index.isValid():
            ans.append(index.row())
            index = self.parent(index)
        ans.reverse()
        return ans

    def index_for_path(self, path: Sequence[int]) -> QModelIndex:
        parent = QModelIndex()
        for idx, v in enumerate(path):
            tparent = self.index(v, 0, parent)
            if not tparent.isValid():
                if v > 0 and idx == len(path) - 1:
                    # Probably the last item went away. Use the one before it
                    tparent = self.index(v - 1, 0, parent)
                    if not tparent.isValid():
                        # Not valid. Use the last valid index
                        break
                else:
                    # There isn't one before it. Use the last valid index
                    break
            parent = tparent
        return parent

    def index(self, row: int, column: int, parent: QModelIndex = QModelIndex()) -> QModelIndex:
        if not self.hasIndex(row, column, parent):
            return QModelIndex()

        if not parent.isValid():
            parent_item = self.root_item
        else:
            parent_item = self.get_node(parent)

        try:
            child_item = parent_item.children[row]
        except IndexError:
            return QModelIndex()

        ans = self.createIndex(row, column, child_item)
        return ans

    @overload
    def parent(self, child: QModelIndex, index: QModelIndex = ...) -> QModelIndex: ...
    @overload
    def parent(self) -> QObject | None: ...
    def parent(self, child: QModelIndex = QModelIndex(), index: QModelIndex = QModelIndex()) -> QModelIndex | QObject | None:
        if not child.isValid():
            return QModelIndex()

        child_item = self.get_node(child)
        parent_item = getattr(child_item, 'parent', None)

        if parent_item is self.root_item or parent_item is None:
            return QModelIndex()

        ans = self.createIndex(parent_item.row(), 0, parent_item)
        if not ans.isValid():
            return QModelIndex()
        return ans

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        if parent.column() > 0:
            return 0

        if not parent.isValid():
            parent_item = self.root_item
        else:
            parent_item = self.get_node(parent)

        return len(parent_item.children)

    def reset_all_states(self, except_: Tag | None = None) -> None:
        update_list: list[Tag] = []

        def process_tag(tag_item: TagTreeItem) -> None:
            tag = tag_item.tag
            if tag is except_:
                tag_index = self.createIndex(tag_item.row(), 0, tag_item)
                self.dataChanged.emit(tag_index, tag_index)
            elif tag.state != 0 or tag in update_list:
                tag_index = self.createIndex(tag_item.row(), 0, tag_item)
                tag.state = 0
                update_list.append(tag)
                self.dataChanged.emit(tag_index, tag_index)
            for t in tag_item.children:
                process_tag(t)

        for t in self.root_item.children:
            process_tag(t)

    def clear_state(self) -> None:
        self.reset_all_states()

    def toggle(self, index: QModelIndex, exclusive: bool, set_to: int | None = None) -> bool:
        """
        exclusive: clear all states before applying this one
        set_to: None => advance the state, otherwise a value from TAG_SEARCH_STATES
        """
        if not index.isValid():
            return False
        item = self.get_node(index)
        tag = item.tag
        if tag.category == 'search' and tag.search_expression is None:
            return False
        item.toggle(set_to=set_to)
        if exclusive:
            self.reset_all_states(except_=item.tag)
        self.dataChanged.emit(index, index)
        return True

    def tokens(self) -> list[str]:
        ans: list[str] = []
        # Tags can be in the news and the tags categories. However, because of
        # the desire to use two different icons (tags and news), the nodes are
        # not shared, which can lead to the possibility of searching twice for
        # the same tag. The tags_seen set helps us prevent that
        tags_seen = set()
        # Tag nodes are in their own category and possibly in User categories.
        # They will be 'checked' in both places, but we want to put the node
        # into the search string only once. The nodes_seen set helps us do that
        nodes_seen = set()
        stars = rating_to_stars(3, True)

        node_searches = {
            TAG_SEARCH_STATES['mark_plus']: 'true',
            TAG_SEARCH_STATES['mark_plusplus']: '.true',
            TAG_SEARCH_STATES['mark_minus']: 'false',
            TAG_SEARCH_STATES['mark_minusminus']: '.false',
        }

        for node in self.category_nodes:
            if node.tag.state:
                if node.category_key == 'news':
                    if node_searches[node.tag.state] == 'true':
                        ans.append('tags:"=' + _('News') + '"')
                    else:
                        ans.append('( not tags:"=' + _('News') + '")')
                else:
                    ans.append(f'{node.category_key}:{node_searches[node.tag.state]}')

            key = node.category_key
            for tag_item in node.all_children():
                if tag_item.type == TagTreeItem.CATEGORY:
                    if self.collapse_model == 'first letter' and tag_item.temporary and not key.startswith('@') and tag_item.tag.state:
                        k = key
                        if key == 'authors' and (self.db is None or not sort_authors_by_name_in_category(key, self.db.field_metadata)):
                            k = 'author_sort'
                        letters_seen = {}
                        for subnode in tag_item.children:
                            if subnode.tag.sort:
                                c = subnode.tag.sort[0]
                                if c in r'\.^$[]|()':
                                    c = f'\\{c}'
                                letters_seen[c] = True
                        if letters_seen:
                            charclass = ''.join(letters_seen)
                            if k == 'author_sort':
                                expr = rf'{k}:"""~(^[{charclass}])|(&\s*[{charclass}])"""'
                            elif k == 'series':
                                expr = rf'series_sort:"""~^[{charclass}]"""'
                            else:
                                expr = rf'{k}:"""~^[{charclass}]"""'
                        else:
                            expr = rf'{k}:false'
                        if node_searches[tag_item.tag.state] == 'true':
                            ans.append(expr)
                        else:
                            ans.append('(not ' + expr + ')')
                    continue
                tag = tag_item.tag
                if tag.state != TAG_SEARCH_STATES['clear']:
                    if tag.state == TAG_SEARCH_STATES['mark_minus'] or tag.state == TAG_SEARCH_STATES['mark_minusminus']:
                        prefix = 'not '
                    else:
                        prefix = ''
                    if node.is_gst:
                        category = key
                    else:
                        category = tag.category if key != 'news' else 'tag'
                    add_colon = False
                    tokens_db = self.db
                    assert tokens_db is not None
                    assert tag.category is not None
                    fm = tokens_db.field_metadata[tag.category]
                    if fm['is_csp']:
                        add_colon = True

                    if fm['datatype'] == 'rating' and tag.name and tag.name[0] in stars:  # char is a star or a half
                        rnum = len(tag.name)
                        if tag.name.endswith(stars[-1]):
                            rnum = f'{rnum - 1}.5'
                        ans.append(f'{prefix}{category}:{rnum}')
                    else:
                        name = tag.original_name
                        use_prefix = tag.state in [
                            TAG_SEARCH_STATES['mark_plusplus'],
                            TAG_SEARCH_STATES['mark_minusminus'],
                        ]
                        if category == 'tags':
                            if name in tags_seen:
                                continue
                            tags_seen.add(name)
                        if tag in nodes_seen:
                            continue
                        nodes_seen.add(tag)
                        if name.startswith('.') and not add_colon and not node.is_gst and category != 'search':
                            # A leading period in an equality search means a
                            # hierarchical search, so use an anchored regular
                            # expression to match the name literally
                            pat = '^' + re.escape(name) + (f'(?:{re.escape(self.hierarchy_separator(tag.category))}|$)' if use_prefix else '$')
                            ans.append(f'{prefix}{category}:"~{escape_search_value(pat)}"')
                            continue
                        n = escape_search_value(name)
                        if name.startswith('.'):
                            n = '.' + n
                        ans.append('{}{}:"={}{}{}"'.format(prefix, category, '.' if use_prefix else '', n, ':' if add_colon else ''))
        return ans

    def find_item_node(self, key: str | None, txt: str, start_path: list[int] | None, equals_match: bool = False) -> list[int] | None:
        """
        Search for an item (a node) in the tags browser list that matches both
        the key (exact case-insensitive match) and txt (not equals_match =>
        case-insensitive contains match; equals_match => case_insensitive
        equal match). Returns the path to the node. Note that paths are to a
        location (second item, fourth item, 25 item), not to a node. If
        start_path is None, the search starts with the topmost node. If the tree
        is changed subsequent to calling this method, the path can easily refer
        to a different node or no node at all.
        """
        if not txt:
            return None
        txt = lower(txt) if not equals_match else txt
        self.path_found: list[int] | None = None
        if start_path is None:
            start_path = []

        if prefs['use_primary_find_in_search']:

            def final_equals(x: str, y: str) -> bool:
                return primary_strcmp(x, y) == 0

            def final_contains(x: str, y: str) -> bool:
                return primary_contains(x, y)

        else:

            def final_equals(x: str, y: str) -> bool:
                return strcmp(x, y) == 0

            def final_contains(filt: str, txt: str) -> bool:
                return contains(filt, icu_lower(txt))

        def process_tag(depth: int, tag_index: QModelIndex, tag_item: TagTreeItem, start_path: list[int]) -> bool:
            path = self.path_for_index(tag_index)
            if depth < len(start_path) and path[depth] <= start_path[depth]:
                return False
            tag = tag_item.tag
            if tag is None:
                return False
            name = tag.original_name
            if (equals_match and final_equals(name, txt)) or (not equals_match and final_contains(txt, name)):
                self.path_found = path
                return True
            # ruff: ignore[reimplemented-builtin]
            for i, c in enumerate(tag_item.children):
                if process_tag(depth + 1, self.createIndex(i, 0, c), c, start_path):
                    return True
            return False

        def process_level(depth: int, category_index: QModelIndex, start_path: list[int]) -> bool:
            path = self.path_for_index(category_index)
            if depth < len(start_path):
                if path[depth] < start_path[depth]:
                    return False
                if path[depth] > start_path[depth]:
                    start_path = path
            my_key = self.get_node(category_index).category_key
            for j in range(self.rowCount(category_index)):
                tag_index = self.index(j, 0, category_index)
                tag_item = self.get_node(tag_index)
                if tag_item.type == TagTreeItem.CATEGORY:
                    if process_level(depth + 1, tag_index, start_path):
                        return True
                elif not key or strcmp(key, my_key) == 0:
                    if process_tag(depth + 1, tag_index, tag_item, start_path):
                        return True
            return False

        for i in range(self.rowCount(QModelIndex())):
            if process_level(0, self.index(i, 0, QModelIndex()), start_path):
                break
        return self.path_found

    def find_category_node(self, key: str, parent: QModelIndex = QModelIndex()) -> list[int] | None:
        """
        Search for an category node (a top-level node) in the tags browser list
        that matches the key (exact case-insensitive match). Returns the path to
        the node. Paths are as in find_item_node.
        """
        if not key:
            return None

        for i in range(self.rowCount(parent)):
            idx = self.index(i, 0, parent)
            node = self.get_node(idx)
            if node.type == TagTreeItem.CATEGORY:
                ckey = node.category_key
                if strcmp(ckey, key) == 0:
                    return self.path_for_index(idx)
                if len(node.children):
                    v = self.find_category_node(key, idx)
                    if v is not None:
                        return v
        return None

    def set_boxed(self, idx: QModelIndex) -> None:
        tag_item = self.get_node(idx)
        tag_item.boxed = True
        self.dataChanged.emit(idx, idx)

    def clear_boxed(self) -> None:
        """
        Clear all boxes around items.
        """

        def process_tag(tag_index: QModelIndex, tag_item: TagTreeItem) -> None:
            if tag_item.boxed:
                tag_item.boxed = False
                self.dataChanged.emit(tag_index, tag_index)
            for i, c in enumerate(tag_item.children):
                process_tag(self.index(i, 0, tag_index), c)

        def process_level(category_index: QModelIndex) -> None:

            for j in range(self.rowCount(category_index)):
                tag_index = self.index(j, 0, category_index)
                tag_item = self.get_node(tag_index)
                if tag_item.boxed:
                    tag_item.boxed = False
                    self.dataChanged.emit(tag_index, tag_index)
                if tag_item.type == TagTreeItem.CATEGORY:
                    process_level(tag_index)
                else:
                    process_tag(tag_index, tag_item)

        for i in range(self.rowCount(QModelIndex())):
            process_level(self.index(i, 0, QModelIndex()))

    # }}}
