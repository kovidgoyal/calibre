#!/usr/bin/env python
# License: GPLv3 Copyright: 2015, Kovid Goyal <kovid at kovidgoyal.net>

import json
import os
import shutil
import stat
import tempfile
import time
from threading import Event, Lock, Thread
from typing import TYPE_CHECKING, NamedTuple

from qt.core import QApplication, QCursor, QFileSystemWatcher, QObject, Qt, QTimer, pyqtSignal

from calibre import prints
from calibre.constants import config_dir
from calibre.db.adding import compile_rule, filter_filename
from calibre.ebooks import BOOK_EXTENSIONS
from calibre.gui2 import gprefs
from calibre.gui2.dialogs.duplicates import DuplicatesQuestion
from calibre.utils.config import JSONConfig
from calibre.utils.filenames import make_long_path_useable
from calibre.utils.localization import _
from calibre.utils.tdir_in_cache import tdir_in_cache

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping
    from unittest import TestSuite

    AddedData = list[tuple[str, str]]  # (file name, temp dir with metadata)

AUTO_ADDED = frozenset(BOOK_EXTENSIONS) - {'pdr', 'mbp', 'tan'}
# Extensions used by browsers, download managers, torrent clients and file
# transfer tools for files that are still being downloaded
PARTIAL_DOWNLOAD_EXTENSIONS = frozenset((
    'part',
    'partial',
    'crdownload',
    'download',
    'opdownload',
    'filepart',
    'tmp',
    'temp',
    '!qb',
    '!ut',
    'aria2',
    'bc!',
    'dlpart',
))
# Formats that are ZIP files and so can be checked for completeness by
# looking for the End of Central Directory record at the end of the file
ZIP_FORMATS = frozenset((
    'epub',
    'kepub',
    'zip',
    'cbz',
    'htmlz',
    'txtz',
    'pmlz',
    'oebzip',
    'fbz',
    'odt',
    'docx',
    'docm',
    'xps',
    'oxps',
    'ibook',
    'ibooks',
    'iba',
))
# A file must be unchanged for at least this many seconds before it is added
SETTLE_TIME = 2.0
# Files that look truncated are not added until they have been unchanged
# for this many seconds, after which they are assumed to be simply corrupt
INCOMPLETE_GRACE_TIME = 300.0
# Modification times that differ by no more than this are considered the same, as
# some file systems, such as FAT and network drives, have only low resolution
# timestamps. Real changes normally differ by more than this, as a file must be
# unchanged for SETTLE_TIME before it is added.
MTIME_TOLERANCE_NS = 2 * 10**9


def is_partial_download(name: str, names_in_dir: set[str] | frozenset[str]) -> bool:
    """Return True if name is a temporary file used while downloading or
    copying, or if it is the target of a download that is still in progress,
    as indicated by the presence of a sibling file such as name.part (Firefox
    placeholders) or name.aria2 (aria2 control files)"""
    if name.startswith(('.', '~$')):
        # Hidden files: temporary files created by rsync, gvfs, etc. and
        # macOS AppleDouble ._ files
        return True
    ext = name.rpartition('.')[-1].lower() if '.' in name else ''
    if ext in PARTIAL_DOWNLOAD_EXTENSIONS:
        return True
    return any(f'{name}.{x}' in names_in_dir for x in ('part', 'aria2', 'crdownload', 'download', '!qB', '!ut'))


def looks_complete(path: str, fmt: str) -> bool:
    """Check the end of the file for the trailer that formats such as ZIP and PDF
    are required to have. Missing trailers usually mean the file is still being
    written. Raises OSError if the file cannot be read."""
    if fmt in ZIP_FORMATS:
        from calibre.utils.zipfile import _EndRecData

        with open(path, 'rb') as f:
            return _EndRecData(f) is not None
    if fmt == 'pdf':
        with open(path, 'rb') as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - 4096))
            return b'%%EOF' in f.read()
    with open(path, 'rb'):
        # Only check that the file is readable, on Windows this fails if the
        # file is open for writing by another process
        pass
    return True


