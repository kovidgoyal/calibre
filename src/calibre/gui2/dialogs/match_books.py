#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal kovid@kovidgoyal.net

from contextlib import suppress
from typing import TYPE_CHECKING, cast

from qt.core import QAbstractItemView, QApplication, QCursor, QDialog, Qt, QTableWidgetItem, QTimer

from calibre.gui2 import error_dialog, gprefs
from calibre.gui2.dialogs.match_books_ui import Ui_MatchBooks
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, ngettext
from calibre.utils.search_query_parser import ParseException

if TYPE_CHECKING:
    from qt.core import QKeyEvent, QModelIndex, QResizeEvent

    from calibre.gui2.library.models import DeviceBooksModel
    from calibre.gui2.library.views import BooksView
    from calibre.gui2.ui import Main


class TableItem(QTableWidgetItem):
    """
    A QTableWidgetItem that sorts on a separate string and uses ICU rules
    """

    def __init__(self, val: str, sort: str | None, idx: float | None = 0) -> None:
        self.sort = sort
        self.sort_idx = idx
        QTableWidgetItem.__init__(self, val)
        self.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)

    def __ge__(self, other: QTableWidgetItem) -> bool:
        l = sort_key(self.sort)
        r = sort_key(getattr(other, 'sort'))
        if l > r:
            return True
        if l == r:
            return self.sort_idx >= getattr(other, 'sort_idx')
        return False

    def __lt__(self, other: QTableWidgetItem) -> bool:
        l = sort_key(self.sort)
        r = sort_key(getattr(other, 'sort'))
        if l < r:
            return True
        if l == r:
            return self.sort_idx < getattr(other, 'sort_idx')
        return False


