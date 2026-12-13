#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import os

from qt.core import QCheckBox, QDialog, QDialogButtonBox, QHBoxLayout, QIcon, QLabel, QLineEdit, QPlainTextEdit, QPushButton, Qt, QVBoxLayout, QWidget

from calibre.constants import iswindows
from calibre.ebooks.metadata import check_isbn, normalize_isbn
from calibre.gui2 import error_dialog, gprefs, qapplication_or_fail, question_dialog
from calibre.utils.localization import _


class AddFromISBN(QDialog):
    def __init__(self, parent: QWidget | None = None) -> None:
        QDialog.__init__(self, parent)
        self.setup_ui()

        path = 'C:\\Users\\kovid\\e-books\\some_book.epub' if iswindows else '/Users/kovid/e-books/some_book.epub'
        self.label.setText(str(self.label.text()) % path)

        self.isbns: list[str] = []
        self.books: list[dict[str, str | None]] = []
        self.set_tags: list[str] = []

    def setup_ui(self) -> None:
        self.resize(678, 430)
        self.setWindowTitle(_('Add books by ISBN'))
        self.setWindowIcon(QIcon.ic('add_book.png'))
        self.l = l = QVBoxLayout(self)
        self.h = h = QHBoxLayout()
        l.addLayout(h)
        self.bb = bb = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self)
        _ok_btn = bb.button(QDialogButtonBox.StandardButton.Ok)
        assert _ok_btn is not None
        _ok_btn.setText(_('&OK'))
        l.addWidget(bb), bb.accepted.connect(self.accept), bb.rejected.connect(self.reject)
        self.ll = l = QVBoxLayout()
        h.addLayout(l)
        self.isbn_box = i = QPlainTextEdit(self)
        i.setFocus(Qt.FocusReason.OtherFocusReason)
        l.addWidget(i)
        self.paste_button = b = QPushButton(_('&Paste from clipboard'), self)
        l.addWidget(b), b.clicked.connect(self.paste)
        self.lll = l = QVBoxLayout()
        h.addLayout(l)
        self.label = la = QLabel(
            _(
                '<p>Enter a list of ISBNs in the box to the left, one per line. calibre will automatically'
                ' create entries for books based on the ISBN and download metadata and covers for them.</p>\n'
                '<p>Any invalid ISBNs in the list will be ignored.</p>\n'
                '<p>You can also specify a file that will be added with each ISBN. To do this enter the full'
                ' path to the file after a <code>&gt;&gt;</code>. For example:</p>\n'
                '<p><code>9788842915232 &gt;&gt; %s</code></p>'
                '<p>Repeated ISBNs create only a single book entry, using the first file specified for them.</p>\n'
                '<p>To use identifiers other than ISBN use key:value syntax, For example:</p>\n'
                '<p><code>amazon:B001JK9C72</code></p>'
            ),
            self,
        )

        l.addWidget(la), la.setWordWrap(True)
        l.addSpacing(20)
        self.la2 = la = QLabel(_('&Tags to set on created book entries:'), self)
        l.addWidget(la)
        self.add_tags = le = QLineEdit(self)
        le.setText(', '.join(gprefs.get('add from ISBN tags', [])))
        la.setBuddy(le)
        l.addWidget(le)
        self._check_for_existing = ce = QCheckBox(_('Check for books with the same ISBN or other identifier already in library'), self)
        ce.setChecked(gprefs.get('add from ISBN dup check', False))
        l.addWidget(ce)
        self._convert_to_13 = c13 = QCheckBox(_('Convert ISBN-10 to ISBN-13 automatically'), self)
        c13.setChecked(gprefs.get('convert_isbn_10_to_13', False))
        l.addWidget(c13)

        l.addStretch(10)

    def paste(self, *args: object) -> None:
        app = qapplication_or_fail()
        c = app.clipboard()
        assert c is not None
        txt = str(c.text()).strip()
        if txt:
            old = str(self.isbn_box.toPlainText()).strip()
            new = old + '\n' + txt
            self.isbn_box.setPlainText(new)

    @property
    def check_for_existing(self) -> bool:
        return self._check_for_existing.isChecked()

    @property
    def convert_to_13(self) -> bool:
        return self._convert_to_13.isChecked()

    def accept(self, *args: object) -> None:
        tags = str(self.add_tags.text()).strip().split(',')
        tags = list(filter(None, [x.strip() for x in tags]))
        with gprefs:
            gprefs['add from ISBN tags'] = tags
            gprefs['add from ISBN dup check'] = self.check_for_existing
            gprefs['convert_isbn_10_to_13'] = self.convert_to_13
        self.set_tags = tags
        bad = set()
        isbns: list[str] = []
        books: list[dict[str, str | None]] = []
        for line in str(self.isbn_box.toPlainText()).strip().splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split('>>')
            if len(parts) > 2:
                parts = [parts[0] + '>>'.join(parts[1:])]
            parts = [x.strip() for x in parts]
            if not parts[0]:
                continue
            if ':' in parts[0]:
                prefix, val = parts[0].partition(':')[::2]
                prefix, val = prefix.strip().lower(), val.strip()
            else:
                prefix, val = 'isbn', parts[0]
            path = None
            if len(parts) > 1 and parts[1] and os.access(parts[1], os.R_OK) and os.path.isfile(parts[1]):
                path = parts[1]

            if prefix == 'isbn':
                isbn = check_isbn(val)
                if isbn is not None:
                    if gprefs['convert_isbn_10_to_13']:
                        isbn = normalize_isbn(isbn)
                    isbn = isbn.upper()
                    if isbn not in isbns:
                        isbns.append(isbn)
                        books.append({'isbn': isbn, 'path': path, '': 'isbn'})
                    elif path:
                        # Repeated ISBN, use its file if the earlier entry has none
                        for book in books:
                            if book.get('isbn') == isbn and not book['path']:
                                book['path'] = path
                else:
                    bad.add(parts[0])
            elif prefix != 'path':
                books.append({prefix: val, 'path': path, '': prefix})
        if bad:
            if books:
                if not question_dialog(
                    self,
                    _('Some invalid ISBNs'),
                    _('Some of the ISBNs you entered were invalid. They will be ignored. Click "Show details" to see which ones. Do you want to proceed?'),
                    det_msg='\n'.join(bad),
                    show_copy_button=True,
                ):
                    return
            else:
                error_dialog(
                    self,
                    _('All invalid ISBNs'),
                    _('All the ISBNs you entered were invalid. No books can be added.'),
                    show=True,
                )
                return
        self.isbns, self.books = isbns, books
        QDialog.accept(self, *args)
