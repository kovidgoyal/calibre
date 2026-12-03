#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import os
import shutil
import sys
import tempfile
import time
import traceback
import weakref
from collections import OrderedDict
from io import BytesIO
from queue import Empty
from threading import Thread
from typing import TYPE_CHECKING, cast

from qt.core import QObject, Qt, pyqtSignal

from calibre import as_unicode, prints
from calibre.constants import DEBUG, filesystem_encoding, ismacos, iswindows
from calibre.customize.ui import run_plugins_on_postadd, run_plugins_on_postimport
from calibre.db.adding import compile_rule, find_books_in_directory
from calibre.db.utils import find_identical_books
from calibre.ebooks.metadata import authors_to_sort_string
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.opf2 import OPF
from calibre.gui2 import error_dialog, gprefs, warning_dialog
from calibre.gui2.dialogs.duplicates import DuplicatesQuestion
from calibre.gui2.dialogs.progress import ProgressDialog
from calibre.ptempfile import PersistentTemporaryDirectory
from calibre.utils import join_with_timeout
from calibre.utils.config import prefs
from calibre.utils.filenames import make_long_path_useable
from calibre.utils.icu import lower as icu_lower
from calibre.utils.ipc.pool import Failure, Pool
from calibre.utils.localization import _, ngettext

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Sequence
    from unittest import TestSuite

    from qt.core import QWidget

    from calibre.db.legacy import LibraryDatabase
    from calibre.utils.ipc.pool import Result


def validate_source(source: str | bytes | Sequence[str], parent: QWidget | None = None) -> bool:  # {{{
    if isinstance(source, (str, bytes)):
        if not os.path.exists(source):
            error_dialog(parent, _('Cannot add books'), _('The path %s does not exist') % source, show=True)
            return False
        if not os.access(source, os.X_OK | os.R_OK):
            error_dialog(parent, _('Cannot add books'), _('You do not have permission to read %s') % source, show=True)
            return False
    else:
        ok = False
        for path in source:
            if os.access(path, os.R_OK):
                ok = True
                break
        if not ok:
            error_dialog(
                parent,
                _('Cannot add books'),
                _('You do not have permission to read any of the selected files'),
                det_msg='\n'.join(source),
                show=True,
            )
            return False
    return True


# }}}


def resolve_windows_links(paths: Iterable[str], hwnd: int | None = None) -> Iterator[str]:
    from calibre_extensions.winutil import resolve_lnk

    for x in paths:
        if x.lower().endswith('.lnk'):
            try:
                if hwnd is None:
                    x = resolve_lnk(x)
                else:
                    x = resolve_lnk(x, 0, hwnd)
            except Exception as e:
                print('Failed to resolve link', x, 'with error:', e, file=sys.stderr)
                continue
        yield x


