#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import sys
from collections import Counter, defaultdict
from functools import partial
from threading import Lock
from typing import TYPE_CHECKING, cast

from calibre.db.tables import MANY_MANY, MANY_ONE, ONE_ONE, null
from calibre.db.utils import atof, current_day, force_to_bool
from calibre.db.write import Writer
from calibre.ebooks.metadata import author_to_author_sort, rating_to_stars, title_sort
from calibre.utils.config_base import tweaks
from calibre.utils.date import UNDEFINED_DATE, clean_date_for_sort, parse_date
from calibre.utils.formatter import TEMPLATE_ERROR
from calibre.utils.icu import sort_key
from calibre.utils.localization import _, calibre_langcode_to_name

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
    from datetime import datetime

    from calibre.db.backend import DB
    from calibre.db.cache import Cache
    from calibre.db.categories import Tag
    from calibre.db.legacy import LibraryDatabase
    from calibre.db.tables import AuthorsTable, FieldMetadataEntry, FormatsTable, IdentifiersTable, ManyToManyTable, ManyToOneTable, OneToOneTable, Table
    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.utils.formatter import Funcs, TemplateCache, TemplateFormatter

rendering_composite_name = '__rendering_composite__'


def bool_sort_key(bools_are_tristate: bool) -> Callable[[bool | None], int]:
    return (lambda x: {True: 1, False: 2, None: 3}.get(x, 3)) if bools_are_tristate else lambda x: {True: 1, False: 2, None: 2}.get(x, 2)


def sort_value_for_undefined_numbers() -> float:
    t = tweaks['value_for_undefined_numbers_when_sorting']
    try:
        if t == 'minimum':
            return float('-inf')
        if t == 'maximum':
            return float('inf')
        return float(t)
    except Exception:
        print('***** Bad value in undefined sort number tweak', t, file=sys.stderr)
        return 0


def numeric_sort_key(defval: float, x: object) -> float:
    # It isn't clear whether this function can ever be called with a non-numeric
    # argument, but we check just in case
    return x if type(x) in (int, float) else defval  # ty: ignore[invalid-explicit-return]


def IDENTITY[T](x: T) -> T:
    return x


class InvalidLinkTable(Exception):
    def __init__(self, name: str) -> None:
        Exception.__init__(self, name)
        self.field_name = name