def needed_access(delete_files: bool | None = None) -> int:
    "The access needed to the watched folder and the files in it, writing is needed only to delete files"
    if delete_files is None:
        delete_files = gprefs['auto_add_delete_files']
    return os.R_OK | os.W_OK if delete_files else os.R_OK


class KeptFilesConfig(JSONConfig):
    def to_raw(self) -> bytes:
        # File names that are not valid unicode are represented using surrogate
        # escapes, which cannot be encoded as UTF-8, so output pure ASCII
        return json.dumps(self, indent=2, sort_keys=True).encode('ascii')


class KeptFiles:
    """A persistent record of the files in a watched folder that have been added
    to calibre but not deleted from the folder, so that they are not added
    again the next time calibre is started. Used from both the worker and GUI
    threads."""

    def __init__(self, folder: str, base_path: str = config_dir) -> None:
        self.lock = Lock()
        self.folder = os.path.normcase(os.path.abspath(folder))
        self.config = KeptFilesConfig('auto_add_kept_files', base_path)
        self.files: dict[str, tuple[int, int]] = {}  # name -> (size, mtime_ns)
        try:
            self.files = {name: (int(size), int(mtime_ns)) for name, (size, mtime_ns) in self.config.get(self.folder, {}).items()}
        except Exception:
            import traceback

            traceback.print_exc()

    def save(self) -> None:
        # Failure to save is not fatal as self.files is still correct for this session
        try:
            self.config[self.folder] = self.files.copy()
        except Exception:
            import traceback

            traceback.print_exc()

    def record(self, files: Mapping[str, os.stat_result]) -> None:
        with self.lock:
            self.files.update({name: (st.st_size, st.st_mtime_ns) for name, st in files.items()})
            self.save()

    def __contains__(self, item: tuple[str, os.stat_result]) -> bool:
        name, st = item
        with self.lock:
            entry = self.files.get(name)
        return entry is not None and entry[0] == st.st_size and abs(entry[1] - st.st_mtime_ns) <= MTIME_TOLERANCE_NS

    def forget_missing(self, names_in_dir: set[str] | frozenset[str]) -> None:
        "Forget files that are no longer present in the folder"
        if not names_in_dir:
            return  # possibly the mount point of an unmounted drive
        with self.lock:
            missing = self.files.keys() - names_in_dir
            if missing:
                for name in missing:
                    del self.files[name]
                self.save()


class Observation(NamedTuple):
    signature: tuple[int, int]  # (size, mtime_ns)
    unchanged_since: float  # time.monotonic() value
    complete: bool | None = None  # None means not yet checked


def normalize_extension(ext: str) -> str:
    "Normalize a user entered file extension, for example, ' .ABC' to 'abc'"
    return ext.strip().lstrip('.').strip().lower()


def blocked_auto_formats(fmts: Iterable[str] | None = None) -> frozenset[str]:
    "Return the normalized set of extensions to ignore when auto-adding"
    if fmts is None:
        fmts = gprefs['blocked_auto_formats']
    return frozenset(filter(None, map(normalize_extension, fmts)))


class AllAllowed:
    def __init__(self) -> None:
        self.disallowed = blocked_auto_formats()

    def __contains__(self, x: object) -> bool:
        return x not in self.disallowed


def allowed_formats() -> AllAllowed | frozenset[str]:
    "Return an object that can be used to test if a format (lowercase) is allowed for auto-adding"
    if gprefs['auto_add_everything']:
        allowed = AllAllowed()
    else:
        allowed = AUTO_ADDED - blocked_auto_formats()
    return allowed


