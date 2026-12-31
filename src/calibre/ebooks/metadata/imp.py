# License: GPLv3 Copyright: 2008, Ashish Kulkarni <kulkarni.ashish@gmail.com>

"""Read meta information from IMP files"""

import sys
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation, string_to_authors

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata

MAGIC = (b'\x00\x01BOOKDOUG', b'\x00\x02BOOKDOUG')


def get_metadata(stream: IO[bytes]) -> Metadata:
    """Return metadata as a L{MetaInfo} object"""
    title = 'Unknown'
    mi = MetaInformation(title, ['Unknown'])
    stream.seek(0)
    try:
        if stream.read(10) not in MAGIC:
            print("Couldn't read IMP header from file", file=sys.stderr)
            return mi

        def cString(skip: int = 0) -> str:
            result = bytearray()  # appending to bytes takes quadratic time
            while 1:
                data = stream.read(1)
                if not data:
                    raise EOFError('Unexpected end of file')
                if data == b'\x00':
                    if not skip:
                        return result.decode('utf-8')
                    skip -= 1
                    result.clear()
                else:
                    result += data

        stream.read(38)  # skip past some uninteresting headers
        cString()
        category, title, author = cString(), cString(1), cString(2)

        if title:
            mi.title = title
        if author:
            mi.authors = string_to_authors(author)
            mi.author = author
        if category:
            mi.category = category
    except Exception as err:
        msg = f"Couldn't read metadata from imp: {mi.title} with error {err!s}"
        print(msg.encode('utf8'), file=sys.stderr)
    return mi


def find_tests() -> unittest.TestSuite:
    import io
    import unittest

    def imp_book(*strings: bytes) -> io.BytesIO:
        return io.BytesIO(MAGIC[0] + b'\0' * 38 + b''.join(x + b'\0' for x in strings))

    class Truncated(io.BytesIO):
        eof_reads = 0

        def read(self, size: int | None = -1, /) -> bytes:
            ans = super().read(size)
            if not ans:
                self.eof_reads += 1
                if self.eof_reads > 1:
                    # Fail, rather than hang, if reading does not stop at the end of the file
                    raise SystemExit('Read past the end of the file repeatedly')
            return ans

    class Test(unittest.TestCase):
        def test_imp_metadata(self) -> None:
            mi = get_metadata(imp_book(b'id', b'Fiction', b'x', b'Title', b'x', b'x', b'A B & C D'))
            self.assertEqual(mi.title, 'Title')
            self.assertEqual(mi.authors, ['A B', 'C D'])
            self.assertEqual(mi.category, 'Fiction')
            # A truncated file must not cause an infinite loop
            mi = get_metadata(Truncated(imp_book(b'id', b'Fiction', b'x', b'Title').getvalue()[:-1]))
            self.assertEqual(mi.title, 'Unknown')

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