class Field:
    is_many = False
    is_many_many = False
    is_composite = False

    def __init__(
        self,
        name: str,
        table: Table,
        bools_are_tristate: bool,
        get_template_functions: Callable[[], Funcs],
        db_weakref: Callable[[], Cache | LibraryDatabase | None],
    ) -> None:
        self.name, self.table = name, table
        dt = self.metadata['datatype']
        self.db_weakref = db_weakref  # this can be an instance of either Cache or LibraryDatabase
        self.has_text_data = dt in {'text', 'comments', 'series', 'enumeration'}
        self.table_type = self.table.table_type
        self._sort_key = sort_key if dt in ('text', 'series', 'enumeration') else IDENTITY

        # This will be compared to the output of sort_key() which is a
        # bytestring, therefore it is safer to have it be a bytestring.
        # Coercing an empty bytestring to unicode will never fail, but the
        # output of sort_key cannot be coerced to unicode
        self._default_sort_key = b''

        if dt in {'int', 'float', 'rating'}:
            self._default_sort_key = sort_value_for_undefined_numbers()
            self._sort_key = partial(numeric_sort_key, self._default_sort_key)
        elif dt == 'bool':
            self._default_sort_key = None
            self._sort_key = bool_sort_key(bools_are_tristate)
        elif dt == 'datetime':
            self._default_sort_key = UNDEFINED_DATE
            if tweaks['sort_dates_using_visible_fields']:
                fmt = None
                if name in {'timestamp', 'pubdate', 'last_modified'}:
                    fmt = tweaks[f'gui_{name}_display_format']
                elif self.metadata['is_custom']:
                    fmt = self.metadata.get('display', {}).get('date_format', None)
                self._sort_key = partial(clean_date_for_sort, fmt=fmt)
        elif dt == 'comments' or name == 'identifiers':
            self._default_sort_key = ''

        if self.name == 'languages':
            self._sort_key = lambda x: sort_key(calibre_langcode_to_name(x))
        self.is_multiple = bool(self.metadata['is_multiple']) or self.name == 'formats'
        self.sort_sort_key = True
        if self.is_multiple and '&' in self.metadata['is_multiple']['list_to_ui']:
            self._sort_key = lambda x: sort_key(author_to_author_sort(x))
            self.sort_sort_key = False
        self.default_value = {} if name == 'identifiers' else () if self.is_multiple else None
        self.category_formatter = str
        if dt == 'rating':
            if self.metadata['display'].get('allow_half_stars', False):
                self.category_formatter = lambda x: rating_to_stars(x, True)
            else:
                self.category_formatter = rating_to_stars
        elif name == 'languages':
            self.category_formatter = calibre_langcode_to_name
        self.writer = Writer(self)
        self.series_field: Field | None = None
        self.get_template_functions = get_template_functions

    @property
    def metadata(self) -> FieldMetadataEntry:
        return self.table.metadata

    def for_book(self, book_id: int, default_value: object = None) -> object:
        """
        Return the value of this field for the book identified by book_id.
        When no value is found, returns ``default_value``.
        """
        raise NotImplementedError()

    def ids_for_book(self, book_id: int) -> tuple[int, ...]:
        """
        Return a tuple of items ids for items associated with the book
        identified by book_ids. Returns an empty tuple if no such items are
        found.
        """
        raise NotImplementedError()

    def books_for(self, item_id: int) -> set[int]:
        """
        Return the ids of all books associated with the item identified by
        item_id as a set. An empty set is returned if no books are found.
        """
        raise NotImplementedError()

    def __iter__(self) -> Iterator[int]:
        """
        Iterate over the ids for all values in this field.

        WARNING: Some fields such as composite fields and virtual
        fields like ondevice do not have ids for their values, in such
        cases this is an empty iterator.
        """
        return iter(())

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        """
        Return a function that maps book_id to sort_key. The sort key is suitable for
        use in sorting the list of all books by this field, via the python cmp
        method.
        """
        raise NotImplementedError()

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        """
        Return a generator that yields items of the form (value, set of books
        ids that have this value). Here, value is a searchable value. Returned
        books_ids are restricted to the set of ids in candidates.
        """
        raise NotImplementedError()

    def category_items(self, item_ids: Iterable[int | str] | None = None) -> Iterable[tuple[int | str, set[int]]]:
        """The (item id, book ids) pairs to build categories from: all of them, or only those of item_ids"""
        cbm = self.table.col_book_map  # ty: ignore[missing-attribute]
        if item_ids is None:
            return cbm.items()
        return ((i, cbm[i]) for i in item_ids if i in cbm)

    def get_categories(
        self,
        tag_class: Callable[..., Tag],
        book_rating_map: Mapping[int, int],
        lang_map: Mapping[int, Sequence[str]],
        book_ids: Collection[int] | None = None,
        item_ids: Iterable[int | str] | None = None,
    ) -> list[Tag]:
        ans = []
        if not self.is_many:
            return ans

        id_map = self.table.id_map  # ty: ignore[missing-attribute]
        sort_fn = getattr(self, 'category_sort_value', None)
        for item_id, item_book_ids in self.category_items(item_ids):
            if book_ids is not None:
                item_book_ids = item_book_ids.intersection(book_ids)
            if item_book_ids:
                ratings = tuple(r for r in (book_rating_map.get(book_id, 0) for book_id in item_book_ids) if r > 0)
                avg = sum(ratings) / len(ratings) if ratings else 0
                try:
                    name = self.category_formatter(id_map[item_id])
                except KeyError:
                    # db has entries in the link table without entries in the
                    # id table, for example, see
                    # https://bugs.launchpad.net/bugs/1218783
                    raise InvalidLinkTable(self.name)
                sval = sort_fn(item_id, item_book_ids, lang_map) if sort_fn is not None else name
                c = tag_class(name, id=item_id, sort=sval, avg=avg, id_set=item_book_ids, count=len(item_book_ids))
                ans.append(c)
        return ans


