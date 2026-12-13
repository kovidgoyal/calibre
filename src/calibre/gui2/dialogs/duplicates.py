#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import os.path
from typing import TYPE_CHECKING

from qt.core import QApplication, QCheckBox, QDialog, QDialogButtonBox, QFont, QGridLayout, QIcon, QLabel, Qt, QTreeWidget, QTreeWidgetItem

from calibre.ebooks.metadata import authors_to_string
from calibre.gui2 import gprefs
from calibre.utils.icu import primary_sort_key
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from qt.core import QWidget

    from calibre.db.legacy import LibraryDatabase
    from calibre.ebooks.metadata.book.base import Metadata

    DuplicateEntry = tuple[Metadata, str | None, Sequence[str]]
    # An incoming book and the id of the existing book it should be merged into
    MergeEntry = tuple[Metadata, str | None, Sequence[str], int]

# Types of the items in the tree of duplicates
INCOMING_BOOK = QTreeWidgetItem.ItemType.UserType.value
INFO_ROW = INCOMING_BOOK + 1
EXISTING_BOOK = INCOMING_BOOK + 2
REPLACE_FORMATS_PREF = 'duplicates_question_replace_formats'


class DuplicatesQuestion(QDialog):
    def __init__(
        self,
        db: LibraryDatabase,
        duplicates: Sequence[DuplicateEntry],
        parent: QWidget | None = None,
        allow_merge: bool = True,
        extra_message: str = '',
    ) -> None:
        QDialog.__init__(self, parent)
        self.allow_merge = allow_merge
        self.ignore_item_changes = False
        self.l = l = QGridLayout()
        self.setLayout(l)
        t = ngettext('Duplicate found', '{} duplicates found', len(duplicates)).format(len(duplicates))
        self.setWindowTitle(t)
        self.i = i = QIcon.ic('dialog_question.png')
        self.setWindowIcon(i)

        self.l1 = l1 = QLabel()
        msg = _('Books with the same titles as the following already exist in calibre. Select which books you want added anyway.')
        if allow_merge:
            msg += ' ' + _(
                'To instead update a book already in calibre with the files from the book being added, select that existing book.'
                ' Its metadata will not be changed.'
            )
        if extra_message:
            msg += ' ' + extra_message
        self.l2 = l2 = QLabel(msg)
        l2.setWordWrap(True)
        l1.setPixmap(i.pixmap(128, 128))
        l.addWidget(l1, 0, 0)
        l.addWidget(l2, 0, 1)

        self.dup_list = dl = QTreeWidget(self)
        l.addWidget(dl, 1, 0, 1, 2)
        dl.setHeaderHidden(True)
        dl.addTopLevelItems(list(self.process_duplicates(db, duplicates)))
        dl.expandAll()
        dl.setIndentation(30)
        dl.itemChanged.connect(self.item_changed)

        self.replace_formats = rf = QCheckBox(_('&Replace existing formats when updating books'), self)
        rf.setToolTip(
            _(
                'When updating a book already in calibre, replace any of its formats that are also present in the book being added.'
                ' The replaced files are moved to the calibre trash. If unchecked, only formats the existing book does not already have are added.'
            )
        )
        rf.setChecked(bool(gprefs.get(REPLACE_FORMATS_PREF, True)))
        rf.setVisible(allow_merge)
        l.addWidget(rf, 2, 0, 1, 2)

        self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        l.addWidget(bb, 3, 0, 1, 2)
        l.setColumnStretch(1, 10)
        self.ab = ab = bb.addButton(_('Select &all'), QDialogButtonBox.ButtonRole.ActionRole)
        assert ab is not None
        ab.clicked.connect(self.select_all), ab.setIcon(QIcon.ic('plus.png'))
        self.nb = ab = bb.addButton(_('Select &none'), QDialogButtonBox.ButtonRole.ActionRole)
        assert ab is not None
        ab.clicked.connect(self.select_none), ab.setIcon(QIcon.ic('minus.png'))
        self.cb = cb = bb.addButton(_('&Copy to clipboard'), QDialogButtonBox.ButtonRole.ActionRole)
        assert cb is not None
        cb.setIcon(QIcon.ic('edit-copy.png'))
        cb.clicked.connect(self.copy_to_clipboard)

        self.resize(self.sizeHint())
        self.restore_geometry(gprefs, 'duplicates-question-dialog-geometry')
        self.exec()

    def copy_to_clipboard(self) -> None:
        clipboard = QApplication.clipboard()
        assert clipboard is not None
        clipboard.setText(self.as_text)

    @property
    def incoming_items(self) -> Iterator[QTreeWidgetItem]:
        for i in range(self.dup_list.topLevelItemCount()):
            x = self.dup_list.topLevelItem(i)
            assert x is not None
            yield x

    def existing_items(self, parent: QTreeWidgetItem) -> Iterator[QTreeWidgetItem]:
        for j in range(parent.childCount()):
            c = parent.child(j)
            assert c is not None
            if c.type() == EXISTING_BOOK:
                yield c

    def item_changed(self, item: QTreeWidgetItem, column: int) -> None:
        # Adding an incoming book as a new book and merging it into one of the
        # existing books are mutually exclusive, so checking any of these
        # unchecks the others.
        if self.ignore_item_changes or item.checkState(0) != Qt.CheckState.Checked:
            return
        parent = item.parent() if item.type() == EXISTING_BOOK else item if item.type() == INCOMING_BOOK else None
        if parent is None:
            return
        self.ignore_item_changes = True
        try:
            if parent is not item:
                parent.setCheckState(0, Qt.CheckState.Unchecked)
            for c in self.existing_items(parent):
                if c is not item:
                    c.setCheckState(0, Qt.CheckState.Unchecked)
        finally:
            self.ignore_item_changes = False

    def select_all(self) -> None:
        for x in self.incoming_items:
            x.setCheckState(0, Qt.CheckState.Checked)

    def select_none(self) -> None:
        for x in self.incoming_items:
            x.setCheckState(0, Qt.CheckState.Unchecked)
            for c in self.existing_items(x):
                c.setCheckState(0, Qt.CheckState.Unchecked)

    def reject(self) -> None:
        self.save_geometry()
        self.select_none()
        QDialog.reject(self)

    def accept(self) -> None:
        self.save_geometry()
        if self.allow_merge:
            gprefs.set(REPLACE_FORMATS_PREF, self.replace_formats.isChecked())
        QDialog.accept(self)

    def save_geometry(self, prefs: object = None, name: object = None) -> None:
        super().save_geometry(gprefs, 'duplicates-question-dialog-geometry')

    def process_duplicates(self, db: LibraryDatabase, duplicates: Sequence[DuplicateEntry]) -> Iterator[QTreeWidgetItem]:
        ta = _('%(title)s by %(author)s [%(formats)s]')
        bf = QFont(self.dup_list.font())
        bf.setBold(True)
        itf = QFont(self.dup_list.font())
        itf.setItalic(True)

        for mi, cover, formats in duplicates:
            # formats is a list of file paths
            # Grab just the extension and display to the user
            # Based only off the file name, no file type tests are done.
            incoming_formats = ', '.join(os.path.splitext(path)[-1].replace('.', '').upper() for path in formats)
            item = QTreeWidgetItem([ta % dict(title=mi.title, author=mi.format_field('authors')[1], formats=incoming_formats)], INCOMING_BOOK)
            item.setCheckState(0, Qt.CheckState.Checked)
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            item.setData(0, Qt.ItemDataRole.FontRole, bf)
            item.setData(0, Qt.ItemDataRole.UserRole, (mi, cover, formats))
            matching_books = db.books_with_same_title(mi)

            def add_child(text: str, item_type: int = INFO_ROW) -> QTreeWidgetItem:
                c = QTreeWidgetItem([text], item_type)
                c.setFlags(Qt.ItemFlag.ItemIsEnabled)
                item.addChild(c)  # ruff: ignore[function-uses-loop-variable]
                return c

            add_child(_('Already in calibre:')).setData(0, Qt.ItemDataRole.FontRole, itf)

            author_text: dict[int, str] = {}
            for book_id in matching_books:
                author_text[book_id] = authors_to_string([a.replace('|', ',') for a in (db.authors(book_id, index_is_id=True) or '').split(',')])

            def key(x: int) -> bytes:
                return primary_sort_key(str(author_text[x]))  # ruff: ignore[function-uses-loop-variable]

            for book_id in sorted(matching_books, key=key):
                c = add_child(
                    ta
                    % dict(
                        title=db.title(book_id, index_is_id=True),
                        author=author_text[book_id],
                        formats=db.formats(book_id, index_is_id=True, verify_formats=False),
                    ),
                    EXISTING_BOOK,
                )
                if self.allow_merge:
                    c.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                    c.setCheckState(0, Qt.CheckState.Unchecked)
                    c.setData(0, Qt.ItemDataRole.UserRole, book_id)
                    c.setToolTip(0, _('Update this book with the files from the book being added, instead of adding it as a new book'))
            add_child('')

            yield item

    @property
    def duplicates(self) -> Iterator[DuplicateEntry]:
        "The incoming books that should be added as new books"
        for x in self.incoming_items:
            if x.checkState(0) == Qt.CheckState.Checked:
                yield x.data(0, Qt.ItemDataRole.UserRole)

    @property
    def merges(self) -> Iterator[MergeEntry]:
        "The incoming books that should be merged into existing books, with the id of the existing book"
        for x in self.incoming_items:
            for c in self.existing_items(x):
                if c.checkState(0) == Qt.CheckState.Checked:
                    mi, cover, formats = x.data(0, Qt.ItemDataRole.UserRole)
                    yield mi, cover, formats, int(c.data(0, Qt.ItemDataRole.UserRole))

    @property
    def replace_existing_formats(self) -> bool:
        return self.replace_formats.isChecked()

    @property
    def as_text(self) -> str:
        entries = []
        for x in self.incoming_items:
            check = '✓' if x.checkState(0) == Qt.CheckState.Checked else '✗'
            title = f'{check} {x.text(0)}'
            dups = []
            for j in range(x.childCount()):
                child = x.child(j)
                assert child is not None
                prefix = '✓ ' if child.type() == EXISTING_BOOK and child.checkState(0) == Qt.CheckState.Checked else ''
                dups.append('\t' + prefix + str(child.text(0)))
            entries.append(title + '\n' + '\n'.join(dups))
        return '\n\n'.join(entries)


if __name__ == '__main__':
    from calibre.ebooks.metadata.book.base import Metadata as M
    from calibre.library import db

    app = QApplication([])
    db = db()
    d = DuplicatesQuestion(
        db,
        [(M('Life of Pi', ['Yann Martel']), None, []), (M('Heirs of the blade', ['Adrian Tchaikovsky']), None, [])],
    )
    print(tuple(d.duplicates))
    print(tuple(d.merges))
