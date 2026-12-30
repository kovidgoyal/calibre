#!/usr/bin/env python
# License: GPL v3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import os
import time
import traceback
from functools import lru_cache
from io import BytesIO
from operator import itemgetter
from threading import Thread
from typing import TYPE_CHECKING, TypedDict

from calibre.db.annotations import annotations_as_copied_list, merge_annot_lists, merge_annotations
from calibre.gui2.viewer.convert_book import update_book
from calibre.gui2.viewer.integration import save_annotations_list_to_library
from calibre.gui2.viewer.save_worker import SaveWorker
from calibre.srv.render_book import EPUB_FILE_TYPE_MAGIC
from calibre.utils.filenames import atomic_rename
from calibre.utils.lock import ExclusiveFile
from calibre.utils.serialize import json_dumps, json_loads
from calibre.utils.zipfile import ZipFile, safe_replace
from polyglot.binary import as_base64_bytes

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator
    from unittest import TestSuite

    from calibre.gui2.viewer import BookLibraryDetails, CurrentBookData, LastReadData
    from calibre.gui2.viewer.book_storage import CalibreData

    AnnotationsList = tuple[tuple[dict, float], ...]

    class AnnotationsSaveRequest(TypedDict):
        annotations_list: AnnotationsList
        annotations_path_key: str
        book_library_details: BookLibraryDetails | None
        pathtoebook: str
        in_book_file: bool
        sync_annots_user: str
        calibre_data: CalibreData
        last_read_data: LastReadData


parse_annotations = json_loads


class DamagedAnnotationsFile(ValueError):
    pass


def merge_annotations_file(path: str, annots_map: dict[str, list[dict]]) -> None:
    """
    Merge the annotations from the file at path, if it exists, into annots_map.
    A file that cannot be parsed is renamed, so that it is not overwritten, and
    DamagedAnnotationsFile is raised.
    """
    try:
        with open(path, 'rb') as f:
            raw = f.read()
    except FileNotFoundError:
        return
    try:
        merged = {k: list(v) for k, v in annots_map.items()}
        merge_annotations(parse_annotations(raw), merged)
        tuple(annotations_as_copied_list(merged))  # check the timestamps are valid
    except (ValueError, TypeError, KeyError, AttributeError) as err:
        backup = f'{path}.damaged-{time.time_ns()}'
        os.replace(path, backup)
        raise DamagedAnnotationsFile(f'The annotations file {path} is damaged, it has been renamed to: {backup}') from err
    annots_map.update(merged)


def save_annotations_to_file(annotations_path_key: str, annotations_list: AnnotationsList) -> AnnotationsList:
    """
    Merge annotations_list with the annotations already in the file, which could
    have been written by another viewer process, and return the result.
    """
    base = annotations_dir()
    path = os.path.join(base, annotations_path_key)
    with ExclusiveFile(base + '.lock'):
        annots_map: dict[str, list[dict]] = {}
        # Merged first so that it wins over the file when timestamps are equal
        merge_annotations((annot for annot, seconds in annotations_list), annots_map)
        try:
            merge_annotations_file(path, annots_map)
        except DamagedAnnotationsFile:
            traceback.print_exc()
        merged = tuple(annotations_as_copied_list(annots_map))
        # Write atomically so that the file is never read partially written
        tmp = f'{path}.{os.getpid()}.tmp'
        with open(tmp, 'wb') as f:
            f.write(annot_list_as_bytes(merged))
        atomic_rename(tmp, path)
    return merged


@lru_cache(maxsize=2)
def annotations_dir() -> str:
    from calibre.gui2.viewer.web_view import viewer_config_dir

    return os.path.join(viewer_config_dir, 'annots')


def annot_list_as_bytes(annots: Iterable[tuple[dict, float]]) -> bytes:
    return json_dumps(tuple(annot for annot, seconds in annots))


def split_lines(chunk: bytes, length: int = 80) -> Iterator[bytes]:
    pos = 0
    while pos < len(chunk):
        yield chunk[pos : pos + length]
        pos += length


def save_annots_to_epub(path: str, serialized_annots: bytes) -> None:
    serialized_annots = EPUB_FILE_TYPE_MAGIC + b'\n'.join(split_lines(as_base64_bytes(serialized_annots)))
    safe_replace(path, 'META-INF/calibre_bookmarks.txt', BytesIO(serialized_annots), add_missing=True)


def save_annotations(
    annotations_list: AnnotationsList,
    annotations_path_key: str,
    bld: BookLibraryDetails | None,
    pathtoebook: str,
    in_book_file: bool,
    sync_annots_user: str,
    calibre_data: CalibreData,
    last_read_data: LastReadData | None = None,
) -> None:
    # A failure to write to one destination must not prevent writing to the others
    try:
        annotations_list = save_annotations_to_file(annotations_path_key, annotations_list)
    except Exception:
        traceback.print_exc()
    annots = annot_list_as_bytes(annotations_list)
    if in_book_file and os.access(pathtoebook, os.W_OK):
        try:
            before_stat = os.stat(pathtoebook)
            # Write to the target of symlinks, rather than replacing them
            save_annots_to_epub(os.path.realpath(pathtoebook), annots)
            update_book(pathtoebook, before_stat, {'calibre-book-annotations.json': annots})
        except Exception:
            traceback.print_exc()
    if bld:
        save_annotations_list_to_library(bld, annotations_list, sync_annots_user, calibre_data=calibre_data, last_read_data=last_read_data)


