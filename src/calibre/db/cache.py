#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import hashlib
import operator
import os
import random
import shutil
import sys
import traceback
import types
import weakref
from collections import defaultdict
from collections.abc import Callable, Collection, Container, Generator, Iterable, Iterator, Mapping, MutableSet, Sequence
from collections.abc import Set as AbstractSet
from contextlib import contextmanager
from datetime import datetime
from functools import partial, wraps
from io import DEFAULT_BUFFER_SIZE, BytesIO
from queue import Queue, ShutDown
from threading import Lock
from time import mktime, monotonic, time
from typing import IO, TYPE_CHECKING, Literal, NamedTuple, Protocol, cast, overload

from calibre import as_unicode, detect_ncpus, prints
from calibre.constants import iswindows, preferred_encoding
from calibre.customize.ui import run_plugins_on_import, run_plugins_on_postadd, run_plugins_on_postdelete, run_plugins_on_postimport
from calibre.db import SPOOL_SIZE, _get_next_series_num_for_list
from calibre.db.annotations import merge_annotations
from calibre.db.categories import (
    DEFAULT_HIERARCHY_SEPARATOR,
    CategoriesCache,
    CategoriesInvalidatingLock,
    get_categories,
    hierarchy_separators_from_pref,
    items_of_books,
)
from calibre.db.constants import COVER_FILE_NAME, DATA_DIR_NAME, NOTES_DIR_NAME, Pages
from calibre.db.errors import BooksNotRemoved, NoSuchBook, NoSuchFormat
from calibre.db.fields import IDENTITY, InvalidLinkTable, create_field
from calibre.db.lazy import FormatMetadata, FormatsList, ProxyMetadata
from calibre.db.listeners import EventDispatcher, EventType
from calibre.db.locking import DowngradeLockError, LockingError, RWLockWrapper, SafeReadLock, create_locks, try_lock
from calibre.db.notes.connect import copy_marked_up_text
from calibre.db.page_count import MaintainPageCounts
from calibre.db.search import Search
from calibre.db.tables import VirtualTable, is_safe_file_name
from calibre.db.utils import current_day, type_safe_sort_key_function
from calibre.db.write import get_series_values, split_item_name, sqlite_datetime, uniq
from calibre.ebooks import check_ebook_format
from calibre.ebooks.metadata import author_to_author_sort, string_to_authors, title_sort
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.opf2 import metadata_to_opf
from calibre.ptempfile import PersistentTemporaryFile, SpooledTemporaryFile, base_dir
from calibre.utils.config import prefs, tweaks
from calibre.utils.date import UNDEFINED_DATE, is_date_undefined, local_tz, timestampfromdt, utcnow
from calibre.utils.date import now as nowf
from calibre.utils.filenames import make_long_path_useable
from calibre.utils.icu import lower as icu_lower
from calibre.utils.icu import sort_key
from calibre.utils.iso8601 import parse_iso8601
from calibre.utils.localization import _, canonicalize_lang
from polyglot.builtins import cmp

if TYPE_CHECKING:
    from collections import OrderedDict
    from datetime import timedelta
    from threading import Event
    from types import TracebackType

    from _typeshed import SupportsAllComparisons, SupportsWrite
    from PIL.Image import Image as PILImage
    from qt.core import QImage, QPixmap

    from calibre.db.backend import DB, JSONDict
    from calibre.db.backend import FormatMetadata as FormatMetadataDict
    from calibre.db.book_storage import BookStorageEntry
    from calibre.db.categories import Tag
    from calibre.db.constants import TrashEntry
    from calibre.db.fields import Field
    from calibre.db.fts.connect import FTS, FTSSearchResult
    from calibre.db.legacy import LibraryDatabase
    from calibre.db.listeners import EventCallback
    from calibre.db.notes.connect import NoteData, NotesSearchResult
    from calibre.db.search import VirtualField
    from calibre.db.utils import IdenticalBooksData
    from calibre.library.field_metadata import FieldMetadata
    from calibre.utils.exim import Exporter, Importer
    from calibre.utils.formatter_functions import FormatterUserFunction

    # The value of a field for a book, as returned by Cache.field_for()
    type FieldValue = str | int | float | bool | datetime | tuple[str, ...] | dict[str, str] | None
    # Names of fields whose values are always of the same type
    type StrFieldName = Literal['title', 'sort', 'author_sort', 'path', 'uuid', 'comments', 'publisher', 'series']
    type MultipleFieldName = Literal['authors', 'tags', 'languages', 'formats']
    type DateFieldName = Literal['timestamp', 'pubdate', 'last_modified']
    # Data for a cover, None means remove the cover
    type CoverData = bytes | QImage | QPixmap | IO[bytes] | None

    class SortableVirtualField(Protocol):
        # Fields such as marked that are not stored in the database, see calibre.db.view
        def sort_keys_for_books(
            self, get_metadata: Callable[[int], ProxyMetadata], lang_map: Mapping[int, object]
        ) -> Callable[[int], SupportsAllComparisons]: ...

    class CoverCache(Protocol):
        def invalidate(self, book_ids: Iterable[int]) -> object: ...


class ExtraFile(NamedTuple):
    relpath: str
    file_path: str
    stat_result: os.stat_result


cache_api: dict[str, bool | None] = {}
category_quiet_writes: set[str] = set()


def api[T: types.FunctionType](f: T) -> T:
    cache_api[f.__name__] = None
    return f


def read_api[T: types.FunctionType](f: T) -> T:
    cache_api[f.__name__] = False
    return f


def write_api[T: types.FunctionType](f: T) -> T:
    cache_api[f.__name__] = True
    return f


def quiet_write_api[T: types.FunctionType](f: T) -> T:
    # Cache API methods that take the write lock but must not invalidate the whole
    # cache of computed categories, so they use the quiet write lock instead, generally
    # when they cannot change any of the data the categories are computed from.
    # set_field, set_metadata, create_book_entry and move_format_from_trash are the
    # exceptions: they do change that data, but they report every change they make,
    # set_field() itself and the others through set_field() or by calling
    # categories_cache.field_changed() explicitly, so only the categories that
    # depend on the changed fields need to be recomputed. add_format() is not a
    # write API, but uses the quiet write lock directly in the same way. A function
    # wrongly decorated means the Tag browser silently displays stale data, so it
    # is guarded by ReadingTest.test_categories_cache().
    write_api(f)
    category_quiet_writes.add(f.__name__)
    return f


def wrap_simple[**P, R](lock: RWLockWrapper, func: Callable[P, R]) -> Callable[P, R]:
    @wraps(func)
    def call_func_with_lock(*args: P.args, **kwargs: P.kwargs) -> R:
        try:
            with lock:
                return func(*args, **kwargs)
        except DowngradeLockError:
            # We already have an exclusive lock, no need to acquire a shared
            # lock. See the safe_read_lock properties' documentation for why
            # this is necessary.
            return func(*args, **kwargs)

    return call_func_with_lock


def run_import_plugins(path_or_stream: str | IO[bytes], fmt: str) -> str:
    fmt = fmt.lower()
    if hasattr(path_or_stream, 'seek'):
        path_or_stream.seek(0)  # ty: ignore[not-callable]
        pt = PersistentTemporaryFile('_import_plugin.' + fmt)
        shutil.copyfileobj(path_or_stream, pt, 1024**2)  # ty: ignore[invalid-argument-type]
        pt.close()
        path = pt.name
    else:
        path = path_or_stream
    return run_plugins_on_import(path, fmt)


def _add_newbook_tag(mi: Metadata) -> None:
    tags = prefs['new_book_tags']
    if tags:
        for tag in [t.strip() for t in tags]:
            if tag:
                if not mi.tags:
                    mi.tags = [tag]
                elif tag not in mi.tags:
                    mi.tags.append(tag)


def _add_default_custom_column_values(mi: Metadata, fm: FieldMetadata) -> None:
    cols = fm.custom_field_metadata(include_composites=False)
    for cc, col in cols.items():
        dv = col['display'].get('default_value', None)
        if dv is None:
            continue
        try:
            if not (had_meta := mi.get_user_metadata(cc, make_copy=False)):
                mi.set_user_metadata(cc, col)
            dt = col['datatype']
            if dt == 'datetime' and icu_lower(cast('str', dv)) == 'now':
                dv = nowf()
            if not had_meta or mi.get(cc) is None:
                mi.set(cc, dv)
        except Exception:
            traceback.print_exc()


dynamic_category_preferences = frozenset({
    'grouped_search_make_user_categories',
    'grouped_search_terms',
    'user_categories',
})


