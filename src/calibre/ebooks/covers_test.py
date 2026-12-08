#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Tests for the layout of the text of generated covers
"""

import unittest
from typing import TypedDict

LONG_TITLE = 'The Extraordinary and Unbelievable Adventures of a Remarkably Unremarkable Gentleman Named Bartholomew in the Far North'
LONG_WORDS = 'Supercalifragilisticexpialidocious Incomprehensibilities'
SHORT_TITLE = 'Short'
# Characters outside the BMP take two UTF-16 code units in Qt. Long enough
# to need more lines than fit at the full font size, regardless of the width
# of the emoji glyphs, which depends on the fonts available.
EMOJI_TITLE = '\U0001f600' * 80 + ' The End'
# Too wide for a line even with the smallest font size
UNBREAKABLE_WORD = 'Donaudampfschifffahrtsgesellschaftskapitänswitwe'
LONG_SERIES = 'A Very Long Series Name That Goes On and On Across Several Lines of the Cover'


class BlockInfo(TypedDict):
    font_size: int
    truncated: bool
    broke_words: bool
    bottom: float


class LayoutInfo(TypedDict):
    title: BlockInfo
    subtitle: BlockInfo
    footer_top: float
    max_height: int


def layout_info(title: str, shrink_to_fit: bool | None, series: str = 'A Series Name') -> LayoutInfo:
    from qt.core import QImage

    from calibre.ebooks.covers import Banner, Block, Prefs, cprefs, layout_text, load_color_themes

    prefs = Prefs(**{k: cprefs.defaults[k] for k in cprefs.defaults} | {'shrink_to_fit': shrink_to_fit})
    # Banner has the widest margins, so the least room for the text
    style = Banner(load_color_themes(prefs)[0], prefs)
    img = QImage(prefs.cover_width, prefs.cover_height, QImage.Format.Format_ARGB32)
    max_height = img.height() // 3
    t, s, f = layout_text(prefs, img, f'<b>{title}', f'<i>{series}</i> - III', '<b>Some Author', max_height, style)

    def info(b: Block) -> BlockInfo:
        return {'font_size': b.font_size, 'truncated': b.truncated, 'broke_words': b.broke_words, 'bottom': b.position.y + b.height}

    return {'title': info(t), 'subtitle': info(s), 'footer_top': f.position.y, 'max_height': max_height}


def run_layouts() -> dict[str, LayoutInfo]:
    # Runs in a worker process as laying out text needs a QApplication, which
    # tests must not create
    from calibre.ebooks.covers import init_environment

    init_environment()
    return {
        'long': layout_info(LONG_TITLE, True),
        'long_words': layout_info(LONG_WORDS, True),
        'short': layout_info(SHORT_TITLE, True),
        'no_shrink': layout_info(LONG_TITLE, False),
        'missing_pref': layout_info(LONG_TITLE, None),
        'emoji': layout_info(EMOJI_TITLE, True),
        'emoji_no_shrink': layout_info(EMOJI_TITLE, False),
        'unbreakable': layout_info(UNBREAKABLE_WORD, True),
        'long_series': layout_info(LONG_TITLE, True, LONG_SERIES),
    }


class TestCoverTextLayout(unittest.TestCase):
    results: dict[str, LayoutInfo]

    @classmethod
    def setUpClass(cls) -> None:
        from calibre.utils.ipc.simple_worker import fork_job

        cls.results = fork_job('calibre.ebooks.covers_test', 'run_layouts', no_output=True)['result']

    def test_long_titles_are_shrunk_to_fit(self) -> None:
        from calibre.ebooks.covers import cprefs

        for name in ('long', 'long_words', 'missing_pref', 'emoji'):
            r = self.results[name]
            title, subtitle = r['title'], r['subtitle']
            self.assertFalse(title['truncated'], name)
            self.assertFalse(title['broke_words'], name)
            self.assertLess(title['font_size'], cprefs.defaults['title_font_size'], name)
            # The subtitle is kept, shrunk in proportion with the title
            self.assertFalse(subtitle['truncated'], name)
            self.assertGreater(subtitle['font_size'], 0, name)
            self.assertLessEqual(subtitle['font_size'], title['font_size'], name)
            self.assertLessEqual(subtitle['bottom'], r['footer_top'], name)

    def test_words_too_wide_for_any_size_are_not_shrunk_more_than_needed(self) -> None:
        from calibre.ebooks.covers import MIN_SHRINK_FACTOR, cprefs

        # Breaking the word is unavoidable, so it should only be shrunk as
        # needed to show all the text, not down to the smallest size
        title = self.results['unbreakable']['title']
        self.assertTrue(title['broke_words'])
        self.assertFalse(title['truncated'])
        self.assertGreater(title['font_size'], 2 * int(MIN_SHRINK_FACTOR * cprefs.defaults['title_font_size']))

    def test_subtitle_is_not_shrunk_below_the_minimum(self) -> None:
        from calibre.ebooks.covers import MIN_SHRINK_FACTOR, cprefs

        subtitle = self.results['long_series']['subtitle']
        self.assertGreaterEqual(subtitle['font_size'], int(MIN_SHRINK_FACTOR * cprefs.defaults['subtitle_font_size']))

    def test_short_titles_use_the_configured_sizes(self) -> None:
        from calibre.ebooks.covers import cprefs

        r = self.results['short']
        self.assertEqual(r['title']['font_size'], cprefs.defaults['title_font_size'])
        self.assertEqual(r['subtitle']['font_size'], cprefs.defaults['subtitle_font_size'])
        self.assertFalse(r['title']['truncated'])

    def test_shrinking_can_be_turned_off(self) -> None:
        from calibre.ebooks.covers import cprefs

        for name in ('no_shrink', 'emoji_no_shrink'):
            r = self.results[name]
            self.assertEqual(r['title']['font_size'], cprefs.defaults['title_font_size'], name)
            self.assertTrue(r['title']['truncated'], name)


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestCoverTextLayout)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_cli

    run_cli(find_tests())
