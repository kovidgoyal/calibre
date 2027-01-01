#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import copy
import textwrap
from functools import partial
from typing import TYPE_CHECKING, cast

from qt.core import (
    QAction,
    QActionGroup,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QIcon,
    QLabel,
    QLineEdit,
    QMenu,
    QSizePolicy,
    Qt,
    QTimer,
    QToolButton,
    QVBoxLayout,
    QWidget,
    pyqtSignal,
)

from calibre.ebooks.metadata import title_sort
from calibre.gui2 import config, error_dialog, gprefs, question_dialog, warning_dialog
from calibre.gui2.dialogs.edit_authors_dialog import EditAuthorsDialog
from calibre.gui2.dialogs.tag_categories import TagCategories
from calibre.gui2.dialogs.tag_list_editor import TagListEditor
from calibre.gui2.tag_browser.view import TagsView
from calibre.gui2.widgets import HistoryLineEdit
from calibre.startup import connect_lambda
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Collection, Sequence

    from qt.core import QKeyEvent

    from calibre.db.categories import ItemId
    from calibre.db.legacy import LibraryDatabase
    from calibre.gui2.tag_browser.model import TagTreeItem
    from calibre.gui2.tag_browser.view import ExpansionState
    from calibre.gui2.ui import Main
    from calibre.utils.config import JSONConfig

    # (item id, item name, count), see get_book_ids_in_vl_or_selection()
    type CategoryItems = list[tuple[ItemId | None, str, int]]


