#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Tests for the MTP driver that do not need a connected device.
"""

import unittest
from typing import TYPE_CHECKING
from unittest.mock import patch

from calibre.devices.mtp.driver import MTP_DEVICE, UploadProgress
from calibre.devices.mtp.filesystem_cache import FilesystemCache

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


def find_tests() -> unittest.TestSuite:
    ans = unittest.defaultTestLoader.loadTestsFromTestCase(TestUploadProgress)
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestDeleteBooks))
    return ans


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