class AnnotationsSaveWorker(SaveWorker['AnnotationsSaveRequest']):
    def __init__(self) -> None:
        SaveWorker.__init__(self, 'AnnotSaveWorker')

    def key_for(self, req: AnnotationsSaveRequest) -> str:
        # The viewer reuses this worker when switching books.
        return req['annotations_path_key']

    def combine(self, previous: AnnotationsSaveRequest, req: AnnotationsSaveRequest) -> AnnotationsSaveRequest:
        # A later save must not cancel a pending write into the book file
        req['in_book_file'] = req['in_book_file'] or previous['in_book_file']
        return req

    def write(self, req: AnnotationsSaveRequest) -> None:
        save_annotations(
            req['annotations_list'],
            req['annotations_path_key'],
            req['book_library_details'],
            req['pathtoebook'],
            req['in_book_file'],
            req['sync_annots_user'],
            req['calibre_data'],
            req['last_read_data'],
        )

    def save_annotations(self, current_book_data: CurrentBookData, in_book_file: bool = True, sync_annots_user: str = '') -> None:
        amap = current_book_data['annotations_map']
        alist = tuple(annotations_as_copied_list(amap))
        last_read_data: LastReadData = {}
        if (lr := amap.get('last-read')) and (pos_frac := current_book_data.get('pos_frac')) is not None:
            last_read_data['cfi'] = lr[0]['pos']
            last_read_data['timestamp'] = lr[0]['timestamp']
            last_read_data['pos_frac'] = pos_frac or 0.0
        ebp = current_book_data['pathtoebook']
        ext = ebp.rpartition('.')[-1].lower()
        can_save_in_book_file = ext in ('epub', 'kepub')
        self.put({
            'annotations_list': alist,
            'annotations_path_key': current_book_data['annotations_path_key'],
            'book_library_details': current_book_data['book_library_details'],
            'pathtoebook': current_book_data['pathtoebook'],
            'in_book_file': in_book_file and can_save_in_book_file,
            'sync_annots_user': sync_annots_user,
            'calibre_data': {
                'library_id': current_book_data.get('calibre_library_id'),
                'book_id': current_book_data.get('calibre_book_id'),
                'book_fmt': current_book_data.get('calibre_book_fmt'),
                'book_uuid': current_book_data.get('calibre_book_uuid'),
            },
            'last_read_data': last_read_data,
        })