class Cache:
    """
    An in-memory cache of the metadata.db file from a calibre library.
    This class also serves as a threadsafe API for accessing the database.
    The in-memory cache is maintained in normal form for maximum performance.

    SQLITE is simply used as a way to read and write from metadata.db robustly.
    All table reading/sorting/searching/caching logic is re-implemented. This
    was necessary for maximum performance and flexibility.
    """

    EventType = EventType
    fts_indexing_sleep_time: float = 4  # seconds
    # Tests that do not need page counts set this to False to avoid starting
    # a worker process to count pages whenever an ebook format is added
    maintain_page_counts_in_background: bool = True
    server_library_id: str = ''

    def __init__(self, backend: DB, library_database_instance: LibraryDatabase | None = None) -> None:
        self.shutting_down = False
        self.is_doing_rebuild_or_vacuum = False
        self.backend = backend
        self.maintain_page_counts = MaintainPageCounts(self)
        if self.maintain_page_counts_in_background:
            self.maintain_page_counts.start()
        # We want templates to have access to LibraryDatabase if we have it,
        # otherwise this instance (Cache)
        self.database_instance = weakref.ref(self) if library_database_instance is None else weakref.ref(library_database_instance)
        self.event_dispatcher = EventDispatcher()
        self.fields = {}
        self.composites = {}
        self.read_lock, self.write_lock = create_locks()
        # Writes listed in category_quiet_writes use the quiet lock, all others
        # invalidate the cache of computed categories when they take the lock
        self.categories_cache = CategoriesCache()
        self.quiet_write_lock = self.write_lock
        self.write_lock = CategoriesInvalidatingLock(self.write_lock, self.categories_cache)
        self.format_metadata_cache = defaultdict(dict)
        self.formatter_template_cache = {}
        self.dirtied_cache = {}
        self.link_maps_cache = {}
        self.extra_files_cache = {}
        self.vls_for_books_cache = None
        self.vls_for_books_day = None
        self.vls_for_books_lib_in_process = None
        self.vls_cache_lock = Lock()
        self.dirtied_sequence = 0
        self.cover_caches = set()
        self.clear_search_cache_count = 0

        # Implement locking for all simple read/write API methods
        # An unlocked version of the method is stored with the name starting
        # with a leading underscore. Use the unlocked versions when the lock
        # has already been acquired.
        for name in dir(self):
            if (is_write_api := cache_api.get(name)) is not None:
                func = getattr(self, name)
                # Wrap it in a lock
                lock = self.read_lock
                if is_write_api:
                    lock = self.quiet_write_lock if name in category_quiet_writes else self.write_lock
                setattr(self, name, wrap_simple(lock, func))

        self._search_api = Search(self, 'saved_searches', self.field_metadata.get_search_terms())
        self.initialize_dynamic()
        # The indexing jobs need the fields, so they are started by init()
        self.initialize_fts(start_pool=False)

    @property
    def new_api(self) -> Cache:
        return self

    @property
    def library_id(self) -> str:
        return self.backend.library_id

    @property
    def dbpath(self) -> str:
        return self.backend.dbpath

    @property
    def is_fat_filesystem(self) -> bool:
        return self.backend.is_fat_filesystem

    @property
    def safe_read_lock(self) -> SafeReadLock:
        """A safe read lock is a lock that does nothing if the thread already
        has a write lock, otherwise it acquires a read lock. This is necessary
        to prevent DowngradeLockErrors, which can happen when updating the
        search cache in the presence of composite columns. Updating the search
        cache holds an exclusive lock, but searching a composite column
        involves reading field values via ProxyMetadata which tries to get a
        shared lock. There may be other scenarios that trigger this as well.

        This property returns a new lock object on every access. This lock
        object is not recursive (for performance) and must only be used in a
        with statement as ``with cache.safe_read_lock:`` otherwise bad things
        will happen."""
        return SafeReadLock(self.read_lock)

    @write_api
    def ensure_has_search_category(self, fail_on_existing: bool = True) -> None:
        if len(self._search_api.saved_searches.names()) > 0:
            self.field_metadata.add_search_category(label='search', name=_('Saved searches'), fail_on_existing=fail_on_existing)

    _ensure_has_search_category = ensure_has_search_category

    def _initialize_dynamic_categories(self) -> None:
        # Reconstruct the user categories, putting them into field_metadata
        fm = self.field_metadata
        fm.remove_dynamic_categories()
        for user_cat in sorted(self._pref('user_categories', {}), key=sort_key):
            cat_name = '@' + user_cat  # add the '@' to avoid name collision
            while cat_name:
                try:
                    fm.add_user_category(label=cat_name, name=user_cat)
                except ValueError:
                    break  # Can happen since we are removing dots and adding parent categories ourselves
                cat_name = cat_name.rpartition('.')[0]

        # add grouped search term user categories
        muc = frozenset(self._pref('grouped_search_make_user_categories', []))
        for cat in sorted(self._pref('grouped_search_terms', {}), key=sort_key):
            if cat in muc:
                # There is a chance that these can be duplicates of an existing
                # user category. Print the exception and continue.
                try:
                    self.field_metadata.add_user_category(label='@' + cat, name=cat)
                except ValueError:
                    traceback.print_exc()
        self._ensure_has_search_category()

        self.field_metadata.add_grouped_search_terms(self._pref('grouped_search_terms', {}))
        self._refresh_search_locations()

    @write_api
    def initialize_dynamic(self) -> None:
        self.backend.dirty_books_with_dirtied_annotations()
        self.dirtied_cache = {x: i for i, x in enumerate(self.backend.dirtied_books())}
        if self.dirtied_cache:
            self.dirtied_sequence = max(self.dirtied_cache.values()) + 1
        self._initialize_dynamic_categories()

    _initialize_dynamic = initialize_dynamic

    @quiet_write_api
    def initialize_template_cache(self) -> None:
        self.formatter_template_cache = {}

    _initialize_template_cache = initialize_template_cache

    @write_api
    def set_user_template_functions(self, user_template_functions: dict[str, FormatterUserFunction]) -> None:
        self.backend.set_user_template_functions(user_template_functions)

    _set_user_template_functions = set_user_template_functions

    @quiet_write_api
    def clear_composite_caches(self, book_ids: Iterable[int] | None = None) -> None:
        for field in self.composites.values():
            field.clear_caches(book_ids=book_ids)

    _clear_composite_caches = clear_composite_caches

    @quiet_write_api
    def clear_search_caches(self, book_ids: Collection[int] | None = None) -> None:
        self.clear_search_cache_count += 1
        # Refreshing the cached searches renders the composite columns of the changed books, which must not use the old cache of
        # the virtual libraries for {virtual_libraries}. Rendering refills that cache from searches not yet refreshed, so discard
        # it again afterwards.
        self._clear_vls_for_books_cache()
        try:
            self._search_api.update_or_clear(self, book_ids)
        finally:
            self._clear_vls_for_books_cache()

    _clear_search_caches = clear_search_caches

    def _clear_vls_for_books_cache(self) -> None:
        self.vls_for_books_cache = None
        self.vls_for_books_lib_in_process = None

    @quiet_write_api
    def clear_extra_files_cache(self, book_id: int | None = None) -> None:
        if book_id is None:
            self.extra_files_cache = {}
        else:
            self.extra_files_cache.pop(book_id, None)

    _clear_extra_files_cache = clear_extra_files_cache

    @read_api
    def last_modified(self) -> datetime:
        return self.backend.last_modified()

    _last_modified = last_modified

    def __enter__(self) -> None:
        self.backend.__enter__()

    def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None, tb: TracebackType | None) -> None:
        self.backend.__exit__(exc_type, exc_value, tb)

    @quiet_write_api
    def clear_caches(self, book_ids: Collection[int] | None = None, template_cache: bool = True, search_cache: bool = True) -> None:
        if template_cache:
            self._initialize_template_cache()  # Clear the formatter template cache
        for field in self.fields.values():
            if hasattr(field, 'clear_caches'):
                field.clear_caches(book_ids=book_ids)  # Clear the composite cache and ondevice caches
        if book_ids:
            for book_id in book_ids:
                self.format_metadata_cache.pop(book_id, None)
        else:
            self.format_metadata_cache.clear()
        if search_cache:
            self._clear_search_caches(book_ids)
        self._clear_link_map_cache(book_ids)

    _clear_caches = clear_caches

    @quiet_write_api
    def clear_link_map_cache(self, book_ids: Iterable[int] | None = None) -> None:
        if book_ids is None:
            self.link_maps_cache = {}
        else:
            for book in book_ids:
                self.link_maps_cache.pop(book, None)

    _clear_link_map_cache = clear_link_map_cache

    @write_api
    def reload_from_db(self, clear_caches: bool = True) -> None:
        self.categories_cache.invalidate_all()
        if clear_caches:
            self._clear_caches()
        with self.backend.conn:  # Prevent other processes, such as calibredb from interrupting the reload by locking the db
            self.backend.prefs.load_from_db()
            self._search_api.saved_searches.load_from_db()
            self.backend.read_tables()  # Reread data from metadata.db

    _reload_from_db = reload_from_db

    @property
    def field_metadata(self) -> FieldMetadata:
        return self.backend.field_metadata

    def _get_metadata(self, book_id: int, get_user_categories: bool = True) -> Metadata:  # {{{
        from calibre.ebooks.metadata.book.formatter import SafeFormat

        mi = Metadata(None, template_cache=self.formatter_template_cache, formatter=SafeFormat())

        mi._proxy_metadata = ProxyMetadata(self, book_id, formatter=mi.formatter)

        author_ids = self._field_ids_for('authors', book_id)
        adata = self._author_data(author_ids)
        aut_list = [adata[i] for i in author_ids]
        aum = []
        aus = {}
        for rec in aut_list:
            aut = rec['name']
            aum.append(aut)
            aus[aut] = rec['sort']
        mi.title = self._field_for('title', book_id, default_value=_('Unknown'))
        mi.authors = aum
        mi.author_sort = self._field_for('author_sort', book_id, default_value=_('Unknown'))
        mi.author_sort_map = aus
        mi.comments = self._field_for('comments', book_id)
        mi.publisher = self._field_for('publisher', book_id)
        n = utcnow()
        mi.timestamp = self._field_for('timestamp', book_id, default_value=n)
        mi.pubdate = self._field_for('pubdate', book_id, default_value=n)
        mi.uuid = self._field_for('uuid', book_id, default_value='dummy')
        mi.title_sort = self._field_for('sort', book_id, default_value=_('Unknown'))
        mi.last_modified = self._field_for('last_modified', book_id, default_value=n)
        formats = self._field_for('formats', book_id)
        mi.format_metadata = {}
        mi.languages = list(self._field_for('languages', book_id))
        pages = self._field_for('pages', book_id, default_value=0)
        assert pages is None or isinstance(pages, int)
        mi.pages = pages
        if not formats:
            good_formats = None
        else:
            mi.format_metadata = FormatMetadata(self, book_id, formats)
            good_formats = FormatsList(sorted(formats), mi.format_metadata)
        # These three attributes are returned by the db2 get_metadata(),
        # however, we don't actually use them anywhere other than templates, so
        # they have been removed, to avoid unnecessary overhead. The templates
        # all use _proxy_metadata.
        # mi.book_size   = self._field_for('size', book_id, default_value=0)
        # mi.ondevice_col = self._field_for('ondevice', book_id, default_value='')
        # mi.db_approx_formats = formats
        mi.formats = good_formats
        mi.has_cover = _('Yes') if self._field_for('cover', book_id, default_value=False) else ''
        mi.tags = list(self._field_for('tags', book_id, default_value=()))
        mi.series = self._field_for('series', book_id)
        if mi.series:
            series_index = self._field_for('series_index', book_id, default_value=1.0)
            assert isinstance(series_index, (int, float))
            mi.series_index = series_index
        rating = self._field_for('rating', book_id)
        assert rating is None or isinstance(rating, (int, float))
        mi.rating = rating
        mi.set_identifiers(self._field_for('identifiers', book_id, default_value={}))
        mi.application_id = book_id
        mi.id = book_id
        for key, meta in self.field_metadata.custom_iteritems():
            mi.set_user_metadata(key, meta)
            if meta['datatype'] != 'composite':
                # composites are evaluated on demand in metadata.book.base
                # because their value is None
                val = self._field_for(key, book_id)
                if isinstance(val, tuple):
                    val = list(val)
                extra = self._field_for(key + '_index', book_id)
                mi.set(key, val=val, extra=extra)

        mi.link_maps = self._get_all_link_maps_for_book(book_id)

        user_cat_vals = {}
        if get_user_categories:
            user_cats = self._pref('user_categories', {})
            for ucat in user_cats:
                res = []
                for name, cat, ign in user_cats[ucat]:
                    v = mi.get(cat, None)
                    if isinstance(v, list):
                        if name in v:
                            res.append([name, cat])
                    elif name == v:
                        res.append([name, cat])
                user_cat_vals[ucat] = res
        mi.user_categories = user_cat_vals

        return mi

    # }}}

    @api
    def init(self) -> None:
        """
        Initialize this cache with data from the backend.
        """
        with self.backend.close_connection_on_error():
            with self.write_lock:
                self.backend.read_tables()
                bools_are_tristate = cast('bool', self.backend.prefs['bools_are_tristate'])

                for field, table in self.backend.tables.items():
                    self.fields[field] = create_field(field, table, bools_are_tristate, self.backend.get_template_functions, self.database_instance)
                    if table.metadata['datatype'] == 'composite':
                        self.composites[field] = self.fields[field]

                self.fields['ondevice'] = create_field(
                    'ondevice',
                    VirtualTable('ondevice'),
                    bools_are_tristate,
                    self.backend.get_template_functions,
                    self.database_instance,
                )

                for name, field in self.fields.items():
                    if name[0] == '#' and name.endswith('_index'):
                        field.series_field = self.fields[name[: -len('_index')]]
                        self.fields[name[: -len('_index')]].index_field = field
                    elif name == 'series_index':
                        field.series_field = self.fields['series']
                        self.fields['series'].index_field = field
                    elif name == 'authors':
                        field.author_sort_field = self.fields['author_sort']
                    elif name == 'title':
                        field.title_sort_field = self.fields['sort']
                if self.backend.prefs.get('full_page_scan_requested'):
                    self._queue_pages_scan(by_user=False)
            if self.backend.prefs['update_all_last_mod_dates_on_start']:
                self.update_last_modified(self.all_book_ids())
                self.backend.prefs.set('update_all_last_mod_dates_on_start', False)
            if self.fts_queue_thread is None and self.is_fts_enabled():
                self.start_fts_pool()

    _init = init

    # FTS API {{{
    def initialize_fts(self, start_pool: bool = True) -> FTS | None:
        self.fts_queue_thread = None
        self.fts_measuring_rate = None
        self.fts_num_done_since_start = 0
        self.fts_job_queue = Queue()
        self.fts_indexing_left = self.fts_indexing_total = 0
        fts = self.backend.initialize_fts(weakref.ref(self))
        if start_pool and self.is_fts_enabled():
            self.start_fts_pool()
        return fts

    def start_fts_pool(self) -> None:
        from threading import Event, Thread

        self.fts_dispatch_stop_event = Event()
        self.fts_queue_thread = Thread(
            name='FTSQueue',
            target=Cache.dispatch_fts_jobs,
            args=(self.fts_job_queue, self.fts_dispatch_stop_event, weakref.ref(self)),
            daemon=True,
        )
        self.fts_queue_thread.start()
        self.backend.fts.pool.initialize()  # ty: ignore[missing-union-attribute]
        self.backend.fts.pool.initialized.wait()  # ty: ignore[missing-union-attribute]
        self.queue_next_fts_job()

    @read_api
    def is_fts_enabled(self) -> bool:
        return self.backend.fts_enabled

    _is_fts_enabled = is_fts_enabled

    @quiet_write_api
    def fts_start_measuring_rate(self, measure: bool = True) -> None:
        self.fts_measuring_rate = monotonic() if measure else None
        self.fts_num_done_since_start = 0

    _fts_start_measuring_rate = fts_start_measuring_rate

    def _update_fts_indexing_numbers(self, job_time: float | None = None) -> None:
        # this is called when formats are added, removed or indexed and when
        # books are removed
        nl = self.backend.fts.number_dirtied()  # ty: ignore[missing-union-attribute]
        nt = self.backend.get('SELECT COUNT(*) FROM main.data')[0][0] or 0
        if not nl:
            self._fts_start_measuring_rate(measure=False)
        if job_time is not None and self.fts_measuring_rate is not None:
            self.fts_num_done_since_start += 1
        if (self.fts_indexing_left, self.fts_indexing_total) != (nl, nt) or job_time is not None:
            self.fts_indexing_left = nl
            self.fts_indexing_total = nt
            self.event_dispatcher(EventType.indexing_progress_changed, *self._fts_indexing_progress())

    @read_api
    def fts_indexing_progress(self) -> tuple[int, int, float | None]:
        rate = None
        if self.fts_measuring_rate is not None and self.fts_num_done_since_start > 4:
            rate = self.fts_num_done_since_start / (monotonic() - self.fts_measuring_rate)
        return self.fts_indexing_left, self.fts_indexing_total, rate  # ty: ignore[invalid-explicit-return]

    _fts_indexing_progress = fts_indexing_progress

    @write_api
    def enable_fts(self, enabled: bool = True, start_pool: bool = True) -> FTS | None:
        fts = self.backend.enable_fts(weakref.ref(self) if enabled else None)
        if fts and start_pool:  # used in the tests
            self.start_fts_pool()
        if not fts and self.fts_queue_thread:
            self.fts_job_queue.put(None)
            self.fts_queue_thread = None
            self.fts_job_queue = Queue()
        if fts:
            self._update_fts_indexing_numbers()
        return fts

    _enable_fts = enable_fts

    @quiet_write_api
    def fts_unindex(self, book_id: int, fmt: str | None = None) -> None:
        self.backend.fts_unindex(book_id, fmt=fmt)

    _fts_unindex = fts_unindex

    @staticmethod
    def dispatch_fts_jobs(queue: Queue[bool | None], stop_dispatch: Event, dbref: weakref.ref[Cache]) -> None:
        from .fts.text import is_fmt_extractable

        def do_one() -> bool:
            self = dbref()
            if self is None:
                return False
            start_time = monotonic()
            with self.read_lock:
                if not self.backend.fts_enabled:
                    return False
                book_id, fmt = self.backend.get_next_fts_job()
                if book_id is None:
                    return False
                path = self._format_abspath(book_id, fmt)
            if not path or not is_fmt_extractable(fmt):  # ty: ignore[invalid-argument-type]
                with self.quiet_write_lock:
                    self.backend.remove_dirty_fts(book_id, fmt)  # ty: ignore[invalid-argument-type]
                    self._update_fts_indexing_numbers()
                return True

            with self.read_lock, open(path, 'rb') as src, PersistentTemporaryFile(suffix=f'.{fmt.lower()}') as pt:  # ty: ignore[missing-union-attribute]
                sz = 0
                h = hashlib.sha1()
                while True:
                    chunk = src.read(DEFAULT_BUFFER_SIZE)
                    if not chunk:
                        break
                    sz += len(chunk)
                    h.update(chunk)
                    pt.write(chunk)
            with self.quiet_write_lock:
                queued = self.backend.queue_fts_job(book_id, fmt, pt.name, sz, h.hexdigest(), start_time)  # ty: ignore[invalid-argument-type]
                if not queued:  # means a dirtied book was removed from the dirty list because the text has not changed
                    self._update_fts_indexing_numbers(monotonic() - start_time)
                return self.backend.fts_has_idle_workers

        def loop_while_more_available() -> None:
            self = dbref()
            if not self or not self.backend.fts_enabled:
                return
            has_more = True
            while has_more and not self.shutting_down and self.backend.fts_enabled and not stop_dispatch.is_set():
                try:
                    has_more = do_one()
                except Exception:
                    if self.backend.fts_enabled:
                        traceback.print_exc()
                if stop_dispatch.wait(self.fts_indexing_sleep_time):
                    break

        while True:
            try:
                x = queue.get()
            except ShutDown:
                break
            if x is None:
                break
            loop_while_more_available()

    @quiet_write_api
    def queue_next_fts_job(self) -> None:
        if not self.backend.fts_enabled:
            return
        self.fts_job_queue.put(True)
        self._update_fts_indexing_numbers()

    _queue_next_fts_job = queue_next_fts_job

    @quiet_write_api
    def commit_fts_result(self, book_id: int, fmt: str, fmt_size: int, fmt_hash: str, text: str, err_msg: str, start_time: float) -> None:
        ans = self.backend.commit_fts_result(book_id, fmt, fmt_size, fmt_hash, text, err_msg)
        self._update_fts_indexing_numbers(monotonic() - start_time)
        return ans

    _commit_fts_result = commit_fts_result

    @quiet_write_api
    def reindex_fts_book(self, book_id: int, *fmts: str) -> None:
        if not self.is_fts_enabled():
            return
        if not fmts:
            fmts = self._formats(book_id)
        self.backend.reindex_fts_book(book_id, *fmts)
        self._queue_next_fts_job()

    _reindex_fts_book = reindex_fts_book

    @api
    def reindex_fts(self) -> FTS | None:
        if not self.is_fts_enabled():
            return
        with self.write_lock:
            self._shutdown_fts()
        self._shutdown_fts(stage=2)
        with self.write_lock:
            self.backend.reindex_fts()
            fts = self.initialize_fts()
            fts.initialize(self.backend.conn)  # ensure fts is pre-initialized needed for the tests  # ty: ignore[missing-union-attribute]
            self._queue_next_fts_job()
        return fts

    _reindex_fts = reindex_fts

    @quiet_write_api
    def set_fts_num_of_workers(self, num: int) -> bool:
        existing = self.backend.fts_num_of_workers
        if num != existing:
            self.backend.fts_num_of_workers = num
            if num > existing:
                self._queue_next_fts_job()
            return True
        return False

    _set_fts_num_of_workers = set_fts_num_of_workers

    @quiet_write_api
    def set_fts_speed(self, slow: bool = True) -> bool:
        orig = self.fts_indexing_sleep_time
        if slow:
            self.fts_indexing_sleep_time = Cache.fts_indexing_sleep_time
            changed = self._set_fts_num_of_workers(1)
        else:
            self.fts_indexing_sleep_time = 0.1
            changed = self._set_fts_num_of_workers(max(1, detect_ncpus()))
        changed = changed or orig != self.fts_indexing_sleep_time
        if changed and self.fts_measuring_rate is not None:
            self._fts_start_measuring_rate()
        return changed

    _set_fts_speed = set_fts_speed

    @overload
    def fts_search(
        self,
        fts_engine_query: str,
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        restrict_to_book_ids: Collection[int] | None = None,
        return_text: bool = True,
        *,
        process_each_result: Callable[[FTSSearchResult], FTSSearchResult] | None = None,
        max_snippets: int = 1,
    ) -> tuple[FTSSearchResult, ...]: ...
    @overload
    def fts_search[T](
        self,
        fts_engine_query: str,
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        restrict_to_book_ids: Collection[int] | None = None,
        return_text: bool = True,
        *,
        result_type: Callable[[Iterator[FTSSearchResult]], T],
        process_each_result: Callable[[FTSSearchResult], FTSSearchResult] | None = None,
        max_snippets: int = 1,
    ) -> T: ...
    @quiet_write_api  # we need to use write locking as SQLITE gives a locked table error if multiple FTS queries are made at the same time
    def fts_search(
        self,
        fts_engine_query: str,
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        restrict_to_book_ids: Collection[int] | None = None,
        return_text: bool = True,
        result_type: Callable[[Iterator[FTSSearchResult]], object] = tuple,
        process_each_result: Callable[[FTSSearchResult], FTSSearchResult] | None = None,
        max_snippets: int = 1,
    ) -> object:
        return result_type(
            self.backend.fts_search(
                fts_engine_query,
                use_stemming=use_stemming,
                highlight_start=highlight_start,
                highlight_end=highlight_end,
                snippet_size=snippet_size,
                return_text=return_text,
                restrict_to_book_ids=restrict_to_book_ids,
                process_each_result=process_each_result,
                max_snippets=max_snippets,
            )
        )

    _fts_search = fts_search

    # }}}

    # Notes API {{{
    @read_api
    def notes_for(self, field: str, item_id: int) -> str:
        "Return the notes document or an empty string if not found"
        return self.backend.notes_for(field, item_id)

    _notes_for = notes_for

    @read_api
    def notes_data_for(self, field: str, item_id: int) -> NoteData | None:
        "Return all notes data as a dict or None if note does not exist"
        return self.backend.notes_data_for(field, item_id)

    _notes_data_for = notes_data_for

    @read_api
    def get_all_items_that_have_notes(self, field_name: str | None = None) -> set[int] | dict[str, set[int]]:
        "Return all item_ids for items that have notes in the specified field or all fields if field_name is None"
        return self.backend.get_all_items_that_have_notes(field_name)

    _get_all_items_that_have_notes = get_all_items_that_have_notes

    @read_api
    def field_supports_notes(self, field: str | None = None) -> bool | AbstractSet[str]:
        "Return True iff the specified field supports notes. If field is None return frozenset of all fields that support notes."
        if field is None:
            return self.backend.notes.allowed_fields
        return field in self.backend.notes.allowed_fields

    _field_supports_notes = field_supports_notes

    @read_api
    def items_with_notes_in_book(self, book_id: int) -> dict[str, dict[int, str]]:
        "Return a dict of field to items that have associated notes for that field for the specified book"
        ans = {}
        for k in self.backend.notes.allowed_fields:
            try:
                field = self.fields[k]
            except KeyError:
                continue
            v = {}
            for item_id in field.ids_for_book(book_id):
                if self.backend.notes_for(k, item_id):
                    v[item_id] = field.table.id_map[item_id]
            if v:
                ans[k] = v
        return ans

    _items_with_notes_in_book = items_with_notes_in_book

    @quiet_write_api
    def set_notes_for(
        self,
        field: str,
        item_id: int,
        doc: str,
        searchable_text: str = copy_marked_up_text,
        resource_hashes: Collection[str] = (),
        remove_unused_resources: bool = False,
    ) -> int:
        """
        Set the notes document. If the searchable text is different from the document, specify it as searchable_text. If the document
        references resources their hashes must be present in resource_hashes. Set remove_unused_resources to True to cleanup unused
        resources, note that updating a note automatically cleans up resources pertaining to that note anyway.
        """
        ans = self.backend.set_notes_for(field, item_id, doc, searchable_text, resource_hashes, remove_unused_resources)
        self.event_dispatcher(EventType.notes_changed, field, frozenset({item_id}))
        return ans

    _set_notes_for = set_notes_for

    @quiet_write_api
    def add_notes_resource(self, path_or_stream_or_data: str | bytes | IO[bytes], name: str, mtime: float | None = None) -> str:
        "Add the specified resource so it can be referenced by notes and return its content hash"
        return self.backend.add_notes_resource(path_or_stream_or_data, name, mtime)

    _add_notes_resource = add_notes_resource

    @read_api
    def get_notes_resource(self, resource_hash: str) -> dict | None:
        "Return a dict containing the resource data and name or None if no resource with the specified hash is found"
        return self.backend.get_notes_resource(resource_hash)

    _get_notes_resource = get_notes_resource

    @read_api
    def items_using_notes_resource(self, resource_hash: str) -> frozenset[tuple[str, int]]:
        "Return the set of (field, item_id) pairs for all notes that use the resource with the specified hash"
        return frozenset(self.backend.items_using_notes_resource(resource_hash))

    _items_using_notes_resource = items_using_notes_resource

    @read_api
    def notes_resources_used_by(self, field: str, item_id: int) -> frozenset[str]:
        "Return the set of resource hashes of all resources used by the note for the specified item"
        return frozenset(self.backend.notes_resources_used_by(field, item_id))

    _notes_resources_used_by = notes_resources_used_by

    @quiet_write_api
    def unretire_note_for(self, field: str, item_id: int) -> int:
        "Unretire a previously retired note for the specified item. Notes are retired when an item is removed from the database"
        ans = self.backend.unretire_note_for(field, item_id)
        self.event_dispatcher(EventType.notes_changed, field, frozenset({item_id}))
        return ans

    _unretire_note_for = unretire_note_for

    @read_api
    def export_note(self, field: str, item_id: int) -> str:
        "Export the note as a single HTML document with embedded images as data: URLs"
        return self.backend.export_note(field, item_id)

    _export_note = export_note

    @quiet_write_api
    def import_note(self, field: str, item_id: int, path_to_html_file: str | bytes, path_is_data: bool = False) -> int:
        "Import a previously exported note or an arbitrary HTML file as the note for the specified item"
        if path_is_data:
            html = path_to_html_file
            ctime = mtime = time()
            basedir = base_dir()
        else:
            with open(path_to_html_file, 'rb') as f:
                html = f.read()
                st = os.stat(f.fileno())
                try:
                    ctime, mtime = st.st_birthtime, st.st_mtime
                except AttributeError:
                    ctime, mtime = st.st_ctime, st.st_mtime  # type: ignore
            basedir = os.path.dirname(os.path.abspath(path_to_html_file))
        ans = self.backend.import_note(field, item_id, html, basedir, ctime, mtime)  # ty: ignore[invalid-argument-type]
        self.event_dispatcher(EventType.notes_changed, field, frozenset({item_id}))
        return ans

    _import_note = import_note

    @overload
    def search_notes(
        self,
        fts_engine_query: str = '',
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        restrict_to_fields: tuple[str, ...] = (),
        return_text: bool = True,
        *,
        process_each_result: Callable[[NotesSearchResult], NotesSearchResult] | None = None,
        limit: int | None = None,
    ) -> tuple[NotesSearchResult, ...]: ...
    @overload
    def search_notes[T](
        self,
        fts_engine_query: str = '',
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        restrict_to_fields: tuple[str, ...] = (),
        return_text: bool = True,
        *,
        result_type: Callable[[Iterator[NotesSearchResult]], T],
        process_each_result: Callable[[NotesSearchResult], NotesSearchResult] | None = None,
        limit: int | None = None,
    ) -> T: ...
    @quiet_write_api  # we need to use write locking as SQLITE gives a locked table error if multiple FTS queries are made at the same time
    def search_notes(
        self,
        fts_engine_query: str = '',
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        restrict_to_fields: tuple[str, ...] = (),
        return_text: bool = True,
        result_type: Callable[[Iterator[NotesSearchResult]], object] = tuple,
        process_each_result: Callable[[NotesSearchResult], NotesSearchResult] | None = None,
        limit: int | None = None,
    ) -> object:
        "Search the text of notes using an FTS index. If the query is empty return all notes."
        return result_type(
            self.backend.search_notes(
                fts_engine_query,
                use_stemming=use_stemming,
                highlight_start=highlight_start,
                highlight_end=highlight_end,
                snippet_size=snippet_size,
                return_text=return_text,
                restrict_to_fields=restrict_to_fields,
                process_each_result=process_each_result,
                limit=limit,
            )
        )

    _search_notes = search_notes

    # }}}

    # Cache Layer API {{{

    @quiet_write_api
    def add_listener(self, event_callback_function: EventCallback, check_already_added: bool = False) -> bool:
        """
        Register a callback function that will be called after certain actions are
        taken on this database. The function must take three arguments:
        (:class:`EventType`, library_id, event_type_specific_data)

        Note that only a weak reference to the callback is stored, so you must
        keep a reference to the exact callback object for as long as you want it
        to be called. In particular, for bound methods, store the method itself,
        as every access of a method on an object creates a new bound method
        object, for example::

            self.listener = self.on_event
            db.add_listener(self.listener)
            ...
            db.remove_listener(self.listener)
        """
        self.event_dispatcher.library_id = getattr(self, 'server_library_id', self.library_id)
        if check_already_added and event_callback_function in self.event_dispatcher:
            return False
        self.event_dispatcher.add_listener(event_callback_function)
        return True

    _add_listener = add_listener

    @quiet_write_api
    def remove_listener(self, event_callback_function: EventCallback) -> None:
        self.event_dispatcher.remove_listener(event_callback_function)

    _remove_listener = remove_listener

    @overload
    def field_for(self, name: MultipleFieldName, book_id: int, default_value: object = None) -> tuple[str, ...]: ...
    @overload
    def field_for(self, name: Literal['identifiers'], book_id: int, default_value: object = None) -> dict[str, str]: ...
    @overload
    def field_for(self, name: StrFieldName, book_id: int) -> str | None: ...
    @overload
    def field_for[D](self, name: StrFieldName, book_id: int, default_value: D) -> str | D: ...
    @overload
    def field_for(self, name: DateFieldName, book_id: int) -> datetime | None: ...
    @overload
    def field_for[D](self, name: DateFieldName, book_id: int, default_value: D) -> datetime | D: ...
    @overload
    def field_for(self, name: str, book_id: int) -> FieldValue: ...
    @overload
    def field_for[D](self, name: str, book_id: int, default_value: D) -> FieldValue | D: ...
    @read_api
    def field_for(self, name: str, book_id: int, default_value: object = None) -> object:
        """
        Return the value of the field ``name`` for the book identified
        by ``book_id``. If no such book exists or it has no defined
        value for the field ``name`` or no such field exists, then
        ``default_value`` is returned.

        ``default_value`` is not used for title, title_sort, authors, author_sort
        and series_index. This is because these always have values in the db.
        ``default_value`` is used for all custom columns, except is_multiple ones.

        The returned value for is_multiple fields are always tuples, even when
        no values are found (in other words, default_value is ignored). The
        exception is identifiers for which the returned value is always a dictionary.
        The returned tuples are always in link order, that is, the order in
        which they were created.
        """
        if self.composites and name in self.composites:
            return self.composite_for(name, book_id, default_value=default_value)
        try:
            field = self.fields[name]
        except KeyError:
            return default_value
        if field.is_multiple:
            default_value = field.default_value
        try:
            return field.for_book(book_id, default_value=default_value)
        except KeyError, IndexError:
            return default_value

    _field_for = field_for

    @overload
    def fast_field_for(self, field_obj: Field, book_id: int) -> FieldValue: ...
    @overload
    def fast_field_for[D](self, field_obj: Field, book_id: int, default_value: D) -> FieldValue | D: ...
    @read_api
    def fast_field_for(self, field_obj: Field, book_id: int, default_value: object = None) -> object:
        "Same as field_for, except that it avoids the extra lookup to get the field object"
        if field_obj.is_composite:
            return field_obj.get_value_with_cache(book_id, self._get_proxy_metadata)  # ty: ignore[missing-attribute]
        if field_obj.is_multiple:
            default_value = field_obj.default_value
        try:
            return field_obj.for_book(book_id, default_value=default_value)
        except KeyError, IndexError:
            return default_value

    _fast_field_for = fast_field_for

    @overload
    def all_field_for(self, field: MultipleFieldName, book_ids: Iterable[int], default_value: object = None) -> dict[int, tuple[str, ...]]: ...
    @overload
    def all_field_for(self, field: Literal['identifiers'], book_ids: Iterable[int], default_value: object = None) -> dict[int, dict[str, str]]: ...
    @overload
    # title is NOT NULL in the database so it is always a string for valid book ids
    def all_field_for(self, field: Literal['title'], book_ids: Iterable[int]) -> dict[int, str]: ...
    @overload
    def all_field_for(self, field: StrFieldName, book_ids: Iterable[int]) -> dict[int, str | None]: ...
    @overload
    def all_field_for[D](self, field: StrFieldName, book_ids: Iterable[int], default_value: D) -> dict[int, str | D]: ...
    @overload
    def all_field_for(self, field: str, book_ids: Iterable[int]) -> dict[int, FieldValue]: ...
    @overload
    def all_field_for[D](self, field: str, book_ids: Iterable[int], default_value: D) -> dict[int, FieldValue | D]: ...
    @read_api
    def all_field_for(self, field: str, book_ids: Iterable[int], default_value: object = None) -> dict[int, object]:
        "Same as field_for, except that it operates on multiple books at once"
        try:
            field_obj = self.fields[field]
        except KeyError:
            return dict.fromkeys(book_ids, default_value)
        return {book_id: self._fast_field_for(field_obj, book_id, default_value=default_value) for book_id in book_ids}

    _all_field_for = all_field_for

    @overload
    def composite_for(self, name: str, book_id: int, mi: Metadata | None = None) -> str: ...
    @overload
    def composite_for[D](self, name: str, book_id: int, mi: Metadata | None = None, *, default_value: D) -> str | D: ...
    @read_api
    def composite_for(self, name: str, book_id: int, mi: Metadata | None = None, default_value: object = '') -> object:
        try:
            f = self.fields[name]
        except KeyError:
            return default_value

        if mi is None:
            return f.get_value_with_cache(book_id, self._get_proxy_metadata)
        else:
            return f._render_composite_with_cache(book_id, mi, mi.formatter, mi.template_cache)

    _composite_for = composite_for

    @read_api
    def field_ids_for(self, name: str, book_id: int) -> tuple[int, ...]:
        """
        Return the ids (as a tuple) for the values that the field ``name`` has on the book
        identified by ``book_id``. If there are no values, or no such book, or
        no such field, an empty tuple is returned.

        This is meant for fields whose values have numeric item ids, such as
        authors, tags, series, publisher and many-one or many-many custom
        columns. For one-one fields, such as title, the item id is the book
        id itself. The ``formats`` and ``identifiers`` fields have no item
        ids, for them this returns a tuple of format names and a dict
        mapping identifier types to values, respectively. Use
        :meth:`field_for` to get the format names or identifiers of a book.
        """
        try:
            f = self.fields[name]
            if not f.is_many and not self._has_id(book_id):
                return ()
            return f.ids_for_book(book_id)
        except KeyError, IndexError:
            return ()

    _field_ids_for = field_ids_for

    @read_api
    def books_for_field(self, name: str, item_id: int) -> set[int]:
        """
        Return all the books associated with the item identified by
        ``item_id``, where the item belongs to the field ``name``.

        Returned value is a set of book ids, or the empty set if the item
        or the field does not exist.
        """
        try:
            f = self.fields[name]
            if not f.is_many and not self._has_id(item_id):
                return set()
            # Return a copy so that callers modifying the result do not
            # corrupt the cached item to books map
            return set(f.books_for(item_id))
        except KeyError, IndexError:
            return set()

    _books_for_field = books_for_field

    @read_api
    def books_by_year(self, field: str = 'pubdate', restrict_to_books: Iterable[int] | None = None) -> dict[int, set[int]]:
        books_by_year = defaultdict(set)
        m = self.field_metadata[field]
        value_column = m.get('column') or field
        table = m.get('table') or 'books'
        book_col = 'id' if table == 'books' else 'book'
        query = f'SELECT CAST(substr({value_column}, 1, 4) AS INTEGER), {book_col} FROM {table}'
        if restrict_to_books is None:
            for year, book_id in self.backend.execute(query):
                books_by_year[year].add(book_id)
        else:
            books = tuple(restrict_to_books)
            BATCH_SIZE = self.backend.max_number_of_variables
            for i in range(0, len(books), BATCH_SIZE):
                batch = books[i : i + BATCH_SIZE]
                placeholders = '?,' * len(batch)
                for year, book_id in self.backend.execute(query + f' WHERE {book_col} IN ({placeholders[:-1]})', batch):
                    books_by_year[year].add(book_id)
        return dict(books_by_year)

    _books_by_year = books_by_year

    @read_api
    def books_by_month(self, field: str = 'pubdate', restrict_to_books: Iterable[int] | None = None) -> dict[tuple[int, int], set[int]]:
        m = self.field_metadata[field]
        value_column = m.get('column') or field
        table = m.get('table') or 'books'
        book_col = 'id' if table == 'books' else 'book'

        query = f'''
            SELECT
                CAST(substr({value_column}, 1, 4) AS INTEGER),
                CAST(substr({value_column}, 6, 2) AS INTEGER),
                {book_col}
            FROM {table}
        '''
        ans = defaultdict(set)
        if restrict_to_books is None:
            for year, month, book_id in self.backend.execute(query):
                ans[(year, month)].add(book_id)
        else:
            books = tuple(restrict_to_books)
            BATCH_SIZE = self.backend.max_number_of_variables
            for i in range(0, len(books), BATCH_SIZE):
                batch = books[i : i + BATCH_SIZE]
                placeholders = '?,' * len(batch)
                for year, month, book_id in self.backend.execute(query + f' WHERE {book_col} IN ({placeholders[:-1]})', batch):
                    ans[(year, month)].add(book_id)
        return dict(ans)

    _books_by_month = books_by_month

    @overload
    def all_book_ids(self) -> frozenset[int]: ...
    @overload
    def all_book_ids[T](self, type: Callable[[dict[int, str]], T]) -> T: ...
    @read_api
    def all_book_ids(self, type: Callable[[dict[int, str]], object] = frozenset) -> object:
        """
        Frozen set of all known book ids.
        """
        return type(self.fields['uuid'].table.book_col_map)

    _all_book_ids = all_book_ids

    @read_api
    def all_field_ids(self, name: str) -> frozenset[int]:
        """
        Frozen set of ids for all values in the field ``name``.
        """
        return frozenset(iter(self.fields[name]))

    _all_field_ids = all_field_ids

    @read_api
    def all_field_names(self, field: str, book_ids: Iterable[int] | None = None) -> frozenset[str]:
        """Frozen set of all fields names (should only be used for many-one and many-many fields).
        If book_ids is not None, only names used by the specified books are returned."""
        f = self.fields[field]
        if field == 'formats':
            if book_ids is None:
                return frozenset(f.table.col_book_map)
            bcm = f.table.book_col_map
            return frozenset(fmt for book_id in book_ids for fmt in bcm.get(book_id, ()))

        try:
            id_map = f.table.id_map
        except AttributeError:
            raise ValueError(f'{field} is not a many-one or many-many field')
        if book_ids is None:
            return frozenset(id_map.values())
        return frozenset(id_map[item_id] for book_id in book_ids for item_id in f.ids_for_book(book_id) if item_id in id_map)

    _all_field_names = all_field_names

    @read_api
    def get_usage_count_by_id(self, field: str) -> dict[int, int]:
        """Return a mapping of id to usage count for all values of the specified
        field, which must be a many-one or many-many field."""
        try:
            return {k: len(v) for k, v in self.fields[field].table.col_book_map.items()}
        except AttributeError:
            raise ValueError(f'{field} is not a many-one or many-many field')

    _get_usage_count_by_id = get_usage_count_by_id

    @read_api
    def get_id_map(self, field: str, book_ids: Iterable[int] | None = None) -> dict[int, str]:
        """Return a mapping of id numbers to values for the specified field.
        The field must be a many-one or many-many field, otherwise a ValueError
        is raised. If book_ids is not None, only items used by the specified
        books are returned. For the title field the ids are book ids."""
        f = self.fields[field]
        try:
            id_map = f.table.id_map
        except AttributeError:
            if field == 'title':
                bcm = f.table.book_col_map
                if book_ids is None:
                    return bcm.copy()
                return {book_id: bcm[book_id] for book_id in book_ids if book_id in bcm}
            raise ValueError(f'{field} is not a many-one or many-many field')
        if book_ids is None:
            return id_map.copy()
        return {item_id: id_map[item_id] for book_id in book_ids for item_id in f.ids_for_book(book_id) if item_id in id_map}

    _get_id_map = get_id_map

    @read_api
    def get_item_name(self, field: str, item_id: int) -> str:
        """Return the item name for the item specified by item_id in the
        specified field. See also :meth:`get_id_map`."""
        return self.fields[field].table.id_map[item_id]

    _get_item_name = get_item_name

    @read_api
    def get_item_id(self, field: str, item_name: str, case_sensitive: bool = False) -> int | None:
        """Return the item id for item_name or None if not found.
        This function is very slow if doing lookups for multiple names use either get_item_ids() or get_item_name_map().
        Similarly, case sensitive lookups are faster than case insensitive ones."""
        field = self.fields[field]
        if hasattr(field, 'item_ids_for_names'):
            d = field.item_ids_for_names(self.backend, (item_name,), case_sensitive)
            for v in d.values():
                return v

    _get_item_id = get_item_id

    @read_api
    def get_item_ids(self, field: str, item_names: Iterable[str], case_sensitive: bool = False) -> dict[str, int | None]:
        "Return a dict mapping each of the specified item_names to the item id or None"
        field = self.fields[field]
        if hasattr(field, 'item_ids_for_names'):
            return field.item_ids_for_names(self.backend, item_names, case_sensitive)
        return dict.fromkeys(item_names)

    _get_item_ids = get_item_ids

    @read_api
    def get_item_name_map(self, field: str, normalize_func: Callable[[str], str] | None = None) -> dict[str, int]:
        "Return mapping of item values to ids"
        if normalize_func is None:
            return {v: k for k, v in self.fields[field].table.id_map.items()}
        return {normalize_func(v): k for k, v in self.fields[field].table.id_map.items()}

    _get_item_name_map = get_item_name_map

    @overload
    def get_book_path(self, book_id: int, sep: str = ..., unsafe: Literal[False] = False) -> str: ...
    @overload
    def get_book_path(self, book_id: int, sep: str = ..., unsafe: bool = False) -> str | None: ...
    @read_api
    def get_book_path(self, book_id: int, sep: str = os.sep, unsafe: bool = False) -> str | None:
        """
        Return the relative book path for the given id.
        Prefer this because you can choose the directory separator, default use the OS one.
        If unsafe is True, allow to return None if the book_id is not in the library.
        """
        rslt = self._field_for('path', book_id)
        if rslt:
            if sep != '/':
                rslt = rslt.replace('/', sep)
            return rslt
        if unsafe:
            return None
        raise KeyError(f'No book with id {book_id!r} found in the library')

    _get_book_path = get_book_path

    @read_api
    def author_data(self, author_ids: Iterable[int] | None = None) -> dict[int, dict[str, str]]:
        """
        Return a dictionary mapping each matching author id to a dictionary
        with the keys: name, sort, link

        If no authors with the specified ids are found an empty dictionary is
        returned. If author_ids is None, data for all authors is returned.
        """
        af = self.fields['authors']
        if author_ids is None:
            return {aid: af.author_data(aid) for aid in af.table.id_map}
        return {aid: af.author_data(aid) for aid in author_ids if aid in af.table.id_map}

    _author_data = author_data

    @read_api
    def author_sorts(self, author_ids: Iterable[int] | None = None) -> dict[int, str]:
        """
        Return author sorts for specified authors.

        If no authors with the specified ids are found an empty dictionary is
        returned. If author_ids is None, data for all authors is returned.
        """
        af = self.fields['authors']
        m = af.table.asort_map
        if author_ids is None:
            return m.copy()
        return {aid: m[aid] for aid in author_ids if aid in m}

    _author_sorts = author_sorts

    @read_api
    def format_hash(self, book_id: int, fmt: str) -> str:
        """Return the hash of the specified format for the specified book. The
        kind of hash is backend dependent, but is usually SHA-256."""
        try:
            name = self.fields['formats'].format_fname(book_id, fmt)
            path = self._get_book_path(book_id)
        except Exception:
            raise NoSuchFormat(f'Record {book_id} has no fmt: {fmt}')
        return self.backend.format_hash(book_id, fmt, name, path)

    _format_hash = format_hash

    @api
    def format_metadata(self, book_id: int, fmt: str | None, allow_cache: bool = True, update_db: bool = False) -> FormatMetadataDict:
        """
        Return the path, size and mtime for the specified format for the specified book.
        You should not use path unless you absolutely have to,
        since accessing it directly breaks the threadsafe guarantees of this API. Instead use
        the :meth:`copy_format_to` method.

        :param allow_cache: If ``True`` cached values are used, otherwise a
            slow filesystem access is done. The cache values could be out of date
            if access was performed to the filesystem outside of this API.

        :param update_db: If ``True`` The max_size field of the database is updated for this book.
        """
        if not fmt:
            return {}
        fmt = fmt.upper()
        # allow_cache and update_db are mutually exclusive. Give priority to update_db
        if allow_cache and not update_db:
            x = self.format_metadata_cache[book_id].get(fmt, None)
            if x is not None:
                return x
        with self.safe_read_lock:
            try:
                name = self.fields['formats'].format_fname(book_id, fmt)
                path = self._get_book_path(book_id)
            except Exception:
                return {}

            ans: FormatMetadataDict = {}
            if path and name:
                ans = self.backend.format_metadata(book_id, fmt, name, path)
                self.format_metadata_cache[book_id][fmt] = ans
        if update_db and 'size' in ans:
            with self.quiet_write_lock:
                max_size = self.fields['formats'].table.update_fmt(book_id, fmt, name, ans['size'], self.backend)
                self.fields['size'].table.update_sizes({book_id: max_size})

        return ans

    _format_metadata = format_metadata

    @read_api
    def format_files(self, book_id: int) -> dict[str, str]:
        field = self.fields['formats']
        fmts = field.table.book_col_map.get(book_id, ())
        return {fmt: field.format_fname(book_id, fmt) for fmt in fmts}

    _format_files = format_files

    @read_api
    def format_db_size(self, book_id: int, fmt: str) -> int | None:
        field = self.fields['formats']
        return field.format_size(book_id, fmt)

    _format_db_size = format_db_size

    @write_api
    def refresh_format_sizes(self, size_map: dict[tuple[int, str], int]) -> set[int]:
        """
        Update the database with the on-disk sizes of the specified format files.
        ``size_map`` maps ``(book_id, fmt)`` to the size of the format file. Used
        to fix stored sizes that have gone stale because format files were
        changed outside of calibre. Returns the ids of the books whose stored
        sizes were changed.
        """
        formats_field = self.fields['formats']
        max_sizes = {}
        for (book_id, fmt), size in size_map.items():
            fmt = fmt.upper()
            stored_size = formats_field.format_size(book_id, fmt)
            if stored_size is None or stored_size == size:
                continue  # the format was removed or its size is already correct
            name = formats_field.format_fname(book_id, fmt)
            max_sizes[book_id] = formats_field.table.update_fmt(book_id, fmt, name, size, self.backend)
            self.format_metadata_cache[book_id].pop(fmt, None)
        if max_sizes:
            self.fields['size'].table.update_sizes(max_sizes)
            self._clear_composite_caches(max_sizes)
        return set(max_sizes)

    _refresh_format_sizes = refresh_format_sizes

    @overload
    def pref[D](self, name: str, default: D, namespace: str | None = None, get_default_from_defaults: bool = False) -> D: ...
    @overload
    def pref(self, name: str, default: None = None, namespace: str | None = None, get_default_from_defaults: bool = False) -> object: ...
    @read_api
    def pref(self, name: str, default: object = None, namespace: str | None = None, get_default_from_defaults: bool = False) -> object:
        "Return the value for the specified preference or the value specified as ``default`` if the preference is not set."
        p = self.backend.prefs
        if get_default_from_defaults:
            default = p.defaults.get(name, default)
        if namespace is not None:
            return p.get_namespaced(namespace, name, default)
        return p.get(name, default)

    _pref = pref

    @write_api
    def set_pref(self, name: str, val: object, namespace: str | None = None) -> None:
        "Set the specified preference to the specified value. See also :meth:`pref`."
        if namespace is not None:
            self.backend.prefs.set_namespaced(namespace, name, val)
            return
        self.backend.prefs.set(name, val)
        if name in ('categories_using_hierarchy', 'categories_hierarchy_separators'):
            # Composite columns can use the hierarchy separators in templates
            self._clear_composite_caches()
        if name in ('grouped_search_terms', 'virtual_libraries', 'categories_using_hierarchy', 'categories_hierarchy_separators'):
            # Hierarchical searches use the hierarchy separators
            self._clear_search_caches()
        if name in dynamic_category_preferences:
            self._initialize_dynamic_categories()

    _set_pref = set_pref

    @read_api
    def hierarchy_separators(self) -> dict[str, str]:
        """
        Return a map of the keys of the hierarchical categories to the separator
        between the levels of their items. Only the categories in the
        ``categories_using_hierarchy`` preference are hierarchical.
        """
        p = self.backend.prefs
        seps = hierarchy_separators_from_pref(p.get('categories_hierarchy_separators', {}))
        hierarchical = p.get('categories_using_hierarchy', ()) or ()
        return {k: seps.get(k, DEFAULT_HIERARCHY_SEPARATOR) for k in hierarchical if isinstance(k, str)}

    _hierarchy_separators = hierarchy_separators

    @read_api
    def hierarchy_separator(self, field: str) -> str:
        """
        Return the separator between the levels of items in the specified
        field. Fields that are not hierarchical use the default separator, the
        period, in hierarchical searches.
        """
        return self._hierarchy_separators().get(field, DEFAULT_HIERARCHY_SEPARATOR)

    _hierarchy_separator = hierarchy_separator

    @api
    def get_metadata(self, book_id: int, get_cover: bool = False, get_user_categories: bool = True, cover_as_data: bool = False) -> Metadata:
        """
        Return metadata for the book identified by book_id as a :class:`calibre.ebooks.metadata.book.base.Metadata` object.
        Note that the list of formats is not verified. If get_cover is True,
        the cover is returned, either a path to temp file as mi.cover or if
        cover_as_data is True then as mi.cover_data.
        """

        # Check if virtual_libraries_for_books rebuilt its cache. If it did then
        # we must clear the composite caches so the new data can be taken into
        # account. Clearing the caches requires getting a write lock, so it must
        # be done outside of the closure of _get_metadata().
        composite_cache_needs_to_be_cleared = False
        with self.safe_read_lock:
            old_vl_cache = self.vls_for_books_cache
            mi = self._get_metadata(book_id, get_user_categories=get_user_categories)
            if self.vls_for_books_cache is not None and self.vls_for_books_cache is not old_vl_cache:
                composite_cache_needs_to_be_cleared = True
        if composite_cache_needs_to_be_cleared:
            try:
                self.clear_composite_caches()
            except LockingError:
                # We can't clear the composite caches because a read lock is set.
                # As a consequence the value of a composite column that calls
                # virtual_libraries() might be wrong. Oh well. Log and keep running.
                print("Couldn't get write lock after vls_for_books_cache was loaded", file=sys.stderr)
                traceback.print_exc()

        if get_cover:
            if cover_as_data:
                cdata = self.cover(book_id)
                if cdata:
                    mi.cover_data = ('jpeg', cdata)
            else:
                mi.cover = self.cover(book_id, as_path=True)

        return mi

    @read_api
    def get_proxy_metadata(self, book_id: int) -> ProxyMetadata:
        """Like :meth:`get_metadata` except that it returns a ProxyMetadata
        object that only reads values from the database on demand. This is much
        faster than get_metadata when only a small number of fields need to be
        accessed from the returned metadata object."""
        return ProxyMetadata(self, book_id)

    _get_proxy_metadata = get_proxy_metadata

    @overload
    def cover(
        self,
        book_id: int,
        as_file: Literal[False] = False,
        as_image: Literal[False] = False,
        as_path: Literal[False] = False,
        as_pixmap: Literal[False] = False,
    ) -> bytes | None: ...
    @overload
    def cover(self, book_id: int, *, as_file: Literal[True]) -> SpooledTemporaryFile | None: ...
    @overload
    def cover(self, book_id: int, *, as_path: Literal[True]) -> str | None: ...
    @overload
    def cover(self, book_id: int, *, as_image: Literal[True]) -> QImage: ...
    @overload
    def cover(self, book_id: int, *, as_pixmap: Literal[True]) -> QPixmap: ...
    @overload
    def cover(
        self, book_id: int, as_file: bool = False, as_image: bool = False, as_path: bool = False, as_pixmap: bool = False
    ) -> bytes | str | SpooledTemporaryFile | QImage | QPixmap | None: ...
    @api
    def cover(
        self, book_id: int, as_file: bool = False, as_image: bool = False, as_path: bool = False, as_pixmap: bool = False
    ) -> bytes | str | SpooledTemporaryFile | QImage | QPixmap | None:
        """
        Return the cover image or None. By default, returns the cover as a
        bytestring. With as_image=True or as_pixmap=True, a missing cover
        returns a null QImage or QPixmap rather than None. Use isNull() to
        check whether the returned object contains a cover.

        WARNING: Using as_path will copy the cover to a temp file and return
        the path to the temp file. You should delete the temp file when you are
        done with it.

        :param as_file: If True return the image as an open file object (a SpooledTemporaryFile)
        :param as_image: If True return the image as a QImage object, a null QImage if there is no cover
        :param as_pixmap: If True return the image as a QPixmap object, a null QPixmap if there is no cover
        :param as_path: If True return the image as a path pointing to a
                        temporary file
        """
        if as_file:
            ret = SpooledTemporaryFile(SPOOL_SIZE)
            if not self.copy_cover_to(book_id, ret):
                ret.close()
                return
            ret.seek(0)
        elif as_path:
            pt = PersistentTemporaryFile('_dbcover.jpg')
            with pt:
                if not self.copy_cover_to(book_id, pt):
                    return
            ret = pt.name
        elif as_pixmap or as_image:
            from qt.core import QImage, QPixmap

            ret = QImage() if as_image else QPixmap()
            with self.safe_read_lock:
                path = self._format_abspath(book_id, '__COVER_INTERNAL__')
                if path:
                    ret.load(path)
        else:
            buf = BytesIO()
            if not self.copy_cover_to(book_id, buf):
                return
            ret = buf.getvalue()
        return ret

    _cover = cover

    @read_api
    def cover_or_cache(self, book_id: int, timestamp: float, as_what: str = 'bytes') -> tuple[bool, bytes | PILImage | None, float | None]:
        try:
            path = self._get_book_path(book_id)
        except AttributeError, KeyError:
            return False, None, None
        return self.backend.cover_or_cache(path, timestamp, as_what)

    _cover_or_cache = cover_or_cache

    @read_api
    def cover_last_modified(self, book_id: int) -> datetime | None:
        try:
            path = self._get_book_path(book_id)
        except AttributeError, KeyError:
            return
        return self.backend.cover_last_modified(path)

    _cover_last_modified = cover_last_modified

    @read_api
    def cover_timestamp(self, book_id: int) -> float | None:
        try:
            path = self._get_book_path(book_id)
        except AttributeError, KeyError:
            return
        return self.backend.cover_timestamp(path)

    _cover_timestamp = cover_timestamp

    @read_api
    def copy_cover_to(
        self, book_id: int, dest: str | SupportsWrite[bytes], use_hardlink: bool = False, report_file_size: Callable[[int], object] | None = None
    ) -> bool:
        """
        Copy the cover to the file like object ``dest``. Returns False
        if no cover exists or dest is the same file as the current cover
        (for file objects this is detected using their file descriptor).
        dest can also be a path in which case the cover is
        copied to it if and only if the path is different from the current path (taking
        case sensitivity into account).
        """
        try:
            path = self._get_book_path(book_id)
        except AttributeError, KeyError:
            return False

        return self.backend.copy_cover_to(path, dest, use_hardlink=use_hardlink, report_file_size=report_file_size)

    _copy_cover_to = copy_cover_to

    @quiet_write_api
    def compress_covers(
        self, book_ids: Iterable[int], jpeg_quality: int = 100, progress_callback: Callable[[int, int, int | str], object] | None = None
    ) -> None:
        """
        Compress the cover images for the specified books. A compression quality of 100
        will perform lossless compression, otherwise lossy compression.

        The progress callback will be called with the book_id and the old and new sizes
        for each book that has been processed. If an error occurs, the new size will
        be a string with the error details.
        """
        jpeg_quality = max(10, min(jpeg_quality, 100))
        path_map = {}
        for book_id in book_ids:
            try:
                path_map[book_id] = self._get_book_path(book_id)
            except AttributeError, KeyError:
                continue
        self.backend.compress_covers(path_map, jpeg_quality, progress_callback)

    _compress_covers = compress_covers

    @read_api
    def copy_format_to(
        self,
        book_id: int,
        fmt: str | None,
        dest: str | SupportsWrite[bytes],
        use_hardlink: bool = False,
        report_file_size: Callable[[int], object] | None = None,
    ) -> bool:
        """
        Copy the format ``fmt`` to the file like object ``dest``. If the
        specified format does not exist, raises :class:`NoSuchFormat` error.
        dest can also be a path (to a file), in which case the format is copied to it, iff
        the path is different from the current path (taking case sensitivity
        into account).
        """
        fmt = (fmt or '').upper()
        try:
            name = self.fields['formats'].format_fname(book_id, fmt)
            path = self._get_book_path(book_id)
        except KeyError, AttributeError:
            raise NoSuchFormat(f'Record {book_id} has no {fmt} file')

        return self.backend.copy_format_to(book_id, fmt, name, path, dest, use_hardlink=use_hardlink, report_file_size=report_file_size)

    _copy_format_to = copy_format_to

    @read_api
    def format_abspath(self, book_id: int, fmt: str | None) -> str | None:
        """
        Return absolute path to the e-book file of format `format`. You should
        almost never use this, as it breaks the threadsafe promise of this API.
        Instead use, :meth:`copy_format_to`.

        Currently used only in calibredb list, the viewer, edit book,
        compare_format to original format, open with, bulk metadata edit and
        the catalogs (via get_data_as_dict()).

        Apart from the viewer, open with and edit book, I don't believe any of
        the others do any file write I/O with the results of this call.
        """
        fmt = (fmt or '').upper()
        try:
            path = self._get_book_path(book_id)
        except Exception:
            return None
        if path:
            if fmt == '__COVER_INTERNAL__':
                return self.backend.cover_abspath(book_id, path)
            else:
                try:
                    name = self.fields['formats'].format_fname(book_id, fmt)
                except Exception:
                    return None
                if name:
                    return self.backend.format_abspath(book_id, fmt, name, path)

    _format_abspath = format_abspath

    @read_api
    def has_format(self, book_id: int, fmt: str | None) -> bool:
        "Return True iff the format exists on disk"
        fmt = (fmt or '').upper()
        try:
            name = self.fields['formats'].format_fname(book_id, fmt)
            path = self._get_book_path(book_id)
        except Exception:
            return False
        return self.backend.has_format(book_id, fmt, name, path)

    _has_format = has_format

    @api
    def save_original_format(self, book_id: int, fmt: str) -> bool:
        "Save a copy of the specified format as ORIGINAL_FORMAT, overwriting any existing ORIGINAL_FORMAT."
        fmt = fmt.upper()
        if 'ORIGINAL' in fmt:
            raise ValueError('Cannot save original of an original fmt')
        fmtfile = self.format(book_id, fmt, as_file=True)
        if fmtfile is None:
            return False
        with fmtfile:
            nfmt = 'ORIGINAL_' + fmt
            return self.add_format(book_id, nfmt, fmtfile, run_hooks=False)

    _save_original_format = save_original_format

    @write_api
    def restore_original_format(self, book_id: int, original_fmt: str) -> bool:
        """Restore the specified format from the previously saved
        ORIGINAL_FORMAT, if any. Return True on success. The ORIGINAL_FORMAT is
        deleted after a successful restore. Note that ``original_fmt`` must be
        the name of the saved copy, not of the format to restore, for example::

            cache.save_original_format(book_id, 'EPUB')
            cache.restore_original_format(book_id, 'ORIGINAL_EPUB')

        Returns False without changing anything if ``original_fmt`` does not
        start with ``ORIGINAL_``."""
        original_fmt = original_fmt.upper()
        prefix, _, fmt = original_fmt.partition('_')
        if prefix != 'ORIGINAL' or not fmt:
            return False
        try:
            ofmt_name = self.fields['formats'].format_fname(book_id, original_fmt)
            path = self._get_book_path(book_id)
        except Exception:
            return False
        if self.backend.is_format_accessible(book_id, original_fmt, ofmt_name, path):
            try:
                fmt_name = self.fields['formats'].format_fname(book_id, fmt)
            except Exception:
                fmt_name = None
            # Rename the original over the current format before touching any
            # records, so that if the rename fails, the current format is left
            # intact.
            fmt_name = fmt_name or ofmt_name
            file_size = self.backend.rename_format_file(book_id, ofmt_name, original_fmt, fmt_name, fmt, path)
            self.format_metadata_cache[book_id].pop(fmt, None)
            self._record_format_added(book_id, fmt, fmt_name, file_size)
            self.event_dispatcher(EventType.format_added, book_id, fmt)
            # This also updates last modified and queues a pages scan
            self._remove_formats({book_id: (original_fmt,)})
            self._queue_next_fts_job()
            return True
        return False

    _restore_original_format = restore_original_format

    @read_api
    def formats(self, book_id: int, verify_formats: bool = True) -> tuple[str, ...]:
        """
        Return tuple of all formats for the specified book. If verify_formats
        is True, verifies that the files exist on disk.
        """
        ans = self.field_for('formats', book_id)
        if verify_formats and ans:
            try:
                path = self._get_book_path(book_id)
            except Exception:
                return ()

            def verify(fmt: str) -> bool:
                try:
                    name = self.fields['formats'].format_fname(book_id, fmt)
                except Exception:
                    return False
                return self.backend.has_format(book_id, fmt, name, path)

            ans = tuple(x for x in ans if verify(x))
        return ans

    _formats = formats

    @overload
    def format(
        self, book_id: int, fmt: str | None, as_file: Literal[False] = False, as_path: Literal[False] = False, preserve_filename: bool = False
    ) -> bytes | None: ...
    @overload
    def format(self, book_id: int, fmt: str | None, *, as_file: Literal[True]) -> SpooledTemporaryFile | None: ...
    @overload
    def format(self, book_id: int, fmt: str | None, *, as_path: Literal[True], preserve_filename: bool = False) -> str | None: ...
    @overload
    def format(
        self, book_id: int, fmt: str | None, as_file: bool = False, as_path: bool = False, preserve_filename: bool = False
    ) -> bytes | str | SpooledTemporaryFile | None: ...
    @api
    def format(
        self, book_id: int, fmt: str | None, as_file: bool = False, as_path: bool = False, preserve_filename: bool = False
    ) -> bytes | str | SpooledTemporaryFile | None:
        """
        Return the e-book format as a bytestring or `None` if the format doesn't exist,
        its file is missing, or we don't have permission to write to the e-book file.

        :param as_file: If True the e-book format is returned as a file object. Note
                        that the file object is a SpooledTemporaryFile, so if what you want to
                        do is copy the format to another file, use :meth:`copy_format_to`
                        instead for performance.
        :param as_path: Copies the format file to a temp file and returns the
                        path to the temp file
        :param preserve_filename: If True and returning a path the filename is
                                  the same as that used in the library. Note that using
                                  this means that repeated calls for the same book yield the same
                                  temp file (which is re-created each time)
        """
        fmt = (fmt or '').upper()
        ext = ('.' + fmt.lower()) if fmt else ''
        if as_path:
            if preserve_filename:
                with self.safe_read_lock:
                    try:
                        fname = self.fields['formats'].format_fname(book_id, fmt)
                    except Exception:
                        return None
                    fname += ext
                    library_id = self.library_id

                # Use a separate folder per book, so that formats of different
                # books with the same file name do not overwrite each other
                d = os.path.join(base_dir(), 'format_abspath', library_id, str(book_id))
                os.makedirs(d, exist_ok=True)
                ret = os.path.join(d, fname)
                try:
                    if not self.copy_format_to(book_id, fmt, ret):
                        # The file of the format is missing
                        return None
                except NoSuchFormat:
                    return None
            else:
                with PersistentTemporaryFile(ext) as pt:
                    try:
                        copied = self.copy_format_to(book_id, fmt, pt)
                    except NoSuchFormat:
                        copied = False
                    ret = pt.name
                if not copied:
                    os.remove(ret)
                    return None
        elif as_file:
            with self.safe_read_lock:
                try:
                    fname = self.fields['formats'].format_fname(book_id, fmt)
                except Exception:
                    return None
                fname += ext

            ret = SpooledTemporaryFile(SPOOL_SIZE)
            try:
                copied = self.copy_format_to(book_id, fmt, ret)
            except NoSuchFormat:
                copied = False
            if not copied:
                ret.close()
                return None
            ret.seek(0)
            # Various bits of code try to use the name as the default
            # title when reading metadata, so set it
            ret.name = fname
        else:
            buf = BytesIO()
            try:
                if not self.copy_format_to(book_id, fmt, buf):
                    # The file of the format is missing
                    return None
            except NoSuchFormat:
                return None

            ret = buf.getvalue()

        return ret

    _format = format

    @read_api
    def newly_added_book_ids(self, count: int = 5, book_ids: Iterable[int] | None = None) -> list[int]:
        ids_to_sort = self._all_book_ids(list) if book_ids is None else list(book_ids)
        ids_to_sort.sort(reverse=True)
        return ids_to_sort[:count]

    _newly_added_book_ids = newly_added_book_ids

    @read_api
    def size_stats(self) -> dict[str, int]:
        return self.backend.size_stats()

    _size_stats = size_stats

    @read_api
    def multisort(
        self, fields: Sequence[tuple[str, bool]], ids_to_sort: Iterable[int] | None = None, virtual_fields: Mapping[str, SortableVirtualField] | None = None
    ) -> list[int]:
        """
        Return a list of sorted book ids. If ids_to_sort is None, all book ids
        are returned.

        fields must be a list of 2-tuples of the form (field_name,
        ascending=True or False). The most significant field is the first
        2-tuple.
        """
        ids_to_sort = self._all_book_ids() if ids_to_sort is None else ids_to_sort
        get_metadata = self._get_proxy_metadata
        lang_map = self.fields['languages'].book_value_map
        virtual_fields = virtual_fields or {}

        fm = {'title': 'sort', 'authors': 'author_sort'}

        def sort_key_func(field: str) -> Callable[[int], SupportsAllComparisons]:
            "Handle series type fields, virtual fields and the id field"
            idx = field + '_index'
            is_series = idx in self.fields
            try:
                func = self.fields[fm.get(field, field)].sort_keys_for_books(get_metadata, lang_map)
            except KeyError:
                if field == 'id':
                    return IDENTITY
                else:
                    return virtual_fields[fm.get(field, field)].sort_keys_for_books(get_metadata, lang_map)
            if is_series:
                idx_func = self.fields[idx].sort_keys_for_books(get_metadata, lang_map)

                def skf(book_id: int) -> tuple[SupportsAllComparisons, SupportsAllComparisons]:
                    return (func(book_id), idx_func(book_id))

                return skf
            return func

        # Sort only once on any given field
        fields = uniq(fields, operator.itemgetter(0))

        if len(fields) == 1:
            keyfunc = sort_key_func(fields[0][0])
            reverse = not fields[0][1]
            try:
                return sorted(ids_to_sort, key=keyfunc, reverse=reverse)
            except Exception as err:
                print('Failed to sort database on field:', fields[0][0], 'with error:', err, file=sys.stderr)
                try:
                    return sorted(ids_to_sort, key=type_safe_sort_key_function(keyfunc), reverse=reverse)
                except Exception as err:
                    print('Failed to type-safe sort database on field:', fields[0][0], 'with error:', err, file=sys.stderr)
                    return sorted(ids_to_sort, reverse=reverse)
        sort_key_funcs = tuple(sort_key_func(field) for field, order in fields)
        orders = tuple(1 if order else -1 for _, order in fields)
        Lazy = object()  # Lazy load the sort keys for sub-sort fields

        class SortKey:
            __slots__ = 'book_id', 'sort_key'

            def __init__(self, book_id: int) -> None:
                self.book_id = book_id
                # Calculate only the first sub-sort key since that will always be used
                self.sort_key = [key(book_id) if i == 0 else Lazy for i, key in enumerate(sort_key_funcs)]

            def compare_to_other(self, other: SortKey) -> int:
                for i, (order, self_key, other_key) in enumerate(zip(orders, self.sort_key, other.sort_key)):
                    if self_key is Lazy:
                        self_key = self.sort_key[i] = sort_key_funcs[i](self.book_id)
                    if other_key is Lazy:
                        other_key = other.sort_key[i] = sort_key_funcs[i](other.book_id)
                    ans = cmp(self_key, other_key)
                    if ans != 0:
                        return ans * order
                return 0

            def __eq__(self, other: SortKey) -> bool:  # ty: ignore[incompatible-method-override]
                return self.compare_to_other(other) == 0

            def __ne__(self, other: SortKey) -> bool:  # ty: ignore[incompatible-method-override]
                return self.compare_to_other(other) != 0

            def __lt__(self, other: SortKey) -> bool:
                return self.compare_to_other(other) < 0

            def __le__(self, other: SortKey) -> bool:
                return self.compare_to_other(other) <= 0

            def __gt__(self, other: SortKey) -> bool:
                return self.compare_to_other(other) > 0

            def __ge__(self, other: SortKey) -> bool:
                return self.compare_to_other(other) >= 0

        return sorted(ids_to_sort, key=SortKey)

    _multisort = multisort

    @read_api
    def search(
        self,
        query: str,
        restriction: str | None = '',
        virtual_fields: dict[str, VirtualField] | None = None,
        book_ids: set[int] | None = None,
        allow_templates: bool = True,
    ) -> set[int]:
        """
        Search the database for the specified query, returning a set of matched book ids.

        :param restriction: A restriction that is ANDed to the specified query. Note that
            restrictions are cached, therefore the search for a AND b will be slower than a with restriction b.

        :param virtual_fields: Used internally (virtual fields such as on_device to search over).

        :param book_ids: If not None, a set of book ids for which books will
            be searched instead of searching all books.
        """
        # Return a copy as the result can be a set held in the search cache
        return set(self._search_api(self, query, restriction, virtual_fields=virtual_fields, book_ids=book_ids, allow_templates=allow_templates))

    _search = search

    @read_api
    def search_uses_templates(self, query: str) -> bool:
        """
        Return True if the specified search query, or any saved search it uses,
        contains a template search. The query is checked without being evaluated.
        Use this to stop untrusted users from storing search expressions, such as saved
        searches, containing templates, since stored expressions are later
        evaluated with templates allowed, for example, in Virtual libraries.

        Raises ParseException if the query cannot be parsed.
        """
        return self._search_api.query_uses_templates(self, query)

    _search_uses_templates = search_uses_templates

    @read_api
    def books_in_virtual_library(
        self, vl: str | None, search_restriction: str | None = None, virtual_fields: dict[str, VirtualField] | None = None
    ) -> frozenset[int]:
        """
        Return the set of books in the specified virtual library, further
        restricted by ``search_restriction``, if specified. The virtual
        library is looked up by its exact, case sensitive, name. If ``vl`` is
        None or is not the name of an existing virtual library, it is ignored
        and all books in the library (matching ``search_restriction``, if
        any) are returned. To guard against this, check that ``vl`` is in
        ``cache.pref('virtual_libraries', {})`` before using the result.
        """
        vl = self._pref('virtual_libraries', {}).get(vl) if vl else None
        if not vl and not search_restriction:
            return self.all_book_ids()
        # We utilize the search restriction cache to speed this up
        srch = partial(self._search, virtual_fields=virtual_fields)
        if vl:
            if search_restriction:
                return frozenset(srch('', vl) & srch('', search_restriction))
            return frozenset(srch('', vl))
        return frozenset(srch('', search_restriction))

    _books_in_virtual_library = books_in_virtual_library

    @read_api
    def number_of_books_in_virtual_library(self, vl: str | None = None, search_restriction: str | None = None) -> int:
        if not vl and not search_restriction:
            return len(self.fields['uuid'].table.book_col_map)
        return len(self.books_in_virtual_library(vl, search_restriction))

    _number_of_books_in_virtual_library = number_of_books_in_virtual_library

    @api
    def get_categories(
        self,
        sort: str = 'name',
        book_ids: Iterable[int] | None = None,
        already_fixed: str | None = None,
        first_letter_sort: bool = False,
        uncollapsed_categories: Container[str] | None = None,
    ) -> OrderedDict[str, list[Tag]]:
        "Used internally to implement the Tag Browser"
        try:
            with self.safe_read_lock:
                return get_categories(
                    self,
                    sort=sort,
                    book_ids=book_ids,
                    first_letter_sort=first_letter_sort,
                    uncollapsed_categories=uncollapsed_categories,
                )
        except InvalidLinkTable as err:
            bad_field = err.field_name
            if bad_field == already_fixed:
                raise
            with self.write_lock:
                self.fields[bad_field].table.fix_link_table(self.backend)
            return self.get_categories(sort=sort, book_ids=book_ids, already_fixed=bad_field)

    _get_categories = get_categories

    @quiet_write_api
    def update_last_modified(self, book_ids: Collection[int], now: datetime | None = None) -> None:
        if book_ids:
            if now is None:
                now = nowf()
            f = self.fields['last_modified']
            f.writer.set_books({book_id: now for book_id in book_ids}, self.backend)
            if self.composites:
                self._clear_composite_caches(book_ids)
            self._clear_search_caches(book_ids)

    _update_last_modified = update_last_modified

    @quiet_write_api
    def mark_as_dirty(self, book_ids: AbstractSet[int]) -> None:
        self._update_last_modified(book_ids)
        already_dirtied = set(self.dirtied_cache).intersection(book_ids)
        new_dirtied = book_ids - already_dirtied
        already_dirtied = {book_id: self.dirtied_sequence + i for i, book_id in enumerate(already_dirtied)}
        if already_dirtied:
            self.dirtied_sequence = max(already_dirtied.values()) + 1
        self.dirtied_cache.update(already_dirtied)
        if new_dirtied:
            self.backend.dirty_books(new_dirtied)
            new_dirtied = {book_id: self.dirtied_sequence + i for i, book_id in enumerate(new_dirtied)}
            self.dirtied_sequence = max(new_dirtied.values()) + 1
            self.dirtied_cache.update(new_dirtied)

    _mark_as_dirty = mark_as_dirty

    @quiet_write_api
    def commit_dirty_cache(self) -> None:
        if self.dirtied_cache:
            self.backend.dirty_books(self.dirtied_cache)

    _commit_dirty_cache = commit_dirty_cache

    @quiet_write_api
    def check_dirtied_annotations(self) -> None:
        if not self.backend.dirty_books_with_dirtied_annotations():
            return
        book_ids = set(self.backend.dirtied_books())
        new_dirtied = book_ids - set(self.dirtied_cache)
        if new_dirtied:
            new_dirtied = {book_id: self.dirtied_sequence + i for i, book_id in enumerate(new_dirtied)}
            self.dirtied_sequence = max(new_dirtied.values()) + 1
            self.dirtied_cache.update(new_dirtied)

    _check_dirtied_annotations = check_dirtied_annotations

    @quiet_write_api
    def set_field(self, name: str, book_id_to_val_map: Mapping[int, object], allow_case_change: bool = True, do_path_update: bool = True) -> set[int]:
        """
        Set the values of the field specified by ``name``. Returns the set of all book ids that were affected by the change.

        :param book_id_to_val_map: Mapping of book_ids to values that should be applied.
        :param allow_case_change: If True, the case of many-one or many-many fields will be changed.
            For example, if a  book has the tag ``tag1`` and you set the tag for another book to ``Tag1``
            then the both books will have the tag ``Tag1`` if allow_case_change is True, otherwise they will
            both have the tag ``tag1``.
        :param do_path_update: Used internally, you should never change it.
        """
        f = self.fields[name]
        is_series = f.metadata['datatype'] == 'series'
        update_path = name in {'title', 'authors'}
        if update_path and iswindows:
            paths = (x for x in (self._get_book_path(book_id, sep='/', unsafe=True) for book_id in book_id_to_val_map) if x)
            self.backend.windows_check_if_files_in_use(paths)

        if is_series:
            bimap, simap = {}, {}
            sfield = self.fields[name + '_index']
            for k, v in book_id_to_val_map.items():
                if isinstance(v, (str, bytes)):
                    v, sid = get_series_values(v)  # ty: ignore[invalid-argument-type]
                else:
                    v = sid = None
                if sid is None and name.startswith('#'):
                    sid = self._fast_field_for(sfield, k)
                    sid = 1.0 if sid is None else sid  # The value to be set the db link table
                bimap[k] = v
                if sid is not None:
                    simap[k] = sid
            book_id_to_val_map = bimap

        # Report which items of the field the write affects, both the ones the
        # books had before it and the ones they have after it, so that the
        # cached categories can be refreshed without recomputing every item.
        # Only fields with items can be categories, or be depended on by them.
        touched_items = items_of_books(f.table.book_col_map, book_id_to_val_map) if f.is_many else None
        try:
            dirtied = f.writer.set_books(book_id_to_val_map, self.backend, allow_case_change=allow_case_change)
        except Exception:
            # The in memory tables may have been changed before the failure, so
            # the cached categories must not be refreshed incrementally
            self.categories_cache.field_changed(name)
            raise
        if f.is_many:
            items_of_books(f.table.book_col_map, book_id_to_val_map, touched_items)
            # A case change also affects the books of the renamed item, which
            # are in dirtied
            self.categories_cache.field_changed(name, touched_items, dirtied | book_id_to_val_map.keys())
        else:
            self.categories_cache.field_changed(name)

        if is_series and simap:
            sf = self.fields[f.name + '_index']
            dirtied |= sf.writer.set_books(simap, self.backend, allow_case_change=False)

        if dirtied:
            if update_path and do_path_update:
                self._update_path(dirtied, mark_as_dirtied=False)
            self._mark_as_dirty(dirtied)
            self._clear_link_map_cache(dirtied)
            self.event_dispatcher(EventType.metadata_changed, name, dirtied)
        return dirtied

    _set_field = set_field

    # Page counts {{{
    @read_api
    def get_pages(self, book_id: int) -> Pages | None:
        "Return page count information for the specified book"
        for pages, algorithm, format, format_size, timestamp in self.backend.execute(
            f'SELECT pages,algorithm,format,format_size,timestamp FROM books_pages_link WHERE book={book_id:d} LIMIT 1'
        ):
            return Pages(int(pages), int(algorithm), str(format), int(format_size), parse_iso8601(timestamp, assume_utc=True))

    _get_pages = get_pages

    @read_api
    def pages_needs_scan(self, books: Iterable[int] = ()) -> set[int]:
        "Return the subset of books (or all books if empty) that are marked as needing a scan to update page count"
        books = tuple(books)
        if not books:
            return {r[0] for r in self.backend.execute('SELECT book FROM books_pages_link WHERE needs_scan=1')}
        ans = set()
        BATCH_SIZE = self.backend.max_number_of_variables
        for i in range(0, len(books), BATCH_SIZE):
            batch = books[i : i + BATCH_SIZE]
            placeholders = '?,' * len(batch)
            for (book_id,) in self.backend.execute(f'SELECT book FROM books_pages_link WHERE needs_scan=1 AND book IN ({placeholders[:-1]})', batch):
                ans.add(book_id)
        return ans

    _pages_needs_scan = pages_needs_scan

    @read_api
    def num_of_books_that_need_pages_counted(self) -> int:
        for (ans,) in self.backend.execute('SELECT COUNT(*) FROM books_pages_link WHERE needs_scan=1'):
            return ans
        return 0

    _num_of_books_that_need_pages_counted = num_of_books_that_need_pages_counted

    @quiet_write_api
    def mark_for_pages_recount(self, book_id: int = 0) -> None:
        """
        Mark the specified book for a recount of pages. If ``book_id`` is zero
        or omitted, all books with existing page count records are marked.
        This only sets the flag indicating that a scan is needed, use
        :meth:`queue_pages_scan` to actually start a scan.
        """
        if book_id:
            self.backend.execute(f'UPDATE books_pages_link SET needs_scan=1 WHERE book={int(book_id)}')
        else:
            self.backend.execute('UPDATE books_pages_link SET needs_scan=1')

    _mark_for_pages_recount = mark_for_pages_recount

    @quiet_write_api
    def queue_pages_scan(self, book_id: int = 0, force: bool = False, by_user: bool = True) -> None:
        """
        Start a scan updating page counts for all books that need a scan.
        If book_id is specified, then only that book is scanned and it is always scanned.
        When `force` is True, the existing pages value, if any, is discarded so that
        the book is forcibly rescanned even if the existing value was up-to-date.
        """
        book_id = int(book_id)
        if book_id <= 0:
            if force:
                self.backend.execute('DELETE FROM books_pages_link')
                self.fields['pages'].table.book_col_map.clear()
            if len(self.fields['pages'].table.book_col_map) < len(self.fields['uuid'].table.book_col_map):
                self.backend.execute('INSERT OR IGNORE INTO books_pages_link(book,needs_scan) SELECT id,1 FROM books')
            if by_user:
                self._set_pref('full_page_scan_requested', True)
        elif force:
            self.backend.execute(f'DELETE FROM books_pages_link WHERE book={book_id}')
            self.fields['pages'].table.book_col_map.pop(book_id, None)
            self.backend.execute(f'INSERT INTO books_pages_link(book,needs_scan) VALUES ({book_id},1)')
        else:
            self.backend.execute(f'UPDATE books_pages_link SET needs_scan=1 WHERE book={book_id}')
        assert self.maintain_page_counts is not None
        self.maintain_page_counts.queue_scan(book_id)

    _queue_pages_scan = queue_pages_scan

    @property
    def page_count_failures_log_path(self) -> str:
        assert self.maintain_page_counts is not None
        return self.maintain_page_counts.failure_log_path

    @quiet_write_api
    def set_pages(
        self,
        book_id: int,
        pages: int = 0,
        algorithm: int = 0,
        format: str = '',
        format_size: int = 0,
    ) -> None:
        "Set page count information for the specified book. Does nothing if the book does not exist."
        if not self._has_id(book_id):
            # For example, the book was deleted while its pages were being
            # counted in the background
            return
        now = sqlite_datetime(utcnow())
        self.backend.execute(
            '''
            INSERT INTO books_pages_link (book, pages, algorithm, format, format_size, timestamp, needs_scan) VALUES
                             (?,?,?,?,?,?,0)
            ON CONFLICT(book) DO UPDATE SET
                pages = excluded.pages, algorithm = excluded.algorithm,
                format = excluded.format, format_size = excluded.format_size,
                timestamp = excluded.timestamp, needs_scan = excluded.needs_scan;
        ''',
            (book_id, int(pages), int(algorithm), format, int(format_size), now),
        )
        self.fields['pages'].table.book_col_map[book_id] = pages
        self._clear_composite_caches((book_id,))

    _set_pages = set_pages

    # }}}

    @quiet_write_api
    def update_path(self, book_ids: Iterable[int], mark_as_dirtied: bool = True) -> None:
        for book_id in book_ids:
            title = self._field_for('title', book_id, default_value=_('Unknown'))
            try:
                author = self._field_for('authors', book_id, default_value=(_('Unknown'),))[0]
            except IndexError:
                author = _('Unknown')
            self.backend.update_path(book_id, title, author, self.fields['path'], self.fields['formats'])
            self.format_metadata_cache.pop(book_id, None)
            if mark_as_dirtied:
                self._mark_as_dirty({book_id})
            self._clear_link_map_cache((book_id,))

    _update_path = update_path

    @read_api
    def get_a_dirtied_book(self) -> int | None:
        if self.dirtied_cache:
            return random.choice(tuple(self.dirtied_cache))
        return None

    _get_a_dirtied_book = get_a_dirtied_book

    def _metadata_as_object_for_dump(self, book_id: int) -> Metadata:
        mi = self._get_metadata(book_id)
        # Always set cover to cover.jpg. Even if cover doesn't exist,
        # no harm done. This way no need to call dirtied when
        # cover is set/removed
        mi.cover = 'cover.jpg'
        mi.all_annotations = self._all_annotations_for_book(book_id)
        return mi

    @read_api
    def get_metadata_for_dump(self, book_id: int) -> tuple[Metadata | None, int | None]:
        mi = None
        # get the current sequence number for this book to pass back to the
        # backup thread. This will avoid double calls in the case where the
        # thread has not done the work between the put and the get_metadata
        sequence = self.dirtied_cache.get(book_id, None)
        if sequence is not None:
            try:
                # While a book is being created, the path is empty. Don't bother to
                # try to write the opf, because it will go to the wrong folder.
                if self._get_book_path(book_id, unsafe=True):
                    mi = self._metadata_as_object_for_dump(book_id)
            except Exception:
                # This almost certainly means that the book has been deleted while
                # the backup operation sat in the queue.
                traceback.print_exc()
        return mi, sequence

    _get_metadata_for_dump = get_metadata_for_dump

    @quiet_write_api
    def clear_dirtied(self, book_id: int, sequence: int | None) -> None:
        # Clear the dirtied indicator for the books. This is used when fetching
        # metadata, creating an OPF, and writing a file are separated into steps.
        # The last step is clearing the indicator
        dc_sequence = self.dirtied_cache.get(book_id, None)
        if dc_sequence is None or sequence is None or dc_sequence == sequence:
            self.backend.mark_book_as_clean(book_id)
            self.dirtied_cache.pop(book_id, None)

    _clear_dirtied = clear_dirtied

    @quiet_write_api
    def write_backup(self, book_id: int, raw: bytes) -> None:
        try:
            path = self._get_book_path(book_id)
        except Exception:
            return

        self.backend.write_backup(path, raw)

    _write_backup = write_backup

    @read_api
    def dirty_queue_length(self) -> int:
        return len(self.dirtied_cache)

    _dirty_queue_length = dirty_queue_length

    @read_api
    def read_backup(self, book_id: int) -> bytes | None:
        """Return the OPF metadata backup for the book as a bytestring or None
        if no such backup exists."""
        try:
            path = self._get_book_path(book_id)
        except Exception:
            return

        try:
            return self.backend.read_backup(path)
        except OSError:
            return None

    _read_backup = read_backup

    @quiet_write_api
    def dump_metadata(
        self,
        book_ids: Collection[int] | None = None,
        remove_from_dirtied: bool = True,
        callback: Callable[[int, Metadata | bool | None, bool], object] | None = None,
    ) -> None:
        # Write metadata for each record to an individual OPF file. If callback
        # is not None, it is called once at the start with the number of book_ids
        # being processed. And once for every book_id, with arguments (book_id,
        # mi, ok).
        if book_ids is None:
            book_ids = set(self.dirtied_cache)

        if callback is not None:
            callback(len(book_ids), True, False)

        for book_id in book_ids:
            if self._get_book_path(book_id, unsafe=True) is None:
                if callback is not None:
                    callback(book_id, None, False)
                continue
            mi, sequence = self._get_metadata_for_dump(book_id)
            if mi is None:
                if callback is not None:
                    callback(book_id, mi, False)
                continue
            try:
                raw = metadata_to_opf(mi, default_lang='und')
                self._write_backup(book_id, raw)
            except Exception:
                prints('Failed to write backup metadata for id:', book_id)
                traceback.print_exc()
                ok = False
            else:
                ok = True
                if remove_from_dirtied:
                    self._clear_dirtied(book_id, sequence)
            if callback is not None:
                callback(book_id, mi, ok)

    _dump_metadata = dump_metadata

    @quiet_write_api
    def set_cover(self, book_id_data_map: Mapping[int, CoverData]) -> set[int]:
        """Set the cover for this book. The data can be either a QImage,
        QPixmap, file object or bytestring. It can also be None, in which
        case any existing cover is removed."""

        for book_id, data in book_id_data_map.items():
            try:
                path = self._get_book_path(book_id)
            except KeyError, AttributeError:
                self._update_path((book_id,))
                path = self._get_book_path(book_id)

            self.backend.set_cover(book_id, path, data)
        for cc in self.cover_caches:
            cc.invalidate(book_id_data_map)
        return self._set_field('cover', {book_id: (0 if data is None else 1) for book_id, data in book_id_data_map.items()})

    _set_cover = set_cover

    @quiet_write_api
    def add_cover_cache(self, cover_cache: CoverCache) -> None:
        if not callable(cover_cache.invalidate):
            raise TypeError('Cover caches must have an invalidate method')
        self.cover_caches.add(cover_cache)

    _add_cover_cache = add_cover_cache

    @quiet_write_api
    def remove_cover_cache(self, cover_cache: CoverCache) -> None:
        self.cover_caches.discard(cover_cache)

    _remove_cover_cache = remove_cover_cache

    @quiet_write_api
    def set_metadata(
        self,
        book_id: int,
        mi: Metadata,
        ignore_errors: bool = False,
        force_changes: bool = False,
        set_title: bool = True,
        set_authors: bool = True,
        allow_case_change: bool = False,
    ) -> set[int]:
        """
        Set metadata for the book `id` from the `Metadata` object `mi`

        Setting force_changes=True will force set_metadata to update fields even
        if mi contains empty values. In this case, 'None' is distinguished from
        'empty'. If mi.XXX is None, the XXX is not replaced, otherwise it is.
        The tags, identifiers, and cover attributes are special cases. Tags and
        identifiers cannot be set to None so they will always be replaced if
        force_changes is true. You must ensure that mi contains the values you
        want the book to have. Covers are always changed if a new cover is
        provided, but are never deleted. Also note that force_changes has no
        effect on setting title or authors. Custom columns are also special,
        since None is how an empty custom column value is represented, custom
        columns present in mi are always replaced if force_changes is True,
        even if the value is None.
        """
        dirtied = set()

        try:
            # Handle code passing in an OPF object instead of a Metadata object
            mi = mi.to_book_metadata()  # ty: ignore[not-callable] only OPF has it, it raises AttributeError for Metadata
        except AttributeError, TypeError:
            pass

        def set_field(name: str, val: object) -> None:
            dirtied.update(self._set_field(name, {book_id: val}, do_path_update=False, allow_case_change=allow_case_change))

        path_changed = False
        if set_title and mi.title:
            path_changed = True
            set_field('title', mi.title)
        authors_changed = False
        if set_authors:
            path_changed = True
            if not mi.authors:
                mi.authors = [_('Unknown')]
            authors = []
            for a in mi.authors:
                authors += string_to_authors(a)
            set_field('authors', authors)
            authors_changed = True

        if path_changed:
            self._update_path({book_id})

        def protected_set_field(name: str, val: object) -> None:
            try:
                set_field(name, val)
            except Exception:
                if ignore_errors:
                    traceback.print_exc()
                else:
                    raise

        # force_changes has no effect on cover manipulation
        try:
            cdata = mi.cover_data[1]
            if cdata is None and isinstance(mi.cover, (str, bytes)) and mi.cover and os.access(mi.cover, os.R_OK):
                with open(mi.cover, 'rb') as f:
                    cdata = f.read() or None
            if cdata is not None:
                self._set_cover({book_id: cdata})
        except Exception:
            if ignore_errors:
                traceback.print_exc()
            else:
                raise

        try:
            # Speed up set_metadata by not operating in autocommit mode. The files of notes changed by the transaction (for example
            # the note of a tag that is no longer used is retired) are restored if it is rolled back.
            with self.backend.notes.file_transaction(), self.backend.conn:
                for field in ('rating', 'series_index', 'timestamp'):
                    val = getattr(mi, field)
                    if val is not None:
                        protected_set_field(field, val)

                val = mi.get('author_sort', None)
                if authors_changed and (not val or mi.is_null('author_sort')):
                    val = self._author_sort_from_authors(mi.authors)
                if authors_changed or (force_changes and val is not None) or not mi.is_null('author_sort'):
                    protected_set_field('author_sort', val)

                for field in ('publisher', 'series', 'tags', 'comments', 'languages', 'pubdate'):
                    val = mi.get(field, None)
                    if (force_changes and val is not None) or not mi.is_null(field):
                        protected_set_field(field, val)

                val = mi.get('title_sort', None)
                if (force_changes and val is not None) or not mi.is_null('title_sort'):
                    protected_set_field('sort', val)

                # identifiers will always be replaced if force_changes is True
                mi_idents = mi.get_identifiers()
                if force_changes:
                    protected_set_field('identifiers', mi_idents)
                elif mi_idents:
                    identifiers = self._field_for('identifiers', book_id, default_value={})
                    for key, val in mi_idents.items():
                        if val and val.strip():  # Don't delete an existing identifier
                            identifiers[icu_lower(key)] = val
                    protected_set_field('identifiers', identifiers)

                user_mi = mi.get_all_user_metadata(make_copy=False)
                fm = self.field_metadata
                for key in user_mi:
                    if (
                        key in fm
                        and user_mi[key]['datatype'] == fm[key]['datatype']
                        and (user_mi[key]['datatype'] != 'text' or (user_mi[key]['is_multiple'] == fm[key]['is_multiple']))
                    ):
                        val = mi.get(key, None)
                        if force_changes or val is not None:
                            protected_set_field(key, val)
                            idx = key + '_index'
                            if idx in self.fields:
                                extra = mi.get_extra(key)
                                if extra is not None or force_changes:
                                    protected_set_field(idx, extra)
        except Exception:
            # sqlite will rollback the entire transaction, thanks to the with
            # statement, so we have to re-read everything form the db to ensure
            # the db and Cache are in sync
            self._reload_from_db()
            raise
        return dirtied

    _set_metadata = set_metadata

    def _do_add_format(self, book_id: int, fmt: str, stream: str | IO[bytes], name: str | None = None, mtime: float | None = None) -> tuple[int, str]:
        path = self._get_book_path(book_id, unsafe=True)
        if path is None:
            # Theoretically, this should never happen, but apparently it
            # does: https://www.mobileread.com/forums/showthread.php?t=233353
            self._update_path({book_id}, mark_as_dirtied=False)
            path = self._get_book_path(book_id)

        title = self._field_for('title', book_id, default_value=_('Unknown'))
        try:
            author = self._field_for('authors', book_id, default_value=(_('Unknown'),))[0]
        except IndexError:
            author = _('Unknown')

        size, fname = self.backend.add_format(book_id, fmt, stream, title, author, path, name, mtime=mtime)
        return size, fname

    def _record_format_added(self, book_id: int, fmt: str, fname: str, size: int) -> None:
        # Updates the formats and size of the book for a format file that has
        # been added and reports the change to the cache of computed
        # categories, so that callers can use the quiet write lock.
        try:
            max_size = self.fields['formats'].table.update_fmt(book_id, fmt, fname, size, self.backend)
            self.fields['size'].table.update_sizes({book_id: max_size})
        finally:
            # Report the change even if something above failed part way
            # through, since the tables may already have changed. Unlike in
            # set_field() the changed items are known exactly even then: the
            # only item of the formats category a book's format can affect is
            # that format, and a full recompute would read the same in memory
            # tables. Size is not a category, but which books a Virtual
            # library matches can depend on it.
            self.categories_cache.field_changed('formats', (fmt,), (book_id,))
            self.categories_cache.field_changed('size', None, (book_id,))

    @api
    def add_format(
        self,
        book_id: int,
        fmt: str,
        stream_or_path: str | IO[bytes],
        replace: bool = True,
        run_hooks: bool = True,
        dbapi: LibraryDatabase | None = None,
    ) -> bool:
        """
        Add a format to the specified book. Return True if the format was added successfully.

        :param replace: If True replace existing format, otherwise if the format already exists, return False.
        :param run_hooks: If True, file type plugins are run on the format before and after being added.
        :param dbapi: Internal use only.
        """
        needs_close = False
        if run_hooks:
            # Run import plugins, the write lock is not held to cater for
            # broken plugins that might spin the event loop by popping up a
            # message in the GUI during the processing.
            npath = run_import_plugins(stream_or_path, fmt)
            fmt = os.path.splitext(npath)[-1].lower().replace('.', '').upper()
            stream_or_path = open(make_long_path_useable(npath), 'rb')  # ruff: ignore[open-file-without-context-manager]
            needs_close = True
            fmt = check_ebook_format(stream_or_path, fmt)

        # Adding a format changes only the formats and size of the book, which
        # _record_format_added() reports, so the whole cache of computed
        # categories need not be thrown away. Adding books adds a format to
        # every book it creates, so in larger libraries that cost would be paid
        # for every added book. Since this is not a quiet_write_api function,
        # ReadingTest.test_categories_cache() cannot check it, every write made
        # under this lock must be reported explicitly.
        with self.quiet_write_lock:
            if not self._has_id(book_id):
                raise NoSuchBook(book_id)
            fmt = (fmt or '').upper()
            self.format_metadata_cache[book_id].pop(fmt, None)
            try:
                name = self.fields['formats'].format_fname(book_id, fmt)
            except Exception:
                name = None

            if name and not replace:
                if needs_close:
                    stream_or_path.close()  # ty: ignore[missing-union-attribute]
                return False

            if hasattr(stream_or_path, 'read'):
                stream = stream_or_path
            else:
                stream = open(make_long_path_useable(stream_or_path), 'rb')  # ruff: ignore[open-file-without-context-manager]
                needs_close = True
            try:
                size, fname = self._do_add_format(book_id, fmt, stream, name)
            finally:
                if needs_close:
                    stream.close()  # ty: ignore[missing-union-attribute]
            del stream

            self._record_format_added(book_id, fmt, fname, size)
            self._update_last_modified((book_id,))
            self._queue_pages_scan(book_id)
            self.event_dispatcher(EventType.format_added, book_id, fmt)

        if run_hooks:
            # Run post import plugins, the write lock is released so the plugin
            # can call api without a locking violation.
            run_plugins_on_postimport(dbapi or self, book_id, fmt)
            stream_or_path.close()  # ty: ignore[missing-union-attribute]

        self.queue_next_fts_job()
        return True

    _add_format = add_format

    @write_api
    def remove_formats(self, formats_map: Mapping[int, Iterable[str]], db_only: bool = False) -> dict[int, set[str]]:
        """
        Remove the specified formats from the specified books.

        :param formats_map: A mapping of book_id to a list of formats to be removed from the book.
        :param db_only: If True, only remove the record for the format from the db, do not delete the actual format file from the filesystem.
        :return: A map of book id to set of formats actually deleted from the filesystem for that book
        """
        table = self.fields['formats'].table
        formats_map = {
            book_id: frozenset((f or '').upper() for f in fmts).intersection(table.book_col_map.get(book_id, ())) for book_id, fmts in formats_map.items()
        }
        formats_map = {book_id: fmts for book_id, fmts in formats_map.items() if fmts}
        removed_map = {}
        if not formats_map:
            return removed_map

        for book_id, fmts in formats_map.items():
            for fmt in fmts:
                self.format_metadata_cache[book_id].pop(fmt, None)

        if not db_only:
            removes = defaultdict(set)
            metadata_map = {}
            for book_id, fmts in formats_map.items():
                try:
                    path = self._get_book_path(book_id)
                except Exception:
                    continue
                for fmt in fmts:
                    try:
                        name = self.fields['formats'].format_fname(book_id, fmt)
                    except Exception:
                        continue
                    if name and path:
                        removes[book_id].add((fmt, name, path))
                if removes[book_id]:
                    metadata_map[book_id] = {
                        'title': self._field_for('title', book_id),
                        'authors': self._field_for('authors', book_id),
                    }
            if removes:
                removed_map = self.backend.remove_formats(removes, metadata_map)

        size_map = table.remove_formats(formats_map, self.backend)
        self.fields['size'].table.update_sizes(size_map)

        for book_id, fmts in formats_map.items():
            for fmt in fmts:
                run_plugins_on_postdelete(self, book_id, fmt)

        self._update_last_modified(tuple(formats_map))
        for book_id in formats_map:
            self._queue_pages_scan(book_id)
        if self.backend.fts_enabled:
            self._update_fts_indexing_numbers()
        self.event_dispatcher(EventType.formats_removed, formats_map)
        return removed_map

    _remove_formats = remove_formats

    @overload
    def get_next_series_num_for(self, series: str | None, field: str = 'series', current_indices: Literal[False] = False) -> float: ...
    @overload
    def get_next_series_num_for(self, series: str | None, field: str = 'series', *, current_indices: Literal[True]) -> dict[int, float]: ...
    @read_api
    def get_next_series_num_for(self, series: str | None, field: str = 'series', current_indices: bool = False) -> float | dict[int, float]:
        """
        Return the next series index for the specified series, taking into account the various preferences that
        control next series number generation.

        :param field: The series-like field (defaults to the builtin series column)
        :param current_indices: If True, returns a mapping of book_id to current series_index value instead.
        """
        books = ()
        sf = self.fields[field]
        if series:
            q = icu_lower(series)
            for val, book_ids in sf.iter_searchable_values(self._get_proxy_metadata, frozenset(self._all_book_ids())):
                if q == icu_lower(val):
                    books = book_ids
                    break
        idf = sf.index_field
        index_map = {book_id: self._fast_field_for(idf, book_id, default_value=1.0) for book_id in books}
        if current_indices:
            return index_map  # ty: ignore[invalid-explicit-return]
        series_indices = sorted(index_map.values(), key=lambda s: s or 0)  # ty: ignore[no-matching-overload]
        return _get_next_series_num_for_list(tuple(series_indices), unwrap=False)

    _get_next_series_num_for = get_next_series_num_for

    @read_api
    def author_sort_from_authors(self, authors: Iterable[str], key_func: Callable[[str], str] = icu_lower) -> str:
        """Given a list of authors, return the author_sort string for the authors,
        preferring the author sort associated with the author over the computed
        string."""
        table = self.fields['authors'].table
        result = []
        rmap = {key_func(v): k for k, v in table.id_map.items()}
        for aut in authors:
            aid = rmap.get(key_func(aut))
            result.append(author_to_author_sort(aut) if aid is None else table.asort_map[aid])
        return ' & '.join(_f for _f in result if _f)

    _author_sort_from_authors = author_sort_from_authors

    @read_api
    def data_for_has_book(self) -> set[str]:
        """Return data suitable for use in :meth:`has_book`. This can be used for an
        implementation of :meth:`has_book` in a worker process without access to the
        db."""
        try:
            return {icu_lower(title) for title in self.fields['title'].table.book_col_map.values()}
        except TypeError:
            # Some non-unicode titles in the db
            return {icu_lower(as_unicode(title)) for title in self.fields['title'].table.book_col_map.values()}

    _data_for_has_book = data_for_has_book

    @read_api
    def has_book(self, mi: Metadata) -> bool:
        """Return True iff the database contains an entry with the same title
        as the passed in Metadata object. The comparison is case-insensitive.
        See also :meth:`data_for_has_book`."""
        title = mi.title
        if title:
            if isinstance(title, bytes):
                title = title.decode(preferred_encoding, 'replace')
            q = icu_lower(title).strip()
            for title in self.fields['title'].table.book_col_map.values():
                if q == icu_lower(title):
                    return True
        return False

    _has_book = has_book

    @read_api
    def has_id(self, book_id: int) -> bool:
        "Return True iff the specified book_id exists in the db"
        return book_id in self.fields['title'].table.book_col_map

    _has_id = has_id

    # Most fields are set through set_field(), which reports the changed items
    # itself, everything else this changes is reported explicitly below
    @overload
    def create_book_entry(
        self,
        mi: Metadata,
        cover: bytes | None = None,
        add_duplicates: Literal[True] = True,
        force_id: int | None = None,
        apply_import_tags: bool = True,
        preserve_uuid: bool = False,
    ) -> int: ...
    @overload
    def create_book_entry(
        self,
        mi: Metadata,
        cover: bytes | None = None,
        add_duplicates: bool = True,
        force_id: int | None = None,
        apply_import_tags: bool = True,
        preserve_uuid: bool = False,
    ) -> int | None: ...
    @quiet_write_api
    def create_book_entry(
        self,
        mi: Metadata,
        cover: bytes | None = None,
        add_duplicates: bool = True,
        force_id: int | None = None,
        apply_import_tags: bool = True,
        preserve_uuid: bool = False,
    ) -> int | None:
        if mi.tags:
            mi.tags = list(mi.tags)
        if apply_import_tags:
            _add_newbook_tag(mi)
            _add_default_custom_column_values(mi, self.field_metadata)
        if not add_duplicates and self._has_book(mi):
            return
        series_index = self._get_next_series_num_for(mi.series) if mi.series_index is None else mi.series_index
        try:
            series_index = float(series_index)
        except Exception:
            try:
                series_index = float(self._get_next_series_num_for(mi.series))
            except Exception:
                series_index = 1.0
        if not mi.authors:
            mi.set('authors', [_('Unknown')])
        aus = mi.author_sort if not mi.is_null('author_sort') else self._author_sort_from_authors(mi.authors)
        mi.title = mi.title or _('Unknown')
        if mi.is_null('title_sort'):
            mi.title_sort = title_sort(mi.title, lang=mi.languages[0] if mi.languages else None)
        if isinstance(aus, bytes):
            aus = aus.decode(preferred_encoding, 'replace')
        if isinstance(mi.title, bytes):
            mi.title = mi.title.decode(preferred_encoding, 'replace')
        if force_id is None:
            self.backend.execute('INSERT INTO books(title, series_index, author_sort) VALUES (?, ?, ?)', (mi.title, series_index, aus))
        else:
            self.backend.execute(
                'INSERT INTO books(id, title, series_index, author_sort) VALUES (?, ?, ?, ?)',
                (force_id, mi.title, series_index, aus),
            )
        book_id = self.backend.last_insert_rowid()
        self.event_dispatcher(EventType.book_created, book_id)
        # Put the values the database assigned to the fields from the books table in memory before _set_metadata() renders the
        # composite columns and refreshes the cached searches of the new book
        self.fields['size'].table.book_col_map[book_id] = 0
        self._read_books_table_fields(book_id)

        mi.timestamp = utcnow() if (mi.timestamp is None or is_date_undefined(mi.timestamp)) else mi.timestamp
        mi.pubdate = UNDEFINED_DATE if mi.pubdate is None else mi.pubdate
        if cover is not None:
            mi.cover, mi.cover_data = None, (None, cover)
        self._set_metadata(book_id, mi, ignore_errors=True)
        lm = getattr(mi, 'link_maps', None)
        if lm:
            for field, link_map in lm.items():
                if self._has_link_map(field):
                    self._set_link_map(field, link_map, only_set_if_no_existing_link=True)
                    # The Tag browser displays the links of the items of a
                    # category, so it must be rebuilt for this one
                    self.categories_cache.field_changed(field)
        if preserve_uuid and mi.uuid:
            self._set_field('uuid', {book_id: mi.uuid})
        # The writes of _set_metadata() keep the in memory values up to date, this only catches values changed in the database
        # behind their back, so the caches of the book are refreshed only if one of them is stale
        if self._read_books_table_fields(book_id):
            self._clear_composite_caches((book_id,))
            self._clear_search_caches((book_id,))
        # These are not categories, but which books a Virtual library matches
        # can depend on them
        for field in ('size', 'sort', 'series_index', 'author_sort', 'uuid', 'cover'):
            self.categories_cache.field_changed(field, None, (book_id,))

        return book_id

    _create_book_entry = create_book_entry

    def _read_books_table_fields(self, book_id: int) -> bool:
        # Copy the values of the fields stored in the books table into memory for a newly created book. Returns True if any
        # in memory value was changed.
        changed = False
        row = next(self.backend.execute('SELECT sort, series_index, author_sort, uuid, has_cover FROM books WHERE id=?', (book_id,)))
        for field, val in zip(('sort', 'series_index', 'author_sort', 'uuid', 'cover'), row):
            table = self.fields[field].table
            if field == 'cover':
                val = bool(val)
            if book_id in table.book_col_map and table.book_col_map[book_id] == val:
                continue
            if field == 'uuid':
                table.update_uuid_cache({book_id: val})
            table.book_col_map[book_id] = val
            changed = True
        return changed

    @api
    def add_books(
        self,
        books: Iterable[tuple[Metadata, Mapping[str, str | IO[bytes]]]],
        add_duplicates: bool = True,
        apply_import_tags: bool = True,
        preserve_uuid: bool = False,
        run_hooks: bool = True,
        dbapi: LibraryDatabase | None = None,
    ) -> tuple[list[int], list[tuple[Metadata, Mapping[str, str | IO[bytes]]]]]:
        """
        Add the specified books to the library. Books should be an iterable of
        2-tuples, each 2-tuple of the form :code:`(mi, format_map)` where mi is a
        Metadata object and format_map is a dictionary of the form :code:`{fmt: path_or_stream}`,
        for example: :code:`{'EPUB': '/path/to/file.epub'}`.

        Returns a pair of lists: :code:`ids, duplicates`. ``ids`` contains the book ids for all newly created books in the
        database. ``duplicates`` contains the :code:`(mi, format_map)` for all books that already exist in the database
        as per the simple duplicate detection heuristic used by :meth:`has_book`. Note that ``duplicates`` is only
        populated when ``add_duplicates`` is False, in which case such books are skipped. With the default
        ``add_duplicates=True``, matching books are added as new records and are included in ``ids``.
        """
        duplicates, ids = [], []
        for mi, format_map in books:
            book_id = self.create_book_entry(mi, add_duplicates=add_duplicates, apply_import_tags=apply_import_tags, preserve_uuid=preserve_uuid)
            if book_id is None:
                duplicates.append((mi, format_map))
            else:
                fmt_map = {}
                ids.append(book_id)
                for fmt, stream_or_path in format_map.items():
                    if self.add_format(book_id, fmt, stream_or_path, dbapi=dbapi, run_hooks=run_hooks):
                        path = stream_or_path if isinstance(stream_or_path, str) else getattr(stream_or_path, 'name', None)
                        fmt_map[fmt.lower()] = path if isinstance(path, str) and path else '<stream>'
                run_plugins_on_postadd(dbapi or self, book_id, fmt_map)
        return ids, duplicates

    _add_books = add_books

    @write_api
    def remove_books(self, book_ids: Collection[int], permanent: bool = False) -> None:
        """Remove the books specified by the book_ids from the database and delete
        their format files. If ``permanent`` is False, then the format files
        are placed in the per-library trash directory.

        If the files of some books cannot be deleted or moved to the trash,
        those books are left unchanged and :class:`BooksNotRemoved` is raised
        after all the other books have been removed."""
        path_map = {}
        for book_id in book_ids:
            try:
                path = self._get_book_path(book_id)
            except Exception:
                path = None
            path_map[book_id] = path
            # Only write metadata.opf into an existing folder, as creating the
            # folder would cause any existing trash entry for this book to be
            # replaced by a folder containing only metadata.opf
            if not permanent and path and os.path.isdir(os.path.join(self.backend.library_path, path)):
                # ensure metadata.opf is written and up-to-date so we can restore the book
                try:
                    mi = self._metadata_as_object_for_dump(book_id)
                    raw = metadata_to_opf(mi, default_lang='und')
                    self.backend.write_backup(path, raw)
                except Exception:
                    traceback.print_exc()
        failures = self.backend.remove_books(path_map, permanent=permanent)
        if failures:
            book_ids = tuple(book_id for book_id in path_map if book_id not in failures)
        for field in self.fields.values():
            try:
                table = field.table
            except AttributeError:
                continue  # Some fields like ondevice do not have tables
            else:
                table.remove_books(book_ids, self.backend)
        self._search_api.discard_books(book_ids)
        self._clear_caches(book_ids=book_ids, template_cache=False, search_cache=False)
        for cc in self.cover_caches:
            cc.invalidate(book_ids)
        if self.backend.fts_enabled:
            self._update_fts_indexing_numbers()
        self.event_dispatcher(EventType.books_removed, book_ids)
        if failures:
            raise BooksNotRemoved(failures, book_ids)  # ty: ignore[invalid-argument-type]

    _remove_books = remove_books

    @read_api
    def author_sort_strings_for_books(self, book_ids: Iterable[int]) -> dict[int, tuple[str, ...]]:
        val_map = {}
        for book_id in book_ids:
            authors = self._field_ids_for('authors', book_id)
            adata = self._author_data(authors)
            val_map[book_id] = tuple(adata[aid]['sort'] for aid in authors)
        return val_map

    _author_sort_strings_for_books = author_sort_strings_for_books

    @write_api
    def rename_items(
        self,
        field: str,
        item_id_to_new_name_map: Mapping[int, str],
        change_index: bool = True,
        restrict_to_book_ids: Iterable[int] | None = None,
    ) -> tuple[set[int], dict[int, int | None]]:
        """
        Rename items from a many-one or many-many field such as tags or series.

        :param change_index: When renaming in a series-like field, if the books are moved into an already
            existing series, change their series_index values according to the series_index_auto_increment tweak.
        :param restrict_to_book_ids: An optional set of book ids for which the rename is to be performed, defaults to all books.

        Items whose new name is blank are left unchanged.
        """
        f = self.fields[field]
        affected_books = set()
        separators = f.metadata.get('is_multiple')

        def split_name(name: str) -> tuple[str, ...]:
            # Use the same names as set_field below, so the first one keeps
            # the original item's id, notes and link.
            if separators and restrict_to_book_ids is None and separators['ui_to_list'] not in name:
                # A single, unrestricted rename goes straight to the table.
                name = name.strip()
                return (name,) if name else ()
            return split_item_name(name, separators)

        if restrict_to_book_ids is not None:
            # We have a VL. Only change the item name for those books
            if not isinstance(restrict_to_book_ids, (AbstractSet, MutableSet)):
                restrict_to_book_ids = frozenset(restrict_to_book_ids)
            id_map = {}
            default_process_map = {}
            for old_id, new_name in item_id_to_new_name_map.items():
                new_names = split_name(new_name)
                if not new_names:
                    continue
                # Get a list of books in the VL with the item
                books_with_id = f.books_for(old_id)
                books_to_process = books_with_id & restrict_to_book_ids
                if len(books_with_id) == len(books_to_process):
                    # All the books with the ID are in the VL, so we can use
                    # the normal processing
                    default_process_map[old_id] = new_name
                elif books_to_process:
                    affected_books.update(books_to_process)
                    existing_id = self._get_item_id(field, new_names[0])
                    merging = existing_id is not None and existing_id != old_id
                    newvals = {}
                    for book_id in books_to_process:
                        # Get the current values, remove the one being renamed, then add
                        # the new value(s) back.
                        vals = self._field_for(field, book_id)
                        # Check for is_multiple
                        if isinstance(vals, tuple):
                            # We must preserve order.
                            vals = list(vals)
                            # Don't need to worry about case here because we
                            # are fetching its one-true spelling. But lets be
                            # careful anyway
                            try:
                                dex = vals.index(self._get_item_name(field, old_id))
                                # This can put the name back with a different case
                                vals[dex] = new_names[0]
                                # now add any other items if they aren't already there
                                if len(new_names) > 1:
                                    set_vals = {icu_lower(x) for x in vals}
                                    for v in new_names[1:]:
                                        lv = icu_lower(v)
                                        if lv not in set_vals:
                                            vals.append(v)
                                            set_vals.add(lv)
                                newvals[book_id] = vals
                            except Exception:
                                traceback.print_exc()
                        else:
                            newvals[book_id] = new_names[0]
                    # Allow case changes. A case change alters the spelling of
                    # the item for all books, so include those books as well.
                    affected_books.update(self._set_field(field, newvals))
                    id_map[old_id] = self._get_item_id(field, new_names[0])
                    if merging and change_index and hasattr(f, 'index_field') and tweaks['series_index_auto_increment'] != 'no_change':
                        for book_id in newvals:
                            self._set_field(
                                f.index_field.name,
                                {book_id: self._get_next_series_num_for(self._fast_field_for(f, book_id), field=field)},  # ty: ignore[invalid-argument-type]
                            )
            if default_process_map:
                ab, idm = self._rename_items(field, default_process_map, change_index=change_index)
                affected_books.update(ab)
                id_map.update(idm)
            self.event_dispatcher(EventType.items_renamed, field, affected_books, id_map)
            return affected_books, id_map

        try:
            func = f.table.rename_item
        except AttributeError:
            raise ValueError(f'Cannot rename items for one-one fields: {field}')
        moved_books = set()
        id_map = {}
        for item_id, new_name in item_id_to_new_name_map.items():
            new_names = split_name(new_name)
            if not new_names:
                id_map[item_id] = item_id
                continue
            books, new_id = func(item_id, new_names[0], self.backend)
            affected_books.update(books)
            id_map[item_id] = new_id
            if new_id != item_id:
                moved_books.update(books)
            if len(new_names) > 1:
                # Add the extra items to the books
                extra = new_names[1:]
                self._set_field(field, {book_id: self._fast_field_for(f, book_id) + extra for book_id in books})  # ty: ignore[unsupported-operator]

        if affected_books:
            if field == 'authors':
                self._set_field(
                    'author_sort',
                    {k: ' & '.join(v) for k, v in self._author_sort_strings_for_books(affected_books).items()},
                )
                self._update_path(affected_books, mark_as_dirtied=False)
            elif change_index and hasattr(f, 'index_field') and tweaks['series_index_auto_increment'] != 'no_change':
                for book_id in moved_books:
                    self._set_field(
                        f.index_field.name,
                        {book_id: self._get_next_series_num_for(self._fast_field_for(f, book_id), field=field)},  # ty: ignore[invalid-argument-type]
                    )
            self._mark_as_dirty(affected_books)
            self._clear_link_map_cache(affected_books)
        self.event_dispatcher(EventType.items_renamed, field, affected_books, id_map)
        return affected_books, id_map

    _rename_items = rename_items

    @write_api
    def remove_items(self, field: str, item_ids: Iterable[int], restrict_to_book_ids: Iterable[int] | None = None) -> set[int]:
        """Delete all items in the specified field with the specified ids.
        Returns the set of affected book ids. ``restrict_to_book_ids`` is an
        optional set of books ids. If specified the items will only be removed
        from those books."""
        field = self.fields[field]
        if not isinstance(item_ids, Collection):
            # The ids are iterated over more than once
            item_ids = tuple(item_ids)
        if restrict_to_book_ids is not None and not isinstance(restrict_to_book_ids, (MutableSet, AbstractSet)):
            restrict_to_book_ids = frozenset(restrict_to_book_ids)
        affected_books = field.table.remove_items(item_ids, self.backend, restrict_to_book_ids=restrict_to_book_ids)
        if affected_books:
            not_dirtied = affected_books
            if hasattr(field, 'index_field'):
                # set_field() marks as dirty only the books whose series index changed, but all of them lose the series
                not_dirtied = affected_books - self._set_field(field.index_field.name, {bid: 1.0 for bid in affected_books})
            if not_dirtied:
                self._mark_as_dirty(not_dirtied)
            self._clear_link_map_cache(affected_books)
        self.event_dispatcher(EventType.items_removed, field.name, affected_books, item_ids)
        return affected_books

    _remove_items = remove_items

    @quiet_write_api
    def add_custom_book_data(self, name: str, val_map: Mapping[int, object], delete_first: bool = False) -> None:
        """Add data for name where val_map is a map of book_ids to values. If
        delete_first is True, all previously stored data for name will be
        removed."""
        missing = frozenset(val_map) - self._all_book_ids()
        if missing:
            raise ValueError(f'add_custom_book_data: no such book_ids: {missing}')
        self.backend.add_custom_data(name, val_map, delete_first)

    _add_custom_book_data = add_custom_book_data

    @read_api
    def get_custom_book_data(self, name: str, book_ids: Iterable[int] = (), default: object = None) -> dict[int, object]:
        """Get data for name. By default returns data for all book_ids, pass
        in a list of book ids if you only want some data. Returns a map of
        book_id to values. If a particular value could not be decoded, uses
        default for it. Note that books that have no data for name are not
        present in the returned map, except when a single book id is passed in,
        in which case it is mapped to default. Use ``ans.get(book_id, default)``
        to handle missing data."""
        return self.backend.get_custom_book_data(name, book_ids, default)

    _get_custom_book_data = get_custom_book_data

    @quiet_write_api
    def delete_custom_book_data(self, name: str, book_ids: Collection[int] = ()) -> None:
        """Delete data for name. By default deletes all data, if you only want
        to delete data for some book ids, pass in a list of book ids.

        Note that passing an empty collection of book ids also deletes the data
        for name for every book. If you build the list of book ids from a
        selection or search that could be empty, check it first, for example::

            if selected_ids:
                db.delete_custom_book_data(name, selected_ids)
        """
        self.backend.delete_custom_book_data(name, book_ids)

    _delete_custom_book_data = delete_custom_book_data

    @read_api
    def get_ids_for_custom_book_data(self, name: str) -> frozenset[int]:
        """Return the set of book ids for which name has data."""
        return self.backend.get_ids_for_custom_book_data(name)

    _get_ids_for_custom_book_data = get_ids_for_custom_book_data

    @read_api
    def conversion_options(self, book_id: int, fmt: str = 'PIPE') -> bytes | None:
        return self.backend.conversion_options(book_id, fmt)

    _conversion_options = conversion_options

    @read_api
    def has_conversion_options(self, ids: Iterable[int], fmt: str = 'PIPE') -> bool:
        return self.backend.has_conversion_options(ids, fmt)

    _has_conversion_options = has_conversion_options

    @quiet_write_api
    def delete_conversion_options(self, book_ids: Iterable[int], fmt: str = 'PIPE') -> None:
        return self.backend.delete_conversion_options(book_ids, fmt)

    _delete_conversion_options = delete_conversion_options

    @quiet_write_api
    def set_conversion_options(self, options: Mapping[int, object], fmt: str = 'PIPE') -> None:
        """options must be a map of the form {book_id:conversion_options}"""
        return self.backend.set_conversion_options(options, fmt)

    _set_conversion_options = set_conversion_options

    @write_api
    def refresh_format_cache(self) -> None:
        self.fields['formats'].table.read(self.backend)
        self.fields['size'].table.read_from_formats(self.fields['uuid'].table.book_col_map, self.fields['formats'].table)
        self.format_metadata_cache.clear()

    _refresh_format_cache = refresh_format_cache

    @quiet_write_api
    def refresh_ondevice(self) -> None:
        self.fields['ondevice'].clear_caches()
        self.clear_search_caches()
        self.clear_composite_caches()

    _refresh_ondevice = refresh_ondevice

    @read_api
    def books_matching_device_book(self, lpath: str) -> set[int]:
        ans = set()
        for book_id, (_x, _x, _x, _x, lpaths) in self.fields['ondevice'].cache.items():
            if lpath in lpaths:
                ans.add(book_id)
        return ans

    _books_matching_device_book = books_matching_device_book

    @read_api
    def tags_older_than(
        self, tag: str, delta: timedelta | None = None, must_have_tag: str | None = None, must_have_authors: Iterable[str] | None = None
    ) -> set[int]:
        """
        Return the ids of all books having the tag ``tag`` that are older than
        the specified time. tag comparison is case insensitive.

        :param delta: A timedelta object or None. If None, then all ids with
            the tag are returned.

        :param must_have_tag: If not None the list of matches will be
            restricted to books that have this tag

        :param must_have_authors: A list of authors. If not None the list of
            matches will be restricted to books that have these authors (case
            insensitive).

        """
        tag_map = {icu_lower(v): k for k, v in self._get_id_map('tags').items()}
        tag = icu_lower(tag.strip())
        mht = icu_lower(must_have_tag.strip()) if must_have_tag else None
        tag_id, mht_id = tag_map.get(tag), tag_map.get(mht)
        ans = set()
        if mht_id is None and mht:
            return ans
        if tag_id is not None:
            tagged_books = self._books_for_field('tags', tag_id)
            if mht_id is not None and tagged_books:
                tagged_books = tagged_books.intersection(self._books_for_field('tags', mht_id))
            if tagged_books:
                if must_have_authors is not None:
                    amap = {icu_lower(v): k for k, v in self._get_id_map('authors').items()}
                    books = None
                    for author in must_have_authors:
                        abooks = self._books_for_field('authors', amap.get(icu_lower(author)))  # ty: ignore[invalid-argument-type]
                        books = abooks if books is None else books.intersection(abooks)
                        if not books:
                            break
                    tagged_books = tagged_books.intersection(books or set())
                if delta is None:
                    ans = tagged_books
                else:
                    now = nowf()
                    for book_id in tagged_books:
                        ts = self._field_for('timestamp', book_id)
                        if (now - ts) > delta:  # ty: ignore[unsupported-operator]
                            ans.add(book_id)
        return ans

    _tags_older_than = tags_older_than

    @write_api
    def set_sort_for_authors(self, author_id_to_sort_map: Mapping[int, str], update_books: bool = True) -> set[int]:
        sort_map = self.fields['authors'].table.set_sort_names(author_id_to_sort_map, self.backend)
        changed_books = set()
        if update_books:
            val_map = {}
            for author_id in sort_map:
                books = self._books_for_field('authors', author_id)
                changed_books |= books
                for book_id in books:
                    authors = self._field_ids_for('authors', book_id)
                    adata = self._author_data(authors)
                    sorts = [adata[x]['sort'] for x in authors]
                    val_map[book_id] = ' & '.join(sorts)
            if val_map:
                self._set_field('author_sort', val_map)
        if changed_books:
            self._mark_as_dirty(changed_books)
            self._clear_link_map_cache(changed_books)
        return changed_books

    _set_sort_for_authors = set_sort_for_authors

    @write_api
    def set_link_for_authors(self, author_id_to_link_map: Mapping[int, str]) -> set[int]:
        link_map = self.fields['authors'].table.set_links(author_id_to_link_map, self.backend)
        changed_books = set()
        for author_id in link_map:
            changed_books |= self._books_for_field('authors', author_id)
        if changed_books:
            self._mark_as_dirty(changed_books)
            self._clear_link_map_cache(changed_books)
        self.event_dispatcher(EventType.links_changed, 'authors', frozenset(author_id_to_link_map))
        return changed_books

    _set_link_for_authors = set_link_for_authors

    @read_api
    def has_link_map(self, field: str) -> bool:
        return hasattr(getattr(self.fields.get(field), 'table', None), 'link_map')

    _has_link_map = has_link_map

    @read_api
    def get_link_map(self, for_field: str) -> dict[str, str]:
        """
        Return a dictionary of links for the supplied field.

        :param for_field: the lookup name of the field for which the link map is desired

        :return: {field_value:link_value, ...} for non-empty links
        """
        if for_field not in self.fields:
            raise ValueError(f'Lookup name {for_field} is not a valid name')
        table = self.fields[for_field].table
        lm = getattr(table, 'link_map', None)
        if lm is None:
            raise ValueError(f"Lookup name {for_field} doesn't have a link map")
        lm = table.link_map
        vm = table.id_map
        ans = {vm.get(fid): v for fid, v in lm.items() if v}
        ans.pop(None, None)
        return ans

    _get_link_map = get_link_map

    @read_api
    def link_for(self, field: str, item_id: int) -> str | None:
        """
        Return the link, if any, for the specified item or None if no link is found
        """
        f = self.fields.get(field)
        if f is not None:
            table = f.table
            lm = getattr(table, 'link_map', None)
            if lm is not None:
                return lm.get(item_id) or None

    _link_for = link_for

    @read_api
    def get_all_link_maps_for_book(self, book_id: int) -> dict[str, dict[str, str]]:
        """
        Returns all links for all fields referenced by book identified by book_id.
        If book_id doesn't exist then the method returns {}.

        Example: Assume author A has link X, author B has link Y, tag S has link
        F, and tag T has link G. If book 1 has author A and tag T,
        this method returns {'authors':{'A':'X'}, 'tags':{'T':'G'}}.
        If book 2's author is neither A nor B and has no tags, this method returns {}.

        :param book_id: the book id in question.

        :return: A dictionary mapping each field name to a dictionary of item names and their non-empty links,
                 of the form {field: {field_value: link_value, ...}, ...}, for all fields having a field_value with
                 a non-empty link value for that book

        """
        if not self._has_id(book_id):
            # Works for book_id is None.
            return {}
        cached = self.link_maps_cache.get(book_id)
        if cached is not None:
            return cached
        links = {}

        def add_links_for_field(f: str) -> None:
            field_ids = self._field_ids_for(f, book_id)
            if field_ids:
                table = self.fields[f].table
                lm = table.link_map
                id_link_map = {fid: lm.get(fid) for fid in field_ids}
                vm = table.id_map
                d = {vm.get(fid): v for fid, v in id_link_map.items() if v}
                d.pop(None, None)
                if d:
                    links[f] = d

        for field in ('authors', 'publisher', 'series', 'tags'):
            add_links_for_field(field)
        for field in self.field_metadata.custom_field_keys(include_composites=False):
            if self._has_link_map(field):
                add_links_for_field(field)
        self.link_maps_cache[book_id] = links
        return links

    _get_all_link_maps_for_book = get_all_link_maps_for_book

    @write_api
    def set_link_map(self, field: str, value_to_link_map: Mapping[str, str], only_set_if_no_existing_link: bool = False) -> set[int]:
        """
        Sets links for item values in field.
        Note: this method doesn't change values not in the value_to_link_map

        :param field: the lookup name
        :param value_to_link_map: dict(field_value:link, ...). Note that these are values, not field ids.

        :return: books changed by setting the link

        """
        if field not in self.fields:
            raise ValueError(f'Lookup name {field} is not a valid name')
        table = getattr(self.fields[field], 'table', None)
        if table is None:
            raise ValueError(f"Lookup name {field} doesn't have a link map")
        # Clear the links for book cache as we don't know what will be affected
        self.link_maps_cache = {}

        fids = self._get_item_ids(field, value_to_link_map)
        if only_set_if_no_existing_link:
            lm = table.link_map
            id_to_link_map = {fid: value_to_link_map[k] for k, fid in fids.items() if fid is not None and not lm.get(fid)}
        else:
            id_to_link_map = {fid: value_to_link_map[k] for k, fid in fids.items() if fid is not None}
        result_map = table.set_links(id_to_link_map, self.backend)
        changed_books = set()
        for id_ in result_map:
            changed_books |= self._books_for_field(field, id_)
        if changed_books:
            self._mark_as_dirty(changed_books)
            self._clear_link_map_cache(changed_books)
        self.event_dispatcher(EventType.links_changed, field, frozenset(id_to_link_map))
        return changed_books

    _set_link_map = set_link_map

    @read_api
    def lookup_by_uuid(self, uuid: str) -> int | None:
        return self.fields['uuid'].table.lookup_by_uuid(uuid)

    _lookup_by_uuid = lookup_by_uuid

    @write_api
    def delete_custom_column(self, label: str | None = None, num: int | None = None) -> None:
        self.backend.delete_custom_column(label, num)

    _delete_custom_column = delete_custom_column

    @write_api
    def create_custom_column(self, label: str, name: str, datatype: str, is_multiple: bool, editable: bool = True, display: JSONDict | None = None) -> int:
        if display is None:
            display = {}
        return self.backend.create_custom_column(label, name, datatype, is_multiple, editable=editable, display=display)

    _create_custom_column = create_custom_column

    @write_api
    def set_custom_column_metadata(
        self,
        num: int,
        name: str | None = None,
        label: str | None = None,
        is_editable: bool | None = None,
        display: JSONDict | None = None,
        update_last_modified: bool = False,
    ) -> bool:
        changed = self.backend.set_custom_column_metadata(num, name=name, label=label, is_editable=is_editable, display=display)
        if changed:
            if update_last_modified:
                self._update_last_modified(self._all_book_ids())
            else:
                self.backend.prefs.set('update_all_last_mod_dates_on_start', True)
        return changed

    _set_custom_column_metadata = set_custom_column_metadata

    @read_api
    def get_books_for_category(self, category: str, item_id_or_composite_value: int | str) -> set[int]:
        f = self.fields[category]
        if hasattr(f, 'get_books_for_val'):
            # Composite field
            return f.get_books_for_val(item_id_or_composite_value, self._get_proxy_metadata, self._all_book_ids())
        return self._books_for_field(f.name, int(item_id_or_composite_value))

    _get_books_for_category = get_books_for_category

    @read_api
    def split_if_is_multiple_composite[T](self, f: str, val: T) -> T | list[str]:
        """
        If f is a composite column lookup key and the column is is_multiple then
        split v into unique non-empty values. The comparison is case sensitive.
        Order is not preserved. Return a list() for compatibility with proxy
        metadata field getters, for example tags.
        """
        fm = self.field_metadata.get(f, None)
        if fm and fm['datatype'] == 'composite' and fm['is_multiple']:
            sep = fm['is_multiple'].get('cache_to_list', ',')
            return list({v.strip() for v in cast('str', val).split(sep) if v.strip()})
        return val

    _split_if_is_multiple_composite = split_if_is_multiple_composite

    @read_api
    def data_for_find_identical_books(self) -> IdenticalBooksData:
        """Return data that can be used to implement
        :meth:`find_identical_books` in a worker process without access to the
        db. See db.utils for an implementation."""
        at = self.fields['authors'].table
        author_map = defaultdict(set)
        for aid, author in at.id_map.items():
            author_map[icu_lower(author)].add(aid)
        return (
            author_map,
            at.col_book_map.copy(),
            self.fields['title'].table.book_col_map.copy(),
            self.fields['languages'].book_value_map.copy(),
        )

    _data_for_find_identical_books = data_for_find_identical_books

    @read_api
    def update_data_for_find_identical_books(self, book_id: int, data: IdenticalBooksData) -> None:
        author_map, author_book_map, title_map, lang_map = data
        title_map[book_id] = self._field_for('title', book_id)  # ty: ignore[invalid-assignment]
        lang_map[book_id] = self._field_for('languages', book_id)
        at = self.fields['authors'].table
        for aid in at.book_col_map.get(book_id, ()):
            author_map[icu_lower(at.id_map[aid])].add(aid)
            try:
                author_book_map[aid].add(book_id)
            except KeyError:
                author_book_map[aid] = {book_id}

    _update_data_for_find_identical_books = update_data_for_find_identical_books

    @read_api
    def find_identical_books(self, mi: Metadata, search_restriction: str = '', book_ids: set[int] | None = None) -> set[int]:
        """Finds books that have a superset of the authors in mi and the same
        title (title is fuzzy matched). In addition, if both mi and the book
        have languages, the languages must be the same, in the same order.
        The language codes in mi are normalized and undefined languages are
        ignored before the comparison. If either has no languages, the
        languages are not compared. See also :meth:`data_for_find_identical_books`."""
        from calibre.db.utils import fuzzy_title
        from calibre.utils.search_query_parser import exact_match_search

        identical_book_ids = set()
        langq = tuple(x for x in map(canonicalize_lang, mi.languages or ()) if x and x != 'und')
        if mi.authors:
            try:
                quathors = mi.authors[:20]  # Too many authors causes parsing of the search expression to fail
                query = ' and '.join(exact_match_search('authors', a) for a in quathors)
                qauthors = mi.authors[20:]
            except ValueError:
                return identical_book_ids
            try:
                book_ids = self._search(query, restriction=search_restriction, book_ids=book_ids)
            except Exception:
                traceback.print_exc()
                return identical_book_ids
            if qauthors and book_ids:
                matches = set()
                qauthors = {icu_lower(x) for x in qauthors}
                for book_id in book_ids:
                    aut = self._field_for('authors', book_id)
                    if aut:
                        aut = {icu_lower(x) for x in aut}
                        if aut.issuperset(qauthors):
                            matches.add(book_id)
                book_ids = matches

            for book_id in book_ids:
                fbook_title = self._field_for('title', book_id)
                fbook_title = fuzzy_title(fbook_title)  # ty: ignore[invalid-argument-type]
                mbook_title = fuzzy_title(mi.title)
                if fbook_title == mbook_title:
                    bl = self._field_for('languages', book_id)
                    if not langq or not bl or bl == langq:
                        identical_book_ids.add(book_id)
        return identical_book_ids

    _find_identical_books = find_identical_books

    @read_api
    def get_top_level_move_items(self) -> tuple[set[str], dict[str, str]]:
        all_paths = {self._get_book_path(book_id, sep='/').partition('/')[0] for book_id in self._all_book_ids()}
        return self.backend.get_top_level_move_items(all_paths)

    _get_top_level_move_items = get_top_level_move_items

    @write_api
    def move_library_to(self, newloc: str, progress: Callable[[str, int, int], object] | None = None, abort: Event | None = None) -> None:
        def progress_callback(item_name: str, item_count: int, total: int) -> None:
            try:
                if progress is not None:
                    progress(item_name, item_count, total)
            except Exception:
                traceback.print_exc()

        all_paths = {self._get_book_path(book_id, sep='/').partition('/')[0] for book_id in self._all_book_ids()}
        self.backend.move_library_to(all_paths, newloc, progress=progress_callback, abort=abort)

    _move_library_to = move_library_to

    @read_api
    def saved_search_names(self) -> list[str]:
        return self._search_api.saved_searches.names()

    _saved_search_names = saved_search_names

    @read_api
    def saved_search_lookup(self, name: str) -> str | None:
        return self._search_api.saved_searches.lookup(name)

    _saved_search_lookup = saved_search_lookup

    @write_api
    def saved_search_set_all(self, smap: dict[str, str]) -> None:
        self._search_api.saved_searches.set_all(smap)
        self._clear_search_caches()

    _saved_search_set_all = saved_search_set_all

    @write_api
    def saved_search_delete(self, name: str) -> None:
        self._search_api.saved_searches.delete(name)
        self._clear_search_caches()

    _saved_search_delete = saved_search_delete

    @write_api
    def saved_search_add(self, name: str, val: str) -> None:
        self._search_api.saved_searches.add(name, val)
        self._clear_search_caches()

    _saved_search_add = saved_search_add

    @write_api
    def saved_search_rename(self, old_name: str, new_name: str) -> None:
        self._search_api.saved_searches.rename(old_name, new_name)
        self._clear_search_caches()

    _saved_search_rename = saved_search_rename

    @write_api
    def change_search_locations(self, newlocs: Collection[str]) -> None:
        self._search_api.change_locations(newlocs)

    _change_search_locations = change_search_locations

    @write_api
    def refresh_search_locations(self) -> None:
        self._search_api.change_locations(self.field_metadata.get_search_terms())

    _refresh_search_locations = refresh_search_locations

    @write_api
    def dump_and_restore(self, callback: Callable[[str], object] | None = None, sql: str | bytes | None = None) -> None:
        return self.backend.dump_and_restore(callback=callback, sql=sql)

    _dump_and_restore = dump_and_restore

    @write_api
    def vacuum(self, include_fts_db: bool = False, include_notes_db: bool = True, rebuild_annotations_fts: bool = False) -> None:
        self.is_doing_rebuild_or_vacuum = True
        try:
            self.backend.vacuum(include_fts_db, include_notes_db, rebuild_annotations_fts)
        finally:
            self.is_doing_rebuild_or_vacuum = False

    _vacuum = vacuum

    def __del__(self) -> None:
        self.close()

    def _shutdown_fts(self, stage: int = 1) -> None:
        if stage == 1:
            self.backend.shutdown_fts()
            if self.fts_queue_thread is not None:
                self.fts_job_queue.shutdown(True)
            if hasattr(self, 'fts_dispatch_stop_event'):
                self.fts_dispatch_stop_event.set()
            return
        # the fts supervisor thread could be in the middle of committing a
        # result to the db, so holding a lock here will cause a deadlock
        if self.fts_queue_thread is not None:
            t, self.fts_queue_thread = self.fts_queue_thread, None
            if not sys.is_finalizing():
                t.join()
        self.backend.join_fts()

    @api
    def close(self) -> None:
        with self.write_lock:
            if hasattr(self, 'close_called'):
                return
            self.close_called = True
            self.shutting_down = True
            m, self.maintain_page_counts = self.maintain_page_counts, None
            m.shutdown()
            self.event_dispatcher.close()
            self._shutdown_fts()
            try:
                from calibre.customize.ui import available_library_closed_plugins
            except ImportError:
                pass  # happens during interpreter shutdown
            else:
                for plugin in available_library_closed_plugins():
                    try:
                        plugin.run(self)
                    except Exception:
                        traceback.print_exc()
        self._shutdown_fts(stage=2)
        if m is not None:
            m.wait_for_worker_shutdown()
        with self.write_lock:
            self.backend.close()

    _close = close

    @property
    def is_closed(self) -> bool:
        return self.backend.is_closed

    @write_api
    def clear_trash_bin(self) -> None:
        self.backend.clear_trash_dir()

    _clear_trash_bin = clear_trash_bin

    @read_api
    def list_trash_entries(self) -> tuple[list[TrashEntry], list[TrashEntry]]:
        books, formats = self.backend.list_trash_entries()
        for e in formats:
            if self._has_id(e.book_id):
                e.cover_path = self.format_abspath(e.book_id, '__COVER_INTERNAL__')  # ty: ignore[invalid-assignment]
            else:
                e.restorable = False
        return books, formats

    _list_trash_entries = list_trash_entries

    @read_api
    def copy_format_from_trash(self, book_id: int, fmt: str, dest: str) -> None:
        fmt = fmt.upper()
        fpath = self.backend.path_for_trash_format(book_id, fmt)
        if not fpath:
            raise ValueError(f'No format {fmt} found in book {book_id}')
        shutil.copyfile(fpath, dest)

    _copy_format_from_trash = copy_format_from_trash

    # Changes only the formats and size of the book, which _record_format_added() reports
    @quiet_write_api
    def move_format_from_trash(self, book_id: int, fmt: str) -> None:
        """Undelete a format from the trash directory"""
        if not self._has_id(book_id):
            raise ValueError(f'A book with the id {book_id} does not exist')
        fmt = fmt.upper()
        try:
            name = self.fields['formats'].format_fname(book_id, fmt)
        except Exception:
            name = None
        fpath = self.backend.path_for_trash_format(book_id, fmt)
        if not fpath:
            raise ValueError(f'No format {fmt} found in book {book_id}')
        size, fname = self._do_add_format(book_id, fmt, fpath, name)
        self.format_metadata_cache.pop(book_id, None)
        self._record_format_added(book_id, fmt, fname, size)
        # Composite columns (and searches) that use the formats of the book are stale now. Unlike add_format() this does not change the
        # last modified time of the book
        if self.composites:
            self._clear_composite_caches((book_id,))
        self._clear_search_caches((book_id,))
        self._queue_pages_scan(book_id)
        self.event_dispatcher(EventType.format_added, book_id, fmt)
        self.backend.remove_trash_formats_dir_if_empty(book_id)

    _move_format_from_trash = move_format_from_trash

    @read_api
    def copy_book_from_trash(self, book_id: int, dest: str) -> None:
        self.backend.copy_book_from_trash(book_id, dest)

    _copy_book_from_trash = copy_book_from_trash

    @write_api
    def move_book_from_trash(self, book_id: int) -> None:
        """Undelete a book from the trash directory"""
        if self._has_id(book_id):
            raise ValueError(f'A book with the id {book_id} already exists')
        mi, annotations, formats = self.backend.get_metadata_for_trash_book(book_id)
        mi.cover = None
        self._create_book_entry(mi, add_duplicates=True, force_id=book_id, apply_import_tags=False, preserve_uuid=True)
        path = self._get_book_path(book_id)
        self.backend.move_book_from_trash(book_id, path)
        self.format_metadata_cache.pop(book_id, None)
        f = self.fields['formats'].table
        max_size = 0
        for fmt, size, fname in formats:
            max_size = max(max_size, f.update_fmt(book_id, fmt, fname, size, self.backend))
        self.fields['size'].table.update_sizes({book_id: max_size})
        cover = self.backend.cover_abspath(book_id, path)
        if cover and os.path.exists(cover):
            self._set_field('cover', {book_id: 1})
        if annotations:
            self._restore_annotations(book_id, annotations)
        self._queue_pages_scan(book_id)

    _move_book_from_trash = move_book_from_trash

    @write_api
    def delete_trash_entry(self, book_id: int, category: str) -> None:
        "Delete an entry from the trash. Here category is 'b' for books and 'f' for formats."
        self.backend.delete_trash_entry(book_id, category)

    _delete_trash_entry = delete_trash_entry

    @write_api
    def expire_old_trash(self) -> None:
        "Expire entries from the trash that are too old"
        self.backend.expire_old_trash()

    _expire_old_trash = expire_old_trash

    @write_api
    def restore_book(
        self,
        book_id: int,
        mi: Metadata,
        last_modified: datetime,
        path: str,
        formats: Iterable[tuple[str, int, str]],
        annotations: Collection[JSONDict] = (),
    ) -> None:
        """Restore the book entry in the database for a book that already exists on the filesystem"""
        cover, mi.cover = mi.cover, None
        self._create_book_entry(mi, add_duplicates=True, force_id=book_id, apply_import_tags=False, preserve_uuid=True)
        self._update_last_modified((book_id,), last_modified)
        if cover and os.path.exists(cover):
            self._set_field('cover', {book_id: 1})
        f = self.fields['formats'].table
        for fmt, size, fname in formats:
            f.update_fmt(book_id, fmt, fname, size, self.backend)
        self.fields['path'].table.set_path(book_id, path, self.backend)
        if annotations:
            self._restore_annotations(book_id, annotations)
        self._queue_pages_scan(book_id)

    _restore_book = restore_book

    @read_api
    def virtual_libraries_for_books(self, book_ids: Iterable[int] | None, virtual_fields: dict[str, VirtualField] | None = None) -> dict[int, tuple[str, ...]]:
        # use a primitive lock to ensure that only one thread is updating
        # the cache and that recursive calls don't do the update. This
        # method can recurse via self._search()
        with try_lock(self.vls_cache_lock) as got_lock:
            # Using a list is slightly faster than a set.
            c = defaultdict(list)
            if not got_lock:
                # We get here if resolving the books in a VL triggers another VL
                # cache calculation. This can be 'real' recursion, for example a
                # VL expression using a template that calls virtual_libraries(),
                # or a search using a location of 'all' that causes evaluation
                # of a composite that uses virtual_libraries(). The first case
                # is an error and the exception message should appear somewhere.
                # However, the error can seem nondeterministic. It might not be
                # raised if the use is via a composite and that composite is
                # evaluated before it is used in the search. The second case is
                # also an error but if the composite isn't used in a VL then the
                # eventual answer will be correct because get_metadata() will
                # clear the caches.
                raise ValueError(_('Recursion detected while processing Virtual library "%s"') % self.vls_for_books_lib_in_process)
            today = current_day()
            if self.vls_for_books_cache is None or self.vls_for_books_day != today:
                libraries = self._pref('virtual_libraries', {})
                for lib, expr in libraries.items():
                    book = None
                    self.vls_for_books_lib_in_process = lib
                    try:
                        for book in self._search(expr, virtual_fields=virtual_fields):
                            c[book].append(lib)
                    except Exception as e:
                        if book:
                            c[book].append(_('[Error in Virtual library {0}: {1}]').format(lib, str(e)))
                self.vls_for_books_cache = {b: tuple(sorted(libs, key=sort_key)) for b, libs in c.items()}
                self.vls_for_books_day = today
        if not book_ids:
            book_ids = self._all_book_ids()
        # book_ids is usually 1 long. The loop will be faster than a comprehension
        r = {}
        default = ()
        for b in book_ids:
            r[b] = self.vls_for_books_cache.get(b, default)
        return r

    _virtual_libraries_for_books = virtual_libraries_for_books

    @read_api
    def user_categories_for_books(
        self, book_ids: Iterable[int], proxy_metadata_map: Mapping[int, ProxyMetadata] | None = None
    ) -> dict[int, dict[str, list[list[str]]]]:
        """Return the user categories for the specified books.
        proxy_metadata_map is optional and is useful for a performance boost,
        in contexts where a ProxyMetadata object for the books already exists.
        It should be a mapping of book_ids to their corresponding ProxyMetadata
        objects.
        """
        user_cats = self._pref('user_categories', {})
        pmm = proxy_metadata_map or {}
        ans = {}

        for book_id in book_ids:
            proxy_metadata = pmm.get(book_id) or self._get_proxy_metadata(book_id)
            user_cat_vals = ans[book_id] = {}
            for ucat, categories in user_cats.items():
                user_cat_vals[ucat] = res = []
                for name, cat, ign in categories:
                    try:
                        field_obj = self.fields[cat]
                    except KeyError:
                        continue

                    if field_obj.is_composite:
                        v = field_obj.get_value_with_cache(book_id, lambda x: proxy_metadata)  # ruff: ignore[function-uses-loop-variable]
                    else:
                        v = self._fast_field_for(field_obj, book_id)

                    if isinstance(v, (list, tuple)):
                        if name in v:
                            res.append([name, cat])
                    elif name == v:
                        res.append([name, cat])
        return ans

    _user_categories_for_books = user_categories_for_books

    @quiet_write_api
    def embed_metadata(
        self,
        book_ids: Collection[int],
        only_fmts: Iterable[str] | None = None,
        report_error: Callable[[Metadata, str, str], object] | None = None,
        report_progress: Callable[[int, int, Metadata], object] | None = None,
    ) -> None:
        """Update metadata in all formats of the specified book_ids to current metadata in the database."""
        field = self.fields['formats']
        from calibre.customize.ui import apply_null_metadata
        from calibre.ebooks.metadata.meta import set_metadata
        from calibre.ebooks.metadata.opf2 import pretty_print

        if only_fmts:
            only_fmts = {f.lower() for f in only_fmts}

        def doit(fmt: str, mi: Metadata, stream: IO[bytes]) -> int:
            with apply_null_metadata, pretty_print:
                set_metadata(stream, mi, stream_type=fmt, report_error=report_error)
            stream.seek(0, os.SEEK_END)
            return stream.tell()

        for i, book_id in enumerate(book_ids):
            fmts = field.table.book_col_map.get(book_id, ())
            if not fmts:
                continue
            mi = self._get_metadata(book_id)
            buf = BytesIO()
            self._copy_cover_to(book_id, buf)
            cdata = buf.getvalue()
            if cdata:
                mi.cover_data = ('jpeg', cdata)
            try:
                path = self._get_book_path(book_id)
            except Exception:
                continue
            for fmt in fmts:
                if only_fmts is not None and fmt.lower() not in only_fmts:
                    continue
                try:
                    name = self.fields['formats'].format_fname(book_id, fmt)
                except Exception:
                    continue
                if name and path:
                    try:
                        new_size = self.backend.apply_to_format(book_id, path, name, fmt, partial(doit, fmt, mi))
                    except Exception as e:
                        if report_error is not None:
                            tb = traceback.format_exc()
                            if iswindows and isinstance(e, PermissionError) and e.filename and isinstance(e.filename, str):
                                from calibre_extensions import winutil

                                try:
                                    p = winutil.get_processes_using_files(e.filename)
                                except OSError:
                                    pass
                                else:
                                    path_map = {x['path']: x for x in p}
                                    tb = _('Could not open the file: "{}". It is already opened in the following programs:').format(e.filename)
                                    for path, x in path_map.items():
                                        tb += '\n' + f'{x["app_name"]}: {path}'
                            report_error(mi, fmt, tb)
                            new_size = None
                        else:
                            raise
                    if new_size is not None:
                        self.format_metadata_cache[book_id].get(fmt, {})['size'] = new_size
                        max_size = self.fields['formats'].table.update_fmt(book_id, fmt, name, new_size, self.backend)
                        self.fields['size'].table.update_sizes({book_id: max_size})
            if report_progress is not None:
                report_progress(i + 1, len(book_ids), mi)

    _embed_metadata = embed_metadata

    @read_api
    def get_last_read_positions(self, book_id: int, fmt: str = '', user: str = '', order_by: str = '', limit: int = 0) -> tuple[JSONDict, ...]:
        q = 'SELECT device,cfi,epoch,pos_frac,format,user FROM last_read_positions WHERE book=?'
        bindings = [book_id]
        if fmt:
            q += ' AND format=?'
            bindings.append(fmt.upper())
        if user:
            q += ' AND user=?'
            bindings.append(user)
        if order_by in ('pos_frac', 'epoch'):
            q += f' ORDER BY {order_by} DESC'
        if limit:
            q += f' LIMIT {int(limit)}'
        return tuple(
            {'device': device, 'cfi': cfi, 'epoch': epoch, 'pos_frac': pos_frac, 'format': format, 'user': user}
            for device, cfi, epoch, pos_frac, format, user in self.backend.execute(q, tuple(bindings))
        )

    _get_last_read_positions = get_last_read_positions

    @quiet_write_api
    def set_last_read_position(
        self,
        book_id: int,
        fmt: str,
        user: str = '_',
        device: str = '_',
        cfi: str | None = None,
        epoch: float | None = None,
        pos_frac: float = 0,
    ) -> None:
        self.backend.set_last_read_position(book_id, fmt, user, device, cfi, epoch, pos_frac)

    _set_last_read_position = set_last_read_position

    @write_api  # doesn't need write access but sqlite does require only a single thread to access the db during backup
    def export_library(
        self, library_key: str, exporter: Exporter, progress: Callable[[str, int, int], object] | None = None, abort: Event | None = None
    ) -> None:
        from polyglot.binary import as_hex_unicode

        key_prefix = as_hex_unicode(library_key)
        book_ids = self._all_book_ids()
        total = len(book_ids) + 2
        has_fts = self.is_fts_enabled()
        if has_fts:
            total += 1
        poff = 0

        def report_progress(fname: str) -> None:
            nonlocal poff
            if progress is not None:
                progress(fname, poff, total)
            poff += 1

        import tempfile

        # SQLite cannot lock files on some filesystems, such as SMB/CIFS
        # shares, in which case use the system temporary directory
        tdir = exporter.base if self.backend.can_use_sqlite_in(exporter.base) else None

        @contextmanager
        def tempfile_for_export(which: str) -> Generator[str]:
            fd, ans = tempfile.mkstemp(suffix=f'-{which}.db', dir=tdir)
            os.close(fd)
            try:
                yield ans
            finally:
                os.remove(ans)

        report_progress('metadata.db')
        with tempfile_for_export('metadata') as tf:
            self.backend.backup_database(tf)
            dbkey = key_prefix + ':::' + 'metadata.db'
            with open(tf, 'rb') as f:
                exporter.add_file(f, dbkey)
        if has_fts:
            report_progress('full-text-search.db')
            with tempfile_for_export('fts') as tf:
                self.backend.backup_fts_database(tf)
                ftsdbkey = key_prefix + ':::full-text-search.db'
                with open(tf, 'rb') as f:
                    exporter.add_file(f, ftsdbkey)
        with tempfile_for_export('notes') as tf, open(tf, 'r+b') as pt:
            self.backend.export_notes_data(pt)
            pt.flush()
            pt.seek(0)
            report_progress('notes.db')
            notesdbkey = key_prefix + ':::notes.db'
            exporter.add_file(pt, notesdbkey)

        format_metadata = {}
        extra_files = {}
        metadata = {
            'format_data': format_metadata,
            'metadata.db': dbkey,
            'notes.db': notesdbkey,
            'total': total,
            'extra_files': extra_files,
        }
        if has_fts:
            metadata['full-text-search.db'] = ftsdbkey
        for i, book_id in enumerate(book_ids):
            if abort is not None and abort.is_set():
                return
            if progress is not None:
                report_progress(self._field_for('title', book_id))  # ty: ignore[invalid-argument-type]
            format_metadata[book_id] = fm = {}
            for fmt in self._formats(book_id):
                mdata = self.format_metadata(book_id, fmt)
                key = f'{key_prefix}:{book_id}:{fmt}'
                fm[fmt] = key
                mtime = mdata.get('mtime')
                if mtime is not None:
                    mtime = timestampfromdt(mtime)
                with exporter.start_file(key, mtime=mtime) as dest:
                    self._copy_format_to(book_id, fmt, dest)
            cover_key = '{}:{}:{}'.format(key_prefix, book_id, '.cover')
            with exporter.start_file(cover_key) as dest:
                if not self.copy_cover_to(book_id, dest):
                    dest.discard()
                else:
                    fm['.cover'] = cover_key
            bp = self._get_book_path(book_id, sep='/', unsafe=True)
            extra_files[book_id] = ef = {}
            if bp:
                for relpath, fobj, stat_result in self.backend.iter_extra_files(book_id, bp, self.fields['formats']):
                    key = f'{key_prefix}:{book_id}:.|{relpath}'
                    with exporter.start_file(key, mtime=stat_result.st_mtime) as dest:
                        shutil.copyfileobj(fobj, dest)
                    ef[relpath] = key
        exporter.set_metadata(library_key, metadata)
        if progress is not None:
            progress(_('Completed'), total, total)

    _export_library = export_library

    @read_api
    def annotations_map_for_book(self, book_id: int, fmt: str, user_type: str = 'local', user: str = 'viewer') -> dict[str, list[JSONDict]]:
        """
        Return a map of annotation type -> annotation data for the specified book_id, format, user and user_type.
        """
        ans = {}
        for annot in self.backend.annotations_for_book(book_id, fmt, user_type, user):
            ans.setdefault(annot['type'], []).append(annot)
        return ans

    _annotations_map_for_book = annotations_map_for_book

    @read_api
    def all_annotations_for_book(self, book_id: int) -> tuple[JSONDict, ...]:
        """
        Return a tuple containing all annotations for the specified book_id as a dict with keys:
        `format`, `user_type`, `user`, `annotation`. Here, annotation is the annotation data.
        """
        return tuple(self.backend.all_annotations_for_book(book_id))

    _all_annotations_for_book = all_annotations_for_book

    @read_api
    def annotation_count_for_book(self, book_id: int) -> int:
        """
        Return the number of annotations for the specified book available in the database.
        """
        return self.backend.annotation_count_for_book(book_id)

    _annotation_count_for_book = annotation_count_for_book

    @read_api
    def all_annotation_users(self) -> tuple[tuple[str, str], ...]:
        """
        Return a tuple of all (user_type, user name) that have annotations.
        """
        return tuple(self.backend.all_annotation_users())

    _all_annotation_users = all_annotation_users

    @read_api
    def all_annotation_types(self) -> tuple[str, ...]:
        """
        Return a tuple of all annotation types in the database.
        """
        return tuple(self.backend.all_annotation_types())

    _all_annotation_types = all_annotation_types

    @read_api
    def all_annotations(
        self,
        restrict_to_user: tuple[str, str] | None = None,
        limit: int | None = None,
        annotation_type: str | None = None,
        annotation_style: Mapping[str, object] | None = None,
        ignore_removed: bool = False,
        restrict_to_book_ids: Container[int] | None = None,
    ) -> tuple[JSONDict, ...]:
        """
        Return a tuple of all annotations matching the specified criteria.
        `ignore_removed` controls whether removed (deleted) annotations are also returned.
        Removed annotations are just a skeleton used for merging of annotations.
        """
        return tuple(self.backend.all_annotations(restrict_to_user, limit, annotation_type, annotation_style, ignore_removed, restrict_to_book_ids))

    _all_annotations = all_annotations

    @read_api
    def all_annotation_styles(self) -> dict[str, JSONDict]:
        """
        Return a dictionary mapping style names to style definitions. It
        includes all built-in annotation styles as well as custom styles
        used by highlights that have not been removed.
        """
        return self.backend.all_annotation_styles()

    _all_annotation_styles = all_annotation_styles

    @read_api
    def search_annotations(
        self,
        fts_engine_query: str,
        use_stemming: bool = True,
        highlight_start: str | None = None,
        highlight_end: str | None = None,
        snippet_size: int | None = None,
        annotation_type: str | None = None,
        restrict_to_book_ids: Container[int] | None = None,
        restrict_to_user: tuple[str, str] | None = None,
        ignore_removed: bool = False,
        annotation_style: Mapping[str, object] | None = None,
    ) -> tuple[JSONDict, ...]:
        """
        Return of a tuple of annotations matching the specified Full-text query.
        """
        return tuple(
            self.backend.search_annotations(
                fts_engine_query,
                use_stemming,
                highlight_start,
                highlight_end,
                snippet_size,
                annotation_type,
                restrict_to_book_ids,
                restrict_to_user,
                ignore_removed,
                annotation_style,
            )
        )

    _search_annotations = search_annotations

    @read_api
    def book_ids_for_annotations(self, annot_ids: Iterable[int], ignore_removed: bool = False) -> dict[int, int]:
        """
        Return a map of annotation id to book id for those of the specified annotation ids that exist.
        `ignore_removed` controls whether removed (deleted) annotations are also returned.
        """
        return self.backend.book_ids_for_annotations(annot_ids, ignore_removed)

    _book_ids_for_annotations = book_ids_for_annotations

    @quiet_write_api
    def delete_annotations(self, annot_ids: Iterable[int]) -> None:
        """
        Delete annotations with the specified ids.
        """
        self.backend.delete_annotations(annot_ids)

    _delete_annotations = delete_annotations

    @quiet_write_api
    def update_annotations(self, annot_id_map: Mapping[int, JSONDict]) -> None:
        """
        Update annotations.
        """
        self.backend.update_annotations(annot_id_map)

    _update_annotations = update_annotations

    @quiet_write_api
    def restore_annotations(self, book_id: int, annotations: Iterable[JSONDict]) -> None:
        from calibre.utils.date import EPOCH
        from calibre.utils.iso8601 import parse_iso8601

        umap = defaultdict(list)
        for adata in annotations:
            key = adata['user_type'], adata['user'], adata['format']
            a = adata['annotation']
            ts = (parse_iso8601(a['timestamp']) - EPOCH).total_seconds()
            umap[key].append((a, ts))
        for (user_type, user, fmt), annots_list in umap.items():
            self._set_annotations_for_book(book_id, fmt, annots_list, user_type=user_type, user=user)

    _restore_annotations = restore_annotations

    @quiet_write_api
    def set_annotations_for_book(
        self, book_id: int, fmt: str, annots_list: Iterable[tuple[JSONDict, float]], user_type: str = 'local', user: str = 'viewer'
    ) -> None:
        """
        Set all annotations for the specified book_id, fmt, user_type and user.
        """
        self.backend.set_annotations_for_book(book_id, fmt, annots_list, user_type, user)

    _set_annotations_for_book = set_annotations_for_book

    @quiet_write_api
    def merge_annotations_for_book(
        self, book_id: int, fmt: str, annots_list: Iterable[dict] | dict[str, list[dict]], user_type: str = 'local', user: str = 'viewer'
    ) -> None:
        """
        Merge the specified annotations into the existing annotations for book_id, fm, user_type, and user.
        """
        from calibre.utils.date import EPOCH
        from calibre.utils.iso8601 import parse_iso8601

        amap = self._annotations_map_for_book(book_id, fmt, user_type=user_type, user=user)
        merge_annotations(annots_list, amap)
        alist = []
        for val in amap.values():
            for annot in val:
                ts = (parse_iso8601(annot['timestamp']) - EPOCH).total_seconds()
                alist.append((annot, ts))
        self._set_annotations_for_book(book_id, fmt, alist, user_type=user_type, user=user)

    _merge_annotations_for_book = merge_annotations_for_book

    @quiet_write_api
    def save_annotations_list(self, book_id: int, book_fmt: str, sync_annots_user: str, alist: Iterable[tuple[JSONDict, float]]) -> None:
        self.backend.save_annotations_list(book_id, book_fmt, sync_annots_user, alist)

    _save_annotations_list = save_annotations_list

    @read_api
    def book_storage_for_book(self, book_id: int, fmt: str, user_type: str = 'local', user: str = 'viewer') -> BookStorageEntry | None:
        """
        Return the per book storage (used for localStorage in the viewers) for
        the specified book_id, format, user_type and user or None if no storage
        exists. The storage is a dict of the form: {'timestamp': seconds since
        epoch, 'data': {key: value}}.
        """
        return self.backend.book_storage_for_book(book_id, fmt, user_type, user)

    _book_storage_for_book = book_storage_for_book

    @quiet_write_api
    def update_book_storage_for_book(self, book_id: int, fmt: str, entry: BookStorageEntry, user_type: str = 'local', user: str = 'viewer') -> BookStorageEntry:
        """
        Set the per book storage for the specified book_id, format, user_type
        and user, unless the existing storage is newer than entry. Returns the
        storage in effect after the update. Clear the storage by passing an
        entry with empty data. The keys and values in the data must be strings
        and their total size must be at most
        :data:`calibre.db.book_storage.MAX_BOOK_STORAGE_SIZE` UTF-16 code
        units, otherwise :class:`calibre.db.book_storage.InvalidBookStorage`
        is raised and the existing storage is left unchanged.
        """
        return self.backend.update_book_storage_for_book(book_id, fmt, entry, user_type, user)

    _update_book_storage_for_book = update_book_storage_for_book

    @quiet_write_api
    def save_book_storage(self, book_id: int, book_fmt: str, sync_annots_user: str, entry: BookStorageEntry) -> None:
        self.backend.save_book_storage(book_id, book_fmt, sync_annots_user, entry)

    _save_book_storage = save_book_storage

    @quiet_write_api
    def reindex_annotations(self) -> None:
        self.backend.reindex_annotations()

    _reindex_annotations = reindex_annotations

    @read_api
    def are_paths_inside_book_dir(self, book_id: int, paths: Iterable[str], sub_path: str = '') -> set[str]:
        try:
            path = self._get_book_path(book_id)
        except Exception:
            return set()
        return {x for x in paths if self.backend.is_path_inside_book_dir(x, path, sub_path)}

    _are_paths_inside_book_dir = are_paths_inside_book_dir

    @quiet_write_api
    def add_extra_files(
        self, book_id: int, map_of_relpath_to_stream_or_path: Mapping[str, str | IO[bytes]], replace: bool = True, auto_rename: bool = False
    ) -> dict[str, bool]:
        """
        Add extra data files. ``map_of_relpath_to_stream_or_path`` maps
        relative paths inside the book folder to a readable stream or the path
        to a file. Returns a map of the requested relative paths to True if
        the file was added and False otherwise.

        :param replace: If True (the default), an existing file at the requested path is
            overwritten, regardless of the value of ``auto_rename``.
        :param auto_rename: Only used when ``replace`` is False. If True and
            a file already exists at the requested path, the new file is added
            under a ``merge conflict`` sub-folder instead. If False, the file is
            not added. To keep both files, pass ``replace=False, auto_rename=True``
            and use :meth:`list_extra_files` to find the actual path of the
            renamed file.
        """
        path = self._get_book_path(book_id)
        added = {}
        for relpath, stream_or_path in map_of_relpath_to_stream_or_path.items():
            added[relpath] = bool(self.backend.add_extra_file(relpath, stream_or_path, path, replace, auto_rename))
        self._clear_extra_files_cache(book_id)
        return added

    _add_extra_files = add_extra_files

    @quiet_write_api
    def rename_extra_files(self, book_id: int, map_of_relpath_to_new_relpath: Mapping[str, str], replace: bool = False) -> set[str]:
        "Rename extra data files"
        path = self._get_book_path(book_id)
        renamed = set()
        for relpath, newrelpath in map_of_relpath_to_new_relpath.items():
            if self.backend.rename_extra_file(relpath, newrelpath, path, replace):
                renamed.add(relpath)
        self._clear_extra_files_cache(book_id)
        return renamed

    _rename_extra_files = rename_extra_files

    @quiet_write_api
    def merge_extra_files(self, dest_id: int, src_ids: Iterable[int], replace: bool = False) -> set[str | None]:
        "Merge the extra files from src_ids into dest_id. Conflicting files are auto-renamed unless replace=True in which case they are replaced."
        added = set()
        path = self._field_for('path', dest_id)
        if path:
            path = path.replace('/', os.sep)
            for src_id in src_ids:
                book_path = self._field_for('path', src_id)
                if book_path:
                    book_path = book_path.replace('/', os.sep)
                    for relpath, file_path, stat_result in self.backend.iter_extra_files(src_id, book_path, self.fields['formats'], yield_paths=True):
                        added.add(self.backend.add_extra_file(relpath, file_path, path, replace=replace, auto_rename=True))
        self._clear_extra_files_cache(dest_id)
        return added

    _merge_extra_files = merge_extra_files

    @quiet_write_api
    def remove_extra_files(self, book_id: int, relpaths: Iterable[str], permanent: bool = False) -> dict[str, Exception | None]:
        """
        Delete the specified extra files, either to Recycle Bin or permanently.
        """
        path = self._get_book_path(book_id, sep='/', unsafe=True)
        if path:
            self._clear_extra_files_cache(book_id)
            return self.backend.remove_extra_files(path, relpaths, permanent)
        return dict.fromkeys(relpaths)

    _remove_extra_files = remove_extra_files

    @read_api
    def list_extra_files(self, book_id: int, use_cache: bool = False, pattern: str = '') -> tuple[ExtraFile, ...]:
        """
        Get information about extra files in the book's directory.

        :param book_id: the database book id for the book
        :param pattern: the pattern of filenames to search for. Empty pattern matches all extra files. Patterns must use / as separator.
                        Use the DATA_FILE_PATTERN constant to match files inside the data directory.

        :return: A tuple of all extra files matching the specified pattern. Each element of the tuple is
                 ExtraFile(relpath, file_path, stat_result). Where relpath is the relative path of the file
                 to the book directory using / as a separator.
                 stat_result is the result of calling os.stat() on the file.
        """
        ans = self.extra_files_cache.setdefault(book_id, {}).get(pattern)
        if ans is None or not use_cache:
            ans = []
            path = self._get_book_path(book_id, sep='/', unsafe=True)
            if path:
                for relpath, file_path, stat_result in self.backend.iter_extra_files(book_id, path, self.fields['formats'], yield_paths=True, pattern=pattern):
                    ans.append(ExtraFile(relpath, file_path, stat_result))
            self.extra_files_cache[book_id][pattern] = ans = tuple(ans)
        return ans

    _list_extra_files = list_extra_files

    @read_api
    def copy_extra_file_to(self, book_id: int, relpath: str, stream_or_path: str | IO[bytes]) -> None:
        path = self._get_book_path(book_id)
        self.backend.copy_extra_file_to(book_id, path, relpath, stream_or_path)

    _copy_extra_file_to = copy_extra_file_to

    @write_api
    def merge_book_metadata(self, dest_id: int, src_ids: Collection[int], replace_cover: bool = False, save_alternate_cover: bool = False) -> None:
        dest_mi = self.get_metadata(dest_id)
        merged_identifiers = self._field_for('identifiers', dest_id) or {}
        orig_dest_comments = dest_mi.comments
        dest_cover = orig_dest_cover = self.cover(dest_id)
        had_orig_cover = bool(dest_cover)
        alternate_covers = []
        from calibre.utils.date import is_date_undefined

        def is_null_date(x: datetime | None) -> bool:
            return x is None or is_date_undefined(x)

        for src_id in src_ids:
            src_mi = self.get_metadata(src_id)

            if src_mi.comments and orig_dest_comments != src_mi.comments:
                if not dest_mi.comments:
                    dest_mi.comments = src_mi.comments
                else:
                    dest_mi.comments = str(dest_mi.comments) + '\n\n' + str(src_mi.comments)
            if src_mi.title and dest_mi.is_null('title'):
                dest_mi.title = src_mi.title
                dest_mi.title_sort = src_mi.title_sort
            if (src_mi.authors and src_mi.authors[0] != _('Unknown')) and (not dest_mi.authors or dest_mi.authors[0] == _('Unknown')):
                dest_mi.authors = src_mi.authors
                dest_mi.author_sort = src_mi.author_sort
            if src_mi.tags:
                if not dest_mi.tags:
                    dest_mi.tags = src_mi.tags
                else:
                    dest_mi.tags.extend(src_mi.tags)
            if not dest_cover or replace_cover:
                src_cover = self.cover(src_id)
                if src_cover:
                    if save_alternate_cover and dest_cover:
                        alternate_covers.append(dest_cover)
                    dest_cover = src_cover
                    replace_cover = False
            elif save_alternate_cover:
                src_cover = self.cover(src_id)
                if src_cover:
                    alternate_covers.append(src_cover)
            if not dest_mi.publisher:
                dest_mi.publisher = src_mi.publisher
            if not dest_mi.rating:
                dest_mi.rating = src_mi.rating
            if not dest_mi.series:
                dest_mi.series = src_mi.series
                dest_mi.series_index = src_mi.series_index
            if is_null_date(dest_mi.pubdate) and not is_null_date(src_mi.pubdate):
                dest_mi.pubdate = src_mi.pubdate

            src_identifiers = (src_mi.get_identifiers() or {}).copy()
            src_identifiers.update(merged_identifiers)
            merged_identifiers = src_identifiers.copy()

        if merged_identifiers:
            dest_mi.set_identifiers(merged_identifiers)
        self._set_metadata(dest_id, dest_mi, ignore_errors=False)

        if dest_cover and (not had_orig_cover or dest_cover is not orig_dest_cover):
            self._set_cover({dest_id: dest_cover})
        if alternate_covers:
            existing = {x[0] for x in self._list_extra_files(dest_id)}
            h, ext = os.path.splitext(COVER_FILE_NAME)
            template = f'{DATA_DIR_NAME}/{h}-{{:03d}}{ext}'
            for cdata in alternate_covers:
                for i in range(1, 1000):
                    q = template.format(i)
                    if q not in existing:
                        existing.add(q)
                        self._add_extra_files(dest_id, {q: BytesIO(cdata)}, replace=False, auto_rename=True)
                        break

        for key in self.field_metadata:  # loop through all defined fields
            fm = self.field_metadata[key]
            if not fm['is_custom']:
                continue
            dt = fm['datatype']
            label = fm['label']
            try:
                field = self.field_metadata.label_to_key(label)
            except ValueError:
                continue
            # Get orig_dest_comments before it gets changed
            if dt == 'comments':
                orig_dest_value = self._field_for(field, dest_id)

            for src_id in src_ids:
                dest_value = self._field_for(field, dest_id)
                src_value = self._field_for(field, src_id)
                if dt == 'comments' and src_value and src_value != orig_dest_value:
                    if not dest_value:
                        self._set_field(field, {dest_id: src_value})
                    else:
                        dest_value = str(dest_value) + '\n\n' + str(src_value)
                        self._set_field(field, {dest_id: dest_value})
                if dt in {'bool', 'int', 'float', 'rating', 'datetime'} and dest_value is None:
                    self._set_field(field, {dest_id: src_value})
                if dt == 'series' and not dest_value and src_value:
                    src_index = self._field_for(field + '_index', src_id)
                    self._set_field(field, {dest_id: src_value})
                    self._set_field(field + '_index', {dest_id: src_index})
                if (dt == 'enumeration' or (dt == 'text' and not fm['is_multiple'])) and not dest_value:
                    self._set_field(field, {dest_id: src_value})
                if dt == 'text' and fm['is_multiple'] and src_value:
                    if not dest_value:
                        dest_value = src_value
                    else:
                        # values of multiple text fields are tuples of strings
                        dest_value = list(cast('Iterable[str]', dest_value))
                        dest_value.extend(cast('Iterable[str]', src_value))
                    self._set_field(field, {dest_id: dest_value})

    _merge_book_metadata = merge_book_metadata

    @read_api
    def clone_for_readonly_access(self, dest_dir: str) -> str:
        return self.backend.clone_for_readonly_access(dest_dir)

    _clone_for_readonly_access = clone_for_readonly_access