class OneToOneField(Field):
    table: OneToOneTable

    def for_book(self, book_id: int, default_value: object = None) -> object:
        return self.table.book_col_map.get(book_id, default_value)

    def ids_for_book(self, book_id: int) -> tuple[int, ...]:
        return (book_id,)

    def books_for(self, item_id: int) -> set[int]:
        return {item_id}

    def __iter__(self) -> Iterator[int]:
        return iter(self.table.book_col_map)

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        bcmg = self.table.book_col_map.get
        dk = self._default_sort_key
        sk = self._sort_key
        if sk is IDENTITY:
            if dk is not None:

                def none_safe_key(book_id: int) -> object:
                    ans = bcmg(book_id, dk)
                    if ans is None:
                        ans = dk
                    return ans

                return none_safe_key
            return lambda book_id: bcmg(book_id, dk)
        return lambda book_id: sk(bcmg(book_id, dk))  # ty: ignore[invalid-argument-type]

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        cbm = self.table.book_col_map
        for book_id in candidates:
            yield cbm.get(book_id, default_value), {book_id}


class CompositeField(OneToOneField):
    is_composite = True
    SIZE_SUFFIX_MAP = {suffix: i for i, suffix in enumerate(('', 'K', 'M', 'G', 'T', 'P', 'E'))}

    def __init__(
        self,
        name: str,
        table: Table,
        bools_are_tristate: bool,
        get_template_functions: Callable[[], Funcs],
        db_weakref: Callable[[], Cache | LibraryDatabase | None],
    ) -> None:
        super().__init__(name, table, bools_are_tristate, get_template_functions, db_weakref)

        self._render_cache = {}
        self._render_cache_day = current_day()
        self._lock = Lock()
        m = self.metadata
        self._composite_name = '#' + m['label']
        try:
            self.splitter = m['is_multiple'].get('cache_to_list', None)
        except AttributeError:
            self.splitter = None
        composite_sort = m.get('display', {}).get('composite_sort', None)
        if composite_sort == 'number':
            self._default_sort_key = 0
            self._undefined_number_sort_key = sort_value_for_undefined_numbers()
            self._sort_key = self.number_sort_key
        elif composite_sort == 'date':
            self._default_sort_key = UNDEFINED_DATE
            self._filter_date = lambda x: x
            if tweaks['sort_dates_using_visible_fields']:
                fmt = m.get('display', {}).get('date_format', None)
                self._filter_date = partial(clean_date_for_sort, fmt=fmt)
            self._sort_key = self.date_sort_key
        elif composite_sort == 'bool':
            self._default_sort_key = None
            self._bool_sort_key = bool_sort_key(bools_are_tristate)
            self._sort_key = self.bool_sort_key
        elif self.splitter is not None:
            self._default_sort_key = ()
            self._sort_key = self.multiple_sort_key
        else:
            self._sort_key = sort_key

    def multiple_sort_key(self, val: str) -> tuple[bytes, ...]:
        val = (sort_key(x.strip()) for x in (val or '').split(self.splitter))  # ty: ignore[invalid-assignment]
        return tuple(sorted(val))  # ty: ignore[invalid-explicit-return]

    def number_sort_key(self, val: str) -> float:
        try:
            p = 1
            if val and val.endswith('B'):
                p = 1 << (10 * self.SIZE_SUFFIX_MAP.get(val[-2:-1], 0))
                val = val[: (-2 if p > 1 else -1)].strip()
            val = atof(val) * p  # ty: ignore[invalid-assignment]
        except TypeError, AttributeError, ValueError, KeyError:
            val = self._undefined_number_sort_key  # ty: ignore[invalid-assignment]
        return val  # ty: ignore[invalid-explicit-return]

    def date_sort_key(self, val: str) -> datetime:
        try:
            val = self._filter_date(parse_date(val))  # ty: ignore[invalid-assignment]
        except TypeError, ValueError, AttributeError, KeyError:
            val = UNDEFINED_DATE  # ty: ignore[invalid-assignment]
        return val  # ty: ignore[invalid-explicit-return]

    def bool_sort_key(self, val: str) -> int:
        return self._bool_sort_key(force_to_bool(val))

    def _current_render_cache(self) -> dict[int, str]:
        "The cache of rendered values for today, as templates can use the current date"
        today = current_day()
        with self._lock:
            if today != self._render_cache_day:
                # Replaced rather than cleared so that renders that started
                # before midnight do not store their results in the new cache
                self._render_cache, self._render_cache_day = {}, today
            return self._render_cache

    def __render_composite(self, cache: dict[int, str], book_id: int, mi: Metadata, formatter: TemplateFormatter, template_cache: TemplateCache | None) -> str:
        "INTERNAL USE ONLY. DO NOT USE THIS OUTSIDE THIS CLASS!"
        db = self.db_weakref()
        ans = formatter.safe_format(
            self.metadata['display']['composite_template'],
            mi,
            TEMPLATE_ERROR,
            mi,
            column_name=self._composite_name,
            template_cache=template_cache,
            template_functions=self.get_template_functions(),
            global_vars={rendering_composite_name: '1'},
            database=db,
        ).strip()
        with self._lock:
            cache[book_id] = ans
        return ans

    def _render_composite_with_cache(self, book_id: int, mi: Metadata, formatter: TemplateFormatter, template_cache: TemplateCache | None) -> str:
        """INTERNAL USE ONLY. DO NOT USE METHOD DIRECTLY. INSTEAD USE
        db.composite_for() OR mi.get(). Those methods make sure there is no
        risk of infinite recursion when evaluating templates that refer to
        themselves."""
        cache = self._current_render_cache()
        with self._lock:
            ans = cache.get(book_id, None)
        if ans is None:
            return self.__render_composite(cache, book_id, mi, formatter, template_cache)
        return ans

    def clear_caches(self, book_ids: Iterable[int] | None = None) -> None:
        with self._lock:
            if book_ids is None:
                self._render_cache.clear()
            else:
                for book_id in book_ids:
                    self._render_cache.pop(book_id, None)

    def get_value_with_cache(self, book_id: int, get_metadata: Callable[[int], Metadata]) -> str:
        return self._value_from_cache(self._current_render_cache(), book_id, get_metadata)

    def _value_from_cache(self, cache: dict[int, str], book_id: int, get_metadata: Callable[[int], Metadata]) -> str:
        with self._lock:
            ans = cache.get(book_id)
        if ans is None:
            mi = get_metadata(book_id)
            return self.__render_composite(cache, book_id, mi, mi.formatter, mi.template_cache)
        return ans

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        gv = partial(self._value_from_cache, self._current_render_cache())
        sk = self._sort_key
        if sk is IDENTITY:
            return lambda book_id: gv(book_id, get_metadata)
        return lambda book_id: sk(gv(book_id, get_metadata))  # ty: ignore[invalid-argument-type]

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        val_map = defaultdict(set)
        splitter = self.splitter
        cache = self._current_render_cache()
        for book_id in candidates:
            vals = self._value_from_cache(cache, book_id, get_metadata)
            vals = (vv.strip() for vv in vals.split(splitter)) if splitter else (vals,)
            found = False
            for v in vals:
                if v:
                    val_map[v].add(book_id)
                    found = True
            if not found:
                # Convert columns with no value to None to ensure #x:false
                # searches work. We do it outside the loop to avoid generating
                # None for is_multiple columns containing text like "a,,,b".
                val_map[None].add(book_id)
        yield from val_map.items()

    def iter_counts(self, candidates: Iterable[int], get_metadata: Callable[[int], Metadata]) -> Iterator[tuple[int, set[int]]]:
        val_map = defaultdict(set)
        splitter = self.splitter
        for book_id in candidates:
            vals = self.get_value_with_cache(book_id, get_metadata)
            if splitter:
                length = len([vv.strip() for vv in vals.split(splitter) if vv.strip()])
            elif vals.strip():
                length = 1
            else:
                length = 0
            val_map[length].add(book_id)
        yield from val_map.items()

    def get_composite_categories(
        self,
        tag_class: Callable[..., Tag],
        book_rating_map: Mapping[int, int],
        book_ids: Iterable[int],
        is_multiple: str | None,
        get_metadata: Callable[[int], Metadata],
    ) -> list[Tag]:
        ans = []
        id_map = defaultdict(set)
        for book_id in book_ids:
            val = self.get_value_with_cache(book_id, get_metadata)
            vals = [x.strip() for x in val.split(is_multiple)] if is_multiple else [val]
            for val in vals:
                if val:
                    id_map[val].add(book_id)
        for item_id, item_book_ids in id_map.items():
            ratings = tuple(r for r in (book_rating_map.get(book_id, 0) for book_id in item_book_ids) if r > 0)
            avg = sum(ratings) / len(ratings) if ratings else 0
            c = tag_class(item_id, id=item_id, sort=item_id, avg=avg, id_set=item_book_ids, count=len(item_book_ids))
            ans.append(c)
        return ans

    def get_books_for_val(self, value: str, get_metadata: Callable[[int], Metadata], book_ids: Iterable[int]) -> set[int]:
        is_multiple = self.table.metadata['is_multiple'].get('cache_to_list', None)
        ans = set()
        for book_id in book_ids:
            val = self.get_value_with_cache(book_id, get_metadata)
            vals = {x.strip() for x in val.split(is_multiple)} if is_multiple else [val]
            if value in vals:
                ans.add(book_id)
        return ans


