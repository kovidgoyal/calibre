#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import os
import unittest
from pathlib import Path

from calibre.ptempfile import TemporaryDirectory
from calibre.utils.logging import Log
from calibre.web.fetch.simple import create_fetcher, option_parser


class TestRecursiveFetcher(unittest.TestCase):
    def test_max_files_limits_chain_of_links(self) -> None:
        with TemporaryDirectory('web2disk-test') as tdir:
            src = Path(tdir) / 'src'
            src.mkdir()
            for i in range(6):
                link = f'<a href="p{i + 1}.html">Next</a>' if i < 5 else ''
                (src / f'p{i}.html').write_text(f'<html><body>Page {i}{link}</body></html>')
            start = (src / 'p0.html').as_uri()
            for limit in (0, 1, 2):
                dest = os.path.join(tdir, f'saved-{limit}')
                opts, _ = option_parser().parse_args(['web2disk', '--max-files', str(limit), '--max-recursions', '6', '--base-dir', dest, start])
                fetcher = create_fetcher(opts, log=Log(level=Log.ERROR))
                fetcher.show_progress = False
                fetcher.start_fetch(start)
                saved = list(Path(dest).rglob('*.xhtml'))
                self.assertEqual(len(saved), limit + 1, f'max-files: {limit}')

    def test_stylesheet_link_without_type(self) -> None:
        with TemporaryDirectory('web2disk-test') as tdir:
            src = Path(tdir) / 'src'
            src.mkdir()
            (src / 'site.css').write_text('p { font-style: italic; }')
            (src / 'alt.css').write_text('p { color: red; }')
            (src / 'index.html').write_text(
                '<!doctype html><html><head><link rel="stylesheet" href="site.css"><link rel="icon" href="alt.css"></head><body><p>Test.</p></body></html>'
            )
            start = (src / 'index.html').as_uri()
            dest = os.path.join(tdir, 'saved')
            opts, _ = option_parser().parse_args(['web2disk', '--base-dir', dest, start])
            fetcher = create_fetcher(opts, log=Log(level=Log.ERROR))
            fetcher.show_progress = False
            fetcher.start_fetch(start)
            css = list(Path(dest).rglob('*.css'))
            self.assertEqual(1, len(css))
            self.assertIn('italic', css[0].read_text())
            html = next(Path(dest).rglob('*.xhtml')).read_text()
            self.assertIn(f'stylesheets/{css[0].name}', html)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestRecursiveFetcher)