class Worker(Thread):
    def __init__(self, path: str, callback: Callable[[AddedData], object], kept_files: KeptFiles | None = None) -> None:
        Thread.__init__(self)
        self.daemon = True
        self.keep_running = True
        self.wake_up = Event()
        self.path, self.callback = path, callback
        self.kept_files = KeptFiles(path) if kept_files is None else kept_files
        self.staging: set[str] = set()
        self.observed: dict[str, Observation] = {}
        self.next_check_at: float | None = None
        self.allowed = allowed_formats()
        self.read_rules()

    def read_rules(self) -> None:
        try:
            self.compiled_rules = tuple(map(compile_rule, gprefs.get('add_filter_rules', ())))
        except Exception:
            self.compiled_rules = ()
            import traceback

            traceback.print_exc()

    def is_filename_allowed(self, filename: str) -> bool:
        allowed = filter_filename(self.compiled_rules, filename)
        if allowed is None:
            ext = os.path.splitext(filename)[1][1:].lower()
            allowed = ext in self.allowed
        return allowed

    def run(self) -> None:
        self.tdir = tdir_in_cache('aa')
        try:
            while self.keep_running:
                timeout = None if self.next_check_at is None else max(0, self.next_check_at - time.monotonic())
                self.wake_up.wait(timeout)
                self.wake_up.clear()
                if not self.keep_running:
                    break
                try:
                    self.auto_add()
                except Exception:
                    import traceback

                    traceback.print_exc()
        finally:
            shutil.rmtree(self.tdir, ignore_errors=True)

    def files_ready_to_add(self, now: float | None = None) -> list[tuple[str, float]]:
        """Return (name, mtime) for files that are allowed to be added, that have
        not already been added and kept, and that appear to have been completely
        written. Files that are still being written are remembered and
        self.next_check_at is set so that they are re-checked even if no further
        file system notifications arrive. This is needed because, on Linux,
        writes to existing files in a watched directory do not trigger
        notifications."""
        if now is None:
            now = time.monotonic()

        def join(name: str) -> str:
            return make_long_path_useable(os.path.join(self.path, name))

        names = frozenset(os.listdir(make_long_path_useable(self.path)))
        self.kept_files.forget_missing(names)
        candidates: list[tuple[str, os.stat_result]] = []
        for name in names:
            if name in self.staging or is_partial_download(name, names) or not self.is_filename_allowed(name):
                continue
            path = join(name)
            try:
                st = os.stat(path)
            except OSError:
                continue  # deleted or renamed after listdir()
            if (name, st) in self.kept_files:
                continue  # already added
            # Firefox creates 0 byte placeholder files when downloading
            if stat.S_ISREG(st.st_mode) and st.st_size > 0 and os.access(path, needed_access()):
                candidates.append((name, st))

        observed, self.observed = self.observed, {}
        ready: list[tuple[str, float]] = []
        next_check_at: float | None = None
        for name, st in candidates:
            sig = (st.st_size, st.st_mtime_ns)
            obs = observed.get(name)
            if obs is None or obs.signature != sig:
                obs = Observation(sig, now)
            check_at = obs.unchanged_since + SETTLE_TIME
            if check_at <= now:
                if obs.complete is None:
                    try:
                        obs = obs._replace(complete=looks_complete(join(name), os.path.splitext(name)[1][1:].lower()))
                    except OSError:
                        # On Windows, this means the file is open for writing in another process
                        check_at = now + SETTLE_TIME
                if obs.complete is False:
                    check_at = obs.unchanged_since + INCOMPLETE_GRACE_TIME
            self.observed[name] = obs
            if check_at > now:
                next_check_at = check_at if next_check_at is None else min(next_check_at, check_at)
            else:
                ready.append((name, st.st_mtime))
        self.next_check_at = next_check_at
        return ready

    def auto_add(self) -> None:
        from calibre.ebooks.metadata.meta import metadata_from_filename
        from calibre.ebooks.metadata.opf2 import metadata_to_opf
        from calibre.utils.ipc.simple_worker import WorkerError, fork_job

        data: AddedData = []
        for fname, mtime in sorted(self.files_ready_to_add(), key=lambda x: x[1]):
            f = os.path.join(self.path, fname)
            tdir = tempfile.mkdtemp(dir=self.tdir)
            try:
                fork_job('calibre.ebooks.metadata.meta', 'forked_read_metadata', (f, tdir), no_output=True)
            except WorkerError as e:
                prints('Failed to read metadata from:', fname)
                prints(e.orig_tb)
            except Exception:
                import traceback

                traceback.print_exc()

            # Ensure that the pre-metadata file size is present. If it isn't,
            # write 0 so that the file is rescanned
            szpath = os.path.join(tdir, 'size.txt')
            try:
                with open(szpath, 'rb') as f:
                    int(f.read())
            except Exception:
                with open(szpath, 'wb') as f:
                    f.write(b'0')

            opfpath = os.path.join(tdir, 'metadata.opf')
            try:
                if os.stat(opfpath).st_size < 30:
                    raise Exception('metadata reading failed')
            except Exception:
                mi = metadata_from_filename(fname)
                with open(opfpath, 'wb') as f:
                    f.write(metadata_to_opf(mi))
            self.staging.add(fname)
            self.observed.pop(fname, None)
            data.append((fname, tdir))
        if data:
            self.callback(data)


