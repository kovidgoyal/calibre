#!/usr/bin/env python
# License: GPLv3 Copyright: 2011, Kovid Goyal <kovid@kovidgoyal.net>

import ntpath
import numbers
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, cast

from calibre.ebooks.metadata import author_to_author_sort
from calibre.utils.date import UNDEFINED_DATE, parse_date, utc_tz
from calibre.utils.icu import lower as icu_lower
from calibre_extensions.speedup import parse_date as _c_speedup

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable, Mapping
    from collections.abc import Set as AbstractSet

    from apsw import SQLiteValue

    from calibre.db.backend import DB
    from calibre.ebooks.metadata.book.base import FieldMetadataDict as FieldMetadataEntry


def identity[T](x: T) -> T:
    return x


def c_parse(val: SQLiteValue) -> datetime:
    try:
        year, month, day, hour, minutes, seconds, tzsecs = _c_speedup(val)  # ty: ignore[not-iterable, invalid-argument-type]
    except AttributeError, TypeError:
        # If a value like 2001 is stored in the column, apsw will return it as
        # an int
        if isinstance(val, numbers.Number):
            return datetime(int(val), 1, 3, tzinfo=utc_tz)
        if val is None:
            return UNDEFINED_DATE
    except Exception:
        pass
    else:
        try:
            ans = datetime(year, month, day, hour, minutes, seconds, tzinfo=utc_tz)
            if tzsecs != 0:
                ans -= timedelta(seconds=tzsecs)
        except OverflowError:
            ans = UNDEFINED_DATE
        return ans
    try:
        return parse_date(val, as_utc=True, assume_utc=True)  # ty: ignore[invalid-argument-type]
    except ValueError, TypeError:
        return UNDEFINED_DATE


ONE_ONE, MANY_ONE, MANY_MANY = range(3)

null = object()


class Table:
    supports_notes = False
    table_type: int

    def __init__(self, name: str, metadata: FieldMetadataEntry, link_table: str | None = None) -> None:
        self.name, self.metadata = name, metadata
        self.sort_alpha = metadata.get('is_multiple', False) and metadata.get('display', {}).get('sort_alpha', False)
        dt = metadata['datatype']

        # self.unserialize() maps values from the db to python objects
        self.unserialize = {'datetime': c_parse, 'bool': bool}.get(dt)
        self.serialize = None
        if name == 'authors':
            # Legacy
            self.unserialize = lambda x: x.replace('|', ',') if x else ''
            self.serialize = lambda x: x.replace(',', '|')
        self.link_table = link_table or 'books_{}_link'.format(self.metadata['table'])
        if self.supports_notes and dt == 'rating':  # custom ratings table
            self.supports_notes = False

    def remove_books(self, book_ids: Iterable[int], db: DB) -> AbstractSet[object]:
        return set()

    def fix_link_table(self, db: DB) -> None:
        pass

    def fix_case_duplicates(self, db: DB) -> None:
        """If this table contains entries that differ only by case, then merge
        those entries. This can happen in databases created with old versions
        of calibre and non-ascii values, since sqlite's NOCASE only works with
        ascii text."""
        pass


class VirtualTable(Table):
    """
    A dummy table used for fields that only exist in memory like ondevice
    """

    def __init__(self, name: str, table_type: int = ONE_ONE, datatype: str = 'text') -> None:
        metadata: FieldMetadataEntry = {'datatype': datatype, 'table': name}
        self.table_type = table_type
        Table.__init__(self, name, metadata)


class OneToOneTable(Table):
    """
    Represents data that is unique per book (it may not actually be unique) but
    each item is assigned to a book in a one-to-one mapping. For example: uuid,
    timestamp, size, etc.
    """

    table_type = ONE_ONE
    book_col_map: dict[int, object]

    def read(self, db: DB) -> None:
        idcol = 'id' if self.metadata['table'] == 'books' else 'book'
        query = db.execute('SELECT {}, {} FROM {}'.format(idcol, self.metadata['column'], self.metadata['table']))
        if self.unserialize is None:
            try:
                self.book_col_map = dict(query)
            except UnicodeDecodeError:
                # The db is damaged, try to work around it by ignoring
                # failures to decode utf-8
                query = db.execute('SELECT {}, cast({} as blob) FROM {}'.format(idcol, self.metadata['column'], self.metadata['table']))
                self.book_col_map = {k: bytes(val).decode('utf-8', 'replace') for k, val in query}
        else:
            us = self.unserialize
            self.book_col_map = {book_id: us(val) for book_id, val in query}

    @property
    def is_books_table_column(self) -> bool:
        return self.metadata.get('table') == 'books' and bool(self.metadata.get('column'))

    def read_from_column_data(self, book_ids: Iterable[int], vals: Iterable[SQLiteValue]) -> None:
        """Same as read() except the data is supplied by read_books_table_columns()"""
        if self.unserialize is not None:
            vals = map(self.unserialize, vals)  # ty: ignore[invalid-assignment]
        self.book_col_map = dict(zip(book_ids, vals))

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[object]:
        clean = set()
        for book_id in book_ids:
            val = self.book_col_map.pop(book_id, null)
            if val is not null:
                clean.add(val)
        return clean


