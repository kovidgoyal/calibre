#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Omaralsaabi

"""
Tests for the images engine of PDF Input, which turns every page of the PDF
into an image, instead of extracting its text
"""

import os
import re
import shutil
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from calibre.ebooks.metadata.pdf import get_tools, page_images, render_all_pages
from calibre.ebooks.pdf.pdftohtml_test import BODY, FULL_PAGE_IMAGE, make_pdf
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.imghdr import identify

PAGES = BODY, FULL_PAGE_IMAGE, BODY
HAS_PDFTOPPM = bool(shutil.which(get_tools()[1]))


def run_conversion_checks(names: list[str]) -> dict[str, list[str]]:
    # Runs in a worker process, as conversion creates a QApplication, which
    # tests must not do, see TestPageImagesConversion.setUpClass()
    from calibre.utils.run_tests import init_env

    init_env()
    ans = {}
    for name in names:
        result = unittest.TestResult()
        ConversionChecks(name).run(result)
        ans[name] = [tb for test, tb in result.errors + result.failures]
    return ans


class ConversionChecks(unittest.TestCase):
    """Checks of conversions with the images engine, run by TestPageImages in worker processes"""

    def setUp(self) -> None:
        from calibre.customize.ui import plugin_for_input_format

        # Plugin instances are shared, so do not affect other tests
        self.pdf_input = plugin_for_input_format('pdf')
        self.addCleanup(setattr, self.pdf_input, 'is_image_collection', False)

    def convert(self, tdir: str, output_name: str, *recommendations: tuple[str, object], engine: str = 'images', outline_page: int = 0) -> str:
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.utils.logging import DevNull

        # Use a non-ASCII file name, as the PDF is read by command line tools
        src, dest = os.path.join(tdir, 'كتاب.pdf'), os.path.join(tdir, output_name)
        make_pdf(src, PAGES, outline_page)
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

    def check_every_page_becomes_a_page_of_the_book_showing_its_image(self) -> None:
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

    def toc_entries(self, files: dict[str, bytes]) -> list[tuple[str, str]]:
        ncx = files['toc.ncx'].decode('utf-8')
        return re.findall(r'<text>([^<]+)</text>\s*</navLabel>\s*<content src="([^"]+)"', ncx)

    def check_outline_of_the_pdf_becomes_the_table_of_contents(self) -> None:
        with TemporaryDirectory() as tdir:
            files = self.read_epub(self.convert(tdir, 'book.epub', outline_page=2))[3]
        entries = self.toc_entries(files)
        self.assertEqual([x[0] for x in entries], ['The Chapter'])
        # The entry links to the wrapper of the second page
        self.assertIn('2.jpg', files[entries[0][1]].decode('utf-8'))

    def check_pages_are_the_table_of_contents_of_pdfs_without_outline(self) -> None:
        with TemporaryDirectory() as tdir:
            files = self.read_epub(self.convert(tdir, 'book.epub'))[3]
        self.assertEqual([x[0] for x in self.toc_entries(files)], [f'Page {i + 1}' for i in range(len(PAGES))])

    def check_negative_size_of_page_images_is_an_error(self) -> None:
        with TemporaryDirectory() as tdir, self.assertRaisesRegex(ValueError, 'page image size'):
            self.convert(tdir, 'book.epub', ('pdf_image_size', -800))

    def check_size_of_page_images_can_be_changed(self) -> None:
        # With a size of zero, the pages are rendered at 150 pixels per inch
        for size, expected in ((800, 800), (0, 1650)):
            with self.subTest(size=size), TemporaryDirectory() as tdir:
                _, _, images, files = self.read_epub(self.convert(tdir, 'book.epub', ('pdf_image_size', size)))
                for image in images:
                    self.assertEqual(max(identify(files[image])[1:]), expected)

    def check_cover_does_not_replace_the_first_page(self) -> None:
        with TemporaryDirectory() as tdir:
            make_pdf(os.path.join(tdir, 'cover.pdf'), [''])
            page_images(os.path.join(tdir, 'cover.pdf'), tdir, prefix='cover', scale_to=100)
            cover = os.path.join(tdir, 'cover-1.jpg')
            _, _, images, files = self.read_epub(self.convert(tdir, 'book.epub', ('cover', cover)))
        self.assertEqual(max(identify(files[images[0]])[1:]), 1600)

    def check_pdf_to_pdf(self) -> None:
        from calibre.utils.podofo import get_image_count, get_page_count

        with TemporaryDirectory() as tdir:
            dest = self.convert(tdir, 'book.pdf')
            self.assertEqual(get_page_count(dest), len(PAGES))
            self.assertEqual(get_image_count(dest), len(PAGES))

    def check_images_engine_does_not_affect_later_conversions(self) -> None:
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