class OnDeviceField(OneToOneField):
    def __init__(
        self,
        name: str,
        table: Table,
        bools_are_tristate: bool,
        get_template_functions: Callable[[], Funcs],
        db_weakref: Callable[[], Cache | LibraryDatabase | None],
    ) -> None:
        self.name = name
        self.db_weakref = db_weakref
        self.book_on_device_func = None
        self.is_multiple = False
        self.cache = {}
        self._lock = Lock()
        self._metadata: FieldMetadataEntry = {
            'table': None,
            'column': None,
            'datatype': 'text',
            'is_multiple': {},
            'kind': 'field',
            'name': _('On Device'),
            'search_terms': ['ondevice'],
            'is_custom': False,
            'is_category': False,
            'is_csp': False,
            'display': {},
        }

    @property
    def metadata(self) -> FieldMetadataEntry:
        return self._metadata

    def clear_caches(self, book_ids: Iterable[int] | None = None) -> None:
        with self._lock:
            if book_ids is None:
                self.cache.clear()
            else:
                for book_id in book_ids:
                    self.cache.pop(book_id, None)

    def book_on_device(self, book_id: int) -> Sequence[object] | None:
        with self._lock:
            ans = self.cache.get(book_id, null)
        if ans is null and callable(self.book_on_device_func):
            ans = self.book_on_device_func(book_id)
            with self._lock:
                self.cache[book_id] = ans
        return None if ans is null else ans

    def set_book_on_device_func(self, func: Callable[[int], Sequence[object] | None] | None) -> None:
        self.book_on_device_func = func

    def for_book(self, book_id: int, default_value: object = None) -> object:
        loc = []
        count = 0
        on = self.book_on_device(book_id)
        if on is not None:
            m, a, b, count = on[:4]
            if m is not None:
                loc.append(_('Main'))
            if a is not None:
                loc.append(_('Card A'))
            if b is not None:
                loc.append(_('Card B'))
        return ', '.join(loc) + ((f' ({count} books)') if count > 1 else '')  # ty: ignore[unsupported-operator]

    def __iter__(self) -> Iterator[int]:
        return iter(())

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        return self.for_book

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        val_map = defaultdict(set)
        for book_id in candidates:
            val_map[self.for_book(book_id, default_value=default_value)].add(book_id)
        yield from val_map.items()


