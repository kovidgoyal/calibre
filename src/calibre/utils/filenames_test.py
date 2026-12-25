#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import unittest

from calibre.constants import ismacos, iswindows
from calibre.utils.filenames import ascii_text, limit_component


class TestFilenames(unittest.TestCase):
    def test_limit_component(self) -> None:
        encoding = 'utf-16' if iswindows or ismacos else 'utf-8'
        # Characters that are more than one byte long used to cause an infinite loop
        for ch in ('a', 'é', '漢', '\\U0001f600'):
            name = ch * 300 + '.epub'
            ans = limit_component(name)
            self.assertLessEqual(len(ans.encode(encoding)), 254)
            self.assertGreater(len(ans), 50)
            self.assertTrue(ans.startswith(ch) and ans.endswith('.epub'), ans)
        self.assertEqual(limit_component('short.epub'), 'short.epub')

    def test_ascii_text_upper_case(self) -> None:
        self.assertEqual(ascii_text('თბილისი'), 't`bilisi')
        # Upper case Georgian letters used to be replaced by question marks
        self.assertEqual(ascii_text('ᲗᲑᲘᲚᲘᲡᲘ'), 'T`BILISI')
        # The table has only a placeholder for the upper case letter
        self.assertEqual(ascii_text('STRAẞE'), 'STRASSE')
        # Neither case has a replacement
        self.assertEqual(ascii_text('Ჷ'), '?')


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestFilenames)