class TagBrowserMixin:  # {{{
    def populate_tb_manage_menu(self: Main, db: LibraryDatabase) -> None:
        self.populate_manage_categories_menu(db, self.alter_tb.manage_menu, add_column_items=False)

    def populate_manage_categories_menu(self: Main, db: LibraryDatabase, menu: QMenu, add_column_items: bool = False) -> None:
        from calibre.db.categories import find_categories

        fm = db.new_api.field_metadata

        # Get the custom categories
        cust_cats = [x[0] for x in find_categories(fm) if fm.is_custom_field(x[0])]
        cust_cats = [c for c in cust_cats if fm[c]['datatype'] not in ('composite', 'rating')]

        m = menu
        m.clear()

        def cat_display_name(x: str) -> str:
            try:
                if x == 'series':
                    return ngettext('Series', 'Series', 2)
                if x == 'user:':
                    return _('User categories')
                return fm[x]['name'] or ''
            except Exception:
                return ''

        def get_icon(cat_name: str) -> QIcon:
            icon = self.tags_view._model.category_custom_icons.get(cat_name, None)
            if not icon:
                from calibre.library.field_metadata import category_icon_map

                icon = QIcon.ic(category_icon_map.get(cat_name) or category_icon_map['custom:'])
            return icon

        def menu_func(cat_name: str, item: str | None) -> partial[None]:
            if cat_name == 'authors':
                return partial(
                    self.do_author_sort_edit,
                    self,
                    None if item is None else db.new_api.get_item_id('authors', item),
                    select_sort=False,
                )
            elif cat_name == 'user:':
                return partial(self.do_edit_user_categories, None)
            elif cat_name == 'search':
                return partial(self.do_saved_search_edit, None)
            else:
                return partial(self.do_tags_list_edit, item, cat_name)

        # Check if the current cell is a category. If so, show an action for it
        # and its items on the current book.
        current_cat = None
        idx = self.library_view.currentIndex() if add_column_items else None
        if idx is not None and idx.isValid():
            col = idx.column()
            model = self.library_view._model
            if col in range(len(model.column_map)):
                current_cat = model.column_map[col]
                if current_cat in ('authors', 'series', 'publisher', 'tags') or current_cat in cust_cats:
                    cdn = cat_display_name(current_cat) or current_cat
                    m.addAction(get_icon(current_cat), cdn.replace('&', '&&'), menu_func(current_cat, None))
                    proxy_md = db.new_api.get_proxy_metadata(db.id(idx.row()))
                    items = cast('Sequence[str] | str | None', proxy_md.get(current_cat))
                    if isinstance(items, str):
                        items = [items]
                    if items:
                        items_title = _('{category} for current book').format(category=cdn)
                        if len(items) > 4:
                            im = QMenu(items_title, m)
                            im.setIcon(get_icon(current_cat))
                            m.addMenu(im)
                        else:
                            m.addSection(items_title)
                            im = m
                        for item in sorted(items, key=sort_key):
                            im.addAction(get_icon(current_cat), item, menu_func(current_cat, item))
                    m.addSection(_('Other categories'))
        # Standard columns
        for key in ('authors', 'series', 'publisher', 'tags', 'user:', 'search'):
            if cat_display_name(key) and key != current_cat:
                m.addAction(get_icon(key), cat_display_name(key), menu_func(key, None))

        # Custom columns
        if cust_cats:
            if len(cust_cats) > 5:
                m = m.addMenu(_('Custom categories'))
                assert m is not None
            for cat in sorted(cust_cats, key=lambda v: sort_key(cat_display_name(v))):
                if cat == current_cat:
                    continue
                m.addAction(get_icon(cat), cat_display_name(cat).replace('&', '&&'), menu_func(cat, None))

    def init_tag_browser_mixin(self: Main, db: LibraryDatabase) -> None:
        m = self.library_view._model
        m.count_changed_signal.connect(self.tags_view.recount_with_position_based_index)
        self.tags_view.set_database(db, self.alter_tb)
        self.tags_view.tags_marked.connect(self.search.set_search_string)
        self.tags_view.tags_list_edit.connect(self.do_tags_list_edit)
        self.tags_view.edit_user_category.connect(self.do_edit_user_categories)
        self.tags_view.delete_user_category.connect(self.do_delete_user_category)
        self.tags_view.del_item_from_user_cat.connect(self.do_del_item_from_user_cat)
        self.tags_view.add_subcategory.connect(self.do_add_subcategory)
        self.tags_view.add_item_to_user_cat.connect(self.do_add_item_to_user_cat)
        self.tags_view.saved_search_edit.connect(self.do_saved_search_edit)
        self.tags_view.rebuild_saved_searches.connect(self.do_rebuild_saved_searches)
        self.tags_view.author_sort_edit.connect(self.do_author_sort_edit)
        self.tags_view.tag_item_renamed.connect(self.do_field_item_value_changed)
        self.tags_view.search_item_renamed.connect(self.saved_searches_changed)
        self.tags_view.drag_drop_finished.connect(self.drag_drop_finished)
        self.tags_view.restriction_error.connect(self.do_restriction_error, type=Qt.ConnectionType.QueuedConnection)
        self.tags_view.tag_item_delete.connect(self.do_tag_item_delete)
        self.tags_view.tag_identifier_delete.connect(self.delete_identifier)
        self.tags_view.apply_tag_to_selected.connect(self.apply_tag_to_selected)
        self.populate_tb_manage_menu(db)
        self.tags_view._model.user_categories_edited.connect(self.user_categories_edited, type=Qt.ConnectionType.QueuedConnection)
        self.tags_view._model.user_category_added.connect(self.user_categories_edited, type=Qt.ConnectionType.QueuedConnection)
        self.tags_view.edit_enum_values.connect(self.edit_enum_values)
        self.tags_view._model.research_required.connect(self.do_gui_research, type=Qt.ConnectionType.QueuedConnection)

    def do_gui_research(self: Main) -> None:
        self.library_view._model.research()
        # The count can change if the current search uses in_tag_browser, perhaps in a VL
        self.library_view._model.count_changed()

    def user_categories_edited(self: Main) -> None:
        current_row_id = self.library_view.current_id
        self.library_view._model.refresh(reset=True)
        self.library_view._model.research(reset=False)
        self.library_view.current_id = current_row_id  # the setter checks for None

    def do_restriction_error(self: Main, e: str) -> None:
        error_dialog(
            self.tags_view,
            _('Invalid search restriction'),
            _('The current search restriction is invalid'),
            det_msg=str(e) if e else '',
            show=True,
        )

    def do_add_subcategory(self: Main, on_category_key: str, new_category_name: str | None = None) -> None:
        """
        Add a subcategory to the category 'on_category'. If new_category_name is
        None, then a default name is shown and the user is offered the
        opportunity to edit the name.
        """
        db = self.library_view._model.db
        m = self.tags_view._model
        # Can't add an unnamed pref when empty categories are hidden. There is no
        # way for the user to see/edit it.
        if new_category_name is None and m.prefs['tag_browser_hide_empty_categories']:
            error_dialog(
                self.tags_view,
                _('Cannot add subcategory to category'),
                _(
                    "The option 'Preferences -> Look & feel -> Tag browser -> "
                    "Hide empty categories' is enabled, preventing the creation "
                    "of new empty user subcategories because they won't be "
                    "displayed. Either change the option or use the 'Manage "
                    "Categories' dialog to add the subcategories."
                ),
                show=True,
            )
            return
        assert db is not None
        user_cats = db.new_api.pref('user_categories', {})

        # Ensure that the temporary name we will use is not already there
        i = 0
        if new_category_name is not None:
            new_name = new_category_name.replace('.', '')
        else:
            new_name = _('New category').replace('.', '')
        n = new_name
        while True:
            new_cat = on_category_key[1:] + '.' + n
            if new_cat not in user_cats:
                break
            i += 1
            n = new_name + str(i)
        # Add the new category
        user_cats[new_cat] = []
        db.new_api.set_pref('user_categories', user_cats)
        self.tags_view.recount()
        db.new_api.clear_search_caches()
        path = m.find_category_node('@' + new_cat)
        assert path is not None
        idx = m.index_for_path(path)
        self.tags_view.show_item_at_index(idx)
        # Open the editor on the new item to rename it
        if new_category_name is None:
            item = m.get_node(idx)
            item.use_vl = False
            item.ignore_vl = True
            self.tags_view.edit(idx)

    def do_edit_user_categories(self: Main, on_category: str | None = None) -> None:
        """
        Open the User categories editor.
        """
        db = self.library_view._model.db
        assert db is not None
        d = TagCategories(self, db, on_category, book_ids=self.tags_view._model.get_book_ids_to_use())
        if d.exec() == QDialog.DialogCode.Accepted:
            # Order is important. The categories must be removed before setting
            # the preference because setting the pref recomputes the dynamic categories
            db.field_metadata.remove_user_categories()
            db.new_api.set_pref('user_categories', d.categories)
            db.new_api.refresh_search_locations()
            self.tags_view.recount()
            db.new_api.clear_search_caches()
            self.user_categories_edited()

    def do_delete_user_category(self: Main, category_name: str) -> int | None:
        """
        Delete the User category named category_name. Any leading '@' is removed
        """
        category_name = category_name.removeprefix('@')
        db = self.library_view._model.db
        assert db is not None
        user_cats = db.new_api.pref('user_categories', {})
        cat_keys = sorted(user_cats.keys(), key=sort_key)
        has_children = False
        found = False
        for k in cat_keys:
            if k == category_name:
                found = True
                has_children = len(user_cats[k])
            elif k.startswith(category_name + '.'):
                has_children = True
        if not found:
            return error_dialog(self.tags_view, _('Delete User category'), _('%s is not a User category') % category_name, show=True)
        if has_children:
            if not question_dialog(
                self.tags_view,
                _('Delete User category'),
                _('%s contains items. Do you really want to delete it?') % category_name,
            ):
                return
        for k in cat_keys:
            if k == category_name:
                del user_cats[k]
            elif k.startswith(category_name + '.'):
                del user_cats[k]
        db.new_api.set_pref('user_categories', user_cats)
        self.tags_view.recount()
        db.new_api.clear_search_caches()
        self.user_categories_edited()

    def do_del_item_from_user_cat(self: Main, user_cat: str, item_name: str, item_category: str) -> None:
        """
        Delete the item (item_name, item_category) from the User category with
        key user_cat. Any leading '@' characters are removed
        """
        user_cat = user_cat.removeprefix('@')
        db = self.current_db
        user_cats = db.new_api.pref('user_categories', {})
        if user_cat not in user_cats:
            error_dialog(self.tags_view, _('Remove category'), _('User category %s does not exist') % user_cat, show=True)
            return
        self.tags_view._model.delete_item_from_user_category(user_cat, item_name, item_category)
        self.tags_view.recount()
        db.new_api.clear_search_caches()
        self.user_categories_edited()

    def do_add_item_to_user_cat(self: Main, dest_category: str | None, src_name: str, src_category: str | None) -> int | None:
        """
        Add the item src_name in src_category to the User category
        dest_category. Any leading '@' is removed
        """
        db = self.current_db
        user_cats = db.new_api.pref('user_categories', {})

        if dest_category and dest_category.startswith('@'):
            dest_category = dest_category[1:]

        if dest_category not in user_cats:
            return error_dialog(
                self.tags_view,
                _('Add to User category'),
                _('A User category %s does not exist') % dest_category,
                show=True,
            )

        # Now add the item to the destination User category
        add_it = True
        if src_category == 'news':
            src_category = 'tags'
        for tup in user_cats[dest_category]:
            if src_name == tup[0] and src_category == tup[1]:
                add_it = False
        if add_it:
            user_cats[dest_category].append([src_name, src_category, 0])
        db.new_api.set_pref('user_categories', user_cats)
        self.tags_view.recount()
        db.new_api.clear_search_caches()
        self.user_categories_edited()

    # Keep this for compatibility. It isn't used here but could be used in a plugin
    def get_book_ids(self: Main, use_virtual_library: bool, db: LibraryDatabase, category: str) -> CategoryItems | None:
        return self.get_book_ids_in_vl_or_selection(('virtual_library' if use_virtual_library else None), db, category)

    def get_book_ids_in_vl_or_selection(self: Main, use_what: str | None, db: LibraryDatabase, category: str) -> CategoryItems | None:
        if use_what is None:
            book_ids = None
        elif use_what == 'virtual_library':
            book_ids = self.tags_view._model.get_book_ids_to_use()
        else:
            book_ids = self.library_view.get_selected_ids()
            if not book_ids:
                warning_dialog(self.tags_view, _('No books selected'), _('No books are selected. Showing all items.'), show=True)
                book_ids = None
        data = db.new_api.get_categories(book_ids=book_ids)
        if category in data:
            result = [(t.id, t.original_name, t.count) for t in data[category] if t.count > 0]
        else:
            result = None
        return result

    def do_tags_list_edit(self: Main, tag: str | None, category: str, is_first_letter: bool = False) -> None:
        """
        Open the 'manage_X' dialog where X == category. If tag is not None, the
        dialog will position the editor on that item.
        """

        db = self.current_db
        if category == 'series':

            def key(x: str) -> bytes:
                return sort_key(title_sort(x))

        else:
            key = sort_key

        d = TagListEditor(
            self,
            category=category,
            cat_name=db.field_metadata[category]['name'],
            tag_to_match=tag,
            get_book_ids=partial(self.get_book_ids_in_vl_or_selection, db=db, category=category),
            sorter=key,
            ttm_is_first_letter=is_first_letter,
            fm=db.field_metadata[category],
            link_map=db.new_api.get_link_map(category),
        )
        d.exec()
        if d.result() == QDialog.DialogCode.Accepted:
            to_rename = d.to_rename  # dict of old id to new name
            to_delete = d.to_delete  # list of ids
            orig_name = d.original_names  # dict of id: name

            if category in ['tags', 'series', 'publisher'] or db.new_api.field_metadata.is_custom_field(category):
                m = self.tags_view._model
                for item in to_delete:
                    m.delete_item_from_all_user_categories(orig_name[item], category)
                for old_id in to_rename:
                    m.rename_item_in_all_user_categories(orig_name[old_id], category, str(to_rename[old_id]))

                db.new_api.remove_items(category, to_delete)
                db.new_api.rename_items(category, to_rename, change_index=False)

                # Must do this at the end so renames and deletes are accounted for
                db.new_api.set_link_map(category, d.links)

                # Clean up the library view
                self.do_field_item_value_changed()
                self.tags_view.recount()

    def do_tag_item_delete(
        self: Main,
        category: str,
        item_id: ItemId | None,
        orig_name: str,
        restrict_to_book_ids: list[int] | None = None,
        children: list[TagTreeItem] | None = None,
    ) -> None:
        """
        Delete an item from some category.
        """
        if children is None:
            children = []
        tag_names = []
        for child in children:
            if child.tag.is_editable:
                tag_names.append(child.tag.original_name)
        n = '\n   '.join(tag_names)
        if n:
            n = '{}:\n   {}\n{}:\n   {}'.format(_('Item'), orig_name, _('Children'), n)
        if n:
            # Use a new "see this again" name to force the dialog to appear at
            # least once, thus announcing the new feature.
            skip_dialog_name = 'tag_item_delete_hierarchical'
            if restrict_to_book_ids:
                msg = _('%s and its children will be deleted from books in the Virtual library. Are you sure?') % orig_name
            else:
                msg = _('%s and its children will be deleted from all books. Are you sure?') % orig_name
        else:
            skip_dialog_name = 'tag_item_delete'
            if restrict_to_book_ids:
                msg = _('%s will be deleted from books in the Virtual library. Are you sure?') % orig_name
            else:
                msg = _('%s will be deleted from all books. Are you sure?') % orig_name
        if not question_dialog(
            self.tags_view,
            title=_('Delete item'),
            msg='<p>' + msg,
            det_msg=n,
            skip_dialog_name=skip_dialog_name,
            skip_dialog_msg=_('Show this confirmation again'),
        ):
            return
        ids_to_remove = []
        if item_id is not None:
            ids_to_remove.append(item_id)
        for child in children:
            if child.tag.is_editable:
                ids_to_remove.append(child.tag.id)

        # The items of the categories whose items can be deleted have integer ids
        self.current_db.new_api.remove_items(category, cast('list[int]', ids_to_remove), restrict_to_book_ids=restrict_to_book_ids)
        if restrict_to_book_ids is None:
            m = self.tags_view._model
            m.delete_item_from_all_user_categories(orig_name, category)

        # Clean up the library view
        self.do_field_item_value_changed()
        self.tags_view.recount()

    def apply_tag_to_selected(self: Main, field_name: str, item_name: str, remove: bool) -> int | None:
        db = self.current_db.new_api
        fm = db.field_metadata.get(field_name)
        if fm is None:
            return
        book_ids = self.library_view.get_selected_ids()
        if not book_ids:
            return error_dialog(
                self.library_view,
                _('No books selected'),
                _('You must select some books to apply {} to').format(item_name),
                show=True,
            )
        existing_values = db.all_field_for(field_name, book_ids)
        series_index_field = None
        if fm['datatype'] == 'series':
            series_index_field = field_name + '_index'
        changes = {}
        for book_id, existing in existing_values.items():
            if isinstance(existing, tuple):
                existing = list(existing)
                if remove:
                    try:
                        existing.remove(item_name)
                    except ValueError:
                        continue
                    changes[book_id] = existing
                elif item_name not in existing:
                    changes[book_id] = existing + [item_name]
            elif remove:
                if existing == item_name:
                    changes[book_id] = None
            elif existing != item_name:
                changes[book_id] = item_name
        if changes:
            db.set_field(field_name, changes)
            if series_index_field is not None:
                for book_id in changes:
                    si = db.get_next_series_num_for(item_name, field=field_name)
                    db.set_field(series_index_field, {book_id: si})
            self.library_view._model.refresh_ids(set(changes), current_row=self.library_view.currentIndex().row())
            self.tags_view.recount_with_position_based_index()

    def delete_identifier(self: Main, name: str, in_vl: bool) -> None:
        d = self.current_db.new_api
        changed = False
        books_to_use = self.tags_view._model.get_book_ids_to_use() if in_vl else d.all_book_ids()
        # in_vl is True only when a Virtual library is in use
        assert books_to_use is not None
        ids = d.all_field_for('identifiers', books_to_use)
        new_ids = {}
        for id_ in ids:
            for identifier_type in ids[id_]:
                if identifier_type == name:
                    new_ids[id_] = copy.copy(ids[id_])
                    new_ids[id_].pop(name)
                    changed = True
        if changed:
            if in_vl:
                msg = _('The identifier %s will be deleted from books in the current virtual library. Are you sure?') % name
            else:
                msg = _('The identifier %s will be deleted from all books. Are you sure?') % name
            if not question_dialog(
                self,
                title=_('Delete identifier'),
                msg=msg,
                skip_dialog_name='tag_browser_delete_identifiers',
                skip_dialog_msg=_('Show this confirmation again'),
            ):
                return
            d.set_field('identifiers', new_ids)
            self.tags_view.recount_with_position_based_index()

    def edit_enum_values(self: Main, parent: QWidget, db: LibraryDatabase, key: str) -> None:
        from calibre.gui2.dialogs.enum_values_edit import EnumValuesEdit

        d = EnumValuesEdit(parent, db, key)
        d.exec()

    def do_field_item_value_changed(self: Main) -> None:
        # Clean up library view and search, which also cleans up book details

        # get information to redo the selection
        sm = self.library_view.selectionModel()
        assert sm is not None
        rows = [r.row() for r in sm.selectedRows()]
        m = self.library_view._model
        ids = [m.id(r) for r in rows]

        self.tags_view._model.reset_notes_and_link_maps()
        m.refresh(reset=False)
        m.research()
        self.library_view.select_rows(ids)
        # refreshing the tags view happens at the emit()/call() site

    do_tag_item_renamed = do_field_item_value_changed  # alias for backcompat

    def do_author_sort_edit(
        self: Main,
        parent: QWidget | None,
        id_: ItemId | None,
        select_sort: bool = True,
        select_link: bool = False,
        is_first_letter: bool = False,
        lookup_author: bool = False,
    ) -> None:
        """
        Open the manage authors dialog
        """
        db = self.current_db
        get_authors_func = partial(self.get_book_ids_in_vl_or_selection, db=db, category='authors')
        if lookup_author:
            authors = get_authors_func(None)
            assert authors is not None
            for t in authors:
                if t[1] == id_:
                    id_ = t[0]
                    break
        editor = EditAuthorsDialog(parent, db, id_, select_sort, select_link, get_authors_func, is_first_letter)
        if editor.exec() == QDialog.DialogCode.Accepted:
            # Save and restore the current selections. Note that some changes
            # will cause sort orders to change, so don't bother with attempting
            # to restore the position. Restoring the state has the side effect
            # of refreshing book details.
            with self.library_view.preserve_state(preserve_hpos=False, preserve_vpos=False):
                affected_books, id_map = set(), {}
                db = db.new_api
                rename_map = {author_id: new_author for author_id, old_author, new_author, new_sort, new_link in editor.result_val if old_author != new_author}
                if rename_map:
                    affected_books, id_map = db.rename_items('authors', rename_map)
                link_map = {id_map.get(author_id, author_id): new_link for author_id, old_author, new_author, new_sort, new_link in editor.result_val}
                affected_books |= db.set_link_for_authors(link_map)  # ty: ignore[invalid-argument-type]
                sort_map = {id_map.get(author_id, author_id): new_sort for author_id, old_author, new_author, new_sort, new_link in editor.result_val}
                affected_books |= db.set_sort_for_authors(sort_map)  # ty: ignore[invalid-argument-type]
                self.library_view._model.refresh_ids(affected_books, current_row=self.library_view.currentIndex().row())
            self.do_field_item_value_changed()
            self.tags_view.recount()

    def drag_drop_finished(self: Main, ids: Collection[int]) -> None:
        self.library_view._model.refresh_ids(ids)

    def tb_category_visibility(self: Main, category: str, operation: str) -> bool | None:
        """
        Hide or show categories in the tag browser. 'category' is the lookup key.
        Operation can be:
        - 'show' to show the category in the tag browser
        - 'hide' to hide the category
        - 'toggle' to invert its visibility
        - 'is_visible' returns True if the category is currently visible, False otherwise
        """
        self.tags_view._model.ensure_tree_built()
        if category not in self.tags_view._model.categories:
            raise ValueError(_('change_tb_category_visibility: category %s does not exist') % category)
        cats = self.tags_view.hidden_categories
        if operation == 'hide':
            cats.add(category)
        elif operation == 'show':
            cats.discard(category)
        elif operation == 'toggle':
            if category in cats:
                cats.remove(category)
            else:
                cats.add(category)
        elif operation == 'is_visible':
            return category not in cats
        else:
            raise ValueError(_('change_tb_category_visibility: invalid operation %s') % operation)
        self.current_db.new_api.set_pref('tag_browser_hidden_categories', sorted(cats))
        self.tags_view.recount()