class LazySortMap:
    __slots__ = ('cache', 'default_sort_key', 'id_map', 'sort_key_func')

    def __init__(self, default_sort_key: object, sort_key_func: Callable[[object], object], id_map: Mapping[int, object]) -> None:
        self.default_sort_key = default_sort_key
        self.sort_key_func = sort_key_func
        self.id_map = id_map
        self.cache = {None: default_sort_key}

    def __call__(self, item_id: int | None) -> object:
        try:
            return self.cache[item_id]
        except KeyError:
            try:
                val = self.cache[item_id] = self.sort_key_func(self.id_map[item_id])  # ty: ignore[invalid-argument-type]
            except KeyError:
                val = self.cache[item_id] = self.default_sort_key
            return val


class ManyToOneField(Field):
    is_many = True
    table: ManyToOneTable

    def for_book(self, book_id: int, default_value: object = None) -> object:
        ids = self.table.book_col_map.get(book_id, None)
        if ids is not None:
            ans = self.table.id_map[ids]
        else:
            ans = default_value
        return ans

    def ids_for_book(self, book_id: int) -> tuple[int, ...]:
        id_ = self.table.book_col_map.get(book_id, None)
        if id_ is None:
            return ()
        return (id_,)

    def books_for(self, item_id: int) -> set[int]:
        return self.table.col_book_map.get(item_id, set())

    def __iter__(self) -> Iterator[int]:
        return iter(self.table.id_map)

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        sk_map = LazySortMap(self._default_sort_key, self._sort_key, self.table.id_map)  # ty: ignore[invalid-argument-type]
        bcmg = self.table.book_col_map.get
        return lambda book_id: sk_map(bcmg(book_id, None))

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        cbm = self.table.col_book_map
        empty = set()
        for item_id, val in self.table.id_map.items():
            book_ids = cbm.get(item_id, empty).intersection(candidates)
            if book_ids:
                yield val, book_ids

    @property
    def book_value_map(self) -> dict[int, str | int]:
        try:
            return {book_id: self.table.id_map[item_id] for book_id, item_id in self.table.book_col_map.items()}
        except KeyError:
            raise InvalidLinkTable(self.name)

    def item_ids_for_names(self, db: DB, item_names: Iterable[str], case_sensitive: bool = False) -> dict[str, int | None]:
        return self.table.item_ids_for_names(db, item_names, case_sensitive)