@unittest.skipUnless(HAS_PDFTOPPM, 'pdftoppm is not available')
class TestPageImages(unittest.TestCase):
    def test_page_images_renders_all_pages_when_last_is_none(self) -> None:
        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'test.pdf')
            make_pdf(src, PAGES)
            page_images(src, tdir, last=None, prefix='page')
            self.assertEqual(sorted(x for x in os.listdir(tdir) if x.endswith('.jpg')), ['page-1.jpg', 'page-2.jpg', 'page-3.jpg'])

    def test_page_images_singlefile_name_does_not_depend_on_page_count(self) -> None:
        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'test.pdf')
            # pdftoppm pads the page numbers in the names to the digits of the page count
            make_pdf(src, [BODY] * 10)
            page_images(src, tdir, prefix='page')
            page_images(src, tdir, prefix='single', image_format='png', singlefile=True)
            self.assertEqual(sorted(x for x in os.listdir(tdir) if x.endswith(('.jpg', '.png'))), ['page-01.jpg', 'single.png'])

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

    def test_render_all_pages_gives_the_same_files_as_one_pdftoppm(self) -> None:
        pages = [BODY] * 9 + [FULL_PAGE_IMAGE] * 3
        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'test.pdf')
            make_pdf(src, pages)

            def render(max_workers: int) -> dict[str, bytes]:
                out = os.path.join(tdir, str(max_workers))
                os.mkdir(out)
                if max_workers:
                    render_all_pages(src, out, prefix='page', scale_to=300, max_workers=max_workers)
                else:
                    page_images(src, out, last=None, prefix='page', scale_to=300)
                ans = {}
                for x in os.listdir(out):
                    with open(os.path.join(out, x), 'rb') as f:
                        ans[x] = f.read()
                return ans

            expected = render(0)
            # Three pdftoppm processes, for the pages 1-4, 5-8 and 9-12
            self.assertEqual(render(3), expected)
            self.assertEqual(len(expected), len(pages))
            self.assertIn('page-01.jpg', expected)
            # A wrong page count must not lose pages or stop the conversion
            for count in (8, 16):
                with (
                    self.subTest(count=count),
                    patch('calibre.ebooks.metadata.pdf.pdf_page_count', return_value=count),
                    patch('calibre.ebooks.metadata.pdf.prints'),
                ):
                    self.assertEqual(render(count + 1), expected)
            # A thread or process that cannot be started, as with a low limit
            # on the number of processes, must fall back to one pdftoppm
            # The output directory is named after max_workers, so each case uses a new one
            for max_workers, err in ((2, RuntimeError("can't start new thread")), (4, BlockingIOError(11, 'Resource temporarily unavailable'))):
                with (
                    self.subTest(err=err),
                    patch('concurrent.futures.ThreadPoolExecutor', side_effect=err),
                    patch('calibre.ebooks.metadata.pdf.prints') as prints,
                ):
                    self.assertEqual(render(max_workers), expected)
                    prints.assert_called_once()


@unittest.skipUnless(HAS_PDFTOPPM, 'pdftoppm is not available')
class TestPageImagesConversion(unittest.TestCase):
    # All the conversions are run in a single worker process, as starting one
    # for each is slow, so keep the tests of this class in one test runner worker
    max_parallel_workers = 1
    results: dict[str, list[str]]

    @classmethod
    def setUpClass(cls) -> None:
        from calibre.utils.ipc.simple_worker import fork_job

        names = [n for n in dir(ConversionChecks) if n.startswith('check_')]
        cls.results = fork_job('calibre.ebooks.pdf.page_images_test', 'run_conversion_checks', (names,), no_output=True)['result']

    def check_passed(self, name: str) -> None:
        if errors := self.results[name]:
            self.fail('\n'.join(errors))

    def test_every_page_becomes_a_page_of_the_book_showing_its_image(self) -> None:
        self.check_passed('check_every_page_becomes_a_page_of_the_book_showing_its_image')

    def test_outline_of_the_pdf_becomes_the_table_of_contents(self) -> None:
        self.check_passed('check_outline_of_the_pdf_becomes_the_table_of_contents')

    def test_pages_are_the_table_of_contents_of_pdfs_without_outline(self) -> None:
        self.check_passed('check_pages_are_the_table_of_contents_of_pdfs_without_outline')

    def test_negative_size_of_page_images_is_an_error(self) -> None:
        self.check_passed('check_negative_size_of_page_images_is_an_error')

    def test_size_of_page_images_can_be_changed(self) -> None:
        self.check_passed('check_size_of_page_images_can_be_changed')

    def test_cover_does_not_replace_the_first_page(self) -> None:
        self.check_passed('check_cover_does_not_replace_the_first_page')

    def test_pdf_to_pdf(self) -> None:
        self.check_passed('check_pdf_to_pdf')

    def test_images_engine_does_not_affect_later_conversions(self) -> None:
        self.check_passed('check_images_engine_does_not_affect_later_conversions')


def find_tests() -> unittest.TestSuite:
    load = unittest.defaultTestLoader.loadTestsFromTestCase
    return unittest.TestSuite((load(TestPageImages), load(TestPageImagesConversion)))


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=4).run(find_tests())