class MatchBooks(QDialog, Ui_MatchBooks):
    def __init__(self, gui: Main, view: BooksView, id_: int, row_index: QModelIndex) -> None:
        QDialog.__init__(self, gui, flags=Qt.WindowType.Window)
        Ui_MatchBooks.__init__(self)
        self.setupUi(self)
        self.isClosed = False

        self.books_table_column_widths = None
        try:
            self.books_table_column_widths = gprefs.get('match_books_dialog_books_table_widths', None)
            self.restore_geometry(gprefs, 'match_books_dialog_geometry')
        except Exception:
            pass

        self.search_text.initialize('match_books_dialog')

        # Remove the help button from the window title bar
        icon = self.windowIcon()
        self.setWindowFlags(self.windowFlags() & (~Qt.WindowType.WindowContextHelpButtonHint))
        self.setWindowIcon(icon)

        self.device_db = cast('DeviceBooksModel', view.model()).db
        library_db = gui.library_view.model().db
        assert library_db is not None
        self.library_db = library_db
        self.view = view
        self.gui = gui
        self.current_device_book_id = id_
        self.current_device_book_index = row_index
        self.current_library_book_id = None

        # Set up the books table columns
        self.books_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.books_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.books_table.setColumnCount(3)
        t = QTableWidgetItem(_('Title'))
        self.books_table.setHorizontalHeaderItem(0, t)
        t = QTableWidgetItem(_('Authors'))
        self.books_table.setHorizontalHeaderItem(1, t)
        t = QTableWidgetItem(ngettext('Series', 'Series', 1))
        self.books_table.setHorizontalHeaderItem(2, t)
        self.books_table_header_height = self.books_table.height()
        self.books_table.cellDoubleClicked.connect(self.book_doubleclicked)
        selection_model = self.books_table.selectionModel()
        assert selection_model is not None
        selection_model.selectionChanged.connect(self.selection_changed)
        self.books_table.cellClicked.connect(self.book_clicked)
        self.books_table.sortByColumn(0, Qt.SortOrder.AscendingOrder)

        # get the standard table row height. Do this here because calling
        # resizeRowsToContents can word wrap long cell contents, creating
        # double-high rows
        self.books_table.setRowCount(1)
        self.books_table.setItem(0, 0, TableItem('A', ''))
        self.books_table.resizeRowsToContents()
        self.books_table_row_height = self.books_table.rowHeight(0)
        self.books_table.setRowCount(0)

        self.search_button.clicked.connect(self.do_search)
        self.search_button.setDefault(False)
        line_edit = self.search_text.lineEdit()
        assert line_edit is not None
        line_edit.returnPressed.connect(self.return_pressed)

        self.buttonBox.accepted.connect(self.accept)
        self.buttonBox.rejected.connect(self.reject)
        self.ignore_next_key = False

        self.device_book_title = self.device_db[self.current_device_book_id].title.strip()
        search_text = self.device_book_title
        search_text = search_text.replace('(', '\\(').replace(')', '\\)')
        self.device_book_search_query = search_text
        self.search_text.setText(search_text)
        if search_text and len(self.library_db.new_api.all_book_ids()) < 8000:
            QTimer.singleShot(0, self.search_button.click)

    def return_pressed(self) -> None:
        self.ignore_next_key = True
        self.do_search()

    def keyPressEvent(self, a0: QKeyEvent | None) -> None:
        if self.ignore_next_key:
            self.ignore_next_key = False
        else:
            QDialog.keyPressEvent(self, a0)

    def search_library(self, query: str) -> list[int]:
        # Search the whole library, as the book might not be in the current
        # Virtual library
        return self.library_db.data.search_getting_ids(query, '', use_virtual_library=False)

    def do_search(self) -> None:
        query = str(self.search_text.text())
        if not query:
            d = error_dialog(self.gui, _('Match books'), _('You must enter a search expression into the search field'))
            d.exec()
            return
        try:
            self.search_button.setEnabled(False)
            QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))
            try:
                books = self.search_library(query)
            except ParseException as e:
                error_dialog(
                    self.gui,
                    _('Could not search'),
                    _('The search expression {} is not valid.').format(query),
                    det_msg=str(e),
                    show=True,
                )
                return
            if not books and query == self.device_book_search_query:
                import re

                modified = re.sub(r'\s*\([^)]*\)$', '', self.device_book_title).replace('(', r'\(').replace(')', r'\)')
                if modified:
                    with suppress(ParseException):
                        books = self.search_library(modified)
                if not books:
                    again = False
                    if ':' in modified:
                        modified = modified.partition(':')[0]
                        again = True
                    elif ':' in self.device_book_title:
                        modified = self.device_book_title.partition(':')[0]
                        modified = modified.replace('(', r'\(').replace(')', r'\)')
                        again = True
                    if again:
                        with suppress(ParseException):
                            books = self.search_library(modified)
            self.books_table.setRowCount(len(books))

            self.books_table.setSortingEnabled(False)
            for row, b in enumerate(books):
                mi = self.library_db.get_metadata(b, index_is_id=True, get_user_categories=False)
                a = TableItem(mi.title, mi.title_sort)
                a.setData(Qt.ItemDataRole.UserRole, b)
                self.books_table.setItem(row, 0, a)
                a = TableItem(' & '.join(mi.authors), mi.author_sort)
                self.books_table.setItem(row, 1, a)
                series = mi.format_field('series')[1]
                if series is None:
                    series = ''
                a = TableItem(series, mi.series, mi.series_index)
                self.books_table.setItem(row, 2, a)
                self.books_table.setRowHeight(row, self.books_table_row_height)

            self.books_table.setSortingEnabled(True)
        finally:
            self.search_button.setEnabled(True)
            QApplication.restoreOverrideCursor()

    # Deal with sizing the table columns. Done here because the numbers are not
    # correct until the first paint.
    def resizeEvent(self, a0: QResizeEvent | None = None) -> None:
        QDialog.resizeEvent(self, a0)
        if self.books_table_column_widths is not None:
            for c, w in enumerate(self.books_table_column_widths):
                self.books_table.setColumnWidth(c, w)
        else:
            # the vertical scroll bar might not be rendered, so might not yet
            # have a width. Assume 25. Not a problem because user-changed column
            # widths will be remembered
            vertical_header = self.books_table.verticalHeader()
            assert vertical_header is not None
            w = self.books_table.width() - 25 - vertical_header.width()
            w //= self.books_table.columnCount()
            for c in range(self.books_table.columnCount()):
                self.books_table.setColumnWidth(c, w)
        self.save_state()

    def selection_changed(self) -> None:
        x = self.books_table.selectedIndexes()
        if x:
            id_ = x[0].data(Qt.ItemDataRole.UserRole)
            self.current_library_book_id = id_

    def book_clicked(self, row: int, column: int) -> None:
        self.book_selected = True
        item = self.books_table.item(row, 0)
        assert item is not None
        id_ = int(item.data(Qt.ItemDataRole.UserRole))
        self.current_library_book_id = id_

    def book_doubleclicked(self, row: int, column: int) -> None:
        self.book_clicked(row, column)
        self.accept()

    def save_state(self) -> None:
        self.books_table_column_widths = []
        for c in range(self.books_table.columnCount()):
            self.books_table_column_widths.append(self.books_table.columnWidth(c))
        gprefs['match_books_dialog_books_table_widths'] = self.books_table_column_widths
        self.save_geometry(gprefs, 'match_books_dialog_geometry')
        self.search_text.save_history()

    def close(self) -> None:  # ty: ignore[incompatible-method-override] shadows QWidget.close(), renaming would break API
        self.save_state()
        # clean up to prevent memory leaks
        self.device_db = self.view = self.gui = None

    def accept(self) -> None:
        if not self.current_library_book_id:
            d = error_dialog(self.gui, _('Match books'), _('You must select a matching book'))
            d.exec()
            return
        mi = self.library_db.get_metadata(self.current_library_book_id, index_is_id=True, get_user_categories=False, get_cover=True)
        assert self.device_db is not None
        book = self.device_db[self.current_device_book_id]
        book.smart_update(mi, replace_metadata=True)
        gui = self.gui
        assert gui is not None
        gui.update_thumbnail(book)
        book.in_library_waiting = True
        view = self.view
        assert view is not None
        view.model().current_changed(self.current_device_book_index, self.current_device_book_index)
        self.save_state()
        QDialog.accept(self)

    def reject(self) -> None:
        self.close()
        QDialog.reject(self)
