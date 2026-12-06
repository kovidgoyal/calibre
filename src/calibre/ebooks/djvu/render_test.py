#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Olga Bulat

import hashlib
import os
import unittest
from base64 import b64decode
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from unittest.mock import patch

from calibre.ebooks.djvu.render import Document, page_images_in_worker, render_rgb
from calibre.ptempfile import TemporaryDirectory

# A bundled document of three 300x180 pages at 300 dpi, made with DjVuLibre
# 3.5.29 (c44, cjb2, djvumake, djvused and djvm): a color background under a
# mask in a palette color, a mask alone turned 90 degrees counterclockwise,
# and a gray background under a mask in the colors of a foreground layer. The
# first page also has a line of text, as DJVU Input converts only files with text
DOCUMENT = b64decode(
    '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'
)
# The SHA-256 of each page as DjVuLibre's ddjvu renders it, before its
# rotation, as RGB rows top first
PAGE_HASHES = (
    '6d393ced92e8961cc5da4b2fee63ee0836ff7fadbeb19493b7619c2a92018b35',
    'bdfc64304227a5021a9c81e24664e472a17d387b4d9d070bae395b8080f70591',
    '2e49c6dc2202390a70c75d65a82ba539772a8195fa1706fe068055a71b42c733',
)


# A 61x47 color image made with c44 -crcbhalf, its chrominance at half
# resolution, and the SHA-256 of ddjvu's render of it
HALF_CHROMA = b64decode(
    'QVQmVEZPUk0AAAJqREpWVUlORk8AAAAKAD0ALxgAZAAWAUJHNDQAAABbAEoBAgA9AC8K/Lpumm+CHSwltxN2+FKSJTRTGiVaXK+M'
    'N//8nVfahfTfbAIbhtbgTf+Ux+lkiVvIF4uvcRfpCcoFdHSNyzEu3JvJYrtmnfOl6p2aNvCEGzxQWwBCRzQ0AAAAeAEP/68aHE0+'
    'uyk4qVCXYqegnmQ5PB/VQswd/5Fw6nId0GcGNpbIZO2t2oNGHx8ibUPXE6jEG1JZBH2h7Y+JAfK+LNrpZ2gF86piGVmzdATyDLDM'
    'PTp2k4osJbcLqx+K8n3CX86orHJmKrN4hVtdB/kD8NcD6wAqP0JHNDQAAAFoAgrZR2EeAOzh3RIlRwjMUoENR6sSN/dRIqjA1Y7n'
    'sqMO20l0y1r1qkXrpw6/E9K/ttHHYc1/xk0w1xGLxKO78/c8wiwVAqBr7OhoXFLzsewI87jXUsp47YCNDelQ14dWH5yN7Q4Q/hY1'
    'BEPOneBVgT/XTxlx9P964mJD+fOmZsYv7w9jRfnBzavjqRr/obPqgeuIo1xtmu1yJlt4PVU6THXDHbqYNlWKnbRf/UnN7CxH8d9e'
    'UqCUJlwSq0wj7T/tjTGmiwkLE7vXWFZJE3WxPW28Oz5gvDPESCtPHdRfCPTYXlOt0/LFeaMghTwP2MIc27b338X0hkGtK1czP/JU'
    '9s3mZ5yx6MCrtdwPA66rEAmGtEBT/h35eCHrO2lzRNGoH/cBOM2NKxYZvlFGU3mks6zjrmE6OOdfDA8BTtDG0jDviHYFUHnrEcux'
    'C0IwUnaFNZd3fIbFtYr3sIUFgxvfiriJ2GqsS8Sv'
)
HALF_CHROMA_HASH = '736cd52b1d26966b00872f1967717c5cc048f385c0b4274e0c4a6c3d676b5e89'