def read_books_table_columns(db: DB, tables: Iterable[OneToOneTable]) -> bool:
    """
    Read all the specified tables, which must be columns in the books table,
    using a single scan of the books table rather than one scan per column,
    which is faster in larger libraries. Returns False if the tables must
    be read individually instead.
    """
    tables = tuple(tables)
    if len(tables) < 2:
        return False
    try:
        rows = db.execute('SELECT id, {} FROM books'.format(', '.join(t.metadata['column'] for t in tables))).fetchall()  # ty: ignore[no-matching-overload]
    except UnicodeDecodeError:
        # The db is damaged, the individual reads work around that
        return False
    if rows:
        book_ids, *columns = zip(*rows)
    else:
        book_ids, columns = (), [()] * len(tables)
    del rows
    for table, vals in zip(tables, columns):
        table.read_from_column_data(book_ids, vals)
    return True


def is_safe_book_path(path: object) -> bool:
    "Return True if path is a relative path that stays inside the folder it is joined to on every platform"
    if not isinstance(path, str) or not path or '\0' in path or path[0] in '/\\' or ntpath.splitdrive(path)[0]:
        return False
    return not any(x in ('', '.', '..') for x in path.replace('\\', '/').split('/'))


def is_safe_file_name(name: object) -> bool:
    "Return True if name is a single path component on every platform"
    return isinstance(name, str) and is_safe_book_path(name) and '/' not in name and '\\' not in name


class PathTable(OneToOneTable):
    def read(self, db: DB) -> None:
        super().read(db)
        self.ignore_invalid_paths()

    def read_from_column_data(self, book_ids: Iterable[int], vals: Iterable[SQLiteValue]) -> None:
        super().read_from_column_data(book_ids, vals)
        self.ignore_invalid_paths()

    def ignore_invalid_paths(self) -> None:
        # The path of a book is joined to the library folder to read, write,
        # move and delete files, so ignore paths that would escape it, which
        # can only come from a damaged or malicious metadata.db, for example
        # in a library or an export of one from someone else. Such books get
        # a new path the next time their title or authors are changed.
        for book_id, path in self.book_col_map.items():
            if path and not is_safe_book_path(path):
                print(f'Ignoring invalid path for book {book_id}: {path!r}', file=sys.stderr)
                self.book_col_map[book_id] = ''

    def set_path(self, book_id: int, path: str, db: DB) -> None:
        self.book_col_map[book_id] = path
        db.execute('UPDATE books SET path=? WHERE id=?', (path, book_id))


def sqlite_sort_key(val: int | float | str | bytes) -> tuple[int, int | float | str | bytes]:
    """Sort key matching the order SQLite uses when comparing values of
    different storage classes: numbers < text < blobs"""
    if isinstance(val, numbers.Number):
        return 0, val
    if isinstance(val, str):
        return 1, val
    return 2, bytes(val)  # ty: ignore[invalid-argument-type]


class SizeTable(OneToOneTable):
    def read(self, db: DB) -> None:
        # A single aggregate pass over data is much faster than running a
        # correlated subquery for every book
        query = db.execute(
            'SELECT books.id, s.size FROM books LEFT JOIN (SELECT book, MAX(uncompressed_size) AS size FROM data GROUP BY book) AS s ON s.book=books.id'
        )
        self.book_col_map = dict(query)

    def read_from_formats(self, book_ids: Iterable[int], formats_table: FormatsTable) -> bool:
        """Same as read() except the sizes are taken from the scan of the
        data table done by formats_table.read(). Returns False if the formats
        table has no sizes from a read, in which case read() must be used."""
        max_sizes = formats_table.pop_max_sizes()
        if max_sizes is None:
            return False
        # Iterate over book_ids rather than max_sizes so that books without
        # formats get None and orphaned rows in data are ignored, as in read()
        msg = max_sizes.get
        self.book_col_map = {book_id: msg(book_id) for book_id in book_ids}
        return True

    def update_sizes(self, size_map: Mapping[int, int]) -> None:
        self.book_col_map.update(size_map)


