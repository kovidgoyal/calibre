#!/usr/bin/env python
# License: GPL v3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import filecmp
import os
from collections import defaultdict
from typing import TYPE_CHECKING, cast

from calibre.db.annotations import safe_timestamp_sort_key
from calibre.db.utils import find_identical_books
from calibre.utils.config import prefs
from calibre.utils.date import now

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterable
    from typing import TypedDict

    from calibre.db.backend import JSONDict
    from calibre.db.cache import Cache
    from calibre.db.legacy import LibraryDatabase
    from calibre.db.utils import IdenticalBooksData
    from calibre.ebooks.metadata.book.base import Metadata

    class CopyResult(TypedDict):
        book_id: int
        title: str
        authors: list[str]
        author: str
        action: str
        new_book_id: int | None


source_removal_actions = frozenset({'add', 'automerge'})


def merge_extra_files(newdb: Cache, book_id: int, extra_file_map: dict[str, str]) -> None:
    # Files with content identical to an existing extra file are skipped, so
    # that repeated copies do not accumulate merge conflict duplicates.
    # Conflicting files are auto-renamed so that no data is ever discarded.
    existing = newdb.list_extra_files(book_id)
    to_add: dict[str, str] = {}
    for relpath, path in extra_file_map.items():
        size = os.path.getsize(path)
        if not any(ef.stat_result.st_size == size and filecmp.cmp(path, ef.file_path, shallow=False) for ef in existing):
            to_add[relpath] = path
    if to_add:
        newdb.add_extra_files(book_id, to_add, replace=False, auto_rename=True)


def merge_annotations(
    db: Cache,
    book_id: int,
    newdb: Cache,
    dest_book_ids: Collection[int],
    format_map: dict[str, str],
    adapt: Callable[[list[JSONDict], dict[str, list[JSONDict]]], list[JSONDict]] | None = None,
) -> None:
    # A move removes the source even when no new book is added, so annotations
    # must follow their format. Positions are only meaningful in the file they
    # were made in, so destination books that do not end up with the incoming
    # file (because theirs was kept) do not get its annotations. Each reader's
    # annotations are merged with their own, including deletion markers.
    groups = defaultdict(list)
    for item in db.all_annotations_for_book(book_id):
        groups[item['format'].upper(), item['user_type'], item['user']].append(item['annotation'])
    for (fmt, user_type, user), annotations in groups.items():
        path = format_map.get(fmt)
        if path is None:
            continue
        for dest_id in dest_book_ids:
            dest_path = newdb.format_abspath(dest_id, fmt)
            if dest_path and filecmp.cmp(path, dest_path, shallow=False):
                incoming = annotations
                if adapt is not None:
                    incoming = adapt(annotations, newdb.annotations_map_for_book(dest_id, fmt, user_type=user_type, user=user))
                newdb.merge_annotations_for_book(dest_id, fmt, incoming, user_type=user_type, user=user)


def keep_all_bookmarks(incoming: list[JSONDict], existing: dict[str, list[JSONDict]]) -> list[JSONDict]:
    # Bookmarks are identified only by their title, and unrelated records often
    # use the same titles, such as the ones suggested by the viewer. So rather
    # than letting one bookmark replace or delete another, rename the incoming
    # one. Highlights have unique ids and need no changes.
    by_title = {b['title']: b for b in existing.get('bookmark', ())}
    taken = set(by_title) | {a['title'] for a in incoming if a['type'] == 'bookmark'}

    def is_same_place(a: JSONDict, b: JSONDict | None) -> bool:
        return b is not None and not b.get('removed') and (a.get('pos_type'), a.get('pos')) == (b.get('pos_type'), b.get('pos'))

    ans: list[JSONDict] = []
    for annot in incoming:
        if annot['type'] != 'bookmark':
            ans.append(annot)
            continue
        if annot.get('removed'):
            continue
        title = annot['title']
        current = by_title.get(title)
        # A deletion marker older than the bookmark can simply be replaced
        if current is None or (current.get('removed') and safe_timestamp_sort_key(annot) > safe_timestamp_sort_key(current)):
            ans.append(annot)
            continue
        number = 1
        while not is_same_place(annot, current):
            number += 1
            new_title = f'{title} ({number})'
            current = by_title.get(new_title)
            if new_title not in taken:
                taken.add(new_title)
                ans.append(annot | {'title': new_title})
                break
    return ans


def merge_annotations_within_library(db: Cache, dest_id: int, src_ids: Iterable[int]) -> None:
    for src_id in src_ids:
        format_map = {fmt.upper(): path for fmt in db.formats(src_id) if (path := db.format_abspath(src_id, fmt))}
        merge_annotations(db, src_id, db, (dest_id,), format_map, adapt=keep_all_bookmarks)