class Adder(QObject):
    do_one_signal = pyqtSignal()

    def __init__(
        self,
        source: str | Iterable[str],
        single_book_per_directory: bool = True,
        db: LibraryDatabase | None = None,
        parent: QWidget | None = None,
        callback: Callable[[Adder], object] | None = None,
        pool: Pool | None = None,
        list_of_archives: bool = False,
    ) -> None:
        if isinstance(source, str):
            source = make_long_path_useable(source)
        else:
            source = list(map(make_long_path_useable, source))
        if not validate_source(source, parent):
            return
        QObject.__init__(self, parent)
        self.author_map_rules = None
        if gprefs.get('author_map_on_add_rules'):
            from calibre.ebooks.metadata.author_mapper import compile_rules as acr

            self.author_map_rules = acr(gprefs['author_map_on_add_rules'])
        self.single_book_per_directory = single_book_per_directory
        self.ignore_opf = False
        self.list_of_archives = list_of_archives
        self.callback = callback
        self.add_formats_to_existing = prefs['add_formats_to_existing']
        self.do_one_signal.connect(self.tick, type=Qt.ConnectionType.QueuedConnection)
        self.pool = pool
        self.pd = ProgressDialog(_('Adding books...'), _('Scanning for files...'), min=0, max=0, parent=parent, icon='add_book.png')
        self.win_id: int | None = None
        if parent is not None and hasattr(parent, 'effectiveWinId'):
            win_id = parent.effectiveWinId()
            if win_id is not None:
                self.win_id = int(win_id)
        self.db = getattr(db, 'new_api', None)
        if self.db is not None:
            self.dbref = weakref.ref(db)
        self.source = source
        self.tdir = PersistentTemporaryDirectory('_add_books')
        self.scan_error = None
        self.file_groups = OrderedDict()
        self.abort_scan = False
        self.duplicates = []
        self.report = []
        self.items = []
        self.added_book_ids = set()
        self.merged_formats_added_to = set()
        self.merged_books = set()
        # Existing books the user chose to update in the duplicates dialog
        self.updated_book_ids: set[int] = set()
        self.replace_formats_on_update = True
        self.added_duplicate_info = set()
        self.pd.show()

        self.scan_thread = Thread(target=self.scan, name='ScanBooks')
        self.scan_thread.daemon = True
        self.scan_thread.start()
        self.do_one = self.monitor_scan
        self.do_one_signal.emit()
        if DEBUG:
            self.start_time = time.time()

    def break_cycles(self) -> None:
        self.abort_scan = True
        pd = self.pd
        assert pd is not None
        pd.close()
        pd.deleteLater()
        if self.pool is not None:
            self.pool.shutdown()
        if not self.items:
            tdir = self.tdir
            assert tdir is not None
            shutil.rmtree(tdir, ignore_errors=True)
        self.setParent(None)
        self.find_identical_books_data = self.merged_books = self.added_duplicate_info = self.pool = self.items = self.duplicates = self.pd = self.db = (
            self.dbref
        ) = self.tdir = self.file_groups = self.scan_thread = None
        self.deleteLater()

    def tick(self) -> None:
        pd = self.pd
        assert pd is not None
        if pd.canceled:
            try:
                if callable(self.callback):
                    self.callback(self)
            finally:
                self.break_cycles()
            return
        self.do_one()

    # Filesystem scan {{{

    def scan(self) -> None:
        file_groups = self.file_groups
        assert file_groups is not None

        try:
            compiled_rules = tuple(map(compile_rule, gprefs.get('add_filter_rules', ())))
        except Exception:
            compiled_rules = ()
            import traceback

            traceback.print_exc()

        if iswindows or ismacos:

            def find_files(root: str) -> None:
                for dirpath, dirnames, filenames in os.walk(root):
                    for files in find_books_in_directory(dirpath, self.single_book_per_directory, compiled_rules=compiled_rules):
                        if self.abort_scan:
                            return
                        if iswindows:
                            files = list(resolve_windows_links(files, hwnd=self.win_id))
                        if files:
                            file_groups[len(file_groups)] = files

        else:

            def find_files(root: str | bytes) -> None:
                if isinstance(root, str):
                    root = root.encode(filesystem_encoding)
                for dirpath, dirnames, filenames in os.walk(root):
                    try:
                        dirpath = dirpath.decode(filesystem_encoding)
                    except UnicodeDecodeError:
                        prints('Ignoring non-decodable directory:', dirpath)
                        continue
                    for files in find_books_in_directory(dirpath, self.single_book_per_directory, compiled_rules=compiled_rules):
                        if self.abort_scan:
                            return
                        file_groups[len(file_groups)] = files

        def extract(source: str) -> str:
            tdir = tempfile.mkdtemp(suffix='_archive', dir=self.tdir)
            if source.lower().endswith('.zip'):
                from calibre.utils.zipfile import extractall

                try:
                    extractall(source, tdir)
                except Exception:
                    prints('Corrupt ZIP file, trying to use local headers')
                    from calibre.utils.localunzip import extractall

                    extractall(source, tdir)
            elif source.lower().endswith('.rar'):
                from calibre.utils.unrar import extract

                extract(source, tdir)
            elif source.lower().endswith('.7z'):
                from calibre.utils.seven_zip import extract

                extract(source, tdir)
            return tdir

        try:
            if isinstance(self.source, (str, bytes)):
                find_files(self.source)
                self.ignore_opf = True
            else:
                unreadable_files = []
                for path in self.source:
                    if self.abort_scan:
                        return
                    if os.access(path, os.R_OK):
                        if self.list_of_archives:
                            find_files(extract(path))
                            self.ignore_opf = True
                        else:
                            x = [path]
                            if iswindows:
                                x = list(resolve_windows_links(x, hwnd=self.win_id))
                            if x:
                                file_groups[len(file_groups)] = x
                            else:
                                unreadable_files.append(path)
                    else:
                        unreadable_files.append(path)
                if unreadable_files:
                    if not self.file_groups:
                        m = ngettext(
                            'You do not have permission to read the selected file.',
                            'You do not have permission to read the selected files.',
                            len(unreadable_files),
                        )
                        self.scan_error = m + '\n' + '\n'.join(unreadable_files)
                    else:
                        a = self.report.append
                        for f in unreadable_files:
                            a(_('Could not add {} as you do not have permission to read the file').format(f))
                            a('')
        except Exception:
            self.scan_error = traceback.format_exc()

    def monitor_scan(self) -> None:
        scan_thread = self.scan_thread
        assert scan_thread is not None
        scan_thread.join(0.05)
        if scan_thread.is_alive():
            self.do_one_signal.emit()
            return
        if self.scan_error is not None:
            error_dialog(
                self.pd,
                _('Cannot add books'),
                _('Failed to add any books, click "Show details" for more information.'),
                det_msg=self.scan_error,
                show=True,
            )
            self.break_cycles()
            return
        if not self.file_groups:
            error_dialog(self.pd, _('Could not add'), _('No e-book files were found in %s') % self.source, show=True)
            self.break_cycles()
            return
        pd = self.pd
        assert pd is not None
        pd.max = len(self.file_groups)
        pd.title = ngettext(
            'Reading metadata and adding to library (one book)...',
            'Reading metadata and adding to library ({} books)...',
            pd.max,
        ).format(pd.max)
        pd.msg = ''
        pd.value = 0
        self.pool = Pool(name='AddBooks') if self.pool is None else self.pool
        if self.db is not None:
            if self.add_formats_to_existing:
                self.find_identical_books_data = self.db.data_for_find_identical_books()
            else:
                try:
                    self.pool.set_common_data(self.db.data_for_has_book())
                except Failure as err:
                    error_dialog(
                        pd,
                        _('Cannot add books'),
                        _('Failed to add any books, click "Show details" for more information.'),
                        det_msg=as_unicode(err.failure_message) + '\n' + as_unicode(err.details),
                        show=True,
                    )
                    pd.canceled = True
        self.groups_to_add = iter(self.file_groups)
        self.do_one = self.do_one_group
        self.do_one_signal.emit()

    # }}}

    def do_one_group(self) -> None:
        try:
            group_id = next(self.groups_to_add)
        except StopIteration:
            self.do_one = self.monitor_pool
            self.do_one_signal.emit()
            return
        pool = self.pool
        assert pool is not None
        file_groups = self.file_groups
        assert file_groups is not None
        tdir = self.tdir
        assert tdir is not None
        pd = self.pd
        assert pd is not None
        try:
            pool(group_id, 'calibre.ebooks.metadata.worker', 'read_metadata', file_groups[group_id], group_id, tdir)
        except Failure as err:
            error_dialog(
                pd,
                _('Cannot add books'),
                _('Failed to add any books, click "Show details" for more information.'),
                det_msg=as_unicode(err.failure_message) + '\n' + as_unicode(err.details),
                show=True,
            )
            pd.canceled = True
        self.do_one_signal.emit()

    def monitor_pool(self) -> None:
        pool = self.pool
        assert pool is not None
        pd = self.pd
        assert pd is not None
        file_groups = self.file_groups
        assert file_groups is not None
        try:
            worker_result = pool.results.get(True, 0.05)
            pool.results.task_done()
        except Empty:
            try:
                pool.wait_for_tasks(timeout=0.01)
            except RuntimeError:
                pass  # Tasks still remaining
            except Failure as err:
                error_dialog(
                    pd,
                    _('Cannot add books'),
                    _('Failed to add some books, click "Show details" for more information.'),
                    det_msg=str(err.failure_message) + '\n' + str(err.details),
                    show=True,
                )
                pd.canceled = True
            else:
                # All tasks completed
                try:
                    join_with_timeout(pool.results, 0.01)
                except RuntimeError:
                    pass  # There are results remaining
                else:
                    # No results left
                    self.process_duplicates()
                    return
        else:
            group_id = worker_result.id
            if worker_result.is_terminal_failure:
                error_dialog(
                    pd,
                    _('Critical failure'),
                    _(
                        'The read metadata worker process crashed while processing'
                        ' some files. Adding of books is aborted. Click "Show details"'
                        ' to see which files caused the problem.'
                    ),
                    show=True,
                    det_msg='\n'.join(file_groups[group_id]),
                )
                pd.canceled = True
            else:
                try:
                    self.process_result(group_id, worker_result.result)
                except Exception:
                    self.report_metadata_failure(group_id, traceback.format_exc())
                pd.value += 1

        self.do_one_signal.emit()

    def report_metadata_failure(self, group_id: int, details: str | None) -> Metadata:
        a = self.report.append
        file_groups = self.file_groups
        assert file_groups is not None
        paths = file_groups[group_id]
        a(''), a('-' * 70)
        m = ngettext('Failed to read metadata from the file:', 'Failed to read metadata from the files:', len(paths))
        a(m)
        [a('\t' + f) for f in paths]
        a(_('With error:')), a(details)
        mi = Metadata(_('Unknown'))
        mi.read_metadata_failed = False
        return mi

    def process_result(self, group_id: int, result: Result) -> None:
        file_groups = self.file_groups
        assert file_groups is not None
        pd = self.pd
        assert pd is not None
        added_duplicate_info = self.added_duplicate_info
        assert added_duplicate_info is not None
        if result.err:
            mi = self.report_metadata_failure(group_id, result.traceback)
            paths = file_groups[group_id]
            has_cover = False
            duplicate_info = set() if self.add_formats_to_existing else False
        else:
            # See calibre.ebooks.metadata.worker.read_metadata() for the type of result.value
            paths, opf, has_cover, duplicate_info = cast('tuple[list[str], bytes, bool, bool | str | None]', result.value)
            try:
                mi = OPF(BytesIO(opf), basedir=cast('str', self.tdir), populate_spine=False, try_to_guess_cover=False).to_book_metadata()
                mi.read_metadata_failed = False
            except Exception:
                mi = self.report_metadata_failure(group_id, traceback.format_exc())

        if mi.is_null('title'):
            for path in paths:
                mi.title = os.path.splitext(os.path.basename(path))[0]
                break
        if mi.application_id == '__calibre_dummy__':
            mi.application_id = None
        if gprefs.get('tag_map_on_add_rules'):
            from calibre.ebooks.metadata.tag_mapper import map_tags

            mi.tags = map_tags(mi.tags, gprefs['tag_map_on_add_rules'])
        if self.author_map_rules:
            from calibre.ebooks.metadata.author_mapper import map_authors

            new_authors = map_authors(mi.authors, self.author_map_rules)
            if new_authors != mi.authors:
                mi.authors = new_authors
                if self.db is None:
                    mi.author_sort = authors_to_sort_string(mi.authors)
                else:
                    mi.author_sort = self.db.author_sort_from_authors(mi.authors)

        pd.msg = mi.title

        assert self.tdir is not None
        cover_path = os.path.join(self.tdir, f'{group_id}.cdata') if has_cover else None

        if self.db is None:
            if paths:
                items = self.items
                assert items is not None
                items.append((mi, cover_path, paths))
            return

        if self.add_formats_to_existing:
            identical_book_ids = find_identical_books(mi, self.find_identical_books_data)  # ty: ignore[invalid-argument-type]
            if identical_book_ids:
                try:
                    self.merge_books(mi, cover_path, paths, identical_book_ids)
                except Exception:
                    a = self.report.append
                    a(''), a('-' * 70)
                    a(_('Failed to merge the book: ') + mi.title)
                    [a('\t' + f) for f in paths]
                    a(_('With error:')), a(traceback.format_exc())
            else:
                self.add_book(mi, cover_path, paths)
        elif duplicate_info or icu_lower(mi.title or _('Unknown')) in added_duplicate_info:
            duplicates = self.duplicates
            assert duplicates is not None
            duplicates.append((mi, cover_path, paths))
        else:
            self.add_book(mi, cover_path, paths)

    def merge_books(self, mi: Metadata, cover_path: str | None, paths: Sequence[str], identical_book_ids: Collection[int]) -> None:
        merged_books = self.merged_books
        assert merged_books is not None
        merged_books.add((mi.title, ' & '.join(mi.authors)))
        seen_fmts = set()
        replace = gprefs['automerge'] == 'overwrite'
        cover_removed = False
        db = self.db
        assert db is not None
        for identical_book_id in identical_book_ids:
            ib_fmts = {fmt.upper() for fmt in db.formats(identical_book_id)}
            seen_fmts |= ib_fmts
            self.add_formats(identical_book_id, paths, mi, replace=replace)
            self.merged_formats_added_to.add(identical_book_id)
        self.set_cover_if_missing(identical_book_ids, cover_path)
        if gprefs['automerge'] == 'new record':
            incoming_fmts = {path.rpartition(os.extsep)[-1].upper() for path in paths}
            if incoming_fmts.intersection(seen_fmts):
                # There was at least one duplicate format so create a new
                # record and put the incoming formats into it We should
                # arguably put only the duplicate formats, but no real harm is
                # done by having all formats
                self.add_book(mi, cover_path, paths)
                cover_removed = True
        if not cover_removed and cover_path:
            try:
                os.remove(cover_path)
            except Exception:
                pass

    def set_cover_if_missing(self, book_ids: Iterable[int], cover_path: str | None) -> None:
        if not cover_path:
            return
        db = self.db
        assert db is not None
        needs_cover = [book_id for book_id in book_ids if not db.field_for('cover', book_id)]
        if needs_cover:
            with open(cover_path, 'rb') as f:
                cdata = f.read()
            db.set_cover(dict.fromkeys(needs_cover, cdata))

    def update_existing_book(self, mi: Metadata, cover_path: str | None, paths: Sequence[str], book_id: int, replace: bool) -> None:
        "Add the formats from an incoming book to the existing book book_id, leaving its metadata unchanged"
        db = self.db
        assert db is not None
        try:
            if replace:
                # Remove the formats being replaced first, rather than
                # overwriting them, so that they go to the trash and can be
                # restored if the wrong book was chosen.
                incoming = {p.rpartition(os.extsep)[-1].upper() for p in paths}
                if self.ignore_opf:
                    incoming.discard('OPF')
                to_replace = incoming & {fmt.upper() for fmt in db.formats(book_id)}
                if to_replace:
                    db.remove_formats({book_id: to_replace})
            self.add_formats(book_id, paths, mi, replace=replace)
            self.updated_book_ids.add(book_id)
            self.merged_formats_added_to.add(book_id)
            self.set_cover_if_missing((book_id,), cover_path)
        except Exception:
            a = self.report.append
            a(''), a('-' * 70)
            a(_('Failed to update the book {0} with the files:').format(db.field_for('title', book_id) or str(book_id)))
            [a('\t' + f) for f in paths]
            a(_('With error:')), a(traceback.format_exc())
        if cover_path:
            try:
                os.remove(cover_path)
            except FileNotFoundError:
                pass
            except OSError:
                traceback.print_exc()

    def add_book(self, mi: Metadata, cover_path: str | None, paths: Sequence[str]) -> None:
        if DEBUG:
            st = time.time()
        try:
            cdata = None
            if cover_path:
                with open(cover_path, 'rb') as f:
                    cdata = f.read()
                try:
                    os.remove(cover_path)
                except Exception:
                    pass
            dbref = self.dbref
            assert dbref is not None
            db_inst = dbref()
            assert db_inst is not None
            # create_book_entry() only returns None when add_duplicates is False
            book_id = cast('int', db_inst.create_book_entry(mi, cover=cdata))
            self.added_book_ids.add(book_id)
        except Exception:
            a = self.report.append
            a(''), a('-' * 70)
            a(_('Failed to add the book: ') + mi.title)
            [a('\t' + f) for f in paths]
            a(_('With error:')), a(traceback.format_exc())
            return
        self.add_formats(book_id, paths, mi, is_an_add=True)
        try:
            if self.add_formats_to_existing:
                db = self.db
                assert db is not None
                db.update_data_for_find_identical_books(book_id, self.find_identical_books_data)
            else:
                added_duplicate_info = self.added_duplicate_info
                assert added_duplicate_info is not None
                added_duplicate_info.add(icu_lower(mi.title or _('Unknown')))
        except Exception:
            # Ignore this exception since all it means is that duplicate
            # detection/automerge will fail for this book.
            traceback.print_exc()
        if DEBUG:
            prints('Added', mi.title, f'to db in: {time.time() - st:.1f}')

    def add_formats(self, book_id: int, paths: Iterable[str], mi: Metadata, replace: bool = True, is_an_add: bool = False) -> None:
        fmap = {p.rpartition(os.path.extsep)[-1].lower(): p for p in paths}
        fmt_map = {}
        db = self.db
        assert db is not None
        dbref = self.dbref
        assert dbref is not None
        db_inst = dbref()
        assert db_inst is not None
        for fmt, path in fmap.items():
            # The onimport plugins have already been run by the read metadata
            # worker
            if self.ignore_opf and fmt.lower() == 'opf':
                continue
            try:
                if db.add_format(book_id, fmt, path, run_hooks=False, replace=replace):
                    run_plugins_on_postimport(db_inst, book_id, fmt)
                    fmt_map[fmt.lower()] = path
            except Exception:
                a = self.report.append
                a(''), a('-' * 70)
                a(_('Failed to add the file {0} to the book: {1}').format(path, mi.title))
                a(_('With error:')), a(traceback.format_exc())
        if is_an_add:
            run_plugins_on_postadd(db_inst, book_id, fmt_map)

    def process_duplicates(self) -> None:
        if self.duplicates:
            dbref = self.dbref
            assert dbref is not None
            pd = self.pd
            assert pd is not None
            db_inst = dbref()
            assert db_inst is not None
            d = DuplicatesQuestion(db_inst, self.duplicates, pd)
            # None as the target means add as a new book
            to_process: list[tuple[Metadata, str | None, Sequence[str], int | None]] = [(mi, cover, paths, None) for mi, cover, paths in d.duplicates]
            to_process.extend(d.merges)
            self.replace_formats_on_update = d.replace_existing_formats
            d.deleteLater()
            if to_process:
                self.do_one = self.process_duplicate
                self.duplicates_to_process = iter(to_process)
                pd.title = _('Adding duplicates')
                pd.msg = ''
                pd.max, pd.value = len(to_process), 0
                self.do_one_signal.emit()
                return
        self.finish()

    def process_duplicate(self) -> None:
        try:
            mi, cover_path, paths, target_book_id = next(self.duplicates_to_process)
        except StopIteration:
            self.finish()
            return
        pd = self.pd
        assert pd is not None
        pd.value += 1
        pd.msg = mi.title
        if target_book_id is None:
            self.add_book(mi, cover_path, paths)
        else:
            self.update_existing_book(mi, cover_path, paths, target_book_id, self.replace_formats_on_update)
        self.do_one_signal.emit()

    def finish(self) -> None:
        added_book_ids = self.added_book_ids
        assert added_book_ids is not None
        pd = self.pd
        assert pd is not None
        if DEBUG:
            items = self.items
            assert items is not None
            prints(f'Added {len(added_book_ids or items)} books in {time.time() - self.start_time:.1f} seconds')
        if self.report:
            added_some = self.items or added_book_ids
            d = warning_dialog if added_some else error_dialog
            msg = (
                _('There were problems adding some files, click "Show details" for more information')
                if added_some
                else _('Failed to add any books, click "Show details" for more information')
            )
            d(pd, _('Errors while adding'), msg, det_msg='\n'.join(self.report), show=True)

        potentially_convertible = added_book_ids | self.merged_formats_added_to
        from calibre.gui2.ui import get_gui

        g = get_gui()
        if gprefs['manual_add_auto_convert'] and potentially_convertible and g is not None:
            g.iactions['Convert Books'].auto_convert_auto_add(potentially_convertible)

        try:
            if callable(self.callback):
                self.callback(self)
        finally:
            self.break_cycles()

    @property
    def number_of_books_added(self) -> int:
        return len(self.added_book_ids)


