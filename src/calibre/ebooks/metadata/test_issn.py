#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import unittest

from calibre.ebooks.metadata import check_issn


class TestCheckISSN(unittest.TestCase):
    def test_check_issn(self) -> None:
        self.assertEqual(check_issn('0317-8471'), '03178471')
        self.assertEqual(check_issn('1050-124x'), '1050124X')
        # A check digit of zero
        self.assertEqual(check_issn('0002-9890'), '00029890')
        self.assertEqual(check_issn('2049-3630'), '20493630')
        for issn in ('0002-9891', '0317-8470', '1050-1240', '0002-98900', '0317-84712', '0317-847', '', None):
            with self.subTest(issn=issn):
                self.assertIsNone(check_issn(issn))

    def test_issn_url(self) -> None:
        from calibre.ebooks.metadata.sources.identify import urls_from_identifiers

        self.assertEqual(urls_from_identifiers({'issn': '0002-9890'}), [('00029890', 'issn', '00029890', 'https://www.worldcat.org/issn/00029890')])


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(TestCheckISSN)