def automerge_book(
    automerge_action: str,
    book_id: int,
    mi: Metadata,
    identical_book_list: Collection[int],
    newdb: Cache,
    format_map: dict[str, str],
    extra_file_map: dict[str, str],
) -> int | None:
    seen_fmts: set[str] = set()
    for identical_book in identical_book_list:
        seen_fmts |= {fmt.upper() for fmt in newdb.formats(identical_book)}
    incoming_fmts = {fmt.upper() for fmt in format_map}
    # If there is at least one duplicate format, create a new record and put
    # the incoming formats and extra files into it. We should arguably put
    # only the duplicate formats, but no real harm is done by having all
    # formats
    create_new_record = automerge_action == 'new record' and bool(incoming_fmts & seen_fmts)
    replace = automerge_action == 'overwrite'
    for identical_book in identical_book_list:
        for fmt, path in format_map.items():
            newdb.add_format(identical_book, fmt, path, replace=replace, run_hooks=False)
        # Extra files are merged regardless of whether any formats were added,
        # as otherwise they would be lost when moving books between libraries
        if extra_file_map and not create_new_record:
            merge_extra_files(newdb, identical_book, extra_file_map)
        if mi.cover_data[1] and not newdb.field_for('cover', identical_book):
            newdb.set_cover({identical_book: mi.cover_data[1]})

    if create_new_record:
        new_book_id = newdb.add_books(
            [(mi, format_map)],
            add_duplicates=True,
            apply_import_tags=prefs['add_new_book_tags_when_importing_books'],
            preserve_uuid=False,
            run_hooks=False,
        )[0][0]
        if extra_file_map:
            newdb.add_extra_files(new_book_id, extra_file_map)
        return new_book_id


def postprocess_copy(
    book_id: int,
    new_book_id: int | None,
    new_authors: Collection[str],
    db: Cache,
    newdb: Cache,
    identical_books_data: IdenticalBooksData | None,
    duplicate_action: str,
) -> None:
    if not new_book_id:
        return
    if new_authors:
        author_id_map = db.get_item_ids('authors', new_authors)
        sort_map: dict[int, str] = {}
        for author, aid in author_id_map.items():
            if aid is not None:
                adata = db.author_data((aid,)).get(aid)
                if adata is not None:
                    aid = newdb.get_item_id('authors', author)
                    if aid is not None:
                        asv = adata.get('sort')
                        if asv:
                            sort_map[aid] = asv
        if sort_map:
            newdb.set_sort_for_authors(sort_map, update_books=False)

    co = db.conversion_options(book_id)
    if co is not None:
        newdb.set_conversion_options({new_book_id: co})
    annots = db.all_annotations_for_book(book_id)
    if annots:
        newdb.restore_annotations(new_book_id, annots)
    if identical_books_data is not None and duplicate_action != 'add':
        newdb.update_data_for_find_identical_books(new_book_id, identical_books_data)


def copy_one_book(
    book_id: int,
    src_db: Cache | LibraryDatabase,
    dest_db: Cache | LibraryDatabase,
    duplicate_action: str = 'add',
    automerge_action: str = 'overwrite',
    preserve_date: bool = True,
    identical_books_data: IdenticalBooksData | None = None,
    preserve_uuid: bool = False,
) -> CopyResult:
    db = src_db.new_api
    newdb = dest_db.new_api
    with db.safe_read_lock, newdb.write_lock:
        mi = db.get_metadata(book_id, get_cover=True, cover_as_data=True)
        if not preserve_date:
            mi.timestamp = now()
        format_map: dict[str, str] = {}
        fmts = list(db.formats(book_id, verify_formats=False))
        extra_file_map: dict[str, str] = {}
        for ef in db.list_extra_files(book_id):
            extra_file_map[ef.relpath] = ef.file_path
        for fmt in fmts:
            path = db.format_abspath(book_id, fmt)
            if path:
                format_map[fmt.upper()] = path
        identical_book_list: set[int] = set()
        new_authors = {k for k, v in newdb.get_item_ids('authors', mi.authors).items() if v is None}
        new_book_id = None
        return_data: CopyResult = {
            'book_id': book_id,
            'title': mi.title,
            'authors': mi.authors,
            'author': cast('str', mi.format_field('authors')[1]),  # authors is never null, so this is never None
            'action': 'add',
            'new_book_id': None,
        }
        if duplicate_action != 'add':
            # Scanning for dupes can be slow on a large library so
            # only do it if the option is set
            if identical_books_data is None:
                identical_books_data = newdb.data_for_find_identical_books()
            identical_book_list = find_identical_books(mi, identical_books_data)
            if identical_book_list:  # books with same author and nearly same title exist in newdb
                if duplicate_action == 'add_formats_to_existing':
                    new_book_id = automerge_book(automerge_action, book_id, mi, identical_book_list, newdb, format_map, extra_file_map)
                    return_data['action'] = 'automerge'
                    return_data['new_book_id'] = new_book_id
                    if new_book_id is None:
                        merge_annotations(db, book_id, newdb, identical_book_list, format_map)
                    else:
                        postprocess_copy(book_id, new_book_id, new_authors, db, newdb, identical_books_data, duplicate_action)
                else:
                    return_data['action'] = 'duplicate'
                return return_data

        new_book_id = newdb.add_books(
            [(mi, format_map)],
            add_duplicates=True,
            apply_import_tags=prefs['add_new_book_tags_when_importing_books'],
            preserve_uuid=preserve_uuid,
            run_hooks=False,
        )[0][0]
        bp = db.get_book_path(book_id, sep='/', unsafe=True)
        if bp:
            for relpath, src_path, stat_result in db.backend.iter_extra_files(book_id, bp, db.fields['formats'], yield_paths=True):
                nbp = newdb.field_for('path', new_book_id)
                if nbp:
                    newdb.backend.add_extra_file(relpath, src_path, nbp)
        postprocess_copy(book_id, new_book_id, new_authors, db, newdb, identical_books_data, duplicate_action)
        return_data['new_book_id'] = new_book_id
        return return_data
