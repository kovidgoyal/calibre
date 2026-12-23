#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import os
from collections import defaultdict
from functools import partial
from typing import TYPE_CHECKING, cast

from qt.core import QDialog, QPixmap, QTimer

from calibre import as_unicode, guess_type, prepare_string_for_xml
from calibre.constants import iswindows
from calibre.ebooks import BOOK_EXTENSIONS
from calibre.ebooks.metadata import MetaInformation, normalize_isbn
from calibre.gui2 import (
    choose_dir,
    choose_files,
    choose_files_and_remember_all_files,
    error_dialog,
    gprefs,
    info_dialog,
    qapplication_or_fail,
    question_dialog,
    warning_dialog,
)
from calibre.gui2.actions import InterfaceAction
from calibre.gui2.dialogs.add_empty_book import AddEmptyBookDialog
from calibre.gui2.dialogs.confirm_delete import confirm
from calibre.gui2.dialogs.progress import ProgressDialog
from calibre.ptempfile import PersistentTemporaryFile, delete_temp_file
from calibre.utils.config_base import tweaks
from calibre.utils.filenames import ascii_filename, make_long_path_useable
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Sequence

    from qt.core import QDropEvent

    from calibre.gui2.add import Adder
    from calibre.gui2.device import DeviceJob
    from calibre.gui2.library.models import DeviceBooksModel
    from calibre.gui2.library.views import DeviceBooksView

    ISBNBook = dict[str, str | None]


def get_filters() -> list[tuple[str, list[str]]]:
    archives = ['zip', 'rar', '7z']
    return [
        (_('Books'), [x for x in BOOK_EXTENSIONS if x not in archives]),
        (_('EPUB books'), ['epub', 'kepub']),
        (_('Kindle books'), ['mobi', 'prc', 'azw', 'azw3', 'kfx', 'tpz', 'azw1', 'azw4']),
        (_('PDF books'), ['pdf', 'azw4']),
        (_('HTML books'), ['htm', 'html', 'xhtm', 'xhtml']),
        (_('LIT books'), ['lit']),
        (_('Text books'), ['txt', 'text', 'rtf', 'md', 'markdown', 'textile', 'txtz']),
        (_('Comics'), ['cbz', 'cbr', 'cbc', 'cb7']),
        (_('Archives'), archives),
        (_('Wordprocessor files'), ['odt', 'doc', 'docx']),
        (_('FB2 books'), ['fb2', 'fb2.zip']),
    ]


