#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Hassan Raza <raihassanraza10 at gmail.com>

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata


def path_in_archive_root(root: str, path: str) -> str | None:
    "Resolve a path from archive metadata, returning None if it leaves root."
    import os

    from calibre.utils.filenames import is_path_inside, path_from_root

    if isinstance(path, str) and os.path.isabs(path):
        if is_path_inside(root, path):
            return os.path.abspath(path)
    else:
        try:
            return path_from_root(root, path, ignore_redundant_components=True)
        except ValueError:
            pass


def archive_file_data(root: str, path: str) -> tuple[str, bytes] | None:
    resolved = path_in_archive_root(root, path)
    if resolved is not None:
        import os

        if os.path.isfile(resolved):
            with open(resolved, 'rb') as f:
                return os.path.basename(resolved), f.read()


def find_tests() -> unittest.TestSuite:
    import io
    import os
    import tempfile
    import unittest

    from calibre.utils.zipfile import ZipFile

    class ArchiveInputTest(unittest.TestCase):
        def test_comic_metadata_null_fields(self) -> None:
            import json

            from calibre.ebooks.metadata.archive import get_comic_metadata, parse_comic_comment

            info = {'title': 'Book', 'series': None, 'publisher': None, 'rating': None, 'credits': None, 'tags': [None, 'Adventure']}
            buf = io.BytesIO()
            with ZipFile(buf, 'w') as zf:
                zf.writestr('1.jpg', b'page')
                zf.comment = json.dumps({'ComicBookInfo/1.0': info}).encode()
            buf.seek(0)
            mi = get_comic_metadata(buf, 'cbz')
            self.assertEqual(mi.title, 'Book')
            self.assertEqual(mi.tags, ['Adventure'])
            self.assertIsNone(mi.rating)
            info = {'title': None, 'publisher': 'Press', 'rating': 0, 'credits': [None, {'role': 'Writer', 'person': 'Doe, June'}]}
            mi = parse_comic_comment(json.dumps({'ComicBookInfo/1.0': info}))
            self.assertEqual((mi.publisher, mi.rating, mi.authors), ('Press', 0, ['June Doe']))

        def test_comic_metadata_wrong_types(self) -> None:
            import json

            from calibre.ebooks.metadata.archive import parse_comic_comment

            def parse(info: object) -> Metadata:
                return parse_comic_comment(json.dumps({'ComicBookInfo/1.0': info}))

            mi = parse({
                'title': 1984,
                'series': 5,
                'volume': '2',
                'rating': '4',
                'tags': 'One, Two',
                'publisher': ['x'],
                'language': 3,
                'comments': {},
                'credits': ['x', {'role': [], 'person': 'A'}, {'role': 'Writer', 'person': 7}],
                'publicationYear': '2001',
                'publicationMonth': '2',
            })
            self.assertEqual((mi.title, mi.series, mi.series_index, mi.rating), ('1984', '5', 2, 4))
            self.assertEqual((mi.tags, mi.authors, mi.languages), (['One', 'Two'], ['7'], []))
            self.assertEqual((mi.publisher, mi.comments), (None, None))
            assert mi.pubdate is not None
            self.assertEqual((mi.pubdate.year, mi.pubdate.month), (2001, 2))
            for bad in ('x', True, [], {}, float('inf'), 10**400):
                with self.subTest(bad=bad):
                    mi = parse({'title': 'T', 'rating': bad, 'tags': bad if bad != 'x' else 1, 'credits': bad, 'publicationYear': bad})
                    self.assertEqual((mi.title, mi.rating, mi.tags), ('T', None, []))
            for info in ('x', 1, [1]):
                with self.subTest(info=info):
                    self.assertTrue(parse(info).is_null('title'))

        def test_comic_archive_detection(self) -> None:
            from calibre.ebooks.metadata.archive import is_comic

            for page in ('1.JPG', 'chapter/2.WebP', '3.png', '4.avif', '5.gif', '6.jxl', '7.jpeg'):
                with self.subTest(page=page):
                    self.assertTrue(is_comic([page]))
                    self.assertTrue(is_comic([page, 'chapter/ComicInfo.xml', 'Thumbs.db', '__MACOSX/._1.jpg', '.DS_Store']))
                    self.assertTrue(is_comic([page, 'MetronInfo.xml', 'chapter/Desktop.ini', 'book.acbf', 'checksums.SFV']))
            self.assertTrue(is_comic(['1.webp', '__MACOSX 2/._ComicInfo.xml']))
            for files in (
                [],
                ['README'],
                ['ComicInfo.xml'],
                ['Thumbs.db'],
                ['MetronInfo.xml', 'desktop.ini', 'book.acbf', 'checksums.sfv'],
                ['__MACOSX/._1.jpg'],
                ['__MACOSX 2/._1.webp'],
                ['1.png', 'chapter.txt'],
                ['1.jpg', 'book.epub'],
                ['1.webp', '__MACOSX 2/book.pdf'],
                ['1.jpg', 'other.xml'],
            ):
                with self.subTest(files=files):
                    self.assertFalse(is_comic(files))

        def test_macos_junk_is_not_a_page(self) -> None:
            from calibre.library.page_count import count_pages_cbz
            from calibre.libunzip import extract_cover_image

            for junk in ('__MACOSX/._1.jpg', '__MACOSX 2/._1.jpg', 'c/__MACOSX/._1.webp'):
                with self.subTest(junk=junk), tempfile.TemporaryDirectory() as tdir:
                    path = os.path.join(tdir, 'comic.cbz')
                    with ZipFile(path, 'w') as zf:
                        zf.writestr(junk, b'junk')
                        zf.writestr('c/1.webp', b'page')
                    self.assertEqual(extract_cover_image(path), ('c/1.webp', b'page'))
                    self.assertEqual(count_pages_cbz(path), 1)

        def test_metadata_of_archive_without_files(self) -> None:
            from calibre.ebooks.metadata.zip import get_metadata

            for names in ((), ('folder.d/',), ('README', 'Thumbs.db')):
                with self.subTest(names=names):
                    buf = io.BytesIO()
                    with ZipFile(buf, 'w') as zf:
                        for name in names:
                            zf.writestr(name, b'')
                    buf.seek(0)
                    self.assertTrue(get_metadata(buf).is_null('title'))

        def test_archive_file_data(self) -> None:
            with tempfile.TemporaryDirectory() as tdir:
                root = os.path.abspath(tdir)
                os.mkdir(os.path.join(root, 'images'))
                with open(os.path.join(root, 'images', 'cover.jpg'), 'wb') as f:
                    f.write(b'cover')
                sibling = root + ' sibling'
                os.mkdir(sibling)
                with open(os.path.join(sibling, 'cover.jpg'), 'wb') as f:
                    f.write(b'outside')

                self.assertEqual(archive_file_data(root, 'images/cover.jpg'), ('cover.jpg', b'cover'))
                self.assertEqual(archive_file_data(root, os.path.join(root, 'images', 'cover.jpg')), ('cover.jpg', b'cover'))
                self.assertEqual(archive_file_data(root, r'images\cover.jpg'), ('cover.jpg', b'cover'))
                self.assertEqual(archive_file_data(root, './images//cover.jpg'), ('cover.jpg', b'cover'))
                for path in (
                    'images/missing.jpg',
                    '../' + os.path.basename(sibling) + '/cover.jpg',
                    './../' + os.path.basename(sibling) + '/cover.jpg',
                    '/cover.jpg',
                    'C:/cover.jpg',
                    'C:cover.jpg',
                    './C:/cover.jpg',
                ):
                    self.assertIsNone(archive_file_data(root, path))

    return unittest.defaultTestLoader.loadTestsFromTestCase(ArchiveInputTest)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