def find_tests() -> TestSuite:
    import unittest

    def bm(title: str, bmid: int, year: int = 20, first_cfi_number: int = 1) -> dict[str, object]:
        return {
            'title': title,
            'id': bmid,
            'timestamp': f'20{year}-06-29T03:21:48.895323+00:00',
            'pos_type': 'epubcfi',
            'pos': f'epubcfi(/{first_cfi_number}/4/8)',
        }

    def hl(uuid: str, hlid: int, year: int = 20, first_cfi_number: int = 1) -> dict[str, object]:
        return {
            'uuid': uuid,
            'id': hlid,
            'timestamp': f'20{year}-06-29T03:21:48.895323+00:00',
            'start_cfi': f'epubcfi(/{first_cfi_number}/4/8)',
        }

    class AnnotationsTest(unittest.TestCase):
        def test_bookmark_title_characters(self) -> None:
            from calibre.ebooks.oeb.iterator.bookmarks import BM_FIELD_SEP, BookmarksMixin, parse_bookmarks

            for title in ('x^2', 'A^1#B', 'a' + BM_FIELD_SEP + 'b'):
                raw = BookmarksMixin().serialize_bookmarks([{'type': 'cfi', 'title': title, 'spine': 2, 'pos': '/4/6[a^]b]'}])
                self.assertEqual(list(parse_bookmarks(raw.encode())), [{'type': 'cfi', 'title': title, 'spine': 2, 'pos': '/4/6[a^]b]'}])

            self.assertEqual(list(parse_bookmarks('x^2^3#start')), [{'type': 'legacy', 'title': 'x^2', 'spine': 3, 'pos': 'start'}])
            pos = BM_FIELD_SEP.join(('start', 'word', 'end'))
            self.assertEqual(list(parse_bookmarks('A^3#' + pos)), [{'type': 'legacy', 'title': 'A', 'spine': 3, 'pos': pos}])

        def test_pending_annotation_saves(self) -> None:
            from tempfile import TemporaryDirectory
            from unittest.mock import patch

            worker = AnnotationsSaveWorker()
            # Queue all three before starting the worker so they are drained together.
            for book, bookmark_id, in_book_file in (('one', 1, True), ('two', 2, False), ('one', 3, False)):
                worker.save_annotations(
                    {
                        'annotations_map': {'bookmark': [bm(book, bookmark_id)]},
                        'annotations_path_key': book + '.json',
                        'book_library_details': None,
                        'pathtoebook': book + '.epub',
                    },
                    in_book_file=in_book_file,
                )
            with (
                TemporaryDirectory() as d,
                patch(f'{__name__}.annotations_dir', return_value=d),
                patch(f'{__name__}.save_annotations', wraps=save_annotations) as save,
            ):
                worker.start()
                worker.shutdown()
                # Books are written in the order of their latest save
                # and a pending write into the book file is not lost
                self.assertEqual([(c.args[1], c.args[4]) for c in save.call_args_list], [('two.json', False), ('one.json', True)])
                for book, bookmark_id in (('one', 3), ('two', 2)):
                    with open(os.path.join(d, book + '.json'), 'rb') as f:
                        self.assertEqual(parse_annotations(f.read()), [dict(bm(book, bookmark_id), type='bookmark')])

        def test_wait_until_saved(self) -> None:
            from threading import Event
            from unittest.mock import patch

            worker = AnnotationsSaveWorker()
            gate = Event()
            with patch(f'{__name__}.save_annotations', side_effect=lambda *a: gate.wait()):
                worker.start()
                worker.save_annotations({'annotations_map': {}, 'annotations_path_key': 'one.json', 'book_library_details': None, 'pathtoebook': 'one.epub'})
                waiter = Thread(target=worker.wait_until_saved, args=('one.json',), daemon=True)
                waiter.start()
                worker.wait_until_saved('two.json')  # other books are not waited for
                waiter.join(0.01)
                self.assertTrue(waiter.is_alive())
                gate.set()
                waiter.join(10)
                self.assertFalse(waiter.is_alive())
                worker.shutdown()

        def test_save_destinations_are_independent(self) -> None:
            from tempfile import TemporaryDirectory
            from unittest.mock import patch

            with (
                TemporaryDirectory() as d,
                patch(f'{__name__}.annotations_dir', return_value=os.path.join(d, 'missing')),
                patch(f'{__name__}.save_annotations_list_to_library') as to_library,
                patch(f'{__name__}.update_book'),
                patch('traceback.print_exc') as errors,
            ):
                book, link = os.path.join(d, 'book.epub'), os.path.join(d, 'link.epub')
                with open(book, 'wb') as f:
                    f.write(b'not a zip file')
                bld: BookLibraryDetails = {'dbpath': '', 'book_id': 1, 'fmt': 'EPUB', 'library_id': ''}
                save_annotations((), 'k.json', bld, book, True, '', {})
                self.assertEqual((errors.call_count, to_library.call_count), (2, 1))
                if hasattr(os, 'symlink') and os.name != 'nt':
                    os.remove(book)
                    with ZipFile(book, 'w') as zf:
                        zf.writestr('mimetype', 'application/epub+zip')
                    os.symlink(book, link)
                    save_annotations((), 'k.json', None, link, True, '', {})
                    self.assertTrue(os.path.islink(link))
                    with ZipFile(book) as zf:
                        self.assertIn('META-INF/calibre_bookmarks.txt', zf.namelist())

        def test_saving_merges_with_the_file(self) -> None:
            from tempfile import TemporaryDirectory
            from unittest.mock import patch

            def alist(*annots: dict[str, object]) -> AnnotationsList:
                return tuple(annotations_as_copied_list({'bookmark': list(annots)}))

            def titles(annots: AnnotationsList) -> dict[str, object]:
                return {a['title']: a.get('removed', False) for a, seconds in annots}

            with TemporaryDirectory() as d, patch(f'{__name__}.annotations_dir', return_value=os.path.join(d, 'a')):
                os.mkdir(annotations_dir())
                save_annotations_to_file('k.json', alist(bm('mine', 1), bm('other', 2)))
                # Another process that does not know about 'other' and has removed 'mine'
                merged = save_annotations_to_file('k.json', alist(dict(bm('mine', 1, 30), removed=True)))
                self.assertEqual(titles(merged), {'mine': True, 'other': False})
                path = os.path.join(annotations_dir(), 'k.json')
                with open(path, 'wb') as f:
                    f.write(b'[{"type": "bookmark"')
                with self.assertRaises(DamagedAnnotationsFile):
                    merge_annotations_file(path, {})
                backups = [x for x in os.listdir(annotations_dir()) if x.startswith('k.json.damaged-')]
                self.assertEqual((len(backups), os.path.exists(path)), (1, False))

        def test_merge_annotations(self) -> None:
            for atype in 'bookmark highlight'.split():
                f = bm if atype == 'bookmark' else hl
                a = [
                    f('one', 1, 20, 2),
                    f('two', 2, 20, 4),
                    f('a', 3, 20, 16),
                ]
                b = [
                    f('one', 10, 30, 2),
                    f('two', 20, 10, 4),
                    f('b', 30, 20, 8),
                ]
                c = merge_annot_lists(a, b, atype)
                self.assertEqual(tuple(map(itemgetter('id'), c)), (10, 2, 30, 3))

    return unittest.TestLoader().loadTestsFromTestCase(AnnotationsTest)