class UUIDTable(OneToOneTable):
    def read(self, db: DB) -> None:
        OneToOneTable.read(self, db)
        self.uuid_to_id_map = {v: k for k, v in self.book_col_map.items()}

    def read_from_column_data(self, book_ids: Iterable[int], vals: Iterable[SQLiteValue]) -> None:
        OneToOneTable.read_from_column_data(self, book_ids, vals)
        self.uuid_to_id_map = {v: k for k, v in self.book_col_map.items()}

    def update_uuid_cache(self, book_id_val_map: Mapping[int, str]) -> None:
        for book_id, uuid in book_id_val_map.items():
            self.uuid_to_id_map.pop(self.book_col_map.get(book_id, None), None)  # discard old uuid
            self.uuid_to_id_map[uuid] = book_id

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[object]:
        clean = set()
        for book_id in book_ids:
            val = self.book_col_map.pop(book_id, null)
            if val is not null:
                self.uuid_to_id_map.pop(val, None)
                clean.add(val)
        return clean

    def lookup_by_uuid(self, uuid: str) -> int | None:
        return self.uuid_to_id_map.get(uuid, None)


class CompositeTable(OneToOneTable):
    def read(self, db: DB) -> None:
        self.book_col_map = {}
        d = self.metadata['display']
        self.composite_template = ['composite_template']
        self.contains_html = d.get('contains_html', False)
        self.make_category = d.get('make_category', False)
        self.composite_sort = d.get('composite_sort', False)
        self.use_decorations = d.get('use_decorations', False)

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[object]:
        return set()