class ManyToManyField(Field):
    is_many = True
    is_many_many = True
    table: ManyToManyTable

    def __init__(self, *args: object, **kwargs: object) -> None:
        Field.__init__(self, *args, **kwargs)  # ty: ignore[invalid-argument-type]

    def item_ids_for_names(self, db: DB, item_names: Iterable[str], case_sensitive: bool = False) -> dict[str, int | None]:
        return self.table.item_ids_for_names(db, item_names, case_sensitive)

    def for_book(self, book_id: int, default_value: object = None) -> object:
        ids = self.table.book_col_map.get(book_id, ())
        if ids:
            ans = (self.table.id_map[i] for i in ids)
            if self.table.sort_alpha:
                ans = tuple(sorted(ans, key=sort_key))
            else:
                ans = tuple(ans)
        else:
            ans = default_value
        return ans

    def ids_for_book(self, book_id: int) -> tuple[int, ...]:
        return self.table.book_col_map.get(book_id, ())

    def books_for(self, item_id: int) -> set[int]:
        return self.table.col_book_map.get(item_id, set())

    def __iter__(self) -> Iterator[int]:
        return iter(self.table.id_map)

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        sk_map = LazySortMap(self._default_sort_key, self._sort_key, self.table.id_map)  # ty: ignore[invalid-argument-type]
        bcmg = self.table.book_col_map.get
        dsk = (self._default_sort_key,)
        if self.sort_sort_key:

            def sk(book_id: int) -> tuple[object, ...]:
                return tuple(sorted(sk_map(x) for x in bcmg(book_id, ()))) or dsk  # ty: ignore[invalid-argument-type]

        else:

            def sk(book_id: int) -> tuple[object, ...]:
                return tuple(sk_map(x) for x in bcmg(book_id, ())) or dsk

        return sk

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        cbm = self.table.col_book_map
        empty = set()
        for item_id, val in self.table.id_map.items():
            book_ids = cbm.get(item_id, empty).intersection(candidates)
            if book_ids:
                yield val, book_ids

    def iter_counts(self, candidates: Iterable[int], get_metadata: Callable[[int], Metadata] | None = None) -> Iterator[tuple[int, set[int]]]:
        val_map = defaultdict(set)
        cbm = self.table.book_col_map
        for book_id in candidates:
            val_map[len(cbm.get(book_id, ()))].add(book_id)
        yield from val_map.items()

    @property
    def book_value_map(self) -> dict[int, tuple[str, ...]]:
        try:
            return {book_id: tuple(self.table.id_map[item_id] for item_id in item_ids) for book_id, item_ids in self.table.book_col_map.items()}
        except KeyError:
            raise InvalidLinkTable(self.name)


