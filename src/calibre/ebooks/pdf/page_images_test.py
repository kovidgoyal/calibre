#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Omaralsaabi

"""
Tests for the images engine of PDF Input, which turns every page of the PDF
into an image, instead of extracting its text
"""

import os
import re
import unittest
from zipfile import ZipFile

from calibre.ebooks.metadata.pdf import get_tools, page_images
from calibre.ebooks.pdf.pdftohtml_test import BODY, FULL_PAGE_IMAGE, make_pdf
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.imghdr import identify

PAGES = BODY, FULL_PAGE_IMAGE, BODY


@unittest.skipUnless(os.path.exists(get_tools()[1]), 'pdftoppm is not available')
class TestPageImages(unittest.TestCase):
    def setUp(self) -> None:
        from calibre.customize.ui import plugin_for_input_format

        # Plugin instances are shared, so do not affect other tests
        self.pdf_input = plugin_for_input_format('pdf')
        self.addCleanup(setattr, self.pdf_input, 'is_image_collection', False)

    def convert(self, tdir: str, output_name: str, *recommendations: tuple[str, object], engine: str = 'images') -> str:
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.utils.logging import DevNull

        # Use a non-ASCII file name, as the PDF is read by command line tools
        src, dest = os.path.join(tdir, 'كتاب.pdf'), os.path.join(tdir, output_name)
        make_pdf(src, PAGES)
        plumber = Plumber(src, dest, DevNull())
        plumber.merge_ui_recommendations([(name, val, 3) for name, val in (('pdf_engine', engine), *recommendations)])
        plumber.run()
        return dest

    def read_epub(self, path: str) -> tuple[str, list[str], list[str], dict[str, bytes]]:
        """Return the OPF, the HTML of the pages that are not the cover page, the images in them and all files"""
        with ZipFile(path) as zf:
            files = {name: zf.read(name) for name in zf.namelist()}
        opf = files['content.opf'].decode('utf-8')
        hrefs = {}
        for item in re.findall(r'<item [^>]+>', opf):
            attrs = dict(re.findall(r'([a-z-]+)="([^"]*)"', item))
            hrefs[attrs['id']] = attrs['href']
        spine = [hrefs[x] for x in re.findall(r'<itemref idref="([^"]+)"', opf)]
        pages = [files[x].decode('utf-8') for x in spine if x != 'titlepage.xhtml']
        images = [re.findall(r'(?:src|href)="([^"]+\.jpg)"', page) for page in pages]
        self.assertEqual([len(x) for x in images], [1] * len(PAGES), 'Every page must show one image')
        return opf, pages, [x[0].replace('%20', ' ') for x in images], files

    def test_page_images_renders_all_pages_when_last_is_none(self) -> None:
        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'test.pdf')
            make_pdf(src, PAGES)
            page_images(src, tdir, last=None, prefix='page')
            self.assertEqual(sorted(x for x in os.listdir(tdir) if x.endswith('.jpg')), ['page-1.jpg', 'page-2.jpg', 'page-3.jpg'])

    def test_page_images_are_scaled_so_that_their_longer_side_has_the_given_size(self) -> None:
        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'test.pdf')
            make_pdf(src, [BODY])
            page_images(src, tdir, prefix='page', scale_to=500)
            with open(os.path.join(tdir, 'page-1.jpg'), 'rb') as f:
                width, height = identify(f)[1:]
            # The pages of the PDF are 612x792 points
            self.assertEqual(height, 500)
            self.assertAlmostEqual(width, 500 * 612 / 792, delta=1)

    def test_every_page_becomes_a_page_of_the_book_showing_its_image(self) -> None:
        with TemporaryDirectory() as tdir:
            opf, pages, images, files = self.read_epub(self.convert(tdir, 'book.epub', ('language', 'ar'), ('margin_top', 20.0)))
        self.assertTrue(self.pdf_input.is_image_collection)
        self.assertEqual([x.rpartition('-')[-1] for x in images], ['1.jpg', '2.jpg', '3.jpg'])
        for image in images:
            self.assertEqual(max(identify(files[image])[1:]), 1600)
        # Only the images of the pages are in the book, no text or PDF
        self.assertFalse([x for x in files if x.endswith('.pdf')])
        for page in pages:
            self.assertNotIn('body text', page)
        # Right to left books turn their pages from right to left
        self.assertIn('page-progression-direction="rtl"', opf)
        # The pages have no margins, even if the user sets them, as for comics
        page_styles = files['page_styles.css'].decode('utf-8')
        self.assertEqual(set(re.findall(r'margin-[a-z]+: ([^;]+);', page_styles)), {'0'})

    def test_size_of_page_images_can_be_changed(self) -> None:
        # With a size of zero, the pages are rendered at 150 pixels per inch
        for size, expected in ((800, 800), (0, 1650)):
            with self.subTest(size=size), TemporaryDirectory() as tdir:
                _, _, images, files = self.read_epub(self.convert(tdir, 'book.epub', ('pdf_image_size', size)))
                for image in images:
                    self.assertEqual(max(identify(files[image])[1:]), expected)

    def test_cover_does_not_replace_the_first_page(self) -> None:
        with TemporaryDirectory() as tdir:
            make_pdf(os.path.join(tdir, 'cover.pdf'), [''])
            page_images(os.path.join(tdir, 'cover.pdf'), tdir, prefix='cover', scale_to=100)
            cover = os.path.join(tdir, 'cover-1.jpg')
            _, _, images, files = self.read_epub(self.convert(tdir, 'book.epub', ('cover', cover)))
        self.assertEqual(max(identify(files[images[0]])[1:]), 1600)

    def test_pdf_to_pdf(self) -> None:
        from calibre.utils.podofo import get_image_count, get_page_count

        with TemporaryDirectory() as tdir:
            dest = self.convert(tdir, 'book.pdf')
            self.assertEqual(get_page_count(dest), len(PAGES))
            self.assertEqual(get_image_count(dest), len(PAGES))

    def test_images_engine_does_not_affect_later_conversions(self) -> None:
        with TemporaryDirectory() as tdir:
            self.convert(tdir, 'images.epub')
            self.assertTrue(self.pdf_input.is_image_collection)
            self.assertEqual(len(self.pdf_input.get_images()), len(PAGES))
            dest = self.convert(tdir, 'text.epub', engine='calibre')
            self.assertFalse(self.pdf_input.is_image_collection)
            self.assertRaises(NotImplementedError, self.pdf_input.get_images)
            with ZipFile(dest) as zf:
                text = ''.join(zf.read(x).decode('utf-8') for x in zf.namelist() if x.endswith('html'))
            self.assertIn('body text', text)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestPageImages)


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=4).run(find_tests())