class ManyToOneTable(Table):
    """
    Represents data where one data item can map to many books, for example:
    series or publisher.

    Each book however has only one value for data of this type.
    """

    table_type = MANY_ONE
    supports_notes = True

    def read(self, db: DB) -> None:
        self.id_map = {}
        self.link_map = {}
        self.col_book_map = defaultdict(set)
        self.book_col_map = {}
        self.read_id_maps(db)
        self.read_maps(db)

    def read_id_maps(self, db: DB) -> None:
        query = db.execute('SELECT id, {}, link FROM {}'.format(self.metadata['column'], self.metadata['table']))
        us = identity if self.unserialize is None else self.unserialize
        for id_, val, link in query:
            self.id_map[id_] = us(val)
            self.link_map[id_] = link

    def read_maps(self, db: DB) -> None:
        cbm = self.col_book_map
        bcm = self.book_col_map
        for book, item_id in db.execute('SELECT book, {} FROM {}'.format(self.metadata['link_column'], self.link_table)):
            cbm[item_id].add(book)
            bcm[book] = item_id

    def fix_link_table(self, db: DB) -> None:
        linked_item_ids = set(self.book_col_map.values())
        extra_item_ids = linked_item_ids - set(self.id_map)
        if extra_item_ids:
            for item_id in extra_item_ids:
                book_ids = self.col_book_map.pop(item_id, ())
                for book_id in book_ids:
                    self.book_col_map.pop(book_id, None)
            db.executemany(
                'DELETE FROM {} WHERE {}=?'.format(self.link_table, self.metadata['link_column']),
                tuple((x,) for x in extra_item_ids),
            )

    def fix_case_duplicates(self, db: DB) -> None:
        case_map = defaultdict(set)
        for item_id, val in self.id_map.items():
            case_map[icu_lower(val)].add(item_id)

        for v in case_map.values():
            if len(v) > 1:
                main_id = min(v)
                v.discard(main_id)
                item_map = {}
                for item_id in v:
                    val = self.id_map.pop(item_id, null)
                    if val is not null:
                        item_map[item_id] = val
                    books = self.col_book_map.pop(item_id, set())
                    for book_id in books:
                        self.book_col_map[book_id] = main_id
                db.executemany(
                    'UPDATE {0} SET {1}=? WHERE {1}=?'.format(self.link_table, self.metadata['link_column']),
                    tuple((main_id, x) for x in v),
                )
                db.delete_category_items(self.name, self.metadata['table'], item_map)  # ty: ignore[invalid-argument-type]

    def item_ids_for_names(self, db: DB, item_names: Iterable[str], case_sensitive: bool = False) -> dict[str, int | None]:
        item_names = tuple(item_names)
        if case_sensitive:
            colname = self.metadata['column']
            serialized_names = tuple(map(self.serialize, item_names)) if self.serialize else item_names
            # The column may use a case insensitive collation, so filter the
            # results for exact matches
            inq = ('?,' * len(item_names))[:-1]
            ans: dict[str, int | None] = {name: None for name in item_names}
            wanted = set(serialized_names)
            res: Iterable[tuple[str, int]] = db.get(f'SELECT {colname}, id FROM {self.metadata["table"]} WHERE {colname} IN ({inq})', serialized_names)  # ty: ignore[invalid-assignment]
            res = ((name, iid) for name, iid in res if name in wanted)
            if self.unserialize is not None:
                unserialize = cast('Callable[[str], str]', self.unserialize)
                res = ((unserialize(name), iid) for name, iid in res)
            ans.update(res)
            return ans

        def key(x: object) -> object:
            # Not all items are strings, for example, ratings are numbers
            return icu_lower(x) if isinstance(x, str) else x

        if len(item_names) == 1:
            q = key(item_names[0])
            for iid, name in self.id_map.items():
                if key(name) == q:
                    return {item_names[0]: iid}
            return {item_names[0]: None}
        rmap = {key(v): k for k, v in self.id_map.items()}
        return {name: rmap.get(key(name)) for name in item_names}

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[int]:
        clean = {}
        for book_id in book_ids:
            item_id = self.book_col_map.pop(book_id, None)
            if item_id is not None:
                try:
                    self.col_book_map[item_id].discard(book_id)
                except KeyError:
                    if (val := self.id_map.pop(item_id, null)) is not null:
                        clean[item_id] = val
                else:
                    if not self.col_book_map[item_id]:
                        del self.col_book_map[item_id]
                        if (val := self.id_map.pop(item_id, null)) is not null:
                            clean[item_id] = val
        if clean:
            if self.supports_notes:
                # The notes come back if the items do, for example, when the
                # books are restored from the trash
                db.retire_notes_of_removed_items(self.name, clean)
            db.executemany('DELETE FROM {} WHERE id=?'.format(self.metadata['table']), [(x,) for x in clean])
        return set(clean)

    def remove_items(self, item_ids: Collection[int], db: DB, restrict_to_book_ids: AbstractSet[int] | None = None) -> set[int]:
        affected_books = set()

        if restrict_to_book_ids is not None:
            items_to_process_normally = set()
            # Check if all the books with the item are in the restriction. If
            # so, process them normally
            for item_id in item_ids:
                books_to_process = self.col_book_map.get(item_id, set())
                books_not_to_delete = books_to_process - restrict_to_book_ids
                if books_not_to_delete:
                    # Some books not in restriction. Must do special processing
                    books_to_delete = books_to_process & restrict_to_book_ids
                    # remove the books from the old id maps
                    self.col_book_map[item_id] = books_not_to_delete
                    for book_id in books_to_delete:
                        self.book_col_map.pop(book_id, None)
                    if books_to_delete:
                        # Delete links to the affected books from the link table. As
                        # this is a many-to-one mapping we know that we can delete
                        # links without checking the item ID
                        db.executemany(f'DELETE FROM {self.link_table} WHERE book=?', tuple((x,) for x in books_to_delete))
                        affected_books |= books_to_delete
                else:
                    # Process normally any items where the VL was not significant
                    items_to_process_normally.add(item_id)
            if items_to_process_normally:
                affected_books |= self.remove_items(items_to_process_normally, db)
            return affected_books

        item_map = {}
        for item_id in item_ids:
            val = self.id_map.pop(item_id, null)
            if val is null:
                continue
            item_map[item_id] = val
            book_ids = self.col_book_map.pop(item_id, set())
            for book_id in book_ids:
                self.book_col_map.pop(book_id, None)
            affected_books.update(book_ids)
        db.delete_category_items(self.name, self.metadata['table'], item_map, self.link_table, self.metadata['link_column'])  # ty: ignore[invalid-argument-type]
        return affected_books

    def rename_item(self, item_id: int, new_name: str, db: DB) -> tuple[set[int], int]:
        existing_item = None
        q = icu_lower(new_name)
        for q_id, q_val in self.id_map.items():
            if icu_lower(q_val) == q:
                existing_item = q_id
                break
        table, col, lcol = self.metadata['table'], self.metadata['column'], self.metadata['link_column']
        affected_books = self.col_book_map.get(item_id, set())
        new_id = item_id
        if existing_item is None or existing_item == item_id:
            # A simple rename will do the trick
            self.id_map[item_id] = new_name
            db.execute(f'UPDATE {table} SET {col}=? WHERE id=?', (new_name, item_id))
        else:
            # We have to replace
            new_id = existing_item
            self.id_map.pop(item_id, None)
            self.link_map.pop(item_id, None)
            books = self.col_book_map.pop(item_id, set())
            for book_id in books:
                self.book_col_map[book_id] = existing_item
            self.col_book_map[existing_item].update(books)
            db.rename_category_item(self.name, table, self.link_table, lcol, item_id, existing_item, self.id_map[new_id])  # ty: ignore[invalid-argument-type]
        return affected_books, new_id

    def set_links(self, link_map: Mapping[int, str | None], db: DB) -> dict[int, str]:
        link_map = {id_: (l or '').strip() for id_, l in link_map.items()}
        link_map = {id_: l for id_, l in link_map.items() if l != self.link_map.get(id_)}
        if link_map:
            self.link_map.update(link_map)
            db.executemany(f'UPDATE {self.metadata["table"]} SET link=? WHERE id=?', tuple((v, k) for k, v in link_map.items()))
        return link_map