def import_library(
    library_key: str, importer: Importer, library_path: str, progress: Callable[[str, int, int], object] | None = None, abort: Event | None = None
) -> Cache | None:
    from calibre.db.backend import DB

    metadata = importer.library_export(library_key)
    total = metadata.total
    poff = 0

    def report_progress(fname: str) -> None:
        nonlocal poff
        if progress is not None:
            progress(fname, poff, total)
            poff += 1

    report_progress('metadata.db')
    if abort is not None and abort.is_set():
        return
    importer.save_file(metadata.databases['metadata.db'], 'metadata.db for ' + library_path, os.path.join(library_path, 'metadata.db'))
    if 'full-text-search.db' in metadata.databases:
        if progress is not None:
            progress('full-text-search.db', 1, total)
        if abort is not None and abort.is_set():
            return
        poff += 1
        importer.save_file(
            metadata.databases['full-text-search.db'],
            'full-text-search.db for ' + library_path,
            os.path.join(library_path, 'full-text-search.db'),
        )
    if abort is not None and abort.is_set():
        return
    if 'notes.db' in metadata.databases:
        import zipfile

        notes_dir = os.path.join(library_path, NOTES_DIR_NAME)
        os.makedirs(notes_dir, exist_ok=True)
        with importer.start_file(metadata.databases['notes.db'], 'notes.db for ' + library_path) as stream:
            stream.check_hash = False
            with zipfile.ZipFile(stream) as zf:
                for zi in zf.infolist():
                    tpath = zf.extract(zi, notes_dir, None)
                    date_time = mktime(datetime(*zi.date_time, tzinfo=local_tz).timetuple())
                    os.utime(tpath, (date_time, date_time))
    if abort is not None and abort.is_set():
        return
    if importer.corrupted_files:
        raise ValueError('Corrupted files:\n' + '\n'.join(importer.corrupted_files))
    cache = Cache(DB(library_path, load_user_formatter_functions=False))
    cache.init()
    aborted = False
    with cache.write_lock:
        format_data, extra_files = metadata.format_data, metadata.extra_files
        for i, (book_id, fmt_key_map) in enumerate(format_data.items()):
            if abort is not None and abort.is_set():
                aborted = True
                break
            title = cache._field_for('title', book_id)
            if progress is not None:
                progress(title, i + poff, total)  # ty: ignore[invalid-argument-type]
            cache._update_path((book_id,), mark_as_dirtied=False)
            for fmt, fmtkey in fmt_key_map.items():
                if fmt == '.cover':
                    with importer.start_file(fmtkey, _('Cover for %s') % title) as stream:
                        path = cache._get_book_path(book_id)
                        cache.backend.set_cover(book_id, path, stream, no_processing=True)  # ty: ignore[invalid-argument-type]
                elif not is_safe_file_name('x.' + fmt):
                    print(f'Ignoring invalid format {fmt!r} for book {book_id} in the exported library', file=sys.stderr)
                else:
                    with importer.start_file(fmtkey, _('{0} format for {1}').format(fmt.upper(), title)) as stream:
                        size, fname = cache._do_add_format(book_id, fmt, stream, mtime=stream.mtime)  # ty: ignore[invalid-argument-type]
                        cache.fields['formats'].table.update_fmt(book_id, fmt, fname, size, cache.backend)
            for relpath, efkey in extra_files.get(book_id, {}).items():
                with importer.start_file(efkey, _('Extra file {0} for book {1}').format(relpath, title)) as stream:
                    path = cache._get_book_path(book_id)
                    cache.backend.add_extra_file(relpath, stream, path)  # ty: ignore[invalid-argument-type]
            cache.dump_metadata({book_id})
    if aborted:
        cache.close()
        return
    if importer.corrupted_files:
        raise ValueError('Corrupted files:\n' + '\n'.join(importer.corrupted_files))
    if progress is not None:
        progress(_('Completed'), total, total)
    return cache


# }}}
