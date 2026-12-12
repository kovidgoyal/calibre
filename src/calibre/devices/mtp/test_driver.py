#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Tests for the MTP driver that do not need a connected device.
"""

import unittest
from io import BytesIO
from typing import IO, TYPE_CHECKING
from unittest.mock import patch

from calibre.devices.mtp.books import Book, BookList, JSONCodec
from calibre.devices.mtp.driver import MTP_DEVICE, UploadProgress
from calibre.devices.mtp.filesystem_cache import FilesystemCache
from calibre.ebooks.metadata.book.base import Metadata

if TYPE_CHECKING:
    from collections.abc import Sequence

    from calibre.devices.mtp.filesystem_cache import FileOrFolder, MTPEntry


class TestUploadProgress(unittest.TestCase):
    def test_upload_progress(self) -> None:
        reports: list[tuple[float, str]] = []
        now = [100.0]
        with patch('calibre.devices.mtp.driver.time.monotonic', lambda: now[0]):
            p = UploadProgress(lambda frac, msg: reports.append((frac, msg)), 1, 4, 'A Title')
            # Reports within the throttle interval are dropped
            p(10, 100)
            self.assertEqual(reports, [])
            now[0] += 1
            p(50, 100)
            self.assertEqual(len(reports), 1)
            self.assertAlmostEqual(reports[0][0], 1.5 / 4)
            self.assertIn('A Title', reports[0][1])
            p(60, 100)
            self.assertEqual(len(reports), 1)
            # Fractions are clamped and zero sized files do not divide by zero
            now[0] += 1
            p(200, 100)
            self.assertAlmostEqual(reports[-1][0], 2 / 4)
            now[0] += 1
            p(0, 0)
            self.assertAlmostEqual(reports[-1][0], 2 / 4)


class FakeKindle(MTP_DEVICE):
    """An MTP driver backed by an in-memory device filesystem, where the
    contents of .sdr folders are not in the FilesystemCache, as when scanning a
    real Kindle."""

    STORAGE_ID = 1

    def __init__(self, paths: Sequence[str]) -> None:
        MTP_DEVICE.__init__(self, None)
        self.current_vid = 0x1949
        self.device_entries: dict[int, dict[str, object]] = {}
        self.deleted_paths: list[str] = []
        folder_ids: dict[str, int] = {}
        for path in paths:
            parts = path.split('/')
            for i, name in enumerate(parts):
                key = '/'.join(parts[: i + 1])
                is_folder = i < len(parts) - 1 or path.endswith('.sdr')
                if key not in folder_ids:
                    oid = len(self.device_entries) + 100
                    pid = folder_ids['/'.join(parts[:i])] if i else 0
                    self.device_entries[oid] = {'id': oid, 'parent_id': pid, 'name': name, 'is_folder': is_folder, 'path': key}
                    folder_ids[key] = oid
        storage: dict[str, object] = {'id': self.STORAGE_ID, 'name': 'Main', 'is_folder': True, 'can_delete': False, 'is_system': True}
        cached = [{**e, 'storage_id': self.STORAGE_ID} for e in self.device_entries.values() if '.sdr/' not in str(e['path'])]
        self._fake_cache = FilesystemCache([storage], cached)

    @property
    def filesystem_cache(self) -> FilesystemCache:
        return self._fake_cache

    def list_mtp_folder_by_name(self, parent: FileOrFolder, *names: str) -> Sequence[MTPEntry]:
        folder = self.device_entries[int(parent.object_id)]
        for name in names:
            folder = next(e for e in self.device_entries.values() if e['parent_id'] == folder['id'] and e['name'] == name)
        # Like on Windows, there is no storage_id in the entries
        return [e for e in self.device_entries.values() if e['parent_id'] == folder['id']]

    def delete_file_or_folder(self, obj: FileOrFolder) -> FileOrFolder | None:
        oid = int(obj.object_id)
        if any(e['parent_id'] == oid for e in self.device_entries.values()):
            raise ValueError(f'Cannot delete {obj.full_path} as it is not empty')
        self.deleted_paths.append(str(self.device_entries.pop(oid)['path']))
        parent = obj.parent
        assert parent is not None
        parent.remove_child(obj)
        return parent

    def delete_kindle_cover_thumbnail_for(self, storage: FileOrFolder, mtp_relpath: Sequence[str]) -> None:
        pass

    def book(self, path: str) -> FileOrFolder:
        storage = self.filesystem_cache.entries[0]
        ans = storage.find_path(path.split('/'))
        assert ans is not None
        return ans

    def remaining(self) -> set[str]:
        return {str(e['path']) for e in self.device_entries.values()}


class TestDeleteBooks(unittest.TestCase):
    def test_kindle_sidecar_folders_are_deleted(self) -> None:
        dev = FakeKindle((
            'documents/A/one.azw3',
            'documents/A/one.sdr/one.apnx',
            'documents/A/one.sdr/assets/metadata.kfx',
            'documents/B/two.azw3',
            'documents/B/two.pdf',
            'documents/B/two.sdr/two.apnx',
            'documents/other.txt',
        ))
        dev.delete_books([dev.book('documents/A/one.azw3').mtp_id_path, dev.book('documents/B/two.azw3').mtp_id_path])
        # The sidecar and then the now empty folder are deleted, but a sidecar
        # shared with another book is preserved
        self.assertEqual(
            dev.remaining(), {'documents', 'documents/other.txt', 'documents/B', 'documents/B/two.pdf', 'documents/B/two.sdr', 'documents/B/two.sdr/two.apnx'}
        )
        self.assertEqual(dev.deleted_paths[0], 'documents/A/one.azw3')
        self.assertEqual(dev.deleted_paths[-3:], ['documents/A/one.sdr', 'documents/A', 'documents/B/two.azw3'])

        # Non Kindle devices are left alone
        dev = FakeKindle(('documents/one.azw3', 'documents/one.sdr/one.apnx', 'documents/other.txt'))
        dev.current_vid = 0x1234
        dev.delete_books([dev.book('documents/one.azw3').mtp_id_path])
        self.assertEqual(dev.deleted_paths, ['documents/one.azw3'])


class FakeMetadataDevice(FakeKindle):
    """A non-Kindle MTP device with an in-memory metadata.calibre"""

    def __init__(self, paths: Sequence[str], cached_lpaths: Sequence[str]) -> None:
        FakeKindle.__init__(self, (*paths, 'metadata.calibre'))
        self.current_vid = 0x1234
        self._main_id = self.STORAGE_ID
        self.driveinfo = {'main': {}}
        self.metadata_reads: list[str] = []
        bl = BookList(self.STORAGE_ID)
        for lpath in cached_lpaths:
            b = Book(self.STORAGE_ID, lpath, other=Metadata('Cached'))
            b.size = 0
            bl.append(b)
        stream = BytesIO()
        JSONCodec().encode_to_file(stream, bl)
        self.metadata_cache: bytes | None = stream.getvalue()
        self.cache_written = False

    def get_mtp_file(self, f: FileOrFolder, stream: IO[bytes] | None = None, callback: object = None) -> BytesIO:
        assert f.name == 'metadata.calibre' and self.metadata_cache is not None
        return BytesIO(self.metadata_cache)

    def put_calibre_file(self, storage: FileOrFolder, key: str, stream: IO[bytes], size: int) -> None:
        self.metadata_cache = stream.read()
        self.cache_written = True

    def read_file_metadata(self, mtp_file: FileOrFolder) -> Metadata:
        self.metadata_reads.append('/'.join(mtp_file.full_path[1:]))
        return Metadata('Read')


class TestMetadataCache(unittest.TestCase):
    def test_lpath_case_is_preserved(self) -> None:
        from calibre.utils import icu

        orig_locale = icu._locale
        # The Turkish locale lower cases I to dotless i, which must not break
        # matching of cached entries
        icu.change_locale('tr')
        try:
            self.do_test_lpath_case_is_preserved()
        finally:
            icu.change_locale(orig_locale)

    def do_test_lpath_case_is_preserved(self) -> None:
        path = 'Books/Index/My Book.epub'
        # A cache with lower cased lpaths, as written by older calibre, still
        # matches and is migrated to the case reported by the device
        dev = FakeMetadataDevice((path,), (path.lower(),))
        bl = dev.books()
        self.assertEqual(dev.metadata_reads, [])
        self.assertEqual([(b.lpath, b.title) for b in bl], [(path, 'Cached')])
        self.assertTrue(dev.cache_written)
        # The migrated cache is stable
        dev.cache_written = False
        bl = dev.books()
        self.assertFalse(dev.cache_written)
        self.assertEqual([(b.lpath, b.title) for b in bl], [(path, 'Cached')])

        # Books not in the cache get the case reported by the device
        dev = FakeMetadataDevice((path,), ())
        self.assertEqual([b.lpath for b in dev.books()], [path])
        self.assertEqual(dev.metadata_reads, [path])

        # Uploaded books replace an existing entry that differs only in case
        dev = FakeMetadataDevice((path,), ())
        bl = BookList(dev.STORAGE_ID)
        bl.append(Book(dev.STORAGE_ID, path.lower(), other=Metadata('Old')))
        dev.add_books_to_metadata([(dev.book(path), 0)], [Metadata('New')], [bl])
        self.assertEqual([(b.lpath, b.title) for b in bl], [(path, 'New')])


def find_tests() -> unittest.TestSuite:
    ans = unittest.defaultTestLoader.loadTestsFromTestCase(TestUploadProgress)
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestDeleteBooks))
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestMetadataCache))
    return ans


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
