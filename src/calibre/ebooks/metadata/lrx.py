#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal kovid@kovidgoyal.net

"""
Read metadata from LRX files
"""

import struct
from typing import IO, TYPE_CHECKING
from zlib import decompress

from calibre.ebooks.metadata import MetaInformation, string_to_authors
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata


def _read(f: IO[bytes], at: int, amount: int) -> bytes:
    f.seek(at)
    return f.read(amount)


def word_be(buf: bytes) -> int:
    return struct.unpack('>L', buf)[0]


def word_le(buf: bytes) -> int:
    return struct.unpack('<L', buf)[0]


def short_le(buf: bytes) -> int:
    return struct.unpack('<H', buf)[0]


def get_metadata(f: IO[bytes]) -> Metadata:
    def read(at: int, amount: int) -> bytes:
        return _read(f, at, amount)

    f.seek(0)
    buf = f.read(12)
    if buf[4:] == b'ftypLRX2':
        offset = 0
        while True:
            # A truncated file gives a short header, a damaged box size would loop forever
            if len(buf) < 8 or (size := word_be(buf[:4])) < 8:
                raise ValueError('Not a valid LRX file')
            offset += size
            try:
                buf = read(offset, 8)
            except Exception:
                raise ValueError('Not a valid LRX file')
            if buf[4:] == b'bbeb':
                break
        offset += 8
        buf = read(offset, 16)
        if buf[:8].decode('utf-16-le') != 'LRF\x00':
            raise ValueError('Not a valid LRX file')
        lrf_version = word_le(buf[8:12])
        offset += 0x4C
        compressed_size = short_le(read(offset, 2))
        offset += 2
        if lrf_version >= 800:
            offset += 6
        compressed_size -= 4
        uncompressed_size = word_le(read(offset, 4))
        info = decompress(f.read(compressed_size))
        if len(info) != uncompressed_size:
            raise ValueError('LRX file has malformed metadata section')
        root = safe_xml_fromstring(info)
        bi = root.find('BookInfo')
        assert bi is not None
        title = bi.find('Title')
        assert title is not None
        title_sort = title.get('reading', None)
        title = title.text
        author = bi.find('Author')
        assert author is not None
        author_sort = author.get('reading', None)
        mi = MetaInformation(title, string_to_authors(author.text))
        mi.title_sort = title_sort
        mi.set('author_sort', author_sort)  # None is converted to the null value
        author = author.text
        publisher = bi.find('Publisher')
        mi.publisher = getattr(publisher, 'text', None)
        mi.tags = [x.text for x in bi.findall('Category') if x.text]
        docinfo = root.find('DocInfo')
        assert docinfo is not None
        lang_elem = docinfo.find('Language')
        assert lang_elem is not None
        mi.set('language', lang_elem.text)  # None is converted to the null value
        return mi

    elif buf[4:8] == b'LRX':
        raise ValueError('Librie LRX format not supported')
    else:
        raise ValueError('Not a LRX file')


def find_tests() -> unittest.TestSuite:
    import io
    import unittest
    import zlib

    def lrx_book(box_size: int | None = None) -> bytes:
        xml = b'<Info><BookInfo><Title reading="T">Title</Title><Author>A B</Author></BookInfo><DocInfo><Language>en</Language></DocInfo></Info>'
        data = zlib.compress(xml)
        lrf = 'LRF\0'.encode('utf-16-le') + struct.pack('<L', 800) + bytes(0x4C - 12)
        lrf += struct.pack('<H', len(data) + 4) + bytes(6) + struct.pack('<L', len(xml)) + data
        ftyp = struct.pack('>L', 16) + b'ftypLRX2' + bytes(4)
        if box_size is not None:
            ftyp += struct.pack('>L', box_size) + b'free'
        return ftyp + struct.pack('>L', 8 + len(lrf)) + b'bbeb' + lrf

    class Damaged(io.BytesIO):
        reads = 0

        def read(self, size: int | None = -1, /) -> bytes:
            self.reads += 1
            if self.reads > 100:
                # Fail, rather than hang, if reading does not stop
                raise SystemExit('Too many reads')
            return super().read(size)

    class Test(unittest.TestCase):
        def test_lrx_metadata(self) -> None:
            mi = get_metadata(io.BytesIO(lrx_book()))
            self.assertEqual(mi.title, 'Title')
            self.assertEqual(mi.title_sort, 'T')
            self.assertEqual(mi.authors, ['A B'])
            self.assertEqual(mi.languages, ['en'])
            # A box size of zero must not cause an infinite loop
            self.assertRaises(ValueError, get_metadata, Damaged(lrx_book(0)))
            # The file ends before, or in the middle of, the next box header
            for end in (16, 18):
                self.assertRaises(ValueError, get_metadata, Damaged(lrx_book()[:end]))

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
