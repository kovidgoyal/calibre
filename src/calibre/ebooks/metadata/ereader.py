# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Read meta information from eReader pdb files.
"""

import re
import struct
import unicodedata
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation, authors_to_string
from calibre.ebooks.pdb.ereader.reader132 import HeaderRecord
from calibre.ebooks.pdb.header import PdbHeaderBuilder, PdbHeaderReader
from calibre.utils.filenames import ascii_text
from calibre.utils.localization import _

if TYPE_CHECKING:
    from calibre.ebooks.metadata.book.base import Metadata


def decode_metadata(raw: bytes) -> str:
    # Older versions of calibre wrote the metadata as UTF-8
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        pass
    else:
        # Some cp1252 text is also valid UTF-8, for example an É followed by a
        # non-breaking space or ® decodes to a lowercase IPA letter. A word in
        # capitals ending in such a letter means the text is really cp1252.
        if not re.search(r'[A-Z][\u0240-\u02af](?![^\W\d_])', text):
            return text
    return raw.decode('cp1252', 'replace')


def encode_metadata(text: str) -> bytes:
    # cp1252 has no combining characters, so compose them with their base letters
    text = unicodedata.normalize('NFC', text)
    try:
        return text.encode('cp1252')
    except UnicodeEncodeError:
        pass
    # Not representable in cp1252, so use an ASCII approximation
    parts = []
    for i, c in enumerate(text):
        if not c.encode('cp1252', 'ignore'):
            c = ascii_text(c)
            # ascii_text() adds a space after each CJK character, which is only
            # needed if a word follows
            if not text[i + 1 : i + 2].isalnum():
                c = c.removesuffix(' ')
        parts.append(c)
    return ''.join(parts).encode('cp1252', 'replace')


def split_authors(raw: str) -> list[str]:
    # The inverse of authors_to_string(). Unlike string_to_authors() this does
    # not split single names that contain words such as "and" or "with"
    authors = (x.strip().replace('\uffff', '&') for x in raw.replace('&&', '\uffff').split('&'))
    return [x for x in authors if x]


def get_cover(pheader: PdbHeaderReader, eheader: HeaderRecord) -> tuple[str, bytes | None]:
    cover_data = None

    for i in range(eheader.image_count):
        raw = pheader.section_data(eheader.image_data_offset + i)

        if raw[4 : 4 + 32].strip(b'\x00') == b'cover.png':
            cover_data = raw[62:]
            break

    return ('png', cover_data)


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    """
    Return metadata as a L{MetaInfo} object
    """
    mi = MetaInformation(None, [_('Unknown')])
    stream.seek(0)

    pheader = PdbHeaderReader(stream)

    # Only Dropbook produced 132 byte record0 files are supported
    if len(pheader.section_data(0)) == 132:
        hr = HeaderRecord(pheader.section_data(0))

        if hr.compression in (2, 10) and hr.has_metadata == 1:
            try:
                raw = pheader.section_data(hr.metadata_offset)
                mdata = [re.sub(r'[\x00-\x1f\x7f]', '', x) for x in decode_metadata(raw).split('\x00')]
                mi.title = mdata[0]
                mi.authors = split_authors(mdata[1]) or [_('Unknown')]
                mi.publisher = mdata[3]
                mi.isbn = mdata[4]
            except Exception:
                pass

            if extract_cover:
                mi.cover_data = get_cover(pheader, hr)

    if not mi.title:
        mi.title = pheader.title.decode('utf-8', 'replace') or _('Unknown')

    return mi


def set_metadata(stream: IO[bytes], mi: Metadata) -> None:
    pheader = PdbHeaderReader(stream)

    # Only Dropbook produced 132 byte record0 files are supported
    if len(pheader.section_data(0)) != 132:
        return

    sections = [pheader.section_data(x) for x in range(pheader.section_count())]
    hr = HeaderRecord(sections[0])

    if hr.compression not in (2, 10):
        return

    # Create a metadata record for the file if one does not already exist
    if not hr.has_metadata:
        # Dropbook's trailing text sizes and marker are not image records.
        # Keep them after the new metadata, where the reader expects them.
        marker = b'MeTaInFo\x00'
        metadata_offset = hr.last_data_offset
        tail_size = len(sections) - metadata_offset
        has_trailer = (
            0 < hr.non_text_offset <= metadata_offset
            and hr.metadata_offset == metadata_offset
            and sections[-1] == marker
            and (tail_size == 1 or (tail_size == 2 and len(sections[-2]) == 2 * hr.num_text_pages))
        )
        if not has_trailer:
            metadata_offset = len(sections)
            sections.append(marker)
        sections.insert(metadata_offset, b'')
        last_data = metadata_offset + 1
        header = bytearray(sections[0])

        # Only the section offsets can use the end of the data as a sentinel.
        # Other words include the compression, encoding and text page boundary.
        for i in (32, 36, 38, 40, 42, 48, 50):
            (val,) = struct.unpack('>H', header[i : i + 2])
            if val >= hr.last_data_offset:
                header[i : i + 2] = struct.pack('>H', last_data)

        header[24:26] = struct.pack('>H', 1)  # Set has metadata
        header[44:46] = struct.pack('>H', metadata_offset)  # Set location of metadata
        header[52:54] = struct.pack('>H', last_data)  # Ensure last data offset is updated
        sections[0] = bytes(header)
        hr = HeaderRecord(sections[0])

    # Merge the metadata into the file
    file_mi = get_metadata(stream, False)
    file_mi.smart_update(mi)
    sections[hr.metadata_offset] = encode_metadata(
        '{}\x00{}\x00{}\x00{}\x00{}\x00'.format(file_mi.title, authors_to_string(file_mi.authors), '', file_mi.publisher or '', file_mi.isbn or '')
    )

    # Rebuild the PDB wrapper because the offsets have changed due to the
    # new metadata.
    pheader_builder = PdbHeaderBuilder(pheader.ident, pheader.title)
    stream.seek(0)
    stream.truncate(0)
    pheader_builder.build_header([len(x) for x in sections], stream)

    # Write the data back to the file
    for item in sections:
        stream.write(item)
