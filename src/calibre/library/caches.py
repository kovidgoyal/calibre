#!/usr/bin/env python
# License: GPLv3 Copyright: 2010, Kovid Goyal <kovid@kovidgoyal.net>

import locale
import time
import traceback
from contextlib import suppress
from datetime import timedelta
from itertools import repeat
from threading import Thread
from typing import TYPE_CHECKING, Any, cast

from calibre import force_unicode, prints
from calibre.db.search import CONTAINS_MATCH, EQUALS_MATCH, REGEXP_MATCH, _match
from calibre.ebooks.metadata import author_to_author_sort, title_sort
from calibre.ebooks.metadata.opf2 import metadata_to_opf
from calibre.utils.config import prefs, tweaks
from calibre.utils.date import UNDEFINED_DATE, clean_date_for_sort, now, parse_date
from calibre.utils.icu import lower as icu_lower
from calibre.utils.localization import _, canonicalize_lang, get_udc, lang_map
from calibre.utils.search_query_parser import ParseException, SearchQueryParser
from polyglot.builtins import cmp

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
    from datetime import datetime
    from typing import SupportsIndex

    from calibre.library.database2 import LibraryDatabase2
    from calibre.library.field_metadata import FieldMetadata
    from calibre.library.prefs import DBPrefs
    from calibre.library.sqlite import SQLRow, SQLValue

    # ResultCache defines a method named set, so use an alias for the builtin
    type BookIds = set[int]


class MetadataBackup(Thread):  # {{{
    """
    Continuously backup changed metadata into OPF files
    in the book directory. This class runs in its own
    thread and makes sure that the actual file write happens in the
    GUI thread to prevent Windows' file locking from causing problems.
    """

    def __init__(self, db: LibraryDatabase2) -> None:
        Thread.__init__(self)
        self.daemon = True
        self.db = db
        self.keep_running = True
        from calibre.gui2 import FunctionDispatcher

        self.do_write = FunctionDispatcher(self.write)
        self.get_metadata_for_dump = FunctionDispatcher(db.get_metadata_for_dump)
        self.clear_dirtied = FunctionDispatcher(db.clear_dirtied)
        self.set_dirtied = FunctionDispatcher(db.dirtied)

    def stop(self) -> None:
        self.keep_running = False

    def break_cycles(self) -> None:
        # Break cycles so that this object doesn't hold references to db
        self.do_write = self.get_metadata_for_dump = self.clear_dirtied = self.set_dirtied = self.db = None

    def run(self) -> None:
        get_metadata_for_dump = self.get_metadata_for_dump
        assert get_metadata_for_dump is not None
        clear_dirtied = self.clear_dirtied
        assert clear_dirtied is not None
        do_write = self.do_write
        assert do_write is not None
        while self.keep_running:
            try:
                time.sleep(2)  # Limit to one book per two seconds
                db = self.db
                assert db is not None
                id_, sequence = db.get_a_dirtied_book()
                if id_ is None:
                    continue
                # print('writer thread', id_, sequence)
            except Exception:
                # Happens during interpreter shutdown
                break
            if not self.keep_running:
                break

            try:
                ans = get_metadata_for_dump(id_)
                assert ans is not None
                path, mi, sequence = ans
            except Exception:
                prints('Failed to get backup metadata for id:', id_, 'once')
                traceback.print_exc()
                time.sleep(2)
                try:
                    ans = get_metadata_for_dump(id_)
                    assert ans is not None
                    path, mi, sequence = ans
                except Exception:
                    prints('Failed to get backup metadata for id:', id_, 'again, giving up')
                    traceback.print_exc()
                    continue

            if mi is None:
                clear_dirtied(id_, sequence)
                continue
            if not self.keep_running:
                break

            # Give the GUI thread a chance to do something. Python threads don't
            # have priorities, so this thread would naturally keep the processor
            # until some scheduling event happens. The sleep makes such an event
            time.sleep(0.1)
            try:
                raw = metadata_to_opf(mi, default_lang='und')
            except Exception:
                prints('Failed to convert to opf for id:', id_)
                traceback.print_exc()
                continue

            if not self.keep_running:
                break

            time.sleep(0.1)  # Give the GUI thread a chance to do something
            try:
                do_write(path, raw)
            except Exception:
                prints('Failed to write backup metadata for id:', id_, 'once')
                time.sleep(2)
                try:
                    do_write(path, raw)
                except Exception:
                    prints('Failed to write backup metadata for id:', id_, 'again, giving up')
                    continue

            clear_dirtied(id_, sequence)
        self.break_cycles()

    def write(self, path: str, raw: bytes) -> None:
        with open(path, 'wb') as f:
            f.write(raw)


# }}}

# Global utility function for get_match here and in gui2/library.py
# This is a global for performance
pref_use_primary_find_in_search = False


def set_use_primary_find_in_search(toWhat: bool) -> None:
    global pref_use_primary_find_in_search
    pref_use_primary_find_in_search = toWhat


y, c, n, u = map(icu_lower, (_('yes'), _('checked'), _('no'), _('unchecked')))
yes_vals = {y, c, 'true'}
no_vals = {n, u, 'false'}
del y, c, n, u


def force_to_bool(val: object) -> object:
    if isinstance(val, (bytes, str)):
        if isinstance(val, bytes):
            val = force_unicode(val)
        try:
            val = icu_lower(val)
            if not val:
                val = None
            elif val in yes_vals:
                val = True
            elif val in no_vals:
                val = False
            else:
                val = bool(int(val))
        except Exception:
            val = None
    return val


