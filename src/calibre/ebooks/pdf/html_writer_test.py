#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Tests that PDF Output does not lose the end of a chapter, which happens when it
is on the page with the link anchors, that is deleted after rendering
"""

import os
import re
import shutil
import subprocess
import unittest

from calibre.constants import ismacos, iswindows
from calibre.ebooks.pdf.pdftohtml import PDFTOTEXT, popen
from calibre.ptempfile import TemporaryDirectory
from calibre.test_build import is_ci, is_sanitized

NUM_LINES = 70


def lines(prefix: str) -> list[str]:
    return [f'{prefix}{i:03d}' for i in range(NUM_LINES)]


def paragraphs(prefix: str) -> str:
    return ''.join(f'<p>{line}</p>' for line in lines(prefix))


FLOAT = '<div style="float: left; width: 40%">{}</div><p>After</p>'.format('<br>'.join(lines('F')))
# The name of each chapter mapped to the prefix of its lines, its CSS and its body
CHAPTERS = {
    'float': ('F', '', FLOAT),
    'inline-block': ('B', 'html { text-align: center } body { display: inline-block; text-align: left }', paragraphs('B')),
    'inline-table': ('T', 'html { text-align: right } body { display: inline-table; text-align: left }', paragraphs('T')),
    'inline-grid': ('G', 'html { text-align: center } body { display: inline-grid; text-align: left }', paragraphs('G')),
}


def render_chapters() -> str:
    # Runs in a worker process, as conversion creates a QApplication, which
    # tests must not do, see TestEndOfChapter.setUpClass(). All the chapters are
    # in one book, as every conversion is slow.
    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull
    from calibre.utils.run_tests import init_env

    init_env()
    with TemporaryDirectory() as tdir:
        src, dest = os.path.join(tdir, 'book.opf'), os.path.join(tdir, 'book.pdf')
        manifest, spine = [], []
        for name, (prefix, css, body) in CHAPTERS.items():
            with open(os.path.join(tdir, f'{name}.html'), 'w', encoding='utf-8') as f:
                f.write(f'<html><head><title>x</title><style>{css}</style></head><body>{body}</body></html>')
            manifest.append(f'<item id="{name}" href="{name}.html" media-type="application/xhtml+xml"/>')
            spine.append(f'<itemref idref="{name}"/>')
        with open(src, 'w', encoding='utf-8') as f:
            f.write(
                '<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>x</dc:title><dc:identifier id="uid">x</dc:identifier></metadata>'
                f'<manifest>{"".join(manifest)}</manifest><spine>{"".join(spine)}</spine></package>'
            )
        plumber = Plumber(src, dest, DevNull())
        plumber.merge_ui_recommendations([('paper_size', 'letter', 3)])
        plumber.run()
        p = popen([PDFTOTEXT, '-bbox', '-enc', 'UTF-8', dest, '-'], stdout=subprocess.PIPE)
        ans = p.communicate()[0].decode('utf-8')
        if p.returncode != 0:
            raise ValueError(f'pdftotext failed with return code: {p.returncode}')
    return ans


@unittest.skipUnless(shutil.which(PDFTOTEXT), 'pdftotext is not available')
@unittest.skipIf(is_sanitized, 'WebEngine crashes when the sanitizer is enabled')
@unittest.skipIf(is_ci and (iswindows or ismacos), 'WebEngine is flaky in CI')
class TestEndOfChapter(unittest.TestCase):
    # The tests share one conversion, as it is slow, so keep the tests of this
    # class in one test runner worker
    max_parallel_workers = 1
    text: str

    @classmethod
    def setUpClass(cls) -> None:
        from calibre.utils.ipc.simple_worker import fork_job

        cls.text = fork_job('calibre.ebooks.pdf.html_writer_test', 'render_chapters', no_output=True)['result']

    def test_pdf_output_keeps_the_end_of_chapters(self) -> None:
        for name, (prefix, _css, _body) in CHAPTERS.items():
            with self.subTest(name=name):
                self.assertEqual(sorted(re.findall(rf'>({prefix}\d{{3}})<', self.text)), lines(prefix))

    def test_pdf_output_keeps_the_alignment_of_inline_level_bodies(self) -> None:
        for name, low, high in (('inline-block', 0.45, 0.55), ('inline-table', 0.8, 1), ('inline-grid', 0.45, 0.55)):
            with self.subTest(name=name):
                prefix = CHAPTERS[name][0]
                m = re.search(r'<page width="([\d.]+)"', self.text)
                assert m is not None
                page_width = float(m.group(1))
                words = re.findall(rf'<word xMin="([\d.]+)" yMin="[\d.]+" xMax="([\d.]+)" yMax="[\d.]+">{prefix}\d{{3}}<', self.text)
                self.assertTrue(words)
                for left, right in words:
                    center = (float(left) + float(right)) / 2 / page_width
                    self.assertTrue(low < center < high, center)


class TestCreatorTool(unittest.TestCase):
    def test_pdf_output_creator_tool(self) -> None:
        from io import BytesIO

        from calibre.ebooks.metadata.book.base import Metadata
        from calibre.ebooks.metadata.xmp import metadata_from_xmp_packet
        from calibre.ebooks.pdf.html_writer import update_metadata
        from calibre.ebooks.pdf.image_writer import PDFMetadata
        from calibre.ebooks.pdf.render.serialize import PDFStream
        from calibre.utils.podofo import get_podofo

        mi = Metadata('Title', ['Author'])
        mi.book_producer = 'Source tool'
        stream = BytesIO()
        writer = PDFStream(stream, (100, 100))
        writer.set_metadata(mi=mi)
        writer.end_page()
        writer.end()

        def check() -> None:
            packet = doc.get_xmp_metadata()
            assert packet is not None
            self.assertEqual(metadata_from_xmp_packet(packet).book_producer, doc.creator)
            self.assertNotEqual(doc.creator, mi.book_producer)

        doc = get_podofo().PDFDoc()
        doc.load(stream.getvalue())
        check()  # image based output
        update_metadata(doc, PDFMetadata(mi))
        check()  # HTML based output
        self.assertEqual(mi.book_producer, 'Source tool')


def find_tests() -> unittest.TestSuite:
    load = unittest.defaultTestLoader.loadTestsFromTestCase
    return unittest.TestSuite((load(TestEndOfChapter), load(TestCreatorTool)))