class RatingTable(ManyToOneTable):
    supports_notes = False

    def rename_item(self, item_id: int, new_name: str, db: DB) -> tuple[set[int], int]:
        raise NotImplementedError('Cannot rename ratings')

    def read_id_maps(self, db: DB) -> None:
        ManyToOneTable.read_id_maps(self, db)
        # Ensure there are no records with rating=0 in the table. These should
        # be represented as rating:None instead.
        bad_ids = {item_id for item_id, rating in self.id_map.items() if rating == 0}
        if bad_ids:
            self.id_map = {item_id: rating for item_id, rating in self.id_map.items() if rating != 0}
            db.executemany(
                'DELETE FROM {} WHERE {}=?'.format(self.link_table, self.metadata['link_column']),
                tuple((x,) for x in bad_ids),
            )
            db.execute('DELETE FROM {} WHERE {}=0'.format(self.metadata['table'], self.metadata['column']))


class ManyToManyTable(ManyToOneTable):
    """
    Represents data that has a many-to-many mapping with books. i.e. each book
    can have more than one value and each value can be mapped to more than one
    book. For example: tags or authors.
    """

    table_type = MANY_MANY
    selectq = 'SELECT book, {0} FROM {1} ORDER BY id'
    do_clean_on_remove = True

    def read_maps(self, db: DB) -> None:
        bcm = defaultdict(list)
        cbm = self.col_book_map
        for book, item_id in db.execute(self.selectq.format(self.metadata['link_column'], self.link_table)):
            cbm[item_id].add(book)
            bcm[book].append(item_id)

        self.book_col_map = {k: tuple(v) for k, v in bcm.items()}

    def fix_link_table(self, db: DB) -> None:
        linked_item_ids = {item_id for item_ids in self.book_col_map.values() for item_id in item_ids}
        extra_item_ids = linked_item_ids - set(self.id_map)
        if extra_item_ids:
            for item_id in extra_item_ids:
                book_ids = self.col_book_map.pop(item_id, ())
                for book_id in book_ids:
                    self.book_col_map[book_id] = tuple(iid for iid in self.book_col_map.pop(book_id, ()) if iid not in extra_item_ids)
            db.executemany(
                'DELETE FROM {} WHERE {}=?'.format(self.link_table, self.metadata['link_column']),
                tuple((x,) for x in extra_item_ids),
            )

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[int]:
        clean = {}
        for book_id in book_ids:
            item_ids = self.book_col_map.pop(book_id, ())
            for item_id in item_ids:
                try:
                    self.col_book_map[item_id].discard(book_id)
                except KeyError:
                    if (val := self.id_map.pop(item_id, null)) is not null:
                        clean[item_id] = val
                else:
                    if not self.col_book_map[item_id]:
                        del self.col_book_map[item_id]
                        val = self.id_map.pop(item_id, null)
                        if val is not null:
                            clean[item_id] = val
        if clean and self.do_clean_on_remove:
            if self.supports_notes:
                db.retire_notes_of_removed_items(self.name, clean)
            db.executemany('DELETE FROM {} WHERE id=?'.format(self.metadata['table']), [(x,) for x in clean])
        return set(clean)

    def remove_items(self, item_ids: Collection[int], db: DB, restrict_to_book_ids: AbstractSet[int] | None = None) -> set[int]:
        affected_books = set()
        if restrict_to_book_ids is not None:
            items_to_process_normally = set()
            # Check if all the books with the item are in the restriction. If
            # so, process them normally
            for item_id in item_ids:
                books_to_process = self.col_book_map.get(item_id, set())
                books_not_to_delete = books_to_process - restrict_to_book_ids
                if books_not_to_delete:
                    # Some books not in restriction. Must do special processing
                    books_to_delete = books_to_process & restrict_to_book_ids
                    # remove the books from the old id maps
                    self.col_book_map[item_id] = books_not_to_delete
                    for book_id in books_to_delete:
                        self.book_col_map[book_id] = tuple(x for x in self.book_col_map.get(book_id, ()) if x != item_id)
                    affected_books |= books_to_delete
                else:
                    items_to_process_normally.add(item_id)
            # Delete book/item pairs from the link table. We don't need to do
            # anything with the main table because books with the old ID are
            # still in the library.
            db.executemany(
                'DELETE FROM {} WHERE {}=? and {}=?'.format(self.link_table, 'book', self.metadata['link_column']),
                [(b, i) for b in affected_books for i in item_ids],
            )
            # Take care of any items where the VL was not significant
            if items_to_process_normally:
                affected_books |= self.remove_items(items_to_process_normally, db)
            return affected_books

        item_map = {}
        for item_id in item_ids:
            val = self.id_map.pop(item_id, null)
            if val is null:
                continue
            item_map[item_id] = val
            book_ids = self.col_book_map.pop(item_id, set())
            for book_id in book_ids:
                self.book_col_map[book_id] = tuple(x for x in self.book_col_map.get(book_id, ()) if x != item_id)
            affected_books.update(book_ids)
        db.delete_category_items(self.name, self.metadata['table'], item_map, self.link_table, self.metadata['link_column'])  # ty: ignore[invalid-argument-type]
        return affected_books

    def rename_item(self, item_id: int, new_name: str, db: DB) -> tuple[set[int], int]:
        existing_item = None
        q = icu_lower(new_name)
        for q_id, q_val in self.id_map.items():
            if icu_lower(q_val) == q:
                existing_item = q_id
                break
        table, col, lcol = self.metadata['table'], self.metadata['column'], self.metadata['link_column']
        affected_books = self.col_book_map.get(item_id, set())
        new_id = item_id
        if existing_item is None or existing_item == item_id:
            # A simple rename will do the trick
            self.id_map[item_id] = new_name
            nn = self.serialize(new_name) if self.serialize else new_name
            db.execute(f'UPDATE {table} SET {col}=? WHERE id=?', (nn, item_id))
        else:
            # We have to replace
            new_id = existing_item
            self.id_map.pop(item_id, None)
            self.link_map.pop(item_id, None)
            books = self.col_book_map.pop(item_id, set())
            # Replacing item_id with existing_item could cause the same id to
            # appear twice in the book list. Handle that by removing existing
            # item from the book list before replacing.
            for book_id in books:
                self.book_col_map[book_id] = tuple((existing_item if x == item_id else x) for x in self.book_col_map.get(book_id, ()) if x != existing_item)
            self.col_book_map[existing_item].update(books)
            db.executemany(
                f'DELETE FROM {self.link_table} WHERE book=? AND {lcol}=?',
                [(book_id, existing_item) for book_id in books],
            )
            db.rename_category_item(self.name, table, self.link_table, lcol, item_id, existing_item, self.id_map[new_id])  # ty: ignore[invalid-argument-type]
        return affected_books, new_id

    def fix_case_duplicates(self, db: DB) -> None:
        from calibre.db.write import uniq

        case_map = defaultdict(set)
        for item_id, val in self.id_map.items():
            case_map[icu_lower(val)].add(item_id)

        for v in case_map.values():
            if len(v) > 1:
                done_books = set()
                main_id = min(v)
                v.discard(main_id)
                item_map = {}
                for item_id in v:
                    val = self.id_map.pop(item_id, null)
                    if val is not null:
                        item_map[item_id] = val
                    books = self.col_book_map.pop(item_id, set())
                    for book_id in books:
                        if book_id in done_books:
                            continue
                        done_books.add(book_id)
                        orig = self.book_col_map.get(book_id, ())
                        if not orig:
                            continue
                        vals = uniq(tuple(main_id if x in v else x for x in orig))
                        self.book_col_map[book_id] = vals
                        if len(orig) == len(vals):
                            # We have a simple replacement
                            db.executemany(
                                'UPDATE {0} SET {1}=? WHERE {1}=? AND book=?'.format(self.link_table, self.metadata['link_column']),
                                tuple((main_id, x, book_id) for x in v),
                            )
                        else:
                            # duplicates
                            db.execute(f'DELETE FROM {self.link_table} WHERE book=?', (book_id,))
                            db.executemany(
                                'INSERT INTO {} (book,{}) VALUES (?,?)'.format(self.link_table, self.metadata['link_column']),
                                tuple((book_id, x) for x in vals),
                            )
                db.delete_category_items(self.name, self.metadata['table'], item_map)  # ty: ignore[invalid-argument-type]