class IdentifiersField(ManyToManyField):
    table: IdentifiersTable  # ty: ignore[incompatible-mutable-override]

    def for_book(self, book_id: int, default_value: object = None) -> object:
        ids = self.table.book_col_map.get(book_id, None)
        if ids:
            ids = ids.copy()
        elif default_value is not None:
            try:
                ids = default_value.copy()  # in case default_value is a mutable dict  # ty: ignore[missing-attribute]
            except AttributeError:
                ids = default_value
        else:
            ids = default_value
        return ids

    @property
    def book_value_map(self) -> dict[int, dict[str, str]]:  # ty: ignore[incompatible-property-override]
        # Identifiers are stored as maps of type to value, not as links to an id_map
        return {book_id: ids.copy() for book_id, ids in self.table.book_col_map.items()}

    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        "Sort by identifier keys"
        bcmg = self.table.book_col_map.get
        dv = {self._default_sort_key: None}
        return lambda book_id: tuple(sorted(bcmg(book_id, dv)))  # ty: ignore[invalid-argument-type]

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = ()
    ) -> Iterator[tuple[object, set[int]]]:
        bcm = self.table.book_col_map
        for book_id in candidates:
            val = bcm.get(book_id, default_value)
            if val:
                yield val, {book_id}

    def get_categories(
        self,
        tag_class: Callable[..., Tag],
        book_rating_map: Mapping[int, int],
        lang_map: Mapping[int, Sequence[str]],
        book_ids: Collection[int] | None = None,
        item_ids: Iterable[int | str] | None = None,
    ) -> list[Tag]:
        ans = []

        for id_key, item_book_ids in self.category_items(item_ids):
            if book_ids is not None:
                item_book_ids = item_book_ids.intersection(book_ids)
            if item_book_ids:
                c = tag_class(id_key, id_set=item_book_ids, count=len(item_book_ids))
                ans.append(c)
        return ans


class AuthorsField(ManyToManyField):
    author_sort_field: Field
    table: AuthorsTable  # ty: ignore[incompatible-mutable-override]

    def author_data(self, author_id: int) -> dict[str, str]:
        return {
            'name': self.table.id_map[author_id],
            'sort': self.table.asort_map[author_id],
            'link': self.table.link_map[author_id],
        }

    def category_sort_value(self, item_id: int, book_ids: Iterable[int], lang_map: Mapping[int, Sequence[str]]) -> str:
        return self.table.asort_map[item_id]

    def db_author_sort_for_book(self, book_id: int) -> str:
        return self.author_sort_field.for_book(book_id)  # ty: ignore[invalid-explicit-return]

    def author_sort_for_book(self, book_id: int) -> str:
        return ' & '.join(self.table.asort_map[k] for k in self.table.book_col_map[book_id])


class FormatsField(ManyToManyField):
    table: FormatsTable  # ty: ignore[incompatible-mutable-override]

    def for_book(self, book_id: int, default_value: object = None) -> object:
        return self.table.book_col_map.get(book_id, default_value)

    def format_fname(self, book_id: int, fmt: str) -> str:
        return self.table.fname_map[book_id][fmt.upper()]

    def format_size(self, book_id: int, fmt: str) -> int | None:
        return self.table.size_map.get(book_id, {}).get(fmt.upper(), None)

    def iter_searchable_values(
        self, get_metadata: Callable[[int], Metadata], candidates: Collection[int], default_value: object = None
    ) -> Iterator[tuple[object, set[int]]]:
        val_map = defaultdict(set)
        cbm = self.table.book_col_map
        for book_id in candidates:
            vals = cbm.get(book_id, ())
            for val in vals:
                val_map[val].add(book_id)

        for val, book_ids in val_map.items():
            yield val, book_ids

    def get_categories(
        self,
        tag_class: Callable[..., Tag],
        book_rating_map: Mapping[int, int],
        lang_map: Mapping[int, Sequence[str]],
        book_ids: Collection[int] | None = None,
        item_ids: Iterable[int | str] | None = None,
    ) -> list[Tag]:
        ans = []

        for fmt, item_book_ids in self.category_items(item_ids):
            if book_ids is not None:
                item_book_ids = item_book_ids.intersection(book_ids)
            if item_book_ids:
                c = tag_class(fmt, id_set=item_book_ids, count=len(item_book_ids))
                ans.append(c)
        return ans


class LazySeriesSortMap:
    __slots__ = ('cache', 'default_sort_key', 'id_map', 'sort_key_func')

    def __init__(self, default_sort_key: object, sort_key_func: Callable[[str, str | None], object], id_map: Mapping[int, str]) -> None:
        self.default_sort_key = default_sort_key
        self.sort_key_func = sort_key_func
        self.id_map = id_map
        self.cache = {}

    def __call__(self, item_id: int, lang: str | None) -> object:
        try:
            return self.cache[(item_id, lang)]
        except KeyError:
            try:
                val = self.cache[(item_id, lang)] = self.sort_key_func(self.id_map[item_id], lang)
            except KeyError:
                val = self.cache[(item_id, lang)] = self.default_sort_key
            return val


