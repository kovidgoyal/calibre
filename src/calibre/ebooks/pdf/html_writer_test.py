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
LINES = [f'L{i:03d}' for i in range(NUM_LINES)]
PARAGRAPHS = ''.join(f'<p>{line}</p>' for line in LINES)
FLOAT = '<div style="float: left; width: 40%">{}</div><p>After</p>'.format('<br>'.join(LINES))
CHAPTERS = {
    'float': ('', FLOAT),
    'inline-block': ('html { text-align: center } body { display: inline-block; text-align: left }', PARAGRAPHS),
    'inline-table': ('html { text-align: right } body { display: inline-table; text-align: left }', PARAGRAPHS),
    'inline-grid': ('html { text-align: center } body { display: inline-grid; text-align: left }', PARAGRAPHS),
}


def render_chapters() -> dict[str, str]:
    # Runs in a worker process, as conversion creates a QApplication, which
    # tests must not do, see TestEndOfChapter.setUpClass()
    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull
    from calibre.utils.run_tests import init_env

    init_env()
    ans = {}
    with TemporaryDirectory() as tdir:
        src, dest = os.path.join(tdir, 'chapter.html'), os.path.join(tdir, 'chapter.pdf')
        for name, (css, body) in CHAPTERS.items():
            with open(src, 'w', encoding='utf-8') as f:
                f.write(f'<html><head><title>x</title><style>{css}</style></head><body>{body}</body></html>')
            plumber = Plumber(src, dest, DevNull())
            plumber.merge_ui_recommendations([('paper_size', 'letter', 3)])
            plumber.run()
            p = popen([PDFTOTEXT, '-bbox', '-enc', 'UTF-8', dest, '-'], stdout=subprocess.PIPE)
            ans[name] = p.communicate()[0].decode('utf-8')
            if p.returncode != 0:
                raise ValueError(f'pdftotext failed with return code: {p.returncode}')
    return ans


@unittest.skipUnless(shutil.which(PDFTOTEXT), 'pdftotext is not available')
@unittest.skipIf(is_sanitized, 'WebEngine crashes when the sanitizer is enabled')
@unittest.skipIf(is_ci and (iswindows or ismacos), 'WebEngine is flaky in CI')
class TestEndOfChapter(unittest.TestCase):
    # All the conversions are run in a single worker process, as starting one
    # for each is slow, so keep the tests of this class in one test runner worker
    max_parallel_workers = 1
    chapters: dict[str, str]

    @classmethod
    def setUpClass(cls) -> None:
        from calibre.utils.ipc.simple_worker import fork_job

        cls.chapters = fork_job('calibre.ebooks.pdf.html_writer_test', 'render_chapters', no_output=True)['result']

    def test_pdf_output_keeps_the_end_of_chapters(self) -> None:
        for name, text in self.chapters.items():
            with self.subTest(name=name):
                self.assertEqual(sorted(re.findall(r'>(L\d{3})<', text)), LINES)

    def test_pdf_output_keeps_the_alignment_of_inline_level_bodies(self) -> None:
        for name, low, high in (('inline-block', 0.45, 0.55), ('inline-table', 0.8, 1), ('inline-grid', 0.45, 0.55)):
            with self.subTest(name=name):
                text = self.chapters[name]
                m = re.search(r'<page width="([\d.]+)"', text)
                assert m is not None
                page_width = float(m.group(1))
                words = re.findall(r'<word xMin="([\d.]+)" yMin="[\d.]+" xMax="([\d.]+)" yMax="[\d.]+">L\d{3}<', text)
                self.assertTrue(words)
                for left, right in words:
                    center = (float(left) + float(right)) / 2 / page_width
                    self.assertTrue(low < center < high, center)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestEndOfChapter)
