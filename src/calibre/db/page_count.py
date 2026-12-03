#!/usr/bin/env python
# License: GPLv3 Copyright: 2025, Kovid Goyal <kovid at kovidgoyal.net>

import os
import sys
import weakref
from contextlib import suppress
from queue import Queue, ShutDown
from threading import Event, Thread, current_thread
from typing import TYPE_CHECKING

import apsw

from calibre.constants import cache_dir
from calibre.customize.ui import all_input_formats
from calibre.db.constants import Pages
from calibre.library.page_count import PageCountAborted, Server, timeout_for_file
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.config import prefs
from calibre.utils.date import utcnow
from calibre.utils.filenames import make_long_path_useable

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from calibre.db.cache import Cache
CacheRef = weakref.ref['Cache']
NO_COUNTABLE_FORMATS, COUNT_FAILED, DRMED_FORMATS = -1, -2, -3
# yield so that main thread is not starved by GIL
YIELD_TIME = 0.01


class MaintainPageCounts(Thread):
    def __init__(self, db_new_api: Cache) -> None:
        super().__init__(name='MaintainPageCounts', daemon=True)
        self.shutdown_event = Event()
        self.tick_event = Event()
        self.count_callback = lambda fmt_file: None
        self.dbref: Callable[[], Cache | None] = weakref.ref(db_new_api)
        self.queue: Queue[int] = Queue()
        self.pending_size_updates: dict[tuple[int, str], int] = {}
        self.tdir = ''
        self.failure_log_path = os.path.join(cache_dir(), f'page-count-failures-{db_new_api.library_id}.txt')

    def log_failure(self, book_id: int, ex: str, tb: str, fmt: str = '') -> None:
        title = ''
        if db := self.dbref():
            with suppress(Exception):
                title = db.field_for('title', book_id)
        if title:
            title = repr(title)
        msg = f'[{utcnow().isoformat(" ")}] Failed to count pages for book {book_id} {fmt} {title}, with error: {ex}'
        with suppress(Exception), open(make_long_path_useable(self.failure_log_path), 'a') as f:
            print(msg, file=f)
            print(tb, file=f)
            print(file=f)

    def queue_scan(self, book_id: int = 0) -> None:
        self.queue.put(book_id)

    def shutdown(self) -> None:
        self.shutdown_event.set()
        self.queue.shutdown(immediate=True)
        self.dbref = lambda: None

    def wait_for_worker_shutdown(self, timeout: float | None = None) -> None:
        # Because of a python bug Queue.shutdown() does not work if
        # current_thread() is not alive (for e.g. during interpreter shutdown)
        if current_thread().is_alive() and self.is_alive():
            self.join(timeout)

    def run(self) -> None:
        self.all_input_formats = {f.upper() for f in all_input_formats()}
        self.sort_order = {fmt.upper(): i for i, fmt in enumerate(prefs['input_format_order'])}
        for i, fmt in enumerate(('PDF', 'CBZ', 'CBR', 'CB7', 'TXT', 'TEXT', 'MD', 'TEXTTILE', 'MARKDOWN', 'EPUB')):
            self.sort_order[fmt] = -1000 + i
        g = self.queue.get
        with Server() as server, TemporaryDirectory() as tdir:
            self.tdir = tdir
            while not self.shutdown_event.is_set():
                try:
                    book_id = g()
                except ShutDown:
                    break
                try:
                    if book_id:
                        self.count_book_and_commit(book_id, server)
                        self.flush_size_updates()
                    else:
                        self.do_backlog(server)
                except apsw.ConnectionClosedError:
                    pass  # the database is being closed
                except Exception:
                    # Do not let an unexpected error kill the worker, as then
                    # page counts would silently stop being maintained
                    import traceback

                    traceback.print_exc()
                finally:
                    self.tick_event.set()

    def do_backlog(self, server: Server) -> None:
        while not self.shutdown_event.is_set():
            batch = tuple(self.get_batch())
            if not batch:
                break
            for book_id in batch:
                if self.shutdown_event.is_set():
                    break
                self.count_book_and_commit(book_id, server)
                self.shutdown_event.wait(YIELD_TIME)
            self.flush_size_updates()

    def get_batch(self, size: int = 100) -> Iterator[int]:
        "Order results by book id to prioritise newer books"
        if db := self.dbref():
            with db.safe_read_lock:
                for rec in db.backend.execute(f'SELECT book FROM books_pages_link WHERE needs_scan=1 ORDER BY book DESC LIMIT {size}'):
                    yield rec[0]

    def count_book_and_commit(self, book_id: int, server: Server) -> Pages | None:
        if (db := self.dbref()) is None or self.shutdown_event.is_set():
            return
        try:
            pages = self.count_book(db, book_id, server)
        except PageCountAborted:
            return None
        except Exception as e:
            import traceback

            traceback.print_exc()
            self.log_failure(book_id, str(e), traceback.format_exc())
            pages = Pages(COUNT_FAILED, 0, '', 0, utcnow())
        if pages is not None and not self.shutdown_event.is_set():
            db.set_pages(book_id, pages.pages, pages.algorithm, pages.format, pages.format_size)
        return pages

    def sort_key(self, fmt: str) -> int:
        return self.sort_order.get(fmt, len(self.sort_order) + 100)

    def note_format_size(self, db: Cache, book_id: int, fmt: str, size: int) -> None:
        "Record the on-disk size of a format file so that stale stored sizes can be fixed, in batches"
        if size > -1 and db.format_db_size(book_id, fmt) not in (size, None):
            self.pending_size_updates[(book_id, fmt.upper())] = size

    def flush_size_updates(self) -> None:
        if not self.pending_size_updates:
            return
        # replace the pending map before writing so that a failed write does
        # not cause the same updates to be retried forever
        updates, self.pending_size_updates = self.pending_size_updates, {}
        if (db := self.dbref()) is not None and not self.shutdown_event.is_set():
            db.refresh_format_sizes(updates)

    def count_book(self, db: Cache, book_id: int, server: Server) -> Pages:
        with db.safe_read_lock:
            fmts = db._formats(book_id)
            pages = db._get_pages(book_id)
        fmts = sorted({f.upper() for f in fmts or ()} & self.all_input_formats, key=self.sort_key)
        if not fmts:
            return Pages(NO_COUNTABLE_FORMATS, 0, '', 0, utcnow())
        prev_scan_result = None
        if pages is not None:
            idx = -1
            with suppress(ValueError):
                idx = fmts.index(pages.format)
            if idx > -1:
                sz = -1
                with suppress(Exception):
                    # stat the actual file rather than using the stored size, so
                    # that changes made to the file outside of calibre are detected
                    sz = db.format_metadata(book_id, pages.format, allow_cache=False).get('size', -1)
                    self.note_format_size(db, book_id, pages.format, sz)
                if sz == pages.format_size and pages.algorithm == server.ALGORITHM and pages.pages != COUNT_FAILED:
                    prev_scan_result = pages
                    if idx == 0:
                        return pages

        cleanups = []
        try:
            has_drmed = False
            for fmt in fmts:
                fmt_file = os.path.join(self.tdir, 'book.' + fmt.lower())
                try:
                    db.copy_format_to(book_id, fmt, fmt_file)
                    cleanups.append(fmt_file)
                    fmt_size = os.path.getsize(fmt_file)
                except Exception as e:
                    import traceback

                    traceback.print_exc()
                    self.log_failure(book_id, str(e), traceback.format_exc())
                    continue
                self.note_format_size(db, book_id, fmt, fmt_size)
                try:
                    self.count_callback(fmt_file)
                    pages = server.count_pages(fmt_file, timeout=timeout_for_file(fmt_file), abort=self.shutdown_event.is_set)
                except PageCountAborted:
                    raise
                except Exception as e:
                    import traceback

                    traceback.print_exc()
                    self.log_failure(book_id, str(e), traceback.format_exc(), fmt=fmt)
                else:
                    if isinstance(pages, int):
                        return Pages(pages, server.ALGORITHM, fmt, fmt_size, utcnow())
                    if 'calibre.ebooks.DRMError:' in pages[1]:
                        print(f'Failed to count pages in book: {book_id} {fmt} because it is DRM locked', file=sys.stderr)
                        has_drmed = True
                    else:
                        self.log_failure(book_id, pages[0], pages[1], fmt=fmt)
                        print(f'Failed to count pages in book: {book_id} {fmt} with error:\n{pages[1]}', file=sys.stderr)
            return prev_scan_result or Pages(DRMED_FORMATS if has_drmed else COUNT_FAILED, 0, '', 0, utcnow())
        finally:
            for x in cleanups:
                with suppress(OSError):
                    os.remove(x)