class AuthorsTable(ManyToManyTable):
    def read_id_maps(self, db: DB) -> None:
        self.link_map = lm = {}
        self.asort_map = sm = {}
        self.id_map = im = {}
        us = self.unserialize
        assert us is not None
        for aid, name, sort, link in db.execute('SELECT id, name, sort, link FROM authors'):
            name = us(name)
            im[aid] = name
            sm[aid] = sort or author_to_author_sort(cast('str', name))  # author names are always str
            lm[aid] = link

    def set_sort_names(self, aus_map: Mapping[int, str | None], db: DB) -> dict[int, str]:
        aus_map = {aid: (a or '').strip() for aid, a in aus_map.items()}
        aus_map = {aid: a for aid, a in aus_map.items() if a != self.asort_map.get(aid, None)}
        self.asort_map.update(aus_map)
        db.executemany('UPDATE authors SET sort=? WHERE id=?', [(v, k) for k, v in aus_map.items()])
        return aus_map

    def set_links(self, link_map: Mapping[int, str | None], db: DB) -> dict[int, str]:
        link_map = {aid: (l or '').strip() for aid, l in link_map.items()}
        link_map = {aid: l for aid, l in link_map.items() if l != self.link_map.get(aid, None)}
        self.link_map.update(link_map)
        db.executemany('UPDATE authors SET link=? WHERE id=?', [(v, k) for k, v in link_map.items()])
        return link_map

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[int]:
        clean = ManyToManyTable.remove_books(self, book_ids, db)
        for item_id in clean:
            self.link_map.pop(item_id, None)
            self.asort_map.pop(item_id, None)
        return clean

    def rename_item(self, item_id: int, new_name: str, db: DB) -> tuple[set[int], int]:
        ret = ManyToManyTable.rename_item(self, item_id, new_name, db)
        if item_id not in self.id_map:
            self.asort_map.pop(item_id, None)
        else:
            # Was a simple rename, update the author sort value
            self.set_sort_names({item_id: author_to_author_sort(new_name)}, db)

        return ret

    def remove_items(self, item_ids: Collection[int], db: DB, restrict_to_book_ids: AbstractSet[int] | None = None) -> set[int]:
        raise NotImplementedError('Direct removal of authors is not allowed')


