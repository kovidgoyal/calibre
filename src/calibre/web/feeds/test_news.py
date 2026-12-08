#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import unittest

from calibre.web.feeds.news import BasicNewsRecipe


class TestTagToString(unittest.TestCase):
    def test_options_apply_to_nested_tags(self) -> None:
        R = BasicNewsRecipe
        nested_img = R.soup('<p>A<span><img alt="X"/></span>B</p>').p
        nested_space = R.soup('<p>A<span>C   D</span>B</p>').p
        self.assertEqual(R.tag_to_string(nested_img), 'AXB')
        self.assertEqual(R.tag_to_string(nested_img, use_alt=False), 'AB')
        self.assertEqual(R.tag_to_string(nested_space), 'AC DB')
        self.assertEqual(R.tag_to_string(nested_space, normalize_whitespace=False), 'AC   DB')


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestTagToString)