class TestRender(unittest.TestCase):
    def test_djvu_render_matches_djvulibre(self) -> None:
        doc = Document(DOCUMENT)
        self.assertEqual(doc.page_count, 3)
        for i, expected in enumerate(PAGE_HASHES):
            page = doc.page(i)
            self.assertEqual((page.width, page.height, page.rotation), (300, 180, 270 if i == 1 else 0))
            self.assertEqual(hashlib.sha256(render_rgb(page)).hexdigest(), expected, f'page {i + 1}')

    def test_djvu_render_gamma(self) -> None:
        # The renders of ddjvu of the color pages with gammas of 1 and 3 in
        # their INFO chunks, rather than 2.2
        expected = {
            (0, 1.0): '7be24b03a65274de025fdf0296cced22d9355ff44033ae6c0545d90fdbfd9bb3',
            (0, 3.0): 'a80b4a6a74202bcf443f91ddfb453fbdecb4b6c09915eeaefee110ee3da00ceb',
            (2, 1.0): 'd7c1c1a5f4303069d21aa74b0bad4b837dec979f004c907e605aab2cc78ff35e',
            (2, 3.0): '770b41f2909fa0bc40cb736cda8ccb2434e0b22810e68f88450d3d5d564a4782',
        }
        doc = Document(DOCUMENT)
        for (i, gamma), digest in expected.items():
            page = doc.page(i)._replace(gamma=gamma)
            self.assertEqual(hashlib.sha256(render_rgb(page)).hexdigest(), digest, f'page {i + 1} at gamma {gamma}')

    def test_djvu_render_half_chroma(self) -> None:
        page = Document(HALF_CHROMA).page(0)
        self.assertEqual(hashlib.sha256(render_rgb(page)).hexdigest(), HALF_CHROMA_HASH)

    def test_djvu_render_mask_without_colors(self) -> None:
        # As DjVuLibre renders it, a page with a mask and a background but no
        # colors for the mask is bitonal
        page = Document(DOCUMENT).page(0)

        def without(*ids: bytes) -> bytes:
            return render_rgb(page._replace(chunks=tuple(c for c in page.chunks if c.id not in ids)))

        self.assertEqual(without(b'FGbz'), without(b'FGbz', b'BG44'))
        self.assertNotEqual(without(), without(b'BG44'))

    def test_djvu_page_images(self) -> None:
        from calibre.utils.img import image_from_path

        with TemporaryDirectory('_djvu_page_images') as tdir:
            path = os.path.join(tdir, 'test.djvu')
            with open(path, 'wb') as f:
                f.write(DOCUMENT)
            page_images_in_worker(path, tdir, first=2, last=None)
            names = sorted(x for x in os.listdir(tdir) if x.endswith('.jpg'))
            self.assertEqual(names, ['page-images-2.jpg', 'page-images-3.jpg'])
            # At 150 dpi, the second page turned
            sizes = [image_from_path(os.path.join(tdir, x)).size() for x in names]
            self.assertEqual([(s.width(), s.height()) for s in sizes], [(90, 150), (150, 90)])

    def test_djvu_page_images_skip_unsupported(self) -> None:
        from calibre.ebooks.djvu import render

        def fail_on_page_2(doc: Document, i: int, scale_to: int = 0) -> object:
            if i == 1:
                raise ValueError('DjVu layers of type BGjp are not supported')
            return real_render_page(doc, i, scale_to)

        real_render_page = render.render_page
        with TemporaryDirectory('_djvu_page_images') as tdir, patch.object(render, 'render_page', fail_on_page_2), redirect_stdout(StringIO()):
            path = os.path.join(tdir, 'test.djvu')
            with open(path, 'wb') as f:
                f.write(DOCUMENT)
            render.page_images(path, tdir, first=1, last=None)
            self.assertEqual(sorted(x for x in os.listdir(tdir) if x.endswith('.jpg')), ['page-images-1.jpg', 'page-images-3.jpg'])
            # A page range that cannot be rendered at all fails
            with self.assertRaisesRegex(ValueError, 'BGjp'):
                render.page_images(path, tdir, first=2, last=2)

    def test_djvu_cover(self) -> None:
        from calibre.ebooks.metadata.djvu import get_metadata

        fmt, data = get_metadata(BytesIO(DOCUMENT)).cover_data
        self.assertEqual(fmt, 'jpeg')
        assert data is not None
        self.assertEqual(data[:2], b'\xff\xd8')
        self.assertIsNone(get_metadata(BytesIO(DOCUMENT), cover=False).cover_data[1])
        # A file that cannot be rendered has no cover, and says why
        with redirect_stdout(StringIO()) as out:
            self.assertIsNone(get_metadata(BytesIO(DOCUMENT[:100])).cover_data[1])
        self.assertIn('past the end of the file', out.getvalue())

    def test_djvu_cover_with_other_formats(self) -> None:
        # The cover of another format of the book is better than a rendered page
        import zipfile

        from qt.core import QImage

        from calibre.ebooks.metadata.meta import metadata_from_formats
        from calibre.utils.img import image_to_data

        with TemporaryDirectory() as tdir:
            djvu, cbz = os.path.join(tdir, 'book.djvu'), os.path.join(tdir, 'book.cbz')
            with open(djvu, 'wb') as f:
                f.write(DOCUMENT)
            image = image_to_data(QImage(30, 40, QImage.Format.Format_RGB32), fmt='JPEG')
            with zipfile.ZipFile(cbz, 'w') as z:
                z.writestr('1.jpg', image)
            with patch('calibre.ebooks.djvu.render.cover_image_in_worker') as render_cover:
                self.assertEqual(metadata_from_formats([djvu, cbz], force_read_metadata=True).cover_data[1], image)
                render_cover.assert_not_called()
            self.assertEqual(QImage.fromData(metadata_from_formats([djvu], force_read_metadata=True).cover_data[1]).size().width(), 150)

    def test_quick_metadata_per_thread(self) -> None:
        # Covers are skipped for the thread that asks, until its outermost use ends
        import threading

        from calibre.customize.ui import quick_metadata

        other: list[bool] = []
        with quick_metadata:
            with quick_metadata:
                pass
            self.assertTrue(quick_metadata.quick)
            t = threading.Thread(target=lambda: other.append(quick_metadata.quick))
            t.start()
            t.join()
        self.assertFalse(quick_metadata.quick)
        self.assertEqual(other, [False])

    def test_djvu_input_cover(self) -> None:
        import zipfile

        from qt.core import QImage

        from calibre.customize.conversion import OptionRecommendation
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.utils.img import image_to_data
        from calibre.utils.logging import DevNull

        def cover_size(*recommendations: tuple[str, object, int]) -> tuple[int, int]:
            with TemporaryDirectory() as tdir:
                src, out = os.path.join(tdir, 'book.djvu'), os.path.join(tdir, 'book.epub')
                with open(src, 'wb') as f:
                    f.write(DOCUMENT)
                plumber = Plumber(src, out, DevNull())
                plumber.merge_ui_recommendations(list(recommendations))
                plumber.run()
                with zipfile.ZipFile(out) as z:
                    (name,) = (n for n in z.namelist() if n.endswith(('.jpg', '.jpeg')))
                    image = QImage.fromData(z.read(name))
                    return image.width(), image.height()

        self.assertEqual(cover_size(), (150, 90))
        # A cover given to the conversion, as the GUI gives the library's,
        # replaces the first page, which is then not rendered
        with TemporaryDirectory() as tdir, patch('calibre.ebooks.djvu.render.cover_image_in_worker') as render_cover:
            path = os.path.join(tdir, 'cover.jpg')
            with open(path, 'wb') as f:
                f.write(image_to_data(QImage(30, 40, QImage.Format.Format_RGB32), fmt='JPEG'))
            self.assertEqual(cover_size(('cover', path, OptionRecommendation.HIGH)), (30, 40))
            render_cover.assert_not_called()
        # Unless the cover of the file is preferred
        with TemporaryDirectory() as tdir:
            path = os.path.join(tdir, 'cover.jpg')
            with open(path, 'wb') as f:
                f.write(image_to_data(QImage(30, 40, QImage.Format.Format_RGB32), fmt='JPEG'))
            given = ('cover', path, OptionRecommendation.HIGH)
            self.assertEqual(cover_size(given, ('prefer_metadata_cover', True, OptionRecommendation.HIGH)), (150, 90))

    def test_djvu_corrupt_data(self) -> None:
        with self.assertRaises(ValueError):
            Document(DOCUMENT[:100])
        page = Document(DOCUMENT).page(1)
        sjbz = page.chunk(b'Sjbz')
        assert sjbz is not None
        corrupt = page._replace(chunks=tuple(c._replace(data=memoryview(b'\xff' * 4 + bytes(c.data[4:]))) if c is sjbz else c for c in page.chunks))
        with self.assertRaises(ValueError):
            render_rgb(corrupt)

    def test_djvu_decoder_limits(self) -> None:
        # Tiny crafted layers that used to take gigabytes of memory or minutes
        # to decode must fail fast
        from calibre_extensions import djvudec

        # JB2 data that decoded bitmap after bitmap from the 1s read past its end
        with self.assertRaises(ValueError):
            djvudec.decode_jb2(bytes.fromhex('8074b41f992fc6abb9677bef43a4faf3ffd4eaaeef77dea7a9d200ce69bbac72917ffed26067dbb6374957e2d544a7f86408bf'))
        # JB2 data that made millions of empty symbols
        with self.assertRaises(ValueError):
            djvudec.decode_jb2(bytes.fromhex('8074b41f992fc6abb9677bef43a4faf3fffef5d599d200ce69bbac72917ffe67dbb6374957e2d544a7f8640859664a2e'))
        # A 64x64 symbol copied 5000 times on a 64x64 page, a few bits each
        with self.assertRaises(ValueError):
            djvudec.decode_jb2(bytes.fromhex('81fbe82e9b6d621303467a183811d29c5c1fffffffffffffffffffffffffffffffffffffffffffffe7a9a0000000000000'))

        # 20000 symbols 0 pixels wide and 262142 high
        with self.assertRaises(ValueError):
            djvudec.decode_jb2(bytes.fromhex('bc2ef60000049dbfffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff12893f'))
        # An empty symbol copied 1.1 million times
        with self.assertRaisesRegex(ValueError, 'symbols'):
            djvudec.decode_jb2(
                bytes.fromhex(
                    '800ffeff7a70bda24fffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffc81abf'
                )
            )
        # 9 million empty comments
        with self.assertRaisesRegex(ValueError, 'records'):
            djvudec.decode_jb2(bytes.fromhex('bba22a9f' + 'ff' * 245 + 'f99037'))
        # 200000 records inheriting the 262142 symbols of a shared dictionary
        djbz = bytes.fromhex('e7ef21ffffffffffffffffffe70b47')
        sjbz = bytes.fromhex('1400000000' + 'ff' * 82 + '878a0f72bf')
        self.assertEqual(djvudec.decode_jb2(sjbz, djbz)[:2], (1, 1))
        # A 300x300 symbol copied 12 times, 4 pixels left then right, in a
        # palette color over a background: each copy is in a group of its own
        sjbz = bytes.fromhex('801ecb77f1312e72bb3d90323f1cbfd6ce08517ee936e6c1a2c4ecd384edc4c20000000000')
        background = [bytes((0, 1, 0x81, 2, 0, 1, 0, 1, 0, 0, 0, 0, 0))]
        rgb = djvudec.render_page(1100, 1000, None, sjbz, None, background, [], b'\x01\x01\x01', None)
        self.assertEqual(len(rgb), 1100 * 1000 * 3)
        # A layer larger than its page, as it could be 8191x8191 on a 1x1 page
        with self.assertRaisesRegex(ValueError, 'on a 1x1 page'):
            djvudec.render_page(1, 1, None, None, None, [bytes((0, 1, 0x81, 2, 0, 2, 0, 2, 0, 0, 0, 0, 0))], [], None, None)
        # An IW44 codec of an unknown version
        with self.assertRaisesRegex(ValueError, 'version 2.2'):
            djvudec.decode_iw44([bytes((0, 1, 0x82, 2, 0, 1, 0, 1, 0, 0, 0, 0, 0))])

    def test_djvu_decoder_api(self) -> None:
        from calibre_extensions import djvudec

        chunks: list[object] = []

        class ClearsChunks:
            # Getting its buffer empties the list of chunks being read
            def __buffer__(self, flags: int) -> memoryview:
                chunks.clear()
                return memoryview(b'\0\1')

        chunks.extend([ClearsChunks()] + [b'x' * 10] * 100)
        with self.assertRaises(ValueError):
            djvudec.decode_iw44(chunks)
        # Sizes past the 16 bits of an INFO chunk, and an area past the limit
        for w, h in ((1 << 16, 1), (65535, 2049)):
            with self.assertRaisesRegex(ValueError, 'Cannot render'):
                djvudec.render_page(w, h, None, None, None, [], [], None, None)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestRender)


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=4).run(find_tests())
