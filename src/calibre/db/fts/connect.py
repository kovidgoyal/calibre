#!/usr/bin/env python
# License: GPL v3 Copyright: 2022, Kovid Goyal <kovid at kovidgoyal.net>

import builtins
import hashlib
import os
import sys
from contextlib import suppress
from itertools import count
from threading import Lock
from typing import TYPE_CHECKING

import apsw

from calibre.db import FTSQueryError
from calibre.db.annotations import unicode_normalize
from calibre.utils.date import EPOCH, utcnow

from .pool import Pool
from .schema_upgrade import SchemaUpgrade
from .snippets import MATCH_END, MATCH_START, snippets_from_highlighted_text

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Generator
    from typing import NotRequired, TypedDict, Unpack
    from weakref import ref

    from calibre.db.backend import Connection
    from calibre.db.cache import Cache
    from calibre.type_hints import PrintKwargs

    class FTSSearchResult(TypedDict):
        id: int
        book_id: int
        format: str
        text: str
        # Present only when more than one snippet is requested
        snippets: NotRequired[list[str]]


def print(*args: object, **kwargs: Unpack[PrintKwargs]) -> None:
    kwargs['file'] = sys.__stdout__
    builtins.print(*args, **kwargs)


class FTS:
    def __init__(self, dbref: ref[Cache]) -> None:
        self.dbref = dbref
        self.pool = Pool(dbref)
        self.init_lock = Lock()
        self.temp_table_counter = count()

    def initialize(self, conn: Connection) -> None:
        needs_dirty = False
        with self.init_lock:
            if conn.fts_dbpath is None:
                main_db_path = os.path.abspath(conn.db_filename('main'))
                dbpath = os.path.join(os.path.dirname(main_db_path), 'full-text-search.db')
                conn.execute('ATTACH DATABASE ? AS fts_db', (dbpath,))
                SchemaUpgrade(conn)
                conn.execute('UPDATE fts_db.dirtied_formats SET in_progress=FALSE WHERE in_progress=TRUE')
                num_dirty = conn.get('''SELECT COUNT(*) from fts_db.dirtied_formats''')[0][0]
                if not num_dirty:
                    num_indexed = conn.get('''SELECT COUNT(*) from fts_db.books_text''')[0][0]
                    if not num_indexed:
                        needs_dirty = True
                conn.fts_dbpath = dbpath
        if needs_dirty:
            self.dirty_existing()

    def get_connection(self) -> Connection:
        db = self.dbref()
        if db is None:
            raise RuntimeError('db has been garbage collected')
        ans = db.backend.get_connection()
        self.initialize(ans)
        return ans

    def dirty_existing(self) -> None:
        conn = self.get_connection()
        conn.execute('''
            INSERT OR IGNORE INTO fts_db.dirtied_formats(book, format)
            SELECT book, format FROM main.data;
        ''')

    def number_dirtied(self) -> int:
        conn = self.get_connection()
        return conn.get('''SELECT COUNT(*) from fts_db.dirtied_formats''')[0][0]  # ty: ignore[invalid-explicit-return]

    def all_currently_dirty(self) -> list[tuple[int, str]]:
        conn = self.get_connection()
        return conn.get('''SELECT book, format from fts_db.dirtied_formats''', all=True)  # ty: ignore[invalid-explicit-return]

    def clear_all_dirty(self) -> None:
        conn = self.get_connection()
        conn.execute('DELETE FROM fts_db.dirtied_formats')

    def vacuum(self) -> None:
        conn = self.get_connection()
        conn.execute('VACUUM fts_db')

    def remove_dirty(self, book_id: int, fmt: str) -> None:
        conn = self.get_connection()
        conn.execute('DELETE FROM fts_db.dirtied_formats WHERE book=? AND format=?', (book_id, fmt.upper()))

    def dirty_book(self, book_id: int, *fmts: str) -> None:
        conn = self.get_connection()
        for fmt in fmts:
            conn.execute('INSERT OR IGNORE INTO fts_db.dirtied_formats (book, format) VALUES (?, ?)', (book_id, fmt.upper()))

    def unindex(self, book_id: int, fmt: str | None = None) -> None:
        conn = self.get_connection()
        if fmt is None:
            conn.execute('DELETE FROM books_text WHERE book=?', (book_id,))
        else:
            conn.execute('DELETE FROM books_text WHERE book=? AND format=?', (book_id, fmt.upper()))

    def add_text(self, book_id: int, fmt: str, text: str, text_hash: str = '', fmt_size: int = 0, fmt_hash: str = '', err_msg: str = '') -> None:
        conn = self.get_connection()
        ts = (utcnow() - EPOCH).total_seconds()
        fmt = fmt.upper()
        if err_msg:
            conn.execute(
                'INSERT OR REPLACE INTO fts_db.books_text (book, timestamp, format, format_size, format_hash, err_msg) VALUES (?, ?, ?, ?, ?, ?)',
                (book_id, ts, fmt, fmt_size, fmt_hash, err_msg),
            )
        elif text:
            conn.execute(
                'INSERT OR REPLACE INTO fts_db.books_text '
                '(book, timestamp, format, format_size, format_hash, searchable_text, text_size, text_hash) VALUES '
                '(?, ?, ?, ?, ?, ?, ?, ?)',
                (book_id, ts, fmt, fmt_size, fmt_hash, text, len(text), text_hash),
            )
        else:
            conn.execute('DELETE FROM fts_db.dirtied_formats WHERE book=? AND format=?', (book_id, fmt))

    def get_next_fts_job(self) -> tuple[int, str] | tuple[None, None]:
        conn = self.get_connection()
        for book_id, fmt in conn.get('SELECT book,format FROM fts_db.dirtied_formats WHERE in_progress=FALSE ORDER BY id'):
            return book_id, fmt  # ty: ignore[invalid-explicit-return]
        return None, None

    def commit_result(self, book_id: int, fmt: str, fmt_size: int, fmt_hash: str, text: str, err_msg: str = '') -> None:
        conn = self.get_connection()
        text_hash = ''
        if text:
            text_hash = hashlib.sha1(text.encode('utf-8')).hexdigest()
            for x in conn.get('SELECT id FROM fts_db.books_text WHERE book=? AND format=? AND text_hash=?', (book_id, fmt, text_hash)):
                text = ''
                break
        self.add_text(book_id, fmt, text, text_hash, fmt_size, fmt_hash, err_msg)

    def queue_job(self, book_id: int, fmt: str, path: str, fmt_size: int, fmt_hash: str, start_time: float) -> bool:
        conn = self.get_connection()
        fmt = fmt.upper()
        for x in conn.get(
            'SELECT id FROM fts_db.books_text WHERE book=? AND format=? AND format_size=? AND format_hash=?',
            (book_id, fmt, fmt_size, fmt_hash),
        ):
            break
        else:
            self.pool.add_job(book_id, fmt, path, fmt_size, fmt_hash, start_time)
            conn.execute('UPDATE fts_db.dirtied_formats SET in_progress=TRUE WHERE book=? AND format=?', (book_id, fmt))
            return True
        self.remove_dirty(book_id, fmt)
        with suppress(OSError):
            os.remove(path)
        return False

    def search(
        self,
        fts_engine_query: str,
        use_stemming: bool,
        highlight_start: str | None,
        highlight_end: str | None,
        snippet_size: int | None,
        restrict_to_book_ids: Collection[int] | None,
        return_text: bool = True,
        process_each_result: Callable[[FTSSearchResult], FTSSearchResult] | None = None,
        max_snippets: int = 1,
    ) -> Generator[FTSSearchResult, bool | None]:
        if restrict_to_book_ids is not None and not restrict_to_book_ids:
            return
        fts_engine_query = unicode_normalize(fts_engine_query)
        fts_table = 'books_fts' + ('_stemmed' if use_stemming else '')
        data: list[str] = []
        # Set when more than one snippet is requested
        snippet_args: tuple[str, str, int, int] | None = None
        if return_text:
            text = 'books_text.searchable_text'
            if highlight_start is not None and highlight_end is not None:
                if snippet_size is not None:
                    snippet_size = max(1, min(snippet_size, 64))
                    text = f'''snippet("{fts_table}", 0, ?, ?, '…', {snippet_size})'''
                    if max_snippets > 1:
                        # The other snippets are cut from the highlighted full text
                        snippet_args = highlight_start, highlight_end, snippet_size, max_snippets
                        text += f''', highlight("{fts_table}", 0, ?, ?)'''
                        data.extend((MATCH_START, MATCH_END, MATCH_START, MATCH_END))
                    else:
                        data.extend((highlight_start, highlight_end))
                else:
                    text = f'''highlight("{fts_table}", 0, ?, ?)'''
                    data.extend((highlight_start, highlight_end))
            text = ', ' + text
        else:
            text = ''
        query = 'SELECT {0}.id, {0}.book, {0}.format {1} FROM {0} '.format('books_text', text)
        query += f' JOIN {fts_table} ON fts_db.books_text.id = {fts_table}.rowid'
        query += ' WHERE '
        conn = self.get_connection()
        temp_table_name = ''
        if restrict_to_book_ids:
            if len(restrict_to_book_ids) == 1:
                only_book = int(next(iter(restrict_to_book_ids)))
                query += f' fts_db.books_text.book == {only_book} AND '
            else:
                temp_table_name = f'fts_restrict_search_{next(self.temp_table_counter)}'
                conn.execute(f'CREATE TABLE temp.{temp_table_name}(x INTEGER)')
                conn.executemany(f'INSERT INTO temp.{temp_table_name} VALUES (?)', tuple((x,) for x in restrict_to_book_ids))
                query += f' fts_db.books_text.book IN temp.{temp_table_name} AND '
        query += f' "{fts_table}" MATCH ?'
        data.append(fts_engine_query)
        query += f' ORDER BY {fts_table}.rank '
        if temp_table_name:
            query += f'; DROP TABLE temp.{temp_table_name}'
        try:
            for record in conn.execute(query, tuple(data)):
                result: FTSSearchResult = {
                    'id': record[0],
                    'book_id': record[1],
                    'format': record[2],
                    'text': record[3] if return_text else '',
                }
                if snippet_args is not None:
                    start, end, size, limit = snippet_args
                    result['snippets'] = [
                        x.replace(MATCH_START, start).replace(MATCH_END, end) for x in snippets_from_highlighted_text(record[4], record[3], size, limit)
                    ]
                    result['text'] = result['snippets'][0]
                if process_each_result is not None:
                    result = process_each_result(result)
                ret = yield result
                if ret is True:
                    break
        except apsw.SQLError as e:
            raise FTSQueryError(fts_engine_query, query, e) from e

    def shutdown(self) -> None:
        self.pool.shutdown()