class CacheRow(list):  # {{{
    def __init__(self, db: LibraryDatabase2, composites: dict[int, str], datetimes: Iterable[int], val: SQLRow, series_col: int, series_sort_col: int) -> None:
        from calibre.db.tables import c_parse

        self.db = db
        self._composites = composites
        for num in datetimes:
            val[num] = c_parse(val[num])  # ty: ignore[invalid-argument-type] -- c_parse copes with any value sqlite returns
            if val[num] is UNDEFINED_DATE:
                val[num] = None
        list.__init__(self, val)
        self._must_do = len(composites) > 0
        self._series_col = series_col
        self._series_sort_col = series_sort_col
        self._series_sort = None

    # The row holds heterogeneous database values whose types depend on the
    # column, so element access is necessarily dynamically typed
    def __getitem__(self, col: SupportsIndex | slice) -> Any:  # ruff: ignore[any-type]
        if self._must_do:
            is_comp = False
            if isinstance(col, slice):
                start = 0 if col.start is None else col.start
                step = 1 if col.stop is None else col.stop
                for c in range(start, col.stop, step):
                    if c in self._composites:
                        is_comp = True
                        break
            elif col in self._composites:
                is_comp = True
            if is_comp:
                id_ = list.__getitem__(self, 0)
                self._must_do = False
                mi = self.db.get_metadata(id_, index_is_id=True, get_user_categories=False)
                for c in self._composites:
                    self[c] = mi.get(self._composites[c])
        if col == self._series_sort_col and self._series_sort is None:
            if self[self._series_col]:
                self._series_sort = title_sort(self[self._series_col])
                self[self._series_sort_col] = self._series_sort
            else:
                self._series_sort = ''
                self[self._series_sort_col] = ''
        return list.__getitem__(self, col)

    def __getslice__(self, i: int, j: int) -> list[SQLValue]:
        return self.__getitem__(slice(i, j))

    def refresh_composites(self) -> None:
        for c in self._composites:
            self[c] = None
        self._must_do = True


# }}}