class FormatsTable(ManyToManyTable):
    do_clean_on_remove = False
    supports_notes = False
    max_sizes = None
    book_col_map: dict[int, tuple[str, ...]]
    col_book_map: dict[str, set[int]]

    def read_id_maps(self, db: DB) -> None:
        pass

    def fix_case_duplicates(self, db: DB) -> None:
        pass

    def read_maps(self, db: DB) -> None:
        self.fname_map = fnm = defaultdict(dict)
        self.size_map = sm = defaultdict(dict)
        self.col_book_map = cbm = defaultdict(set)
        bcm = defaultdict(list)
        # The equivalent of SELECT book, MAX(uncompressed_size) FROM data
        # GROUP BY book, computed here to avoid a second scan of data when
        # reading the size table. It considers all rows, including those with
        # a NULL format or with formats that differ only in case.
        self.max_sizes = msz = {}

        for book, fmt, name, sz in db.execute('SELECT book, format, name, uncompressed_size FROM data'):
            if sz is not None:
                cur = msz.get(book)
                try:
                    if cur is None or sz > cur:
                        msz[book] = sz
                except TypeError:
                    # damaged db with non-numeric sizes
                    if sqlite_sort_key(sz) > sqlite_sort_key(cur):  # ty: ignore[unsupported-operator, invalid-argument-type]
                        msz[book] = sz
            if fmt is not None:
                fmt = fmt.upper()
                # The format and name are joined to the book folder to get the
                # path of the format file, so ignore values that would escape
                # it, which can only come from a damaged or malicious metadata.db
                if not is_safe_file_name(f'x.{fmt}'):
                    print(f'Ignoring invalid format for book {book}: {fmt!r}', file=sys.stderr)
                    continue
                if not is_safe_file_name(f'{name}.{fmt}'):
                    print(f'Ignoring invalid file name for the {fmt} format of book {book}: {name!r}', file=sys.stderr)
                    name = f'book_{book}'
                cbm[fmt].add(book)
                bcm[book].append(fmt)
                fnm[book][fmt] = name
                sm[book][fmt] = sz

        self.book_col_map = {k: tuple(sorted(v)) for k, v in bcm.items()}

    def pop_max_sizes(self) -> dict[int, int] | None:
        """Return the maximum size of the rows in data for each book, as seen
        by the last read(). Only available once per read() as it is not kept
        up to date by changes to formats."""
        ans, self.max_sizes = self.max_sizes, None
        return ans

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[int]:
        clean = ManyToManyTable.remove_books(self, book_ids, db)
        for book_id in book_ids:
            self.fname_map.pop(book_id, None)
            self.size_map.pop(book_id, None)
        return clean

    def set_fname(self, book_id: int, fmt: str, fname: str, db: DB) -> None:
        self.fname_map[book_id][fmt] = fname
        db.execute('UPDATE data SET name=? WHERE book=? AND format=?', (fname, book_id, fmt))

    def remove_formats(self, formats_map: Mapping[int, Collection[str]], db: DB) -> dict[int, int]:
        for book_id, fmts in formats_map.items():
            self.book_col_map[book_id] = tuple(fmt for fmt in self.book_col_map.get(book_id, ()) if fmt not in fmts)
            for m in (self.fname_map, self.size_map):
                m[book_id] = {k: v for k, v in m[book_id].items() if k not in fmts}
            for fmt in fmts:
                try:
                    self.col_book_map[fmt].discard(book_id)
                except KeyError:
                    pass
        db.executemany(
            'DELETE FROM data WHERE book=? AND format=?',
            [(book_id, fmt) for book_id, fmts in formats_map.items() for fmt in fmts],
        )

        def zero_max(book_id: int) -> int:
            try:
                return max(self.size_map[book_id].values())
            except ValueError:
                return 0

        return {book_id: zero_max(book_id) for book_id in formats_map}

    def remove_items(self, item_ids: Collection[int], db: DB, restrict_to_book_ids: AbstractSet[int] | None = None) -> set[int]:
        raise NotImplementedError('Cannot delete a format directly')

    def rename_item(self, item_id: int, new_name: str, db: DB) -> tuple[set[int], int]:
        raise NotImplementedError('Cannot rename formats')

    def update_fmt(self, book_id: int, fmt: str, fname: str, size: int, db: DB) -> int:
        fmts = list(self.book_col_map.get(book_id, []))
        try:
            fmts.remove(fmt)
        except ValueError:
            pass
        fmts.append(fmt)
        self.book_col_map[book_id] = tuple(fmts)

        try:
            self.col_book_map[fmt].add(book_id)
        except KeyError:
            self.col_book_map[fmt] = {book_id}

        self.fname_map[book_id][fmt] = fname
        self.size_map[book_id][fmt] = size
        db.execute(
            'INSERT OR REPLACE INTO data (book,format,uncompressed_size,name) VALUES (?,?,?,?)',
            (book_id, fmt, size, fname),
        )
        return max(self.size_map[book_id].values())


