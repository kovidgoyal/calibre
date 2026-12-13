#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import os
import unittest
from pathlib import Path
from typing import IO

from calibre.customize.ui import output_profiles
from calibre.ebooks.conversion.plumber import Plumber, create_oebbook
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.logging import Log
from calibre.web.feeds import Feed, feed_from_xml, feeds_from_index
from calibre.web.feeds.news import BasicNewsRecipe


class Options:
    verbose = 0
    test = False
    username = password = None
    lrf = False
    recipe_specific_option: list[str] | None = None

    def __init__(self) -> None:
        self.output_profile = next(p for p in output_profiles() if p.short_name == 'default')


def download_recipe(recipe_class: type[BasicNewsRecipe], output_dir: str) -> BasicNewsRecipe:
    class NoImages(recipe_class):  # ty: ignore[unsupported-base]
        # Generating the default cover and masthead needs a QApplication,
        # which tests must not create

        def default_cover(self, cover_file: IO[bytes]) -> bool:
            return False

        def resolve_masthead(self) -> None:
            self.masthead_path = None

    cwd = os.getcwd()
    os.chdir(output_dir)
    try:
        recipe = NoImages(Options(), Log(level=Log.ERROR), lambda *a: None)  # ty: ignore[invalid-argument-type]
        recipe.download()
    finally:
        os.chdir(cwd)
    return recipe


class TestTagToString(unittest.TestCase):
    def test_options_apply_to_nested_tags(self) -> None:
        R = BasicNewsRecipe
        nested_img = R.soup('<p>A<span><img alt="X"/></span>B</p>').p
        nested_space = R.soup('<p>A<span>C   D</span>B</p>').p
        self.assertEqual(R.tag_to_string(nested_img), 'AXB')
        self.assertEqual(R.tag_to_string(nested_img, use_alt=False), 'AB')
        self.assertEqual(R.tag_to_string(nested_space), 'AC DB')
        self.assertEqual(R.tag_to_string(nested_space, normalize_whitespace=False), 'AC   DB')


class TestRecipeDownload(unittest.TestCase):
    def test_embedded_article_without_url(self) -> None:
        class Recipe(BasicNewsRecipe):
            title = 'Embedded'
            use_embedded_content = True

            def parse_feeds(self) -> list[Feed]:
                return [
                    feed_from_xml(
                        b'''<rss version="2.0" xmlns:content="http://purl.org/rss/1.0/modules/content/"><channel><title>A</title>
<item><title>No link</title><content:encoded>&lt;p&gt;EmbeddedBody&lt;/p&gt;</content:encoded></item></channel></rss>'''
                    )
                ]

        with TemporaryDirectory('news-test') as tdir:
            download_recipe(Recipe, tdir)
            article = Path(tdir, 'feed_0', 'article_0', 'index.html')
            self.assertTrue(article.exists())
            html = article.read_text()
            self.assertIn('EmbeddedBody', html)
            self.assertNotIn('calibre-downloaded-from', html)

    def test_internal_links_keep_fragment(self) -> None:
        class Recipe(BasicNewsRecipe):
            title = 'Internal links'
            use_embedded_content = True
            resolve_internal_links = True

            def parse_index(self) -> list[tuple[str, list[dict[str, str]]]]:
                links = '<p><a href="https://example.invalid/two#note">a</a><a href="https://example.invalid/two#missing">b</a></p>'
                return [
                    (
                        'News',
                        [
                            dict(title='One', url='https://example.invalid/one', description=links),
                            dict(title='Two', url='https://example.invalid/two', description='<p id="note">Note</p>'),
                        ],
                    )
                ]

        with TemporaryDirectory('news-test') as tdir:
            recipe = download_recipe(Recipe, tdir)
            log = Log(level=Log.ERROR)
            opf = os.path.join(tdir, 'index.opf')
            plumber = Plumber(opf, os.path.join(tdir, 'out.epub'), log)
            plumber.setup_options()
            oeb = create_oebbook(log, opf, plumber.opts)
            recipe.internal_postprocess_book(oeb, plumber.opts, log)
            root = oeb.manifest.hrefs['feed_0/article_0/index.html'].data
            hrefs = [a.get('href') for a in root.xpath('//*[local-name()="p"]/*[local-name()="a"]')]
            self.assertEqual(hrefs[:2], ['../article_1/index.html#note', '../article_1/index.html'])

    def test_recipe_specific_options_in_get_browser(self) -> None:
        seen = []

        class Recipe(BasicNewsRecipe):
            title = 'Options'
            recipe_specific_options = {'edition': {'short': 'Edition', 'default': 'current'}}

            def get_browser(self, *args: object, **kwargs: object) -> object:
                seen.append(self.recipe_specific_options['edition'])
                return super().get_browser(*args, **kwargs)

        opts = Options()
        Recipe(opts, Log(level=Log.ERROR), lambda *a: None)  # ty: ignore[invalid-argument-type]
        opts.recipe_specific_option = ['edition:2030-11-30']
        Recipe(opts, Log(level=Log.ERROR), lambda *a: None)  # ty: ignore[invalid-argument-type]
        self.assertEqual(seen, ['current', '2030-11-30'])

    def test_remove_duplicate_articles(self) -> None:
        class Recipe(BasicNewsRecipe):
            title = 'Duplicates'
            ignore_duplicate_articles = {'title', 'url'}

        recipe = Recipe(Options(), Log(level=Log.ERROR), lambda *a: None)  # ty: ignore[invalid-argument-type]
        u = 'https://example.invalid/'
        index = [
            ('A', [dict(title='Budget', url=u + '1'), dict(title='Budget', url=u + '2'), dict(title='Other', url=u + '1')]),
            ('B', [dict(title='Markets', url=u + '2'), dict(title='Other', url=u + '3')]),
        ]
        feeds = recipe.remove_duplicate_articles(feeds_from_index(index, oldest_article=0))
        # A discarded duplicate must not cause later articles to be discarded
        self.assertEqual([[(a.title, a.url) for a in f] for f in feeds], [[('Budget', u + '1')], [('Markets', u + '2'), ('Other', u + '3')]])


def find_tests() -> unittest.TestSuite:
    ans = unittest.defaultTestLoader.loadTestsFromTestCase(TestTagToString)
    ans.addTests(unittest.defaultTestLoader.loadTestsFromTestCase(TestRecipeDownload))
    return ans
