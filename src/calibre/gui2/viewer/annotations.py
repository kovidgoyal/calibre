#!/usr/bin/env python
# License: GPL v3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import os
from collections import Counter
from functools import lru_cache
from io import BytesIO
from operator import itemgetter
from queue import Empty, Queue, ShutDown
from threading import Condition, Thread
from typing import TYPE_CHECKING, TypedDict

from calibre.db.annotations import annotations_as_copied_list, merge_annot_lists
from calibre.gui2.viewer.convert_book import update_book
from calibre.gui2.viewer.integration import save_annotations_list_to_library
from calibre.srv.render_book import EPUB_FILE_TYPE_MAGIC
from calibre.utils.filenames import atomic_rename
from calibre.utils.serialize import json_dumps, json_loads
from calibre.utils.zipfile import safe_replace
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
    annots = annot_list_as_bytes(annotations_list)
    path = os.path.join(annotations_dir(), annotations_path_key)
    # Write atomically so that the file is never read partially written
    tmp = f'{path}.{os.getpid()}.tmp'
    with open(tmp, 'wb') as f:
        f.write(annots)
    atomic_rename(tmp, path)
    if in_book_file and os.access(pathtoebook, os.W_OK):
        before_stat = os.stat(pathtoebook)
        save_annots_to_epub(pathtoebook, annots)
        update_book(pathtoebook, before_stat, {'calibre-book-annotations.json': annots})
    if bld:
        save_annotations_list_to_library(bld, annotations_list, sync_annots_user, calibre_data=calibre_data, last_read_data=last_read_data)


class AnnotationsSaveWorker(Thread):
    def __init__(self) -> None:
        Thread.__init__(self, name='AnnotSaveWorker')
        self.daemon = True
        self.queue: Queue[AnnotationsSaveRequest] = Queue()
        # Number of requests not yet written, per annotations_path_key
        self.unsaved: Counter[str] = Counter()
        self.unsaved_changed = Condition()

    def shutdown(self) -> None:
        self.queue.shutdown(immediate=False)
        self.join()

    def wait_until_saved(self, annotations_path_key: str) -> None:
        """Block until all queued saves for the specified book have been written"""
        with self.unsaved_changed:
            self.unsaved_changed.wait_for(lambda: not self.unsaved[annotations_path_key])

    def run(self) -> None:
        while True:
            pending: dict[str, AnnotationsSaveRequest] = {}
            num_requests: Counter[str] = Counter()
            try:
                req = self.queue.get()
            except ShutDown:
                break
            while True:
                # The viewer reuses this worker when switching books.
                key = req['annotations_path_key']
                num_requests[key] += 1
                # pop() so that books are written in the order of their latest save
                if previous := pending.pop(key, None):
                    # A later save must not cancel a pending write into the book file
                    req['in_book_file'] = req['in_book_file'] or previous['in_book_file']
                pending[key] = req
                try:
                    req = self.queue.get_nowait()
                except Empty, ShutDown:
                    break
            for key, req in pending.items():
                try:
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
                except Exception:
                    import traceback

                    traceback.print_exc()
                with self.unsaved_changed:
                    self.unsaved[key] -= num_requests[key]
                    self.unsaved_changed.notify_all()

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
        with self.unsaved_changed:
            self.unsaved[current_book_data['annotations_path_key']] += 1
        self.queue.put({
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