class IdentifiersTable(ManyToManyTable):
    supports_notes = False
    book_col_map: dict[int, dict[str, str]]
    col_book_map: dict[str, set[int]]

    def read_id_maps(self, db: DB) -> None:
        pass

    def fix_case_duplicates(self, db: DB) -> None:
        pass

    def read_maps(self, db: DB) -> None:
        self.book_col_map = defaultdict(dict)
        self.col_book_map = defaultdict(set)
        for book, typ, val in db.execute('SELECT book, type, val FROM identifiers'):
            if typ is not None and val is not None:
                self.col_book_map[typ].add(book)
                self.book_col_map[book][typ] = val

    def remove_books(self, book_ids: Iterable[int], db: DB) -> set[str]:  # ty: ignore[incompatible-method-override]
        clean = set()
        for book_id in book_ids:
            item_map = self.book_col_map.pop(book_id, {})
            for item_id in item_map:
                try:
                    self.col_book_map[item_id].discard(book_id)
                except KeyError:
                    clean.add(item_id)
                else:
                    if not self.col_book_map[item_id]:
                        del self.col_book_map[item_id]
                        clean.add(item_id)
        return clean

    def remove_items(self, item_ids: Collection[int], db: DB, restrict_to_book_ids: AbstractSet[int] | None = None) -> set[int]:
        raise NotImplementedError('Direct deletion of identifiers is not implemented')

    def rename_item(self, item_id: int, new_name: str, db: DB) -> tuple[set[int], int]:
        raise NotImplementedError('Cannot rename identifiers')

    def all_identifier_types(self) -> frozenset[str]:

        return frozenset(k for k, v in self.col_book_map.items() if v)
