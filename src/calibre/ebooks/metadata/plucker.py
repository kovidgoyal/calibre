# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Read meta information from Plucker pdb files.
"""

import struct
from datetime import datetime
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation
from calibre.ebooks.pdb.header import PdbHeaderReader
from calibre.ebooks.pdb.plucker.reader import DATATYPE_METADATA, MIBNUM_TO_NAME, SectionHeader
from calibre.utils.date import local_tz
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    """
    Return metadata as a L{MetaInfo} object
    """
    mi = MetaInformation(_('Unknown'), [_('Unknown')])
    stream.seek(0)

    pheader = PdbHeaderReader(stream)
    section_data = None
    for i in range(1, pheader.num_sections):
        raw_data = pheader.section_data(i)
        section_header = SectionHeader(raw_data)
        if section_header.type == DATATYPE_METADATA:
            section_data = raw_data[8:]
            break

    if not section_data:
        return mi

    default_encoding = 'latin-1'
    (record_count,) = struct.unpack('>H', section_data[0:2])
    adv = 0
    title = None
    author = None
    pubdate: int | None = None
    for i in range(record_count):
        try:
            type, length = struct.unpack_from('>HH', section_data, 2 + adv)
        except struct.error:
            break

        # CharSet
        if type == 1:
            (val,) = struct.unpack('>H', section_data[6 + adv : 8 + adv])
            default_encoding = MIBNUM_TO_NAME.get(val, 'latin-1')
        # Author
        elif type == 4:
            author = section_data[6 + adv : 6 + adv + (2 * length)]
        # Title
        elif type == 5:
            title = section_data[6 + adv : 6 + adv + (2 * length)]
        # Publication Date
        elif type == 6:
            (pubdate,) = struct.unpack('>I', section_data[6 + adv : 6 + adv + 4])

        # Each record is a 4 byte header (type, length) followed by length 16-bit words of data
        adv += 4 + 2 * length

    if title:
        mi.title = title.replace(b'\0', b'').decode(default_encoding, 'replace')
    if author:
        mi.authors = author.replace(b'\0', b'').decode(default_encoding, 'replace').split(',')
    if pubdate is not None:
        mi.pubdate = datetime.fromtimestamp(pubdate, tz=local_tz)

    return mi


def find_tests() -> unittest.TestSuite:
    import io
    import unittest

    from calibre.ebooks.pdb.header import PdbHeaderBuilder
    from calibre.utils.date import is_date_undefined

    def plucker_book(*records: tuple[int, bytes]) -> io.BytesIO:
        meta = b''
        for rtype, data in records:
            padded = data + b'\0' * (len(data) % 2)
            meta += struct.pack('>HH', rtype, len(padded) // 2) + padded
        meta = struct.pack('>HHHBBH', 2, 0, 0, DATATYPE_METADATA, 0, len(records)) + meta
        index = struct.pack('>HHH', 1, 0, 0)
        ans = io.BytesIO()
        PdbHeaderBuilder('DataPlkr', 'Book').build_header((len(index), len(meta)), ans)
        ans.write(index + meta)
        return ans

    class Test(unittest.TestCase):
        def test_plucker_metadata(self) -> None:
            mi = get_metadata(plucker_book((1, struct.pack('>H', 106)), (5, 'Café'.encode()), (4, b'A B,C D')))
            self.assertEqual(mi.title, 'Café')
            self.assertEqual(mi.authors, ['A B', 'C D'])
            # No publication date record
            self.assertTrue(is_date_undefined(mi.pubdate), mi.pubdate)
            mi = get_metadata(plucker_book((5, b'Title'), (6, struct.pack('>I', 1000000000))))
            self.assertEqual(mi.title, 'Title')
            self.assertEqual(mi.pubdate, datetime.fromtimestamp(1000000000, tz=local_tz))

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