class AutoAdder(QObject):
    metadata_read = pyqtSignal(object)
    auto_convert = pyqtSignal(object)

    def __init__(self, path: str | None, parent: QObject | None) -> None:
        QObject.__init__(self, parent)
        if path and os.path.isdir(path) and os.access(path, needed_access()):
            self.watcher = QFileSystemWatcher(self)
            self.worker = Worker(path, self.metadata_read.emit)
            self.watcher.directoryChanged.connect(self.dir_changed, type=Qt.ConnectionType.QueuedConnection)
            self.metadata_read.connect(self.add_to_db, type=Qt.ConnectionType.QueuedConnection)
            QTimer.singleShot(2000, self.initialize)
            self.auto_convert.connect(self.do_auto_convert, type=Qt.ConnectionType.QueuedConnection)
        elif path:
            prints(path, 'is not a valid directory to watch for new ebooks, ignoring')

    def read_rules(self) -> None:
        if hasattr(self, 'worker'):
            self.worker.read_rules()

    def initialize(self) -> None:
        try:
            if os.listdir(self.worker.path):
                self.dir_changed()
        except Exception:
            pass
        self.watcher.addPath(self.worker.path)

    def dir_changed(self, *args: object) -> None:
        if os.path.isdir(self.worker.path) and os.access(self.worker.path, needed_access()):
            if not self.worker.is_alive():
                self.worker.start()
            self.worker.wake_up.set()

    def stop(self) -> None:
        if hasattr(self, 'worker'):
            self.worker.keep_running = False
            self.worker.wake_up.set()

    def wait(self) -> None:
        if hasattr(self, 'worker'):
            self.worker.join()

    def __enter__(self) -> None:
        QApplication.setOverrideCursor(QCursor(Qt.CursorShape.WaitCursor))

    def __exit__(self, *args: object) -> None:
        QApplication.restoreOverrideCursor()

    def add_to_db(self, data: AddedData) -> None:
        with self:
            self.do_add(data)

    def do_add(self, data: AddedData) -> None:
        from calibre.ebooks.metadata.opf2 import OPF
        from calibre.gui2.library.models import BooksModel
        from calibre.gui2.ui import get_gui

        gui = get_gui()
        if gui is None:
            return
        m = gui.library_view.model()
        assert isinstance(m, BooksModel)
        count = 0

        needs_rescan = False
        duplicates = []
        added_ids = set()
        delete_files = gprefs['auto_add_delete_files']
        kept: dict[str, os.stat_result] = {}

        try:
            for fname, tdir in data:
                path_to_remove = os.path.join(self.worker.path, fname)
                paths = [path_to_remove]
                try:
                    # Done before adding so that any later change to the file is detected
                    original_stat = os.stat(make_long_path_useable(path_to_remove))
                except OSError:
                    original_stat = None
                fpath = os.path.join(tdir, 'file_changed_by_plugins')
                if os.path.exists(fpath):
                    with open(fpath) as f:
                        paths[0] = f.read()
                book_fmt = os.path.splitext(os.path.basename(paths[0]))[1][1:].upper()
                sz = os.path.join(tdir, 'size.txt')
                try:
                    with open(sz, 'rb') as f:
                        sz = int(f.read())
                    if sz != os.stat(make_long_path_useable(paths[0])).st_size:
                        raise Exception('Looks like the file was written to after we tried to read metadata')
                except Exception:
                    needs_rescan = True
                    try:
                        self.worker.staging.remove(fname)
                    except KeyError:
                        pass

                    continue

                mi = os.path.join(tdir, 'metadata.opf')
                if not os.access(mi, os.R_OK):
                    continue
                with open(mi, 'rb') as f:
                    mi = OPF(f, tdir, populate_spine=False).to_book_metadata()
                if gprefs.get('tag_map_on_add_rules'):
                    from calibre.ebooks.metadata.tag_mapper import map_tags

                    mi.tags = map_tags(mi.tags, gprefs['tag_map_on_add_rules'])
                if gprefs.get('author_map_on_add_rules'):
                    from calibre.ebooks.metadata.author_mapper import compile_rules, map_authors

                    new_authors = map_authors(mi.authors, compile_rules(gprefs['author_map_on_add_rules']))
                    if new_authors != mi.authors:
                        mi.authors = new_authors
                        mi.author_sort = gui.current_db.new_api.author_sort_from_authors(mi.authors)
                mi = [mi]
                dups, ids = gui.current_db.add_books(paths, [book_fmt], mi, add_duplicates=not gprefs['auto_add_check_for_duplicates'], return_ids=True)
                added_ids |= set(ids)
                num = len(ids)
                if dups:
                    path = dups[0][0]
                    with open(os.path.join(tdir, 'dup_cache.' + dups[1][0].lower()), 'wb') as dest, open(path, 'rb') as src:
                        shutil.copyfileobj(src, dest)
                        dups[0][0] = dest.name
                    duplicates.append(dups)

                if delete_files:
                    try:
                        os.remove(make_long_path_useable(path_to_remove))
                        self.worker.staging.remove(fname)
                    except Exception:
                        import traceback

                        traceback.print_exc()
                elif original_stat is None:  # deleted by something else
                    self.worker.staging.discard(fname)
                else:
                    kept[fname] = original_stat
                count += num
        finally:
            # Do this even if adding one of the books failed, and before showing
            # the duplicates dialog, so that books that were already added are
            # not added again if calibre is restarted
            if kept:
                self.worker.kept_files.record(kept)
                self.worker.staging.difference_update(kept)

        if duplicates:
            paths, formats, metadata = [], [], []
            for p, f, mi in duplicates:
                paths.extend(p)
                formats.extend(f)
                metadata.extend(mi)
            dups = [(mic, mic.cover, [p]) for mic, p in zip(metadata, paths)]
            assert m.db is not None
            if delete_files:
                extra_message = _(
                    'The files being added have already been removed from the folder for automatic adding.'
                    ' Any books you leave unselected will be discarded. Clicking Cancel discards all the books shown here.'
                )
            else:
                extra_message = _(
                    'Any books you leave unselected will not be added. Clicking Cancel adds none of the books shown here.'
                    ' The files are kept in the folder for automatic adding, and you will not be asked about them again unless they change.'
                )
            d = DuplicatesQuestion(
                m.db,
                dups,
                parent=gui,
                allow_merge=False,
                extra_message=extra_message,
            )
            dups = tuple(d.duplicates)
            if dups:
                paths, formats, metadata = [], [], []
                for mi, cover, book_paths in dups:
                    paths.extend(book_paths)
                    formats.extend([p.rpartition('.')[-1] for p in book_paths])
                    metadata.extend([mi for i in book_paths])
                ids = gui.current_db.add_books(paths, formats, metadata, add_duplicates=True, return_ids=True)[1]
                added_ids |= set(ids)
                num = len(ids)
                count += num

        for fname, tdir in data:
            try:
                shutil.rmtree(tdir)
            except Exception:
                pass

        if added_ids and gprefs['auto_add_auto_convert']:
            self.auto_convert.emit(added_ids)

        if count > 0:
            m.books_added(count)
            gui.status_bar.show_message(
                (_('Added a book automatically from {src}') if count == 1 else _('Added {num} books automatically from {src}')).format(
                    num=count, src=self.worker.path
                ),
                2000,
            )
            gui.refresh_cover_browser()

        if needs_rescan:
            QTimer.singleShot(2000, self.dir_changed)

    def do_auto_convert(self, added_ids: set[int]) -> None:
        from calibre.gui2.ui import get_gui

        gui = get_gui()
        assert gui is not None
        gui.iactions['Convert Books'].auto_convert_auto_add(added_ids)


