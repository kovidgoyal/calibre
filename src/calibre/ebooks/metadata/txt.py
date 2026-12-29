# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Read meta information from TXT files
"""

import os
import re
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation, string_to_authors
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    """
    Return metadata as a L{MetaInfo} object
    """
    name = getattr(stream, 'name', '').rpartition('.')[0]
    if name:
        name = os.path.basename(name)
    mi = MetaInformation(name or _('Unknown'), [_('Unknown')])
    stream.seek(0)

    mdata = ''
    for x in range(4):
        line = stream.readline().decode('utf-8', 'replace')
        if not line:
            break
        else:
            mdata += line

    mdata = mdata.removeprefix('\ufeff')[:1024]

    mo = re.search(r'(?u)^[ ]*(?P<title>.+)[ ]*(\n{3}|(\r\n){3}|\r{3})[ ]*(?P<author>.+)[ ]*(\n|\r\n|\r)$', mdata)
    if mo is not None:
        mi.title = mo.group('title').strip() or mi.title
        authors = [a for x in mo.group('author').split(',') for a in string_to_authors(x)]
        if authors:
            mi.authors = authors

    return mi


def find_tests() -> unittest.TestSuite:
    import io
    import unittest

    class Test(unittest.TestCase):
        def test_txt_metadata_authors(self) -> None:
            for nl in ('\n', '\r\n'):
                raw = nl.join(('My Title ', '', '', 'Jane Doe, John Roe ', '', 'Text')).encode()
                mi = get_metadata(io.BytesIO(raw))
                self.assertEqual(mi.title, 'My Title')
                self.assertEqual(mi.authors, ['Jane Doe', 'John Roe'])

        def test_txt_metadata_blank_fields(self) -> None:
            stream = io.BytesIO(b'\t\n\n\n , ,\n')
            stream.name = 'filename.txt'
            mi = get_metadata(stream)
            self.assertEqual(mi.title, 'filename')
            self.assertEqual(mi.authors, ['Unknown'])

        def test_txt_metadata_bom(self) -> None:
            mi = get_metadata(io.BytesIO('My Title\n\n\nJane Doe\n'.encode('utf-8-sig')))
            self.assertEqual(mi.title, 'My Title')

        def test_txt_metadata_author_separators(self) -> None:
            mi = get_metadata(io.BytesIO(b'Title\n\n\nA & B, C, and D && E\n'))
            self.assertEqual(mi.authors, ['A', 'B', 'C', 'D & E'])

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