class AddAction(InterfaceAction):
    name = 'Add Books'
    action_spec = (
        _('Add books'),
        'add_book.png',
        _('Add books to the calibre library/device from files on your computer'),
        _('A'),
    )
    action_type = 'current'
    action_add_menu = True
    action_menu_clone_qaction = _('Add books from a single folder')

    def genesis(self) -> None:
        self._add_filesystem_book = self.Dispatcher(self.__add_filesystem_book)
        self.add_menu = self.qaction.menu()
        assert self.add_menu is not None
        ma = partial(self.create_menu_action, self.add_menu)
        ma('recursive-add', _('Add from folders and sub-folders'), icon='mimetypes/dir.png').triggered.connect(self.add_recursive_question)
        ma('archive-add-book', _('Add multiple books from archive (ZIP/RAR/7z)'), icon='mimetypes/zip.png').triggered.connect(self.add_from_archive)
        self.add_menu.addSeparator()
        ma('add-empty', _('Add empty book (Book entry with no formats)'), shortcut='Shift+Ctrl+E').triggered.connect(self.add_empty)
        ma('add-isbn', _('Add from ISBN'), icon='identifiers.png').triggered.connect(self.add_from_isbn)
        self.add_menu.addSeparator()
        ma('add-formats', _('Add files to selected book records'), triggered=self.add_formats, shortcut='Shift+A')
        ma(
            'add-formats-clipboard',
            _('Add files to selected book records from clipboard'),
            triggered=self.add_formats_from_clipboard,
            shortcut='Shift+Alt+A',
            icon='edit-paste.png',
        )
        ma('add-extra-files-to-books', _('Add data files to selected book records')).triggered.connect(self.add_extra_files)
        ma('add-empty-format-to-books', _('Add an empty file to selected book records')).triggered.connect(self.add_empty_format_choose)
        self.add_menu.addSeparator()
        ma('add-config', _('Control the adding of books'), icon='config.png', triggered=self.add_config)
        self.qaction.triggered.connect(self.add_books)

    def location_selected(self, loc: str) -> None:
        enabled = loc == 'library'
        assert self.add_menu is not None
        for action in list(self.add_menu.actions())[1:]:
            action.setEnabled(enabled)

    def add_config(self) -> None:
        self.gui.iactions['Preferences'].do_config(initial_plugin=('Import/Export', 'Adding'), close_after_initial=True)

    def _check_add_formats_ok(self) -> list[int]:
        if self.gui.current_view() is not self.gui.library_view:
            return []
        view = self.gui.library_view
        rows = view.selectionModel().selectedRows()
        if not rows:
            error_dialog(self.gui, _('No books selected'), _('Cannot add files as no books are selected'), show=True)
        ids = [view.model().id(r) for r in rows]
        return ids

    def add_formats_from_clipboard(self) -> int | None:
        ids = self._check_add_formats_ok()
        if not ids:
            return
        _clipboard = qapplication_or_fail().clipboard()
        assert _clipboard is not None
        md = _clipboard.mimeData()
        assert md is not None
        files_to_add = []
        images = []
        if md.hasUrls():
            for url in md.urls():
                if url.isLocalFile():
                    path = url.toLocalFile()
                    if os.access(path, os.R_OK):
                        mt = guess_type(path)[0]
                        if mt and mt.startswith('image/'):
                            images.append(path)
                        else:
                            files_to_add.append(path)
        if not files_to_add and not images:
            return error_dialog(self.gui, _('No files in clipboard'), _('No files have been copied to the clipboard'), show=True)
        if files_to_add:
            self._add_formats(files_to_add, ids)
        if images:
            if len(ids) > 1 and not question_dialog(
                self.gui,
                _('Are you sure?'),
                _('Are you sure you want to set the same cover for all %d books?') % len(ids),
            ):
                return
            with open(images[0], 'rb') as f:
                cdata = f.read()
            self.gui.current_db.new_api.set_cover({book_id: cdata for book_id in ids})
            self.gui.refresh_cover_browser()
            m = self.gui.library_view.model()
            current = self.gui.library_view.currentIndex()
            m.current_changed(current, current)

    def add_formats(self, *args: object) -> None:
        ids = self._check_add_formats_ok()
        if not ids:
            return
        books = choose_files_and_remember_all_files(self.gui, 'add formats dialog dir', _('Select book files'), filters=get_filters())
        if books:
            self._add_formats(books, ids)

    def _add_extra_files(self, book_ids: Collection[int], paths: Iterable[str]) -> None:
        rmap = {'data/' + os.path.basename(x): x for x in paths}
        db = self.gui.current_db.new_api
        for book_id in book_ids:
            db.add_extra_files(book_id, rmap)
        self.gui.library_view.model().refresh_ids(book_ids, current_row=self.gui.library_view.currentIndex().row())

    def add_extra_files(self) -> None:
        ids = self._check_add_formats_ok()
        if not ids:
            return
        books = choose_files_and_remember_all_files(self.gui, 'add extra data files dialog dir', _('Select extra data files'), filters=get_filters())
        if books:
            self._add_extra_files(ids, books)

    def _add_formats(self, paths: Iterable[str], ids: Sequence[int]) -> None:
        if len(ids) > 1 and not question_dialog(
            self.gui,
            _('Are you sure?'),
            _('Are you sure you want to add the same files to all %d books? If the format already exists for a book, it will be replaced.') % len(ids),
        ):
            return
        paths = list(map(make_long_path_useable, paths))

        db = self.gui.current_db
        if len(ids) == 1:
            formats = db.formats(ids[0], index_is_id=True)
            if formats:
                formats = {x.upper() for x in formats.split(',')}
                nformats = {f.rpartition('.')[-1].upper() for f in paths}
                override = formats.intersection(nformats)
                if override:
                    title = db.title(ids[0], index_is_id=True)
                    msg = ngettext(
                        'The {0} format will be replaced in the book {1}. Are you sure?',
                        'The {0} formats will be replaced in the book {1}. Are you sure?',
                        len(override),
                    ).format(', '.join(override), title)
                    if not confirm(msg, 'confirm_format_override_on_add', title=_('Are you sure?'), parent=self.gui):
                        return

        fmt_map = {os.path.splitext(fpath)[1][1:].upper(): fpath for fpath in paths}

        for id_ in ids:
            for fmt, fpath in fmt_map.items():
                if fmt:
                    db.add_format_with_hooks(id_, fmt, fpath, index_is_id=True, notify=True)
            if not db.has_cover(id_):
                from calibre.ebooks.metadata.meta import get_metadata

                for fmt, fpath in fmt_map.items():
                    if fmt:
                        try:
                            with open(fpath, 'rb') as f:
                                mi = get_metadata(f, stream_type=fmt.lower())
                            if mi.cover_data[1]:
                                db.new_api.set_cover({id_: mi.cover_data[1]})
                                break
                        except Exception:
                            pass
        current_idx = self.gui.library_view.currentIndex()
        if current_idx.isValid():
            self.gui.library_view.model().current_changed(current_idx, current_idx)

    def is_ok_to_add_empty_formats(self) -> int | bool | None:
        if self.gui.stack.currentIndex() != 0:
            return
        view = self.gui.library_view
        rows = view.selectionModel().selectedRows()
        if not rows:
            return error_dialog(self.gui, _('No books selected'), _('Cannot add files as no books are selected'), show=True)

        ids = [view.model().id(r) for r in rows]

        if len(ids) > 1 and not question_dialog(
            self.gui,
            _('Are you sure?'),
            _('Are you sure you want to add the same empty file to all %d books? If the format already exists for a book, it will be replaced.') % len(ids),
        ):
            return
        return True

    def add_empty_format_choose(self) -> None:
        if not self.is_ok_to_add_empty_formats():
            return
        from calibre.ebooks.oeb.polish.create import valid_empty_formats
        from calibre.gui2.dialogs.choose_format import ChooseFormatDialog

        d = ChooseFormatDialog(self.gui, _('Choose format of empty file'), sorted(valid_empty_formats))
        if d.exec() != QDialog.DialogCode.Accepted or not (fmt := d.format()):
            return
        self._add_empty_format(fmt)

    def add_empty_format(self, format_: str) -> None:
        if not self.is_ok_to_add_empty_formats():
            return
        self._add_empty_format(format_)

    def _add_empty_format(self, format_: str) -> None:
        view = self.gui.library_view
        rows = view.selectionModel().selectedRows()
        ids = [view.model().id(r) for r in rows]
        db = self.gui.current_db
        if len(ids) == 1:
            formats = db.formats(ids[0], index_is_id=True)
            if formats:
                formats = {x.lower() for x in formats.split(',')}
                if format_ in formats:
                    title = db.title(ids[0], index_is_id=True)
                    msg = _('The {0} format will be replaced in the book: {1}. Are you sure?').format(format_, title)
                    if not confirm(msg, 'confirm_format_override_on_add', title=_('Are you sure?'), parent=self.gui):
                        return

        for id_ in ids:
            self.add_empty_format_to_book(id_, format_)

        current_idx = self.gui.library_view.currentIndex()
        if current_idx.isValid():
            view.model().current_changed(current_idx, current_idx)

    def add_empty_format_to_book(self, book_id: int, fmt: str) -> None:
        from calibre.ebooks.oeb.polish.create import create_book

        db = self.gui.current_db
        pt = PersistentTemporaryFile(suffix='.' + fmt.lower())
        pt.close()
        try:
            mi = db.new_api.get_metadata(book_id, get_cover=False, get_user_categories=False, cover_as_data=False)
            create_book(mi, pt.name, fmt=fmt.lower())
            db.add_format_with_hooks(book_id, fmt, pt.name, index_is_id=True, notify=True)
        finally:
            os.remove(pt.name)

    def add_archive(self, single: bool) -> None:
        paths = choose_files(
            self.gui,
            'recursive-archive-add',
            _('Choose archive file'),
            filters=[(_('Archives'), ('zip', 'rar', '7z'))],
            all_files=False,
            select_only_single_file=False,
        )
        if paths:
            self.do_add_recursive(paths, single, list_of_archives=True)

    def add_from_archive(self) -> None:
        single = question_dialog(self.gui, _('Type of archive'), _('Will the archive have a single book per internal folder?'))
        paths = choose_files(
            self.gui,
            'recursive-archive-add',
            _('Choose archive file'),
            filters=[(_('Archives'), ('zip', 'rar', '7z'))],
            all_files=False,
            select_only_single_file=False,
        )
        if paths:
            self.do_add_recursive(paths, single, list_of_archives=True)

    def add_recursive(self, single: bool) -> int | None:
        root = choose_dir(self.gui, 'recursive book import root dir dialog', _('Select root folder'))
        if not root:
            return
        lp = os.path.normcase(os.path.abspath(self.gui.current_db.library_path))
        if lp.startswith(os.path.normcase(os.path.abspath(root)) + os.pathsep):
            return error_dialog(
                self.gui,
                _('Cannot add'),
                _('Cannot add books from the folder: %s as it contains the currently opened calibre library') % root,
                show=True,
            )
        self.do_add_recursive(root, single)

    def do_add_recursive(self, root: str | Iterable[str], single: bool, list_of_archives: bool = False) -> None:
        from calibre.gui2.add import Adder

        Adder(
            root,
            single_book_per_directory=single,
            db=self.gui.current_db,
            list_of_archives=list_of_archives,
            callback=self._files_added,
            parent=self.gui,
            pool=self.gui.spare_pool(),
        )

    def add_recursive_single(self, *args: object) -> None:
        """
        Add books from the local filesystem to either the library or the device
        recursively assuming one book per folder.
        """
        self.add_recursive(True)

    def add_recursive_multiple(self, *args: object) -> None:
        """
        Add books from the local filesystem to either the library or the device
        recursively assuming multiple books per folder.
        """
        self.add_recursive(False)

    def add_recursive_question(self) -> None:
        single = question_dialog(
            self.gui,
            _('Multi-file books?'),
            _('Assume all e-book files in a single folder are multiple formats of the same book?'),
        )
        self.add_recursive(single)

    def add_empty(self, *args: object) -> None:
        """
        Add an empty book item to the library. This does not import any formats
        from a book file.
        """
        author = series = title = None
        index = self.gui.library_view.currentIndex()
        if index.isValid():
            raw = self.gui.current_db.authors(index.row())
            if raw:
                authors = [a.strip().replace('|', ',') for a in raw.split(',')]
                if authors:
                    author = authors[0]
            series = self.gui.current_db.series(index.row())
            title = self.gui.current_db.title(index.row())
        dlg = AddEmptyBookDialog(self.gui, self.gui.current_db, author, series, dup_title=title)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            temp_files = []
            num = dlg.qty_to_add
            series = dlg.selected_series
            title = dlg.selected_title or _('Unknown')
            db = self.gui.current_db
            ids: list[int] = []
            orig_fmts: Sequence[str] = []
            if dlg.duplicate_current_book:
                origmi = db.get_metadata(index.row(), get_cover=True, cover_as_data=True)
                if dlg.copy_formats.isChecked():
                    book_id = db.id(index.row())
                    orig_fmts = tuple(p for p in (db.new_api.format(book_id, fmt, as_path=True) for fmt in db.new_api.formats(book_id)) if p is not None)

            for x in range(num):
                if dlg.duplicate_current_book:
                    mi = origmi
                else:
                    mi = MetaInformation(title, dlg.selected_authors)
                    if series:
                        mi.series = series
                        mi.series_index = db.get_next_series_num_for(series)
                fmts: Sequence[str] = []
                empty_format = gprefs.get('create_empty_format_file', '')
                if dlg.duplicate_current_book and dlg.copy_formats.isChecked():
                    fmts = orig_fmts
                elif empty_format:
                    from calibre.ebooks.oeb.polish.create import create_book

                    pt = PersistentTemporaryFile(suffix='.' + empty_format)
                    pt.close()
                    temp_files.append(pt.name)
                    create_book(mi, pt.name, fmt=empty_format)
                    fmts = [pt.name]
                ids.append(db.import_book(mi, fmts))
            for path in orig_fmts:
                os.remove(path)
            self.refresh_gui(num)
            if ids:
                ids.reverse()
                self.gui.library_view.select_rows(ids)
            for path in temp_files:
                os.remove(path)

    def check_for_existing_isbns(self, books: Iterable[ISBNBook]) -> list[ISBNBook]:
        db = self.gui.current_db.new_api
        book_id_identifiers = db.all_field_for('identifiers', db.all_book_ids(tuple))
        existing_isbns = {normalize_isbn(ids.get('isbn', '')): book_id for book_id, ids in book_id_identifiers.items()}
        existing_isbns.pop('', None)
        ok = []
        duplicates = []
        checker_maps = {}
        for book in books:
            if 'isbn' in book:
                q = normalize_isbn(book['isbn'])
                if q and q in existing_isbns:
                    duplicates.append((book, existing_isbns[q]))
                else:
                    ok.append(book)
            else:
                key = book['']
                assert key is not None
                if key not in checker_maps:
                    checker_maps[key] = {ids.get(key, ''): book_id for book_id, ids in book_id_identifiers.items()}
                    checker_maps[key].pop('', None)
                q = book[key]
                if q in checker_maps[key]:
                    duplicates.append((book, checker_maps[key][q]))
                else:
                    ok.append(book)
        if duplicates:
            det_msg = '\n'.join(f'{book[""]}:{book[book[""] or ""]}: {db.field_for("title", book_id)}' for book, book_id in duplicates)
            if question_dialog(
                self.gui,
                _('Duplicates found'),
                _(
                    'Books with some of the specified ISBNs or other identifiers already exist in the calibre library.'
                    ' Click "Show details" for the full list. Do you want to add them anyway?'
                ),
                det_msg=det_msg,
            ):
                ok += [x[0] for x in duplicates]
        return ok

    def add_isbns(self, books: Iterable[ISBNBook], add_tags: Collection[str] | None = None, check_for_existing: bool = False) -> None:
        if add_tags is None:
            add_tags = []
        books = list(books)
        if check_for_existing:
            books = self.check_for_existing_isbns(books)
            if not books:
                return
        self.isbn_books = books
        self.add_by_isbn_ids = set()
        self.isbn_add_tags = add_tags
        QTimer.singleShot(10, self.do_one_isbn_add)
        self.isbn_add_dialog = ProgressDialog(_('Adding'), _('Creating book records from ISBNs'), max=len(books), cancelable=False, parent=self.gui)
        self.isbn_add_dialog.exec()

    def do_one_isbn_add(self) -> None:
        try:
            db = self.gui.current_db

            try:
                x = self.isbn_books.pop(0)
            except IndexError:
                self.gui.library_view.model().books_added(self.isbn_add_dialog.value)
                self.isbn_add_dialog.accept()
                self.gui.iactions['Edit Metadata'].download_metadata(ids=self.add_by_isbn_ids, ensure_fields=frozenset(['title', 'authors']))
                return

            mi = MetaInformation(None)
            if x[''] == 'isbn':
                mi.isbn = x['isbn']
            else:
                key = x['']
                val = x[key or '']
                assert key is not None and val is not None
                mi.set_identifiers({key: val})
            if self.isbn_add_tags:
                mi.tags = list(self.isbn_add_tags)
            fmts = [] if x['path'] is None else [x['path']]
            self.add_by_isbn_ids.add(db.import_book(mi, fmts))
            self.isbn_add_dialog.value += 1
            QTimer.singleShot(10, self.do_one_isbn_add)
        except Exception:
            self.isbn_add_dialog.accept()
            raise

    def files_dropped(self, paths: Sequence[str]) -> None:
        to_device = self.gui.stack.currentIndex() != 0
        self._add_books(paths, to_device)

    def remote_file_dropped_on_book(self, url: str, fname: str, cid: int | None = None) -> None:
        if self.gui.current_view() is not self.gui.library_view:
            return
        db = self.gui.current_db
        if cid is None:
            current_idx = self.gui.library_view.currentIndex()
            if not current_idx.isValid():
                return
            cid = db.id(current_idx.row())
        from calibre.gui2.dnd import DownloadDialog

        d = DownloadDialog(url, fname, self.gui)
        d.start_download()
        if d.err is None:
            if self.gui.current_db is not db:
                error_dialog(self.gui, _('Library changed'), _('Cannot add the file {} as the calibre library has changed.').format(fname), show=True)
                return
            self.files_dropped_on_book(None, [d.fpath], cid=cid)

    def files_dropped_on_book(self, event: QDropEvent | None, paths: Iterable[str], cid: int | None = None, do_confirm: bool = True) -> None:
        accept = False
        if self.gui.current_view() is not self.gui.library_view:
            return
        db = self.gui.current_db
        cover_changed = False
        current_idx = self.gui.library_view.currentIndex()
        if cid is None:
            if not current_idx.isValid():
                return
            cid = db.id(current_idx.row()) if cid is None else cid
        if not db.new_api.has_id(cid):
            error_dialog(self.gui, _('Book not found'), _('Cannot add files as the book has been deleted from the library.'), show=True)
            return
        formats = []
        from calibre.gui2.dnd import image_extensions

        image_exts = set(image_extensions()) - set(tweaks['cover_drop_exclude'])
        if iswindows:
            from calibre.gui2.add import resolve_windows_links

            paths = list(resolve_windows_links(paths, hwnd=int(self.gui.effectiveWinId())))
        for path in paths:
            ext = os.path.splitext(path)[1].lower()
            if ext:
                ext = ext[1:]
            if ext in image_exts:
                pmap = QPixmap()
                pmap.load(path)
                if not pmap.isNull():
                    accept = True
                    db.set_cover(cid, pmap)
                    cover_changed = True
            else:
                formats.append((ext, path))
                accept = True
        if accept and event is not None:
            event.accept()
        add_as_book = add_as_data_files = False
        if do_confirm and formats:
            ok, add_as = confirm(
                _('You have dropped some files onto the book <b>%s</b>. This will add or replace the files for this book. Do you want to proceed?')
                % db.title(cid, index_is_id=True),
                'confirm_drop_on_book',
                parent=self.gui,
                extra_button=_('Add as...'),
                extra_button_choices={
                    'book': ngettext('Add as new book', 'Add as new books', len(formats)),
                    'data_files': ngettext('Add as data file', 'Add as data files', len(formats)),
                },
            )
            if ok:
                if add_as == 'book':
                    add_as_book = [path for ext, path in formats]
                    formats = []
                elif add_as == 'data_files':
                    add_as_data_files = [path for ext, path in formats]
                    formats = []
            else:
                formats = []
        for ext, path in formats:
            db.add_format_with_hooks(cid, ext, path, index_is_id=True)
        if current_idx.isValid():
            self.gui.library_view.model().current_changed(current_idx, current_idx)
        if cover_changed:
            self.gui.refresh_cover_browser()
        if add_as_book:
            self.files_dropped(add_as_book)
        if add_as_data_files:
            self._add_extra_files({cid}, add_as_data_files)

    def __add_filesystem_book(self, paths: str | Iterable[str], allow_device: bool = True, delete_after_add: Iterable[str] = ()) -> None:
        if isinstance(paths, (str, bytes)):
            paths = cast('list[str]', [paths])
        books = [path for path in map(os.path.abspath, paths) if os.access(path, os.R_OK)]

        if books:
            to_device = allow_device and self.gui.stack.currentIndex() != 0
            self._add_books(books, to_device, delete_after_add=delete_after_add)
            if to_device:
                self.gui.status_bar.show_message(_('Uploading books to device.'), 2000)

    def add_filesystem_book(self, paths: str | Iterable[str], allow_device: bool = True, delete_after_add: Iterable[str] = ()) -> None:
        # delete_after_add is for temporary files that are to be deleted once
        # they have been added, see calibre --add-and-delete
        self._add_filesystem_book(paths, allow_device=allow_device, delete_after_add=delete_after_add)

    def add_from_isbn(self, *args: object) -> None:
        from calibre.gui2.dialogs.add_from_isbn import AddFromISBN

        d = AddFromISBN(self.gui)
        if d.exec() == QDialog.DialogCode.Accepted and d.books:
            self.add_isbns(d.books, add_tags=d.set_tags, check_for_existing=d.check_for_existing)

    def add_books(self, *args: object) -> None:
        """
        Add books from the local filesystem to either the library or the device.
        """
        filters = get_filters()
        to_device = self.gui.stack.currentIndex() != 0
        if to_device:
            dev = self.gui.device_manager.device
            assert dev is not None
            fmts = dev.settings().format_map
            filters = [(_('Supported books'), fmts)]

        books = choose_files_and_remember_all_files(self.gui, 'add books dialog dir', _('Select books'), filters=filters)
        if not books:
            return
        self._add_books(books, to_device)

    def _add_books(self, paths: Sequence[str], to_device: bool, on_card: str | None = None, delete_after_add: Iterable[str] = ()) -> None:
        if on_card is None:
            on_card = 'carda' if self.gui.stack.currentIndex() == 2 else 'cardb' if self.gui.stack.currentIndex() == 3 else None
        if not paths:
            return
        from calibre.gui2.add import Adder

        Adder(
            paths,
            db=None if to_device else self.gui.current_db,
            parent=self.gui,
            callback=partial(self._files_added, on_card=on_card, delete_after_add=delete_after_add),
            pool=self.gui.spare_pool(),
        )

    def refresh_gui(self, num: int, set_current_row: int = -1, recount: bool = True) -> None:
        tv = self.gui.tags_view
        orig = tv.disable_recounting
        if recount:
            # books_added() changes the count, which recounts the Tag browser
            # using a position based index. The added books can insert new
            # items, changing positions, so recount only once, below, using a
            # name based index instead.
            tv.disable_recounting = True
        try:
            self.gui.library_view.model().books_added(num)
        finally:
            tv.disable_recounting = orig
        if set_current_row > -1:
            self.gui.library_view.set_current_row(0)
        self.gui.refresh_cover_browser()
        if recount:
            tv.recount()

    def _files_added(self, adder: Adder, on_card: str | None = None, delete_after_add: Iterable[str] = ()) -> None:
        if adder.items:
            paths, infos, names = [], [], []
            for mi, cover_path, format_paths in adder.items:
                mi.cover = cover_path
                paths.append(format_paths[0]), infos.append(mi)
                names.append(ascii_filename(os.path.basename(paths[-1])))
            self.gui.upload_books(paths, names, infos, on_card=on_card)
            self.gui.status_bar.show_message(_('Uploading books to device.'), 2000)
            # The books are uploaded to the device from the files themselves,
            # asynchronously, so any temporary ones among them cannot be
            # deleted here. They are deleted when calibre exits instead, see
            # calibre.gui2.ui.Main.handle_cli_args()
            return

        # The adder is done, whether it succeeded, failed or was canceled, and
        # it no longer needs the files it was given, having copied whatever it
        # added into the library, so the temporary ones among them can go.
        for path in delete_after_add:
            delete_temp_file(path)

        if adder.number_of_books_added > 0:
            self.refresh_gui(adder.number_of_books_added, set_current_row=0)

        if adder.merged_books:
            merged = defaultdict(list)
            for title, author in adder.merged_books:
                merged[author].append(title)
            lines = []
            for author in sorted(merged, key=sort_key):
                lines.append(f'<b><i>{prepare_string_for_xml(author)}</i></b><ol style="margin-top: 0">')
                for title in sorted(merged[author]):
                    lines.append(f'<li>{prepare_string_for_xml(title)}</li>')
                lines.append('</ol>')
            pm = ngettext(
                'The following duplicate book was found.',
                'The following {} duplicate books were found.',
                len(adder.merged_books),
            ).format(len(adder.merged_books))
            info_dialog(
                self.gui,
                _('Merged some books'),
                pm
                + ' '
                + _(
                    'Incoming book formats were processed and merged into your '
                    'calibre database according to your auto-merge '
                    'settings. Click "Show details" to see the list of merged books.'
                ),
                det_msg='\n'.join(lines),
                show=True,
                only_copy_details=True,
            )

        if adder.updated_book_ids:
            # Existing books the user chose to update in the duplicates dialog
            self.gui.library_view.model().refresh_ids(adder.updated_book_ids)
            self.gui.refresh_cover_browser()

        if adder.number_of_books_added > 0 or adder.merged_books or adder.updated_book_ids:
            # The formats of the current book could have changed if
            # automerge is enabled or existing books were updated
            current_idx = self.gui.library_view.currentIndex()
            if current_idx.isValid():
                self.gui.library_view.model().current_changed(current_idx, current_idx)

    def _add_from_device_adder(self, adder: Adder, on_card: str | None = None, model: DeviceBooksModel | None = None) -> None:
        self._files_added(adder, on_card=on_card)
        # set the in-library flags, and as a consequence send the library's
        # metadata for this book to the device. This sets the uuid to the
        # correct value. Note that set_books_in_library might sync_booklists
        assert model is not None
        self.gui.set_books_in_library(booklists=[model.db], reset=True)
        self.gui.refresh_ondevice()

    def add_books_from_device(self, view: DeviceBooksView, paths: list[str] | None = None) -> int | None:
        device = self.gui.device_manager.device
        assert device is not None
        backloading_err = device.BACKLOADING_ERROR_MESSAGE
        if backloading_err is not None:
            return error_dialog(self.gui, _('Add to library'), backloading_err, show=True)
        if paths is None:
            rows = view.selectionModel().selectedRows()
            if not rows or len(rows) == 0:
                d = error_dialog(self.gui, _('Add to library'), _('No book selected'))
                d.exec()
                return
            paths = [p for p in view.model().paths(rows) if p is not None]
        ve = self.gui.device_manager.device.VIRTUAL_BOOK_EXTENSIONS

        def ext(x: str) -> str:
            ans = os.path.splitext(x)[1]
            ans = ans[1:] if len(ans) > 1 else ans
            return ans.lower()

        remove = {p for p in paths if ext(p) in ve}
        if remove:
            paths = [p for p in paths if p not in remove]
            vmsg = getattr(self.gui.device_manager.device, 'VIRTUAL_BOOK_EXTENSION_MESSAGE', None) or _(
                'The following books are virtual and cannot be added to the calibre library:'
            )
            info_dialog(self.gui, _('Not Implemented'), vmsg, '\n'.join(remove), show=True)
            if not paths:
                return
        if not paths or len(paths) == 0:
            d = error_dialog(self.gui, _('Add to library'), _('No book files found'))
            d.exec()
            return

        self.gui.device_manager.prepare_addable_books(self.Dispatcher(partial(self.books_prepared, view)), paths)
        self.bpd = ProgressDialog(_('Downloading books'), msg=_('Downloading books from device'), parent=self.gui, cancelable=False)
        QTimer.singleShot(1000, self.show_bpd)

    def show_bpd(self) -> None:
        if self.bpd is not None:
            self.bpd.show()

    def books_prepared(self, view: DeviceBooksView, job: DeviceJob) -> None:
        bpd = self.bpd
        assert bpd is not None
        bpd.hide()
        self.bpd = None
        if job.exception is not None:
            self.gui.device_job_exception(job)
            return
        paths = cast('list[str | tuple[str, str]]', job.result)
        ok_paths = [x for x in paths if isinstance(x, (str, bytes))]
        failed_paths = [x for x in paths if isinstance(x, tuple)]
        if failed_paths:
            if not ok_paths:
                msg = _('Could not download files from the device')
                typ = error_dialog
            else:
                msg = _('Could not download some files from the device')
                typ = warning_dialog
            det_msg = [x[0] + '\n    ' + as_unicode(x[1]) for x in failed_paths]
            det_msg = '\n\n'.join(det_msg)
            typ(self.gui, _('Could not download files'), msg, det_msg=det_msg, show=True)

        if ok_paths:
            from calibre.gui2.add import Adder

            callback = partial(self._add_from_device_adder, on_card=None, model=view.model())
            Adder(ok_paths, db=self.gui.current_db, parent=self.gui, callback=callback, pool=self.gui.spare_pool())