class ResultCache(SearchQueryParser):  # {{{
    """
    Stores sorted and filtered metadata in memory.
    """

    _data: list[CacheRow | None] | None
    _map: list[int]
    _map_filtered: list[int]
    marked_ids_dict: dict[int, str]

    def __init__(self, FIELD_MAP: dict[str | int, int], field_metadata: FieldMetadata, db_prefs: DBPrefs | None = None) -> None:
        self.FIELD_MAP = FIELD_MAP
        self.db_prefs = db_prefs
        self.composites: dict[int, str] = {}
        self.datetimes: set[int] = set()
        self.udc = get_udc()
        for key in field_metadata:
            dt = field_metadata[key]['datatype']
            if dt == 'composite':
                self.composites[field_metadata[key]['rec_index']] = key
            elif dt == 'datetime':
                self.datetimes.add(field_metadata[key]['rec_index'])
        self.series_col = field_metadata['series']['rec_index']
        self.series_sort_col = field_metadata['series_sort']['rec_index']
        self._data = []
        self._map = self._map_filtered = []
        self.first_sort = True
        self.search_restriction = self.base_restriction = ''
        self.base_restriction_name = self.search_restriction_name = ''
        self.search_restriction_book_count = 0
        self.marked_ids_dict = {}
        self.field_metadata = field_metadata
        self.all_search_locations = field_metadata.get_search_terms()
        SearchQueryParser.__init__(self, self.all_search_locations, optimize=True)
        self.build_date_relop_dict()
        self.build_numeric_relop_dict()
        # Do this here so the var get updated when a library changes
        global pref_use_primary_find_in_search
        pref_use_primary_find_in_search = prefs['use_primary_find_in_search']
        self._uuid_column_index = self.FIELD_MAP['uuid']
        self._uuid_map = {}

    def break_cycles(self) -> None:
        self._data = self.field_metadata = self.FIELD_MAP = self.numeric_search_relops = self.date_search_relops = self.db_prefs = self.all_search_locations = (
            None
        )
        self.sqp_change_locations([])

    def __getitem__(self, row: int) -> CacheRow | None:
        data = self._data
        assert data is not None
        return data[self._map_filtered[row]]

    def __len__(self) -> int:
        return len(self._map_filtered)

    def __iter__(self) -> Iterator[CacheRow | None]:
        data = self._data
        assert data is not None
        for id in self._map_filtered:
            yield data[id]

    def iterall(self) -> Iterator[CacheRow]:
        data = self._data
        assert data is not None
        for x in data:
            if x is not None:
                yield x

    def iterallids(self) -> Iterator[int]:
        field_map = self.FIELD_MAP
        assert field_map is not None
        idx = field_map['id']
        for x in self.iterall():
            yield x[idx]

    # Search functions {{{

    def universal_set(self) -> BookIds:
        data = self._data
        assert data is not None
        return {i[0] for i in data if i is not None}

    def change_search_locations(self, locations: list[str]) -> None:
        self.sqp_change_locations(locations)
        self.all_search_locations = locations

    def build_date_relop_dict(self) -> None:
        """
        Because the database dates have time in them, we can't use direct
        comparisons even when field_count == 3. The query has time = 0, but
        the database object has time == something. As such, a complete compare
        will almost never be correct.
        """

        def relop_eq(db: datetime, query: datetime, field_count: int) -> bool:
            if db.tzinfo != query.tzinfo:
                db = db.astimezone(tz=query.tzinfo)
            if db.year == query.year:
                if field_count == 1:
                    return True
                if db.month == query.month:
                    if field_count == 2:
                        return True
                    return db.day == query.day
            return False

        def relop_gt(db: datetime, query: datetime, field_count: int) -> bool:
            if db.tzinfo != query.tzinfo:
                db = db.astimezone(tz=query.tzinfo)
            if db.year > query.year:
                return True
            if field_count > 1 and db.year == query.year:
                if db.month > query.month:
                    return True
                return field_count == 3 and db.month == query.month and db.day > query.day
            return False

        def relop_lt(db: datetime, query: datetime, field_count: int) -> bool:
            if db.tzinfo != query.tzinfo:
                db = db.astimezone(tz=query.tzinfo)
            if db.year < query.year:
                return True
            if field_count > 1 and db.year == query.year:
                if db.month < query.month:
                    return True
                return field_count == 3 and db.month == query.month and db.day < query.day
            return False

        def relop_ne(db: datetime, query: datetime, field_count: int) -> bool:
            if db.tzinfo != query.tzinfo:
                db = db.astimezone(tz=query.tzinfo)
            return not relop_eq(db, query, field_count)

        def relop_ge(db: datetime, query: datetime, field_count: int) -> bool:
            if db.tzinfo != query.tzinfo:
                db = db.astimezone(tz=query.tzinfo)
            return not relop_lt(db, query, field_count)

        def relop_le(db: datetime, query: datetime, field_count: int) -> bool:
            if db.tzinfo != query.tzinfo:
                db = db.astimezone(tz=query.tzinfo)
            return not relop_gt(db, query, field_count)

        self.date_search_relops = {
            '=': (1, relop_eq),
            '>': (1, relop_gt),
            '<': (1, relop_lt),
            '!=': (2, relop_ne),
            '>=': (2, relop_ge),
            '<=': (2, relop_le),
        }

    local_today = ('_today', icu_lower(_('today')))
    local_yesterday = ('_yesterday', icu_lower(_('yesterday')))
    local_thismonth = ('_thismonth', icu_lower(_('thismonth')))
    local_daysago = icu_lower(_('daysago'))
    local_daysago_len = len(local_daysago)
    untrans_daysago = '_daysago'
    untrans_daysago_len = len('_daysago')

    def get_dates_matches(self, location: str, query: str, candidates: Iterable[int]) -> BookIds:
        matches = set()
        if len(query) < 2:
            return matches

        if location == 'date':
            location = 'timestamp'
        field_metadata = self.field_metadata
        assert field_metadata is not None
        data = self._data
        assert data is not None
        loc = field_metadata[location]['rec_index']

        if query == 'false':
            for id_ in candidates:
                item = data[id_]
                if item is None:
                    continue
                v = item[loc]
                if isinstance(v, (bytes, str)):
                    v = parse_date(v)
                if v is None or v <= UNDEFINED_DATE:
                    matches.add(item[0])
            return matches
        if query == 'true':
            for id_ in candidates:
                item = data[id_]
                if item is None:
                    continue
                v = item[loc]
                if isinstance(v, (bytes, str)):
                    v = parse_date(v)
                if v is not None and v > UNDEFINED_DATE:
                    matches.add(item[0])
            return matches

        relop = None
        date_relops = self.date_search_relops
        assert date_relops is not None
        for k in date_relops.keys():
            if query.startswith(k):
                p, relop = date_relops[k]
                query = query[p:]
        if relop is None:
            p, relop = date_relops['=']

        if query in self.local_today:
            qd = now()
            field_count = 3
        elif query in self.local_yesterday:
            qd = now() - timedelta(1)
            field_count = 3
        elif query in self.local_thismonth:
            qd = now()
            field_count = 2
        elif query.endswith((self.local_daysago, self.untrans_daysago)):
            num = query[0 : -(self.untrans_daysago_len if query.endswith(self.untrans_daysago) else self.local_daysago_len)]
            try:
                qd = now() - timedelta(int(num))
            except Exception:
                raise ParseException(_('Number conversion error: {0}').format(num))
            field_count = 3
        else:
            try:
                qd = parse_date(query, as_utc=False)
            except Exception:
                raise ParseException(_('Date conversion error: {0}').format(query))
            if '-' in query:
                field_count = query.count('-') + 1
            else:
                field_count = query.count('/') + 1
        for id_ in candidates:
            item = data[id_]
            if item is None or item[loc] is None:
                continue
            v = item[loc]
            if isinstance(v, (bytes, str)):
                v = parse_date(v, as_utc=False)
            if relop(v, qd, field_count):
                matches.add(item[0])
        return matches

    def build_numeric_relop_dict(self) -> None:
        self.numeric_search_relops = {
            '=': (1, lambda r, q: r == q),
            '>': (1, lambda r, q: r is not None and r > q),
            '<': (1, lambda r, q: r is not None and r < q),
            '!=': (2, lambda r, q: r != q),
            '>=': (2, lambda r, q: r is not None and r >= q),
            '<=': (2, lambda r, q: r is not None and r <= q),
        }

    def get_numeric_matches(self, location: str, query: str, candidates: Iterable[int], val_func: Callable[[CacheRow], SQLValue] | None = None) -> BookIds:
        matches = set()
        if len(query) == 0:
            return matches

        field_metadata = self.field_metadata
        assert field_metadata is not None
        data = self._data
        assert data is not None
        if val_func is None:
            loc = field_metadata[location]['rec_index']

            def val_func(item: CacheRow, loc: int = loc) -> SQLValue:
                return item[loc]

        q = ''
        cast = adjust = lambda x: x
        dt = field_metadata[location]['datatype']

        if query == 'false':
            if dt == 'rating' or location == 'cover':

                def relop(x: object, y: object) -> bool:
                    return not bool(x)

            else:

                def relop(x: object, y: object) -> bool:
                    return x is None

        elif query == 'true':
            if dt == 'rating' or location == 'cover':

                def relop(x: object, y: object) -> bool:
                    return bool(x)

            else:

                def relop(x: object, y: object) -> bool:
                    return x is not None

        else:
            relop = None
            numeric_relops = self.numeric_search_relops
            assert numeric_relops is not None
            for k in numeric_relops.keys():
                if query.startswith(k):
                    p, relop = numeric_relops[k]
                    query = query[p:]
            if relop is None:
                p, relop = numeric_relops['=']

            if dt == 'int':

                def cast(x: str | float) -> int:
                    return int(x)

            elif dt == 'rating':

                def cast(x: str | float | None) -> int:
                    return 0 if x is None else int(x)

                def adjust(x: float) -> float:
                    return x // 2

            elif dt in ('float', 'composite'):

                def cast(x: str | float) -> float:
                    return float(x)

            else:  # count operation

                def cast(x: str | float) -> int:
                    return int(x)

            if len(query) > 1:
                mult = query[-1:].lower()
                mult = {'k': 1024.0, 'm': 1024.0**2, 'g': 1024.0**3}.get(mult, 1.0)
                if mult != 1.0:
                    query = query[:-1]
            else:
                mult = 1.0
            try:
                q = cast(query) * mult
            except Exception:
                raise ParseException(_('Non-numeric value in query: {0}').format(query))

        for id_ in candidates:
            item = data[id_]
            if item is None:
                continue
            try:
                v = cast(val_func(item))  # ty: ignore[invalid-argument-type] -- conversion failures are handled by the except below
            except Exception:
                v = None
            if v:
                v = adjust(v)
            if relop(v, q):
                matches.add(item[0])
        return matches

    def get_user_category_matches(self, location: str, query: str, candidates: BookIds) -> BookIds:
        matches = set()
        if self.db_prefs is None or len(query) < 2:
            return matches
        user_cats = self.db_prefs.get('user_categories', [])
        c = set(candidates)

        if query.startswith('.'):
            check_subcats = True
            query = query[1:]
        else:
            check_subcats = False

        for key in user_cats:
            if key == location or (check_subcats and key.startswith(location + '.')):
                for item, category, ign in user_cats[key]:
                    s = self.get_matches(category, '=' + item, candidates=c)
                    c -= s
                    matches |= s
        if query == 'false':
            return candidates - matches
        return matches

    def get_keypair_matches(self, location: str, query: str, candidates: Iterable[int]) -> BookIds:
        matches = set()
        if query.find(':') >= 0:
            q = [q.strip() for q in query.split(':')]
            if len(q) != 2:
                raise ParseException(_('Invalid query format for colon-separated search: {0}').format(query))
            keyq, valq = q
            keyq_mkind, keyq = self._matchkind(keyq)
            valq_mkind, valq = self._matchkind(valq)
        else:
            keyq = keyq_mkind = ''
            valq_mkind, valq = self._matchkind(query)

        field_metadata = self.field_metadata
        assert field_metadata is not None
        data = self._data
        assert data is not None
        loc = field_metadata[location]['rec_index']
        split_char = field_metadata[location]['is_multiple'].get('cache_to_list', ',')
        for id_ in candidates:
            item = data[id_]
            if item is None:
                continue

            if item[loc] is None:
                if valq == 'false':
                    matches.add(id_)
                continue

            add_if_nothing_matches = valq == 'false'
            pairs = [p.strip() for p in item[loc].split(split_char)]
            for pair in pairs:
                parts = pair.split(':')
                if len(parts) != 2:
                    continue
                k = parts[:1]
                v = parts[1:]
                if keyq and not _match(keyq, k, keyq_mkind, use_primary_find_in_search=pref_use_primary_find_in_search):  # ty: ignore[invalid-argument-type]
                    continue
                if valq:
                    if valq == 'true':
                        if not v:
                            continue
                    elif valq == 'false':
                        if v:
                            add_if_nothing_matches = False
                            continue
                    elif not _match(valq, v, valq_mkind, use_primary_find_in_search=pref_use_primary_find_in_search):
                        continue
                matches.add(id_)

            if add_if_nothing_matches:
                matches.add(id_)
        return matches

    def _matchkind(self, query: str) -> tuple[int, str]:
        matchkind = CONTAINS_MATCH
        if len(query) > 1:
            if query.startswith('\\'):
                query = query[1:]
            elif query.startswith('='):
                matchkind = EQUALS_MATCH
                query = query[1:]
            elif query.startswith('~'):
                matchkind = REGEXP_MATCH
                query = query[1:]

        if matchkind != REGEXP_MATCH:
            # leave case in regexps because it can be significant e.g. \S \W \D
            query = icu_lower(query)
        return matchkind, query

    local_no = icu_lower(_('no'))
    local_yes = icu_lower(_('yes'))
    local_unchecked = icu_lower(_('unchecked'))
    local_checked = icu_lower(_('checked'))
    local_empty = icu_lower(_('empty'))
    local_blank = icu_lower(_('blank'))
    local_bool_values = (
        local_no,
        local_unchecked,
        '_no',
        'false',
        local_yes,
        local_checked,
        '_yes',
        'true',
        local_empty,
        local_blank,
        '_empty',
    )

    def get_bool_matches(self, location: str, query: str, candidates: Iterable[int]) -> BookIds:
        db_prefs = self.db_prefs
        assert db_prefs is not None
        field_metadata = self.field_metadata
        assert field_metadata is not None
        data = self._data
        assert data is not None
        bools_are_tristate = db_prefs.get('bools_are_tristate')
        loc = field_metadata[location]['rec_index']
        matches = set()
        query = icu_lower(query)
        if query not in self.local_bool_values:
            raise ParseException(_('Invalid boolean query "{0}"').format(query))
        for id_ in candidates:
            item = data[id_]
            if item is None:
                continue

            val = force_to_bool(item[loc])
            if not bools_are_tristate:
                if val is None or not val:  # item is None or set to false
                    if query in (self.local_no, self.local_unchecked, '_no', 'false'):
                        matches.add(item[0])
                elif query in (self.local_yes, self.local_checked, '_yes', 'true'):
                    matches.add(item[0])
            elif val is None:
                if query in (self.local_empty, self.local_blank, '_empty', 'false'):
                    matches.add(item[0])
            elif not val:  # is not None and false
                if query in (self.local_no, self.local_unchecked, '_no', 'true'):
                    matches.add(item[0])
            elif query in (self.local_yes, self.local_checked, '_yes', 'true'):
                matches.add(item[0])
        return matches

    def get_matches(self, location: str, query: str, candidates: BookIds | None = None, allow_recursion: bool = True) -> BookIds:
        # If candidates is not None, it must not be modified. Changing its
        # value will break query optimization in the search parser
        all_search_locations = self.all_search_locations
        assert all_search_locations is not None
        matches = set()
        if candidates is None:
            candidates = self.universal_set()
        if len(candidates) == 0:
            return matches
        if location not in all_search_locations:
            return matches

        if (
            len(location) > 2
            and location.startswith('@')
            and self.db_prefs is not None
            and location[1:] in cast('dict[str, list[str]]', self.db_prefs['grouped_search_terms'])
        ):
            location = location[1:]

        if query and query.strip():
            # get metadata key associated with the search term. Eliminates
            # dealing with plurals and other aliases
            original_location = location
            field_metadata = self.field_metadata
            assert field_metadata is not None
            field_key = field_metadata.search_term_to_field_key(icu_lower(location.strip()))
            # grouped search terms
            if isinstance(field_key, list):
                if allow_recursion:
                    if query.lower() == 'false':
                        invert = True
                        query = 'true'
                    else:
                        invert = False
                    for loc in field_key:
                        c = candidates.copy()
                        m = self.get_matches(loc, query, candidates=c, allow_recursion=False)
                        matches |= m
                        c -= m
                        if len(c) == 0:
                            break
                    if invert:
                        matches = self.universal_set() - matches
                    return matches
                raise ParseException(_('Recursive query group detected: {0}').format(query))
            location = field_key

            # apply the limit if appropriate
            if location == 'all' and prefs['limit_search_columns'] and prefs['limit_search_columns_to']:
                terms = set()
                for l in prefs['limit_search_columns_to']:
                    l = icu_lower(l.strip())
                    if l and l != 'all' and l in all_search_locations:
                        terms.add(l)
                if terms:
                    c = candidates.copy()
                    for l in terms:
                        try:
                            m = self.get_matches(l, query, candidates=c, allow_recursion=allow_recursion)
                            matches |= m
                            c -= m
                            if len(c) == 0:
                                break
                        except Exception:
                            pass
                    return matches

            if location in field_metadata:
                fm = field_metadata[location]
                # take care of dates special case
                if fm['datatype'] == 'datetime' or (fm['datatype'] == 'composite' and fm['display'].get('composite_sort', '') == 'date'):
                    return self.get_dates_matches(location, query.lower(), candidates)

                # take care of numbers special case
                if fm['datatype'] in ('rating', 'int', 'float') or (fm['datatype'] == 'composite' and fm['display'].get('composite_sort', '') == 'number'):
                    return self.get_numeric_matches(location, query.lower(), candidates)

                if fm['datatype'] == 'bool':
                    return self.get_bool_matches(location, query, candidates)

                # take care of the 'count' operator for is_multiples
                if fm['is_multiple'] and len(query) > 1 and query.startswith('#') and query[1:2] in '=<>!':

                    def vf(item: CacheRow, loc: int = fm['rec_index'], ms: str = fm['is_multiple']['cache_to_list']) -> int:
                        return len(item[loc].split(ms)) if item[loc] is not None else 0

                    return self.get_numeric_matches(location, query[1:], candidates, val_func=vf)

                # special case: colon-separated fields such as identifiers. isbn
                # is a special case within the case
                if fm.get('is_csp', False):
                    if location == 'identifiers' and original_location == 'isbn':
                        return self.get_keypair_matches('identifiers', '=isbn:' + query, candidates)
                    return self.get_keypair_matches(location, query, candidates)

            # check for user categories
            if len(location) >= 2 and location.startswith('@'):
                return self.get_user_category_matches(location[1:], query.lower(), candidates)
            # everything else, or 'all' matches
            matchkind, query = self._matchkind(query)

            if not isinstance(query, str):
                query = query.decode('utf-8')

            field_map = self.FIELD_MAP
            assert field_map is not None
            data = self._data
            assert data is not None
            db_col = {}
            exclude_fields = []  # fields to not check when matching against text.
            col_datatype = []
            is_multiple_cols = {}
            for x in range(len(field_map)):
                col_datatype.append('')
            for x in field_metadata:
                if x.startswith('@'):
                    continue
                if len(field_metadata[x]['search_terms']):
                    db_col[x] = field_metadata[x]['rec_index']
                    if field_metadata[x]['datatype'] not in ['composite', 'text', 'comments', 'series', 'enumeration']:
                        exclude_fields.append(db_col[x])
                    col_datatype[db_col[x]] = field_metadata[x]['datatype']
                    is_multiple_cols[db_col[x]] = field_metadata[x]['is_multiple'].get('cache_to_list', None)

            try:
                rating_query = int(query) * 2
            except Exception:
                rating_query = None

            location_names = [location] if location != 'all' else list(db_col.keys())
            field_indices = [db_col[loc] for loc in location_names]

            current_candidates = candidates.copy()
            for loc in field_indices:
                if loc == db_col['authors']:
                    # DB stores authors with commas changed to bars, so change query
                    if matchkind == REGEXP_MATCH:
                        q = query.replace(',', r'\|')
                    else:
                        q = query.replace(',', '|')
                elif loc == db_col['languages']:
                    q = canonicalize_lang(query)
                    if q is None:
                        lm = lang_map()
                        rm = {v.lower(): k for k, v in lm.items()}
                        q = rm.get(query, query)
                else:
                    q = query

                for id_ in current_candidates:
                    item = data[id_]
                    if item is None:
                        continue

                    if not item[loc]:
                        if q == 'false' and matchkind == CONTAINS_MATCH:
                            matches.add(item[0])
                        continue  # item is empty. No possible matches below
                    if q == 'false' and matchkind == CONTAINS_MATCH:
                        # Field has something in it, so a false query does not match
                        continue

                    if q == 'true' and matchkind == CONTAINS_MATCH:
                        if isinstance(item[loc], (str, bytes)):
                            if item[loc].strip() == '':
                                continue
                        matches.add(item[0])
                        continue

                    if col_datatype[loc] == 'rating':  # get here if 'all' query
                        if rating_query and rating_query == int(item[loc]):
                            matches.add(item[0])
                        continue

                    try:  # a conversion below might fail
                        # relationals are not supported in 'all' queries
                        if col_datatype[loc] == 'float':
                            if float(query) == item[loc]:
                                matches.add(item[0])
                            continue
                        if col_datatype[loc] == 'int':
                            if int(query) == item[loc]:
                                matches.add(item[0])
                            continue
                    except Exception:
                        # A conversion threw an exception. Because of the type,
                        # no further match is possible
                        continue

                    if loc not in exclude_fields:  # time for text matching
                        if is_multiple_cols[loc] is not None:
                            vals = [v.strip() for v in item[loc].split(is_multiple_cols[loc])]
                        else:
                            vals = [item[loc]]  # make into list to make _match happy
                        if _match(q, vals, matchkind, use_primary_find_in_search=pref_use_primary_find_in_search):
                            matches.add(item[0])
                            continue
                current_candidates -= matches
        return matches

    def search(self, query: str, return_matches: bool = False, sort_results: bool = True) -> list[int] | None:
        ans = self.search_getting_ids(query, self.search_restriction, set_restriction_count=True, sort_results=sort_results)
        if return_matches:
            return ans
        self._map_filtered = ans

    def _build_restriction_string(self, restriction: str) -> str:
        if self.base_restriction:
            if restriction:
                return f'({self.base_restriction}) and ({restriction})'
            else:
                return self.base_restriction
        else:
            return restriction

    def search_getting_ids(
        self,
        query: str,
        search_restriction: str,
        set_restriction_count: bool = False,
        use_virtual_library: bool = True,
        sort_results: bool = True,
        allow_templates: bool = True,
    ) -> list[int]:
        if use_virtual_library:
            search_restriction = self._build_restriction_string(search_restriction)
        q = ''
        if not query or not query.strip():
            q = search_restriction
        else:
            q = query
            if search_restriction:
                q = f'({search_restriction}) and ({query})'
        if not q:
            if set_restriction_count:
                self.search_restriction_book_count = len(self._map)
            return list(self._map)
        matches = self.parse(q)
        data = self._data
        assert data is not None
        tmap = list(repeat(False, len(data)))
        for x in matches:
            tmap[x] = True
        rv = [x for x in self._map if tmap[x]]
        if set_restriction_count and q == search_restriction:
            self.search_restriction_book_count = len(rv)
        return rv

    def get_search_restriction(self) -> str:
        return self.search_restriction

    def set_search_restriction(self, s: str) -> None:
        self.search_restriction = s

    def get_base_restriction(self) -> str:
        return self.base_restriction

    def set_base_restriction(self, s: str) -> None:
        self.base_restriction = s

    def get_base_restriction_name(self) -> str:
        return self.base_restriction_name

    def set_base_restriction_name(self, s: str) -> None:
        self.base_restriction_name = s

    def get_search_restriction_name(self) -> str:
        return self.search_restriction_name

    def set_search_restriction_name(self, s: str) -> None:
        self.search_restriction_name = s

    def search_restriction_applied(self) -> bool:
        return bool(self.search_restriction) or bool(self.base_restriction)

    def get_search_restriction_book_count(self) -> int:
        return self.search_restriction_book_count

    def set_marked_ids(self, id_dict: Mapping[int, object] | Iterable[int]) -> None:
        '''
        ids in id_dict are "marked". They can be searched for by
        using the search term ``marked:true`` or ``marked:value``.
        Pass in an empty dictionary or set to clear marked ids.

        :param id_dict: Either a dictionary mapping ids to values or a set
        of ids. If a mapping is provided, then the search can be used to search
        for particular values: ``marked:value``
        '''
        if not hasattr(id_dict, 'items'):
            # Simple list. Make it a dict of string 'true'
            self.marked_ids_dict = dict.fromkeys(id_dict, 'true')
        else:
            # Ensure that all the items in the dict are text
            id_map = cast('Mapping[int, object]', id_dict)
            self.marked_ids_dict = dict(zip(iter(id_map), map(str, id_map.values())))

        # Set the values in the cache
        field_map = self.FIELD_MAP
        assert field_map is not None
        data = self._data
        assert data is not None
        marked_col = field_map['marked']
        in_tag_browser_col = field_map['in_tag_browser']
        for r in self.iterall():
            r[marked_col] = r[in_tag_browser_col] = None

        for id_, val in self.marked_ids_dict.items():
            with suppress(Exception):
                cast('CacheRow', data[id_])[marked_col] = val

    def get_marked(self, idx: int, index_is_id: bool = True, default_value: str | None = None) -> str | None:
        id_ = idx if index_is_id else cast('CacheRow', self[idx])[0]
        return self.marked_ids_dict.get(id_, default_value)

    # }}}

    def remove(self, id: int) -> None:
        data = self._data
        assert data is not None
        try:
            self._uuid_map.pop(cast('CacheRow', data[id])[self._uuid_column_index], None)
        except IndexError, TypeError:
            pass  # id is out of bounds -- no uuid in the map to remove
        try:
            data[id] = None
        except IndexError:
            pass  # id is out of bounds, no point setting it to None anyway
        try:
            self._map.remove(id)
        except ValueError:
            pass
        try:
            self._map_filtered.remove(id)
        except ValueError:
            pass

    def set(self, row: int, col: int, val: object, row_is_id: bool = False) -> None:
        data = self._data
        assert data is not None
        id = row if row_is_id else self._map_filtered[row]
        d = cast('CacheRow', data[id])
        if col == self._uuid_column_index:
            self._uuid_map.pop(d[col], None)
        d[col] = val
        if col == self._uuid_column_index:
            self._uuid_map[val] = id
        d.refresh_composites()

    def get(self, row: int, col: int, row_is_id: bool = False) -> object:
        data = self._data
        assert data is not None
        id = row if row_is_id else self._map_filtered[row]
        return cast('CacheRow', data[id])[col]

    def index(self, id: int, cache: bool = False) -> int:
        x = self._map if cache else self._map_filtered
        return x.index(id)

    def row(self, id: int) -> int:
        return self.index(id)

    def has_id(self, id: int) -> bool:
        data = self._data
        assert data is not None
        try:
            return data[id] is not None
        except IndexError:
            pass
        return False

    def refresh_ids(self, db: LibraryDatabase2, ids: Iterable[int]) -> list[int] | None:
        """
        Refresh the data in the cache for books identified by ids.
        Returns a list of affected rows or None if the rows are filtered.
        """
        data = self._data
        assert data is not None
        for id in ids:
            try:
                cr = data[id] = CacheRow(
                    db,
                    self.composites,
                    self.datetimes,
                    db.conn.get('SELECT * from meta2 WHERE id=?', (id,))[0],
                    self.series_col,
                    self.series_sort_col,
                )
                cr.append(db.book_on_device_string(id))
                cr.append(self.marked_ids_dict.get(id, None))
                cr.append(None)
                self._uuid_map[cr[self._uuid_column_index]] = id
            except IndexError:
                return None
        try:
            return list(map(self.row, ids))
        except ValueError:
            pass
        return None

    def books_added(self, ids: Sequence[int], db: LibraryDatabase2) -> None:
        if not ids:
            return
        _data = self._data
        assert _data is not None
        _data.extend(repeat(None, max(ids) - len(_data) + 2))
        for id in ids:
            cr = _data[id] = CacheRow(
                db,
                self.composites,
                self.datetimes,
                db.conn.get('SELECT * from meta2 WHERE id=?', (id,))[0],
                self.series_col,
                self.series_sort_col,
            )
            cr.append(db.book_on_device_string(id))
            cr.append(self.marked_ids_dict.get(id, None))
            cr.append(None)  # Series sort column
            self._uuid_map[cr[self._uuid_column_index]] = id
        self._map[0:0] = ids
        self._map_filtered[0:0] = ids

    def books_deleted(self, ids: Iterable[int]) -> None:
        for id in ids:
            self.remove(id)

    def count(self) -> int:
        return len(self._map)

    def refresh_ondevice(self, db: LibraryDatabase2) -> None:
        field_map = self.FIELD_MAP
        assert field_map is not None
        data = self._data
        assert data is not None
        ondevice_col = field_map['ondevice']
        for item in data:
            if item is not None:
                item[ondevice_col] = db.book_on_device_string(item[0])
                item.refresh_composites()

    def refresh(self, db: LibraryDatabase2, field: str | None = None, ascending: bool = True) -> None:
        # reinitialize the template cache in case a composite column has changed
        db.initialize_template_cache()

        temp = db.conn.get('SELECT * FROM meta2')
        self._data = list(repeat(None, cast('int', temp[-1][0]) + 2)) if temp else []
        for r in temp:
            book_id = cast('int', r[0])
            cr = self._data[book_id] = CacheRow(db, self.composites, self.datetimes, r, self.series_col, self.series_sort_col)
            self._uuid_map[cr[self._uuid_column_index]] = book_id

        for item in self._data:
            if item is not None:
                item.append(db.book_on_device_string(item[0]))
                # Temp mark and series_sort columns
                item.extend((None, None, None))

        field_map = self.FIELD_MAP
        assert field_map is not None
        marked_col = field_map['marked']
        for id_, val in self.marked_ids_dict.items():
            try:
                cast('CacheRow', self._data[id_])[marked_col] = val
            except Exception:
                pass

        in_tag_browser_col = field_map['in_tag_browser']
        for r in self.iterall():
            r[in_tag_browser_col] = None

        self._map = [i[0] for i in self._data if i is not None]
        if field is not None:
            self.sort(field, ascending)
        self._map_filtered = list(self._map)
        if self.search_restriction or self.base_restriction:
            self.search('', return_matches=False)

    # Sorting functions {{{

    def sanitize_sort_field_name(self, field: str) -> str | list[str]:
        field_meta = self.field_metadata
        assert field_meta is not None
        key = field_meta.search_term_to_field_key(field.lower().strip())
        # translate some fields to their hidden equivalent
        if key == 'title':
            key = 'sort'
        elif key == 'authors':
            key = 'author_sort'
        return key

    def sort(self, field: str, ascending: bool, subsort: bool = False) -> None:
        self.multisort([(field, ascending)])

    def multisort(self, fields: Iterable[tuple[str, bool]] | None = None, subsort: bool = False, only_ids: list[int] | None = None) -> None:
        """
        fields is a list of 2-tuple, each tuple is of the form
        (field_name, is_ascending)

        If only_ids is a list of ids, this function will sort that list instead
        of the internal mapping of ids.
        """
        if fields is None:
            fields = []
        sanitized_fields = [(self.sanitize_sort_field_name(x), bool(y)) for x, y in fields]
        field_meta = self.field_metadata
        assert field_meta is not None
        keys = field_meta.sortable_field_keys()
        # keys contains only str, so this also filters out grouped search terms (lists)
        sort_fields = [(k, y) for k, y in sanitized_fields if isinstance(k, str) and k in keys]
        if subsort and 'sort' not in [x[0] for x in sort_fields]:
            sort_fields += [('sort', True)]
        if not sort_fields:
            sort_fields = [('timestamp', False)]

        data = self._data
        assert data is not None
        keyg = SortKeyGenerator(sort_fields, field_meta, data, self.db_prefs)
        if only_ids is None:
            self._map.sort(key=keyg)

            tmap = list(repeat(False, len(data)))
            for x in self._map_filtered:
                tmap[x] = True
            self._map_filtered = [x for x in self._map if tmap[x]]
        else:
            only_ids.sort(key=keyg)