def find_tests() -> TestSuite:
    import unittest

    class TestAddDuplicates(unittest.TestCase):
        def test_update_existing_book(self) -> None:
            from calibre.db.legacy import LibraryDatabase
            from calibre.ptempfile import TemporaryDirectory

            # Keep the library path as short as possible as there is a library
            # path length limit on Windows
            with TemporaryDirectory() as tdir:
                db = LibraryDatabase(tdir)
                cache = db.new_api
                # Use formats that are not ebooks so that the db does not start a
                # worker process to count their pages
                ids = cache.add_books([(Metadata('Same', [a]), {'FMT1': BytesIO(b'old ' + a.encode())}) for a in 'AB'])[0]
                paths = []
                for name, data in (('new.fmt1', b'new'), ('new.fmt2', b'two')):
                    paths.append(os.path.join(tdir, name))
                    with open(paths[-1], 'wb') as f:
                        f.write(data)
                # Exercise updating existing books without running a full add,
                # which needs a GUI
                adder = Adder.__new__(Adder)
                QObject.__init__(adder)
                adder.db, adder.ignore_opf, adder.report = cache, False, []
                adder.dbref = cast('weakref.ReferenceType[LibraryDatabase | None]', weakref.ref(db))
                adder.updated_book_ids, adder.merged_formats_added_to = set(), set()
                replaced, kept = ids
                mi = Metadata('Same', ['C'])
                adder.update_existing_book(mi, None, paths, replaced, replace=True)
                adder.update_existing_book(mi, None, paths, kept, replace=False)
                try:
                    self.assertFalse(adder.report)
                    self.assertEqual(adder.updated_book_ids, {replaced, kept})
                    formats = {book_id: {fmt: cache.format(book_id, fmt) for fmt in cache.formats(book_id)} for book_id in ids}
                    self.assertEqual(formats, {replaced: {'FMT1': b'new', 'FMT2': b'two'}, kept: {'FMT1': b'old B', 'FMT2': b'two'}})
                    # metadata is left unchanged
                    self.assertEqual([cache.field_for('authors', book_id) for book_id in ids], [('A',), ('B',)])
                    # replaced formats go to the trash
                    self.assertEqual([(e.book_id, tuple(e.formats)) for e in cache.list_trash_entries()[1]], [(replaced, ('FMT1',))])
                finally:
                    db.close()

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestAddDuplicates)