def find_tests() -> TestSuite:
    import unittest
    import zipfile
    from unittest.mock import Mock, patch

    class TestAutoAdd(unittest.TestCase):
        def setUp(self) -> None:
            self.tdir = tempfile.mkdtemp()
            self.config_dir = tempfile.mkdtemp()
            self.restart()

        def tearDown(self) -> None:
            shutil.rmtree(self.tdir)
            shutil.rmtree(self.config_dir)

        def restart(self) -> None:
            self.worker = Worker(self.tdir, lambda data: None, KeptFiles(self.tdir, self.config_dir))
            self.worker.allowed = AUTO_ADDED
            self.worker.compiled_rules = ()

        def settled(self) -> set[str]:
            "The files that would be added once they have settled"
            self.ready(1000.0)
            return self.ready(1000.0 + SETTLE_TIME)

        def add(self, *names: str, delete: bool = False, fail_on: str = '', duplicate: bool = False) -> tuple[list[str], str]:
            """Run the actual code to add files to the library, with a mock GUI.
            Returns the names of the added files and the message shown in the
            duplicates dialog, if any."""
            from calibre.ebooks.metadata.book.base import Metadata
            from calibre.ebooks.metadata.opf2 import metadata_to_opf
            from calibre.gui2.library.models import BooksModel

            data: AddedData = []
            for name in names:
                tdir = tempfile.mkdtemp(dir=self.config_dir)
                with open(os.path.join(tdir, 'metadata.opf'), 'wb') as f:
                    f.write(metadata_to_opf(Metadata(name)))
                with open(os.path.join(tdir, 'size.txt'), 'w') as f:
                    f.write(str(os.path.getsize(os.path.join(self.tdir, name))))
                self.worker.staging.add(name)
                data.append((name, tdir))
            added: list[str] = []
            messages: list[str] = []

            def add_books(paths: list[str], fmts: list[str], mi: list[Metadata], **kw: object) -> tuple[object, list[int]]:
                name = os.path.basename(paths[0])
                if name == fail_on:
                    raise ValueError('failed to add book')
                if duplicate:
                    return [paths, fmts, mi], []
                added.append(name)
                return None, [len(added)]

            def show_duplicates(*a: object, extra_message: str = '', **kw: object) -> Mock:
                # The record must already be on disk when the dialog is shown
                on_disk = KeptFiles(self.tdir, self.config_dir).files
                self.assertEqual(set(on_disk), set() if delete else set(names))
                messages.append(extra_message)
                return Mock(duplicates=())

            gui = Mock()
            gui.library_view.model.return_value = Mock(spec=BooksModel, db=Mock())
            gui.current_db.add_books = add_books
            adder = AutoAdder(None, None)
            adder.worker = self.worker
            prefs = {'auto_add_delete_files': delete, 'auto_add_check_for_duplicates': duplicate, 'auto_add_auto_convert': False}
            with patch.dict(AutoAdder.do_add.__globals__, gprefs=prefs, DuplicatesQuestion=show_duplicates), patch('calibre.gui2.ui.get_gui', lambda: gui):
                if fail_on:
                    self.assertRaises(ValueError, adder.do_add, data)
                else:
                    adder.do_add(data)
            return added, ''.join(messages)

        def write(self, name: str, data: bytes) -> str:
            path = os.path.join(self.tdir, name)
            with open(path, 'wb') as f:
                f.write(data)
            return path

        def write_zip(self, name: str) -> bytes:
            path = os.path.join(self.tdir, name)
            with zipfile.ZipFile(path, 'w') as zf:
                zf.writestr('mimetype', 'application/epub+zip')
                zf.writestr('content.opf', os.urandom(4096))
            with open(path, 'rb') as f:
                return f.read()

        def ready(self, now: float) -> set[str]:
            return {x[0] for x in self.worker.files_ready_to_add(now)}

        def test_blocked_auto_formats(self) -> None:
            self.assertEqual(blocked_auto_formats(['.ABC', ' txt ', '. pdf', '.', '', 'epub']), {'abc', 'txt', 'pdf', 'epub'})

        def test_partial_download_names(self) -> None:
            names = frozenset(('a.epub', 'a.epub.part', 'b.epub', 'b.epub.aria2', 'c.epub'))
            for name in ('a.epub', 'b.epub', 'x.epub.crdownload', 'x.pdf.PART', '.x.epub', '._x.epub', '~$x.docx', 'x.epub.!qB'):
                self.assertTrue(is_partial_download(name, names), name)
            for name in ('c.epub', 'x.part.epub', 'x'):
                self.assertFalse(is_partial_download(name, names), name)

        def test_looks_complete(self) -> None:
            data = self.write_zip('x.epub')
            self.assertTrue(looks_complete(os.path.join(self.tdir, 'x.epub'), 'epub'))
            self.assertFalse(looks_complete(self.write('y.epub', data[: len(data) // 2]), 'epub'))
            pdf = b'%PDF-1.4\n' + b'x' * 10000 + b'\n%%EOF\n'
            self.assertTrue(looks_complete(self.write('x.pdf', pdf), 'pdf'))
            self.assertFalse(looks_complete(self.write('y.pdf', pdf[:5000]), 'pdf'))
            self.assertTrue(looks_complete(self.write('x.txt', b'xxx'), 'txt'))

        def test_files_ready_to_add(self) -> None:
            data = self.write_zip('done.epub')
            self.write('empty.epub', b'')
            self.write('ignored.epub.part', data)
            self.write('ignored.epub', data[:100])
            self.write('growing.epub', data[:100])
            self.write('trunc.epub', data[:100])
            t = 1000.0
            self.assertEqual(self.ready(t), set())
            self.assertEqual(self.worker.next_check_at, t + SETTLE_TIME)
            self.write('growing.epub', data[:200])
            t += SETTLE_TIME
            # growing.epub changed so it must settle again, trunc.epub has no
            # zip trailer so waits for the grace period
            self.assertEqual(self.ready(t), {'done.epub'})
            self.assertEqual(self.worker.next_check_at, t + SETTLE_TIME)
            self.write('growing.epub', data)
            self.worker.staging.add('done.epub')
            t += SETTLE_TIME
            self.assertEqual(self.ready(t), set())
            t += SETTLE_TIME
            self.assertEqual(self.ready(t), {'growing.epub'})
            self.assertEqual(self.worker.next_check_at, 1000.0 + INCOMPLETE_GRACE_TIME)
            # the download completes and the placeholder is removed
            os.remove(os.path.join(self.tdir, 'ignored.epub.part'))
            self.write('ignored.epub', data)
            self.assertEqual(self.ready(t), {'growing.epub'})
            t += SETTLE_TIME
            self.assertEqual(self.ready(t), {'growing.epub', 'ignored.epub'})
            t = 1000.0 + INCOMPLETE_GRACE_TIME
            self.assertEqual(self.ready(t), {'growing.epub', 'ignored.epub', 'trunc.epub'})
            self.assertIsNone(self.worker.next_check_at)

        def test_kept_files(self) -> None:
            for name in ('a.txt', 'b.txt', 'c.txt'):
                self.write(name, b'xxx')
            self.assertEqual(self.settled(), {'a.txt', 'b.txt', 'c.txt'})
            self.assertEqual(self.add('a.txt', 'b.txt', 'c.txt')[0], ['a.txt', 'b.txt', 'c.txt'])
            self.assertEqual(set(os.listdir(self.tdir)), {'a.txt', 'b.txt', 'c.txt'})
            self.assertFalse(self.worker.staging)
            self.assertEqual(self.settled(), set())
            self.restart()
            self.assertEqual(self.settled(), set())

            # a change in either size or mtime means the file is new, except for tiny differences in mtime
            a, b, c = (os.path.join(self.tdir, x) for x in ('a.txt', 'b.txt', 'c.txt'))
            mtime = os.stat(a).st_mtime_ns
            self.write('a.txt', b'yyyy')
            os.utime(a, ns=(mtime, mtime))
            mtime = os.stat(b).st_mtime_ns + MTIME_TOLERANCE_NS + 1000
            os.utime(b, ns=(mtime, mtime))
            mtime = os.stat(c).st_mtime_ns + MTIME_TOLERANCE_NS // 2
            os.utime(c, ns=(mtime, mtime))
            self.assertEqual(self.settled(), {'a.txt', 'b.txt'})
            self.add('a.txt', 'b.txt')
            self.restart()
            self.assertEqual(self.settled(), set())

            # files already kept are not deleted when deletion is turned on
            self.write('d.txt', b'xxx')
            self.add('d.txt', delete=True)
            self.assertEqual(set(os.listdir(self.tdir)), {'a.txt', 'b.txt', 'c.txt'})
            self.assertEqual(self.settled(), set())

        def test_kept_files_forgotten_when_removed(self) -> None:
            self.write('a.txt', b'xxx')
            self.write('b.txt', b'xxx')
            self.add('a.txt', 'b.txt')
            moved = self.tdir + '-moved'
            # an empty folder could be an unmounted drive, so nothing is forgotten
            os.rename(self.tdir, moved)
            os.mkdir(self.tdir)
            self.assertEqual(self.settled(), set())
            self.restart()
            os.rmdir(self.tdir)
            os.rename(moved, self.tdir)
            self.assertEqual(self.settled(), set())
            # an individual file going away is forgotten, even across restarts
            a, tmp = os.path.join(self.tdir, 'a.txt'), os.path.join(self.config_dir, 'a.txt')
            os.rename(a, tmp)
            self.assertEqual(self.settled(), set())
            self.restart()
            os.rename(tmp, a)
            self.assertEqual(self.settled(), {'a.txt'})

        def test_kept_files_failure_and_duplicates(self) -> None:
            for name in ('a.txt', 'b.txt', 'c.txt'):
                self.write(name, b'xxx')
            self.assertEqual(self.add('a.txt', 'b.txt', 'c.txt', fail_on='b.txt')[0], ['a.txt'])
            self.assertEqual(self.worker.staging, {'b.txt', 'c.txt'})
            self.restart()
            self.assertEqual(self.settled(), {'b.txt', 'c.txt'})
            os.remove(os.path.join(self.tdir, 'a.txt'))
            self.settled()
            added, keep_msg = self.add('b.txt', 'c.txt', duplicate=True)
            self.assertEqual(added, [])
            self.assertTrue(keep_msg)
            self.restart()
            self.assertEqual(self.settled(), set())
            self.assertEqual(set(os.listdir(self.tdir)), {'b.txt', 'c.txt'})

        def test_delete_after_adding(self) -> None:
            self.write('a.txt', b'xxx')
            self.assertEqual(self.add('a.txt', delete=True)[0], ['a.txt'])
            self.assertEqual(os.listdir(self.tdir), [])
            self.assertFalse(self.worker.staging)
            self.assertFalse(self.worker.kept_files.files)
            self.write('a.txt', b'xxx')
            self.assertEqual(self.settled(), {'a.txt'})
            self.assertTrue(self.add('a.txt', delete=True, duplicate=True)[1])
            self.assertEqual(os.listdir(self.tdir), [])

        def test_read_only_files(self) -> None:
            path = self.write('a.txt', b'xxx')
            os.chmod(path, stat.S_IREAD)
            try:
                if os.access(path, os.W_OK):
                    self.skipTest('running as a user that can write to read-only files')
                for delete, expected in ((True, set()), (False, {'a.txt'})):
                    with patch.dict(needed_access.__globals__, gprefs={'auto_add_delete_files': delete}):
                        self.assertEqual(self.settled(), expected)
            finally:
                os.chmod(path, stat.S_IREAD | stat.S_IWRITE)

        def test_kept_files_unusual_names(self) -> None:
            st = os.stat(self.write('a.txt', b'xxx'))
            names = ('b\udcff.txt', 'ü \u4e66\U0001f4d6.txt', '"\\\n.txt', '__class__')
            self.worker.kept_files.record(dict.fromkeys(names, st))
            kept = KeptFiles(self.tdir, self.config_dir)
            self.assertEqual(set(kept.files), set(names))
            for name in names:
                self.assertIn((name, st), kept)
            # a different folder has its own record
            self.assertFalse(KeptFiles(self.config_dir, self.config_dir).files)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestAutoAdd)