class SortKey:
    def __init__(self, orders: Sequence[int], values: Sequence[object]) -> None:
        self.orders, self.values = orders, values

    def compare_to_other(self, other: SortKey) -> int:
        for i, ascending in enumerate(self.orders):
            ans = cmp(self.values[i], other.values[i])
            if ans != 0:
                return ans * ascending
        return 0

    def __eq__(self, other: object) -> bool:
        return self.compare_to_other(cast('SortKey', other)) == 0

    def __ne__(self, other: object) -> bool:
        return self.compare_to_other(cast('SortKey', other)) != 0

    def __lt__(self, other: SortKey) -> bool:
        return self.compare_to_other(other) < 0

    def __le__(self, other: SortKey) -> bool:
        return self.compare_to_other(other) <= 0

    def __gt__(self, other: SortKey) -> bool:
        return self.compare_to_other(other) > 0

    def __ge__(self, other: SortKey) -> bool:
        return self.compare_to_other(other) >= 0


class SortKeyGenerator:
    def __init__(self, fields: Sequence[tuple[str, bool]], field_metadata: FieldMetadata, data: list[CacheRow | None], db_prefs: DBPrefs | None) -> None:
        from calibre.utils.icu import sort_key

        self.field_metadata = field_metadata
        self.db_prefs = db_prefs
        self.orders = [1 if x[1] else -1 for x in fields]
        self.entries = [(x[0], field_metadata[x[0]]) for x in fields]
        self.library_order = tweaks['title_series_sorting'] == 'library_order'
        self.data = data
        self.string_sort_key = sort_key
        self.lang_idx = field_metadata['languages']['rec_index']

    def __call__(self, record: int) -> SortKey:
        values = tuple(self.itervals(cast('CacheRow', self.data[record])))
        return SortKey(self.orders, values)

    def itervals(self, record: CacheRow) -> Iterator[object]:
        for name, fm in self.entries:
            dt = fm['datatype']
            val = record[fm['rec_index']]
            if dt == 'composite':
                sb = fm['display'].get('composite_sort', 'text')
                if sb == 'date':
                    try:
                        val = parse_date(val)
                    except Exception:
                        val = UNDEFINED_DATE
                    dt = 'datetime'
                elif sb == 'number':
                    try:
                        p = 1
                        for i, candidate in enumerate(('B', 'KB', 'MB', 'GB', 'TB', 'PB', 'EB')):
                            if val.endswith(candidate):
                                p = 1024 ** (i)
                                val = val[: -len(candidate)].strip()
                                break
                        val = locale.atof(val) * p
                    except Exception:
                        val = 0.0
                    dt = 'float'
                elif sb == 'bool':
                    val = force_to_bool(val)
                    dt = 'bool'

            if dt == 'datetime':
                if val is None:
                    val = UNDEFINED_DATE
                if tweaks['sort_dates_using_visible_fields']:
                    format = None
                    if name == 'timestamp':
                        format = tweaks['gui_timestamp_display_format']
                    elif name == 'pubdate':
                        format = tweaks['gui_pubdate_display_format']
                    elif name == 'last_modified':
                        format = tweaks['gui_last_modified_display_format']
                    elif fm['is_custom']:
                        format = fm['display'].get('date_format', None)
                    val = clean_date_for_sort(val, format)  # ty: ignore[invalid-argument-type]
            elif dt == 'series':
                if val is None:
                    val = ('', 1)
                else:
                    if self.library_order:
                        try:
                            lang = record[self.lang_idx].partition(',')[0]
                        except AttributeError, ValueError, KeyError, IndexError, TypeError:
                            lang = None
                        val = title_sort(cast('str', val), order='library_order', lang=lang)  # series names are str
                    sidx_fm = self.field_metadata[name + '_index']
                    sidx = record[sidx_fm['rec_index']]
                    val = (self.string_sort_key(val), sidx)

            elif dt in ('text', 'comments', 'composite', 'enumeration'):
                if val:
                    if fm['is_multiple'] and isinstance(val, str):
                        jv = fm['is_multiple']['list_to_ui']
                        sv = fm['is_multiple']['cache_to_list']
                        if '&' in jv:
                            val = jv.join([author_to_author_sort(v) for v in val.split(sv)])
                        else:
                            val = jv.join(sorted(val.split(sv), key=self.string_sort_key))
                val = self.string_sort_key(val)

            elif dt == 'bool':
                db_prefs = self.db_prefs
                if db_prefs is None or not db_prefs.get('bools_are_tristate'):
                    val = {True: 1, False: 2, None: 2}.get(val, 2)
                else:
                    val = {True: 1, False: 2, None: 3}.get(val, 3)

            yield val

    # }}}


# }}}