# }}}


class FindBox(HistoryLineEdit):  # {{{
    def keyPressEvent(self, e: QKeyEvent | None) -> None:
        assert e is not None
        k = e.key()
        if k not in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            return HistoryLineEdit.keyPressEvent(self, e)
        self.blockSignals(True)
        line_edit = self.lineEdit()
        assert line_edit is not None
        if k == Qt.Key.Key_Down and self.currentIndex() == 0 and not line_edit.text():
            self.setCurrentIndex(1), self.setCurrentIndex(0)
            e.accept()
        else:
            HistoryLineEdit.keyPressEvent(self, e)
        self.blockSignals(False)


# }}}


class AlterTabBrowserMenu(QMenu):
    def add_action(self, name: str, text: str, icon: QIcon | None = None) -> QAction:
        ac = self.addAction(text) if icon is None else self.addAction(icon, text)
        assert ac is not None
        ac.setObjectName(name)
        return ac

    def named_action(self, name: str) -> QAction:
        ans = self.findChild(QAction, name)
        if ans is None:
            raise KeyError(f'No action named {name} present')
        return ans


class AlterTagBrowser(QToolButton):
    m: AlterTabBrowserMenu
    match_menu: QMenu
    manage_menu: QMenu


class TagBrowserBar(QWidget):  # {{{
    clear_find = pyqtSignal()

    def __init__(self, parent: TagBrowserWidget) -> None:
        QWidget.__init__(self, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        gp = parent._parent
        self.l = l = QHBoxLayout(self)
        l.setContentsMargins(0, 0, 0, 0)
        self.alter_tb = gp.alter_tb = b = AlterTagBrowser(self)
        b.setAutoRaise(True)
        b.setText(_('Configure')), b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        b.setToolTip(textwrap.fill(_('Change how the Tag browser works, such as, how it is sorted, what happens when you click items, etc.')))
        b.setIcon(QIcon.ic('config.png'))
        b.m = m = AlterTabBrowserMenu(b)
        b.setMenu(m)

        self.item_search = FindBox(gp)
        self.item_search.setMinimumContentsLength(5)
        self.item_search.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.item_search.initialize('tag_browser_search')
        item_search_completer = self.item_search.completer()
        assert item_search_completer is not None
        item_search_completer.setCaseSensitivity(Qt.CaseSensitivity.CaseSensitive)
        self.item_search.setToolTip(
            _(
                '<p>'
                'Search for items in the Tag browser. If the search text begins '
                'with an equals sign (=) then the search is "equals", otherwise '
                'it is "contains". Both the equals and contains searches ignore '
                'case. If the preference <em>Preferences -> Searching -> Unaccented '
                'characters match accented characters ...</em> is checked then a '
                '<em>Character variant search</em> is used, where characters '
                'match regardless of accents, and punctuation is significant. See '
                '<em>The search interface</em> in the calibre manual for more explanation.'
                '</p><p>'
                'You can limit the search to particular categories using syntax '
                "similar to calibre's <em>Search</em>. For example, tags:foo will "
                'find foo in tags but not in authors etc.'
                '</p><p>'
                'Entering *foo will collapse all categories before doing the '
                'search.'
                '</p>'
            )
        )
        ac = QAction(gp)
        gp.addAction(ac)
        gp.keyboard.register_shortcut('tag browser find box', _('Find in the Tag browser'), default_keys=(), action=ac, group=_('Tag browser'))
        ac.triggered.connect(self.set_focus_to_find_box)

        self.search_button = QToolButton()
        self.search_button.setAutoRaise(True)
        self.search_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.search_button.setIcon(QIcon.ic('search.png'))
        self.search_button.setToolTip(_('Find the first/next matching item'))
        ac = QAction(gp)
        gp.addAction(ac)
        gp.keyboard.register_shortcut('tag browser find button', _('Find next match'), default_keys=(), action=ac, group=_('Tag browser'))
        ac.triggered.connect(self.search_button.click)

        self.toggle_search_button = b = QToolButton(self)
        le = self.item_search.lineEdit()
        assert le is not None
        close_action = le.addAction(QIcon.ic('window-close.png'), QLineEdit.ActionPosition.LeadingPosition)
        assert close_action is not None
        close_action.triggered.connect(self.close_find_box)
        b.setText(_('Find')), b.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        b.setCursor(Qt.CursorShape.PointingHandCursor)
        b.setIcon(QIcon.ic('search.png'))
        b.setCheckable(True)
        b.setChecked(gprefs.get('tag browser search box visible', False))
        b.setToolTip(_('Find item in the Tag browser'))
        b.setAutoRaise(True)
        b.toggled.connect(self.update_searchbar_state)
        self.update_searchbar_state()

    def close_find_box(self) -> None:
        self.item_search.setCurrentIndex(0)
        self.item_search.setCurrentText('')
        self.toggle_search_button.click()
        self.clear_find.emit()

    def set_focus_to_find_box(self) -> None:
        self.toggle_search_button.setChecked(True)
        self.item_search.setFocus()
        le_focus = self.item_search.lineEdit()
        assert le_focus is not None
        le_focus.selectAll()

    def update_searchbar_state(self) -> None:
        find_shown = self.toggle_search_button.isChecked()
        self.toggle_search_button.setVisible(not find_shown)
        l = self.l
        while l.count():
            l.takeAt(0)
        if find_shown:
            l.addWidget(self.alter_tb)
            self.alter_tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
            l.addWidget(self.item_search, 10)
            l.addWidget(self.search_button)
            self.item_search.setFocus(Qt.FocusReason.OtherFocusReason)
            self.toggle_search_button.setVisible(False)
            self.search_button.setVisible(True)
            self.item_search.setVisible(True)
        else:
            l.addWidget(self.alter_tb)
            self.alter_tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
            l.addStretch(10)
            l.addStretch(10)
            l.addWidget(self.toggle_search_button)
            self.toggle_search_button.setVisible(True)
            self.search_button.setVisible(False)
            self.item_search.setVisible(False)


# }}}


class TagBrowserWidget(QFrame):  # {{{
    def __init__(self, parent: Main) -> None:
        QFrame.__init__(self, parent)
        self.setFrameStyle(QFrame.Shape.NoFrame)
        self._parent = parent
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)

        # Set up the find box & button
        self.tb_bar = tbb = TagBrowserBar(self)
        tbb.clear_find.connect(self.reset_find)
        self.alter_tb, self.item_search, self.search_button = tbb.alter_tb, tbb.item_search, tbb.search_button
        self.toggle_search_button = tbb.toggle_search_button
        self._layout.addWidget(tbb)

        self.current_find_position = None
        self.search_button.clicked.connect(self.find)
        item_search_le_init = self.item_search.lineEdit()
        assert item_search_le_init is not None
        item_search_le_init.textEdited.connect(self.find_text_changed)
        self.item_search.textActivated.connect(self.do_find)

        # The tags view
        parent.tags_view = TagsView(parent)
        self.tags_view = parent.tags_view
        self._layout.insertWidget(0, parent.tags_view)

        # Now the floating 'not found' box
        l = QLabel(self.tags_view)
        self.not_found_label = l
        l.setFrameStyle(QFrame.Shape.StyledPanel)
        l.setAutoFillBackground(True)
        l.setText('<p><b>' + _('No more matches.</b><p> Click Find again to go to first match'))
        l.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        l.setWordWrap(True)
        l.resize(l.sizeHint())
        l.move(10, 20)
        l.setVisible(False)
        self.not_found_label_timer = QTimer()
        self.not_found_label_timer.setSingleShot(True)
        self.not_found_label_timer.timeout.connect(self.not_found_label_timer_event, type=Qt.ConnectionType.QueuedConnection)
        self.collapse_all_action = ac = QAction(parent)
        parent.addAction(ac)
        parent.keyboard.register_shortcut('tag browser collapse all', _('Collapse all'), default_keys=(), action=ac, group=_('Tag browser'))
        connect_lambda(ac.triggered, self, lambda self: self.tags_view.collapseAll())

        # The Configure Tag Browser button
        l = self.alter_tb
        ac = QAction(parent)
        parent.addAction(ac)
        parent.keyboard.register_shortcut('tag browser alter', _('Configure Tag browser'), default_keys=(), action=ac, group=_('Tag browser'))
        ac.triggered.connect(l.showMenu)
        l.m.aboutToShow.connect(self.about_to_show_configure_menu)
        # Show/hide counts
        ac = l.m.add_action('show_counts_action', 'counts')
        parent.keyboard.register_shortcut('tag browser toggle counts', _('Toggle counts'), default_keys=(), action=ac, group=_('Tag browser'))
        ac.triggered.connect(self.toggle_counts)
        # Show/hide average rating
        ac = l.m.add_action('show_avg_rating_action', icon=QIcon.ic('rating.png'), text='avg rating')
        ac.triggered.connect(self.toggle_avg_rating)
        parent.keyboard.register_shortcut(
            'tag browser toggle average ratings',
            _('Toggle average ratings'),
            default_keys=(),
            action=ac,
            group=_('Tag browser'),
        )
        # Show/hide notes icon
        ac = l.m.add_action('show_notes_icon_action', icon=QIcon.ic('notes.png'), text='notes icon')
        ac.triggered.connect(self.toggle_notes)
        parent.keyboard.register_shortcut('tag browser toggle notes', _('Toggle notes icons'), default_keys=(), action=ac, group=_('Tag browser'))
        # Show/hide links icon
        ac = l.m.add_action('show_links_icon_action', icon=QIcon.ic('external-link.png'), text='links icon')
        ac.triggered.connect(self.toggle_links)
        parent.keyboard.register_shortcut('tag browser toggle links', _('Toggle links icons'), default_keys=(), action=ac, group=_('Tag browser'))

        # Show/hide empty categories
        ac = l.m.add_action('show_empty_categories_action', icon=QIcon.ic('external-link.png'), text='links icon')
        ac.triggered.connect(self.toggle_show_empty_categories)
        parent.keyboard.register_shortcut(
            'tag browser show empty categories',
            _('Show empty categories (columns)'),
            default_keys=(),
            action=ac,
            group=_('Tag browser'),
        )

        # Show items that only contain sub-items before other items
        ac = l.m.add_action('folders_first_action', text='folders first')
        ac.triggered.connect(self.toggle_folders_first)
        parent.keyboard.register_shortcut(
            'tag browser toggle folders first',
            _('Toggle showing items with only sub-items first'),
            default_keys=(),
            action=ac,
            group=_('Tag browser'),
        )

        sb = l.m.add_action('sort_menu', icon=QIcon.ic('sort.png'), text=_('Sort by'))
        m = QMenu(l.m)
        sb.setMenu(m)
        bg = QActionGroup(sb)

        # Must be in the same order as db2.CATEGORY_SORTS
        for i, x in enumerate((_('Name'), _('Number of books'), _('Average rating'))):
            a = m.addAction(x)
            assert a is not None
            parent.keyboard.register_shortcut(
                f"tag browser sort by {('notes', 'number of books', 'average rating')[i]}",
                (_('Sort by name'), _('Sort by number of books'), _('Sort by average rating'))[i],
                default_keys=(),
                action=a,
                group=_('Tag browser'),
            )
            bg.addAction(a)
            a.setCheckable(True)
            if i == 0:
                a.setChecked(True)
        sb.setToolTip(_('Set the sort order for entries in the Tag browser'))
        sb.setStatusTip(sb.toolTip())

        ma = l.m.add_action('search_type', icon=QIcon.ic('search.png'), text=_('Search type when selecting multiple items'))
        m = l.match_menu = QMenu(l.m)
        ma.setMenu(m)
        ag = QActionGroup(ma)

        # Must be in the same order as db2.MATCH_TYPE
        for i, x in enumerate((_('Match any of the items'), _('Match all of the items'))):
            a = m.addAction(x)
            assert a is not None
            ag.addAction(a)
            a.setCheckable(True)
            if i == 0:
                a.setChecked(True)
        ma.setToolTip(_('When selecting multiple entries in the Tag browser match any or all of them'))
        ma.setStatusTip(ma.toolTip())

        mt = l.m.addAction(_('Manage authors, tags, etc.'))
        assert mt is not None
        mt.setToolTip(_('All of these category managers are available by right-clicking on items in the Tag browser above'))
        l.manage_menu = QMenu(l.m)
        mt.setMenu(l.manage_menu)

        ac = l.m.add_action('filter_action', icon=QIcon.ic('filter.png'), text=_('Show only books that have visible categories'))
        # Give it a (complicated) shortcut so people can discover a shortcut
        # is possible, I hope without creating collisions.
        parent.keyboard.register_shortcut(
            'tag browser filter booklist',
            _('Filter book list'),
            default_keys=('Ctrl+Alt+Shift+F',),
            action=ac,
            group=_('Tag browser'),
        )
        ac.triggered.connect(self.filter_book_list)

        l.m.addSeparator()
        ac = l.m.addAction(QIcon.ic('config.png'), _('Show all Tag browser se&ttings'))
        assert ac is not None
        ac.triggered.connect(self.show_tag_browser_preferences)

        ac = QAction(parent)
        parent.addAction(ac)
        parent.keyboard.register_shortcut('tag browser toggle item', _("'Click' found item"), default_keys=(), action=ac, group=_('Tag browser'))
        ac.triggered.connect(self.toggle_item)

        ac = QAction(parent)
        parent.addAction(ac)
        parent.keyboard.register_shortcut(
            'tag browser set focus',
            _('Give the Tag browser keyboard focus'),
            default_keys=(),
            action=ac,
            group=_('Tag browser'),
        )
        ac.triggered.connect(self.give_tb_focus)

        # self.leak_test_timer = QTimer(self)
        # self.leak_test_timer.timeout.connect(self.test_for_leak)
        # self.leak_test_timer.start(5000)

    def show_tag_browser_preferences(self) -> None:
        from calibre.gui2.ui import get_gui

        get_gui(fail_if_absent=True).iactions['Preferences'].do_config(initial_plugin=('Interface', 'Look & Feel', 'tag_browser_tab'), close_after_initial=True)

    def about_to_show_configure_menu(self) -> None:
        m = self.alter_tb.m
        ac = m.named_action('show_counts_action')
        p = gprefs['tag_browser_show_counts']
        ac.setText(_('Hide counts') if p else _('Show counts'))
        ac.setIcon(QIcon.ic('minus.png') if p else QIcon.ic('plus.png'))

        ac = m.named_action('show_avg_rating_action')
        p = config['show_avg_rating']
        ac.setText(_('Hide average rating') if p else _('Show average rating'))
        ac.setIcon(QIcon.ic('minus.png' if p else 'plus.png'))

        ac = m.named_action('show_notes_icon_action')
        p = gprefs['show_notes_in_tag_browser']
        ac.setText(_('Hide notes icon') if p else _('Show notes icon'))
        ac.setIcon(QIcon.ic('minus.png' if p else 'plus.png'))

        ac = m.named_action('show_links_icon_action')
        p = gprefs['show_links_in_tag_browser']
        ac.setText(_('Hide links icon') if p else _('Show links icon'))
        ac.setIcon(QIcon.ic('minus.png' if p else 'plus.png'))

        ac = m.named_action('show_empty_categories_action')
        p = self.tags_view._model.prefs['tag_browser_hide_empty_categories']
        ac.setText(_('Show empty categories (columns)') if p else _('Hide empty categories (columns)'))
        ac.setIcon(QIcon.ic('plus.png' if p else 'minus.png'))

        ac = m.named_action('folders_first_action')
        p = self.tags_view._model.prefs['tag_browser_folders_first']
        ac.setText(_('Sort items with only sub-items normally') if p else _('Show items with only sub-items first'))
        ac.setIcon(QIcon.ic('minus.png' if p else 'plus.png'))

    def filter_book_list(self) -> None:
        self.tags_view._model.set_in_tag_browser()
        self._parent.search.set_search_string('in_tag_browser:true')

    def toggle_counts(self) -> None:
        gprefs['tag_browser_show_counts'] ^= True
        self.tags_view.recount_with_position_based_index()

    def toggle_avg_rating(self) -> None:
        config['show_avg_rating'] ^= True
        self.tags_view.recount_with_position_based_index()

    def toggle_notes(self) -> None:
        gprefs['show_notes_in_tag_browser'] ^= True
        self.tags_view.recount_with_position_based_index()

    def toggle_links(self) -> None:
        gprefs['show_links_in_tag_browser'] ^= True
        self.tags_view.recount_with_position_based_index()

    def toggle_show_empty_categories(self) -> None:
        self.tags_view._model.prefs['tag_browser_hide_empty_categories'] ^= True
        self.tags_view.recount_with_position_based_index()

    def toggle_folders_first(self) -> None:
        self.tags_view._model.prefs['tag_browser_folders_first'] ^= True
        self.tags_view.recount_with_position_based_index()

    def save_state(self, gprefs_local: JSONConfig | None = None) -> None:
        if gprefs_local is None:
            gprefs_local = gprefs
        gprefs_local.set('tag browser search box visible', self.toggle_search_button.isChecked())

    def restore_expansion_state(self, state: ExpansionState | None) -> None:
        """
        Expands the tag browser tree so that the node specified in state is
        visible. Use get_expansion_state() to get the state. The intent is that
        a plugin could restore the state in the library_changed() method.
        """
        if state is not None:
            self.tags_view.restore_expansion(state)

    def get_expansion_state(self) -> ExpansionState | None:
        """
        Returns the currently expanded node in the tag browser as a string
        suitable for restoring using restore_expansion_state.
        """
        return self.tags_view.current_expansion

    def toggle_item(self) -> None:
        self.tags_view.toggle_current_index()

    def give_tb_focus(self, *args: object) -> None:
        if gprefs['tag_browser_allow_keyboard_focus']:
            tb = self.tags_view
            if tb.hasFocus():
                self._parent.shift_esc()
            elif self._parent.current_view() == self._parent.library_view:
                tb.setFocus()
                idx = tb.currentIndex()
                if not idx.isValid():
                    tb_model = tb.model()
                    assert tb_model is not None
                    idx = tb_model.createIndex(0, 0)
                    tb.setCurrentIndex(idx)

    def set_pane_is_visible(self, to_what: bool) -> None:
        self.tags_view.set_pane_is_visible(to_what)
        if not to_what:
            self._parent.shift_esc()

    def find_text_changed(self, str_: str) -> None:
        self.current_find_position = None

    def set_focus_to_find_box(self) -> None:
        self.tb_bar.set_focus_to_find_box()

    def do_find(self, str_: str | None = None) -> None:
        self.current_find_position = None
        self.find()

    @property
    def find_text(self) -> str:
        return str(self.item_search.currentText()).strip()

    def reset_find(self) -> None:
        model = self.tags_view._model
        model.clear_boxed()
        if model.get_categories_filter():
            model.set_categories_filter(None)
            self.tags_view.recount()
            self.current_find_position = None

    def find(self, a0: object = None) -> None:
        model = self.tags_view._model
        model.clear_boxed()

        # When a key is specified don't use the auto-collapsing search.
        # A colon separates the lookup key from the search string.
        # A leading colon says not to use autocollapsing search but search all keys
        txt = self.find_text
        colon = txt.find(':')
        if colon >= 0:
            key = self._parent.current_db.field_metadata.search_term_to_field_key(txt[:colon])
            if key in self._parent.current_db.field_metadata:
                assert isinstance(key, str)
                txt = txt[colon + 1 :]
            else:
                key = ''
                txt = txt[1:] if colon == 0 else txt
        else:
            key = None

        # key is None indicates that no colon was found.
        # key == '' means either a leading : was found or the key is invalid

        # At this point the txt might have a leading =, in which case do an
        # exact match search

        if gprefs.get('tag_browser_always_autocollapse', False) and key is None and not txt.startswith('*'):
            txt = '*' + txt
        if txt.startswith('*'):
            self.tags_view.collapseAll()
            model.set_categories_filter(txt[1:])
            self.tags_view.recount()
            self.current_find_position = None
            return
        if model.get_categories_filter():
            model.set_categories_filter(None)
            self.tags_view.recount()
            self.current_find_position = None

        if not txt:
            return

        item_search_le_find = self.item_search.lineEdit()
        assert item_search_le_find is not None
        item_search_le_find.blockSignals(True)
        self.search_button.setFocus(Qt.FocusReason.OtherFocusReason)
        item_search_le_find.blockSignals(False)

        if txt.startswith('='):
            equals_match = True
            txt = txt[1:]
        else:
            equals_match = False
        self.current_find_position = model.find_item_node(key, txt, self.current_find_position, equals_match=equals_match)

        if self.current_find_position:
            self.tags_view.show_item_at_path(self.current_find_position, box=True)
        elif self.item_search.text():
            self.not_found_label.setVisible(True)
            vsb = self.tags_view.verticalScrollBar()
            assert vsb is not None
            if vsb.isVisible():
                sbw = vsb.width()
            else:
                sbw = 0
            width = self.width() - 8 - sbw
            height = self.not_found_label.heightForWidth(width) + 20
            self.not_found_label.resize(width, height)
            self.not_found_label.move(4, 10)
            self.not_found_label_timer.start(2000)

    def not_found_label_timer_event(self) -> None:
        self.not_found_label.setVisible(False)

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        assert a0 is not None
        if a0.key() in (Qt.Key.Key_Enter, Qt.Key.Key_Return) and self.item_search.hasFocus():
            self.find()
            a0.accept()
            return
        return QFrame.keyPressEvent(self, a0)


# }}}
