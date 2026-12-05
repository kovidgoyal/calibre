# License: GPLv3 Copyright: 2008, Ashish Kulkarni <kulkarni.ashish@gmail.com>

"""Read meta information from RB files"""

import struct
import sys
from typing import IO, TYPE_CHECKING

from calibre import prints
from calibre.ebooks.metadata import MetaInformation, string_to_authors

if TYPE_CHECKING:
    from calibre.ebooks.metadata.book.base import Metadata

MAGIC = b'\xb0\x0c\xb0\x0c\x02\x00NUVO\x00\x00\x00\x00'


def get_metadata(stream: IO[bytes]) -> Metadata:
    """Return metadata as a L{MetaInfo} object"""
    title = 'Unknown'
    mi = MetaInformation(title, ['Unknown'])
    stream.seek(0)
    try:
        if stream.read(14) != MAGIC:
            print("Couldn't read RB header from file", file=sys.stderr)
            return mi
        stream.read(10)

        def read_i32() -> int:
            return struct.unpack('<I', stream.read(4))[0]

        stream.seek(read_i32())
        toc_count = read_i32()

        for i in range(toc_count):
            stream.read(32)
            length, offset, flag = read_i32(), read_i32(), read_i32()
            if flag == 2:
                break
        else:
            print("Couldn't find INFO from RB file", file=sys.stderr)
            return mi

        stream.seek(offset)
        info = stream.read(length).decode('utf-8', 'replace').splitlines()
        for line in info:
            if '=' not in line:
                continue
            key, value = line.split('=', 1)
            if key.strip() == 'TITLE':
                mi.title = value.strip()
            elif key.strip() == 'AUTHOR':
                mi.authors = string_to_authors(value)
    except Exception as err:
        msg = f"Couldn't read metadata from rb: {mi.title} with error {err!s}"
        prints(msg, file=sys.stderr)
        raise
    return mi
