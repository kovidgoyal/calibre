#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import os
import unittest
from base64 import b64encode
from pathlib import Path

from qt.core import QColor, QImage

from calibre.ptempfile import TemporaryDirectory
from calibre.utils.img import image_from_data, image_to_data
from calibre.utils.imghdr import what
from calibre.utils.logging import Log
from calibre.web.fetch.simple import create_fetcher, option_parser
from calibre.web.fetch.utils import rescale_image


def white_png(width: int, height: int) -> bytes:
    img = QImage(width, height, QImage.Format.Format_RGB32)
    img.fill(QColor('white'))
    return image_to_data(img, fmt='PNG')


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

    def test_rescaled_image_respects_size_and_type(self) -> None:
        png = white_png(120, 120)
        for auto_size in (16, None):
            img = image_from_data(rescale_image(png, (64, 64), None, auto_size))
            self.assertEqual((img.width(), img.height()), (64, 64), f'auto_size: {auto_size}')
        with TemporaryDirectory('web2disk-test') as tdir:
            src = Path(tdir) / 'src'
            src.mkdir()
            (src / 'index.html').write_text(f'<html><body><img src="data:image/png;base64,{b64encode(png).decode()}"></body></html>')
            start = (src / 'index.html').as_uri()
            dest = os.path.join(tdir, 'saved')
            opts, _ = option_parser().parse_args(['web2disk', '--base-dir', dest, start])
            opts.compress_news_images = True
            opts.compress_news_images_auto_size = None
            opts.scale_news_images = (64, 64)
            fetcher = create_fetcher(opts, log=Log(level=Log.ERROR))
            fetcher.show_progress = False
            fetcher.start_fetch(start)
            images = list(Path(dest).rglob('img1.*'))
            self.assertEqual(len(images), 1)
            self.assertEqual(images[0].suffix, '.' + what(None, images[0].read_bytes()).replace('jpeg', 'jpg'))

    def test_builtin_link_filter(self) -> None:
        opts, _ = option_parser().parse_args(['web2disk', 'https://example.com'])
        fetcher = create_fetcher(opts, log=Log(level=Log.ERROR))
        for url in ('https://example.com/blogg', 'https://example.com/annexe', 'https://example.com/podmp3'):
            self.assertTrue(fetcher.is_link_ok(url), url)
        for url in ('https://example.com/track.ogg', 'https://example.com/file.EXE', 'https://example.com/a.mp3 ', 'mailto:a@b.c'):
            self.assertFalse(fetcher.is_link_ok(url), url)

    def test_percent_encoded_file_url(self) -> None:
        with TemporaryDirectory('web2disk-test') as tdir:
            src = Path(tdir) / 'src'
            src.mkdir()
            (src / 'my story.html').write_text('<html><body><p>INTENDED</p></body></html>')
            (src / 'my%20story.html').write_text('<html><body><p>UNRELATED</p></body></html>')
            start = (src / 'my story.html').as_uri()
            dest = os.path.join(tdir, 'saved')
            opts, _ = option_parser().parse_args(['web2disk', '--base-dir', dest, start])
            fetcher = create_fetcher(opts, log=Log(level=Log.ERROR))
            fetcher.show_progress = False
            fetcher.start_fetch(start)
            html = next(Path(dest).rglob('*.xhtml')).read_text()
            self.assertIn('INTENDED', html)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestRecursiveFetcher)
