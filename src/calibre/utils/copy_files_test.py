#!/usr/bin/env python
# License: GPLv3 Copyright: 2023, Kovid Goyal <kovid at kovidgoyal.net>

import os
import shutil
import tempfile
import time
import unittest
from contextlib import ExitStack, closing
from unittest.mock import patch

from calibre import walk
from calibre.constants import iswindows

from .copy_files import SourceDeletionFailed, WindowsFileCopier, copy_tree, rename_files
from .filenames import is_path_inside, nlinks_file, path_from_root

if iswindows:
    from calibre_extensions import winutil


class TestCopyFiles(unittest.TestCase):
    ae = unittest.TestCase.assertEqual

    def setUp(self) -> None:
        self.tdir = t = tempfile.mkdtemp()

        def wf(*parts: str) -> None:
            d = os.path.join(t, *parts)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            with open(d, 'w') as f:
                f.write(' '.join(parts))

        wf('base'), wf('src/one'), wf('src/sub/a')
        if not iswindows:
            os.symlink('sub/a', os.path.join(t, 'src/link'))

    def tearDown(self) -> None:
        if self.tdir:
            try:
                shutil.rmtree(self.tdir)
            except OSError:
                time.sleep(1)
                shutil.rmtree(self.tdir)
        self.tdir = ''

    def s(self, *path: str) -> str:
        return os.path.abspath(os.path.join(self.tdir, 'src', *path))

    def d(self, *path: str) -> str:
        return os.path.abspath(os.path.join(self.tdir, 'dest', *path))

    def file_data_eq(self, path: str) -> None:
        with open(self.s(path)) as src, open(self.d(path)) as dest:
            self.ae(src.read(), dest.read())

    def reset(self) -> None:
        self.tearDown()
        self.setUp()

    def test_renaming_of_files(self) -> None:
        for name in 'one two'.split():
            with open(os.path.join(self.tdir, name), 'w') as f:
                f.write(name)
        renames = {os.path.join(self.tdir, k): os.path.join(self.tdir, v) for k, v in {'one': 'One', 'two': 'three'}.items()}
        rename_files(renames)
        contents = set(os.listdir(self.tdir)) - {'base', 'src'}
        self.ae(contents, {'One', 'three'})

    def test_rooted_path_containment(self) -> None:
        root = os.path.join(self.tdir, 'Root')
        sibling = os.path.join(self.tdir, 'Root sibling')
        os.makedirs(root), os.makedirs(sibling)
        good = path_from_root(root, 'data/file.txt')
        self.ae(good, os.path.join(root, 'data', 'file.txt'))
        self.assertTrue(is_path_inside(root, good))
        self.assertTrue(is_path_inside(os.path.join(self.tdir, 'ROOT'), good, case_sensitive=False))
        for bad in (
            '../Root sibling/file.txt',
            'data/../../Root sibling/file.txt',
            '/tmp/x',
            'C:/x',
            'C:x',
            'data//x',
            'data/./x',
        ):
            with self.assertRaises(ValueError):
                path_from_root(root, bad)
        self.assertTrue(path_from_root(root, 'name:with-colon.txt').endswith('name:with-colon.txt'))
        with self.assertRaises(ValueError):
            path_from_root(root, 'name:with-colon.txt', reject_colon=True)
        with self.assertRaises(ValueError):
            path_from_root(root, 123)  # ty: ignore[invalid-argument-type]
        for q in ('./data/file.txt', '././data/file.txt', 'data/./file.txt', 'data//file.txt', './/data/file.txt', '.\\data\\.\\file.txt'):
            self.ae(path_from_root(root, q, ignore_redundant_components=True), good)
            with self.assertRaises(ValueError):
                path_from_root(root, q)
        for bad in (
            '.',
            './',
            'data/',
            './data/.',
            '..',
            './..',
            '../Root sibling/file.txt',
            './../Root sibling/file.txt',
            '.././Root sibling/file.txt',
            './/..//Root sibling/file.txt',
            'data/./../..',
            'data/./../../Root sibling/file.txt',
            'data/../file.txt',
            '.\\..\\Root sibling\\file.txt',
            'data\\.\\..\\..\\Root sibling\\file.txt',
            '/tmp/x',
            '//tmp/x',
            '/./tmp/x',
            '\\x',
            '\\\\server\\share\\x',
            'C:/x',
            'C:x',
            './C:/x',
            './C:x',
            './/C:\\x',
            '.\\C:\\x',
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                path_from_root(root, bad, ignore_redundant_components=True)

    def test_pread_all(self) -> None:
        from calibre_extensions.speedup import pread_all

        n = os.path.join(self.tdir, 'base')
        data = os.urandom(1137 * 1024)
        with open(n, 'wb') as f:
            f.write(data)
        with open(n, 'rb') as f:
            for n, offset in {0: 0, 3: 0, 13: 13}.items():
                self.assertEqual(data[offset : offset + n], pread_all(f.fileno(), n, offset))
            self.assertEqual(data, pread_all(f.fileno(), len(data)))

    def test_copying_of_trees(self) -> None:
        src, dest = self.s(), self.d()
        copy_tree(src, dest)
        eq = self.file_data_eq
        eq('one')
        eq('sub/a')
        if not iswindows:
            eq('link')
            self.ae(os.readlink(self.d('link')), 'sub/a')
        self.ae(nlinks_file(self.s('one')), 2)
        self.ae(set(os.listdir(self.tdir)), {'src', 'dest', 'base'})
        self.reset()
        src, dest = self.s(), self.d()
        copy_tree(src, dest, delete_source=True)
        self.ae(set(os.listdir(self.tdir)), {'dest', 'base'})
        self.ae(nlinks_file(self.d('one')), 1)
        self.assertFalse(os.path.exists(src))

        def transform_destination_filename(src: str, dest: str) -> str:
            return dest + '.extra'

        self.reset()
        src, dest = self.s(), self.d()
        copy_tree(src, dest, transform_destination_filename=transform_destination_filename)
        with open(self.d('sub/a.extra')) as d:
            self.ae(d.read(), 'src/sub/a')
        if not iswindows:
            self.ae(os.readlink(self.d('link.extra')), 'sub/a')

        self.reset()
        src, dest = self.s(), self.d()
        with ExitStack() as stack:
            stack.enter_context(patch('calibre.utils.copy_files.shutil.rmtree', side_effect=OSError('simulated')))
            stack.enter_context(patch('calibre.utils.copy_files.WINDOWS_SLEEP_FOR_RETRY_TIME', 0))
            if iswindows:
                # On Windows the copier deletes the entire source tree via
                # delete on close, so simulate that leaving the source behind
                orig_close_all_handles = WindowsFileCopier.close_all_handles

                def close_all_handles(self: WindowsFileCopier, delete_on_close: bool = False) -> None:
                    orig_close_all_handles(self)

                stack.enter_context(patch.object(WindowsFileCopier, 'close_all_handles', close_all_handles))
            self.assertRaises(SourceDeletionFailed, copy_tree, src, dest, delete_source=True)
        for name in ('one', 'sub/a'):
            with open(self.d(name)) as f:
                self.ae(f.read(), f'src/{name}')

        self.reset()
        src, dest = self.s(), self.d()
        if iswindows:
            os.mkdir(self.s('lockdir'))
            open(self.s('lockdir/lockfile'), 'w').close()
            before = frozenset(walk(src))
            with open(self.s('lockdir/lockfile')):
                self.assertRaises(IOError, copy_tree, src, dest, delete_source=True)
                self.ae(set(os.listdir(self.d())), {'sub', 'lockdir'})
                self.assertFalse(tuple(walk(self.d())))
            self.ae(before, frozenset(walk(src)), 'Source files were deleted despite there being an error')

            shutil.rmtree(dest)
            os.mkdir(dest)
            h = winutil.create_file(
                self.s('lockdir'),
                winutil.GENERIC_READ | winutil.GENERIC_WRITE | winutil.DELETE,
                winutil.FILE_SHARE_READ | winutil.FILE_SHARE_WRITE | winutil.FILE_SHARE_DELETE,
                winutil.OPEN_EXISTING,
                winutil.FILE_FLAG_BACKUP_SEMANTICS,
            )
            with closing(h):
                self.assertRaises(IOError, copy_tree, src, dest, delete_source=True)
                self.ae(set(os.listdir(self.d())), {'sub', 'lockdir'})
                self.assertFalse(tuple(walk(self.d())))
            self.ae(before, frozenset(walk(src)), 'Source files were deleted despite there being an error')


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestCopyFiles)