class SeriesField(ManyToOneField):
    def sort_keys_for_books(self, get_metadata: Callable[[int], Metadata], lang_map: Mapping[int, Sequence[str]]) -> Callable[[int], object]:
        sso = tweaks['title_series_sorting']
        ssk = cast('Callable[[str], object]', self._sort_key)  # series fields use sort_key()
        ts = title_sort

        def sk(val: str, lang: str | None) -> object:
            return ssk(ts(val, order=sso, lang=lang))

        sk_map = LazySeriesSortMap(self._default_sort_key, sk, self.table.id_map)
        bcmg = self.table.book_col_map.get
        lmg = lang_map.get
        default = self._default_sort_key

        def key(book_id: int) -> object:
            item_id = bcmg(book_id)
            if item_id is None:
                # Most books have no series, and the language of a book is only
                # needed to sort the name of the series it is in
                return default
            langs = lmg(book_id)
            return sk_map(item_id, langs[0] if langs else None)

        return key

    def category_sort_value(self, item_id: int, book_ids: Iterable[int], lang_map: Mapping[int, Sequence[str]]) -> str:
        lang = None
        tss = tweaks['title_series_sorting']
        if tss != 'strictly_alphabetic':
            c = Counter()

            for book_id in book_ids:
                l = lang_map.get(book_id, None)
                if l:
                    c[l[0]] += 1

            if c:
                lang = c.most_common(1)[0][0]
        val = self.table.id_map[item_id]
        return title_sort(val, order=tss, lang=lang)

    def iter_searchable_values_for_sort(
        self, candidates: Collection[int], lang_map: Mapping[int, Sequence[str]], default_value: object = None
    ) -> Iterator[tuple[str, set[int]]]:
        cbm = self.table.col_book_map
        sso = tweaks['title_series_sorting']
        ts = title_sort
        empty = set()
        lang_map = {k: v[0] if v else None for k, v in lang_map.items()}  # ty: ignore[invalid-assignment]

        for item_id, val in self.table.id_map.items():
            book_ids = cbm.get(item_id, empty).intersection(candidates)
            if book_ids:
                lang_counts = Counter()
                for book_id in book_ids:
                    lang = lang_map.get(book_id)
                    if lang:
                        lang_counts[lang] += 1
                lang = lang_counts.most_common(1)[0][0] if lang_counts else None
                yield ts(val, order=sso, lang=lang), book_ids


class TagsField(ManyToManyField):
    def get_news_category(self, tag_class: Callable[..., Tag], book_ids: Iterable[int] | None = None) -> list[Tag]:
        news_id = None
        ans = []
        for item_id, val in self.table.id_map.items():
            if val == _('News'):
                news_id = item_id
                break
        if news_id is None:
            return ans

        news_books = self.table.col_book_map[news_id]
        if book_ids is not None:
            news_books = news_books.intersection(book_ids)
        if not news_books:
            return ans
        for item_id, item_book_ids in self.table.col_book_map.items():
            item_book_ids = item_book_ids.intersection(news_books)
            if item_book_ids:
                name = self.category_formatter(self.table.id_map[item_id])
                if name == _('News'):
                    continue
                c = tag_class(name, id=item_id, sort=name, id_set=item_book_ids, count=len(item_book_ids))
                ans.append(c)
        return ans


def create_field(
    name: str,
    table: Table,
    bools_are_tristate: bool,
    get_template_functions: Callable[[], Funcs],
    db_weakref: Callable[[], Cache | LibraryDatabase | None],
) -> Field:

    cls = {
        ONE_ONE: OneToOneField,
        MANY_ONE: ManyToOneField,
        MANY_MANY: ManyToManyField,
    }[table.table_type]
    if name == 'authors':
        cls = AuthorsField
    elif name == 'ondevice':
        cls = OnDeviceField
    elif name == 'formats':
        cls = FormatsField
    elif name == 'identifiers':
        cls = IdentifiersField
    elif name == 'tags':
        cls = TagsField
    elif table.metadata['datatype'] == 'composite':
        cls = CompositeField
    elif table.metadata['datatype'] == 'series':
        cls = SeriesField
    return cls(name, table, bools_are_tristate, get_template_functions, db_weakref)
