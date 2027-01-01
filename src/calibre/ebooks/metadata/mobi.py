#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid at kovidgoyal.net>

import io
import numbers
import os
from struct import pack, unpack
from typing import IO, TYPE_CHECKING

from calibre.ebooks import normalize
from calibre.ebooks.metadata import check_isbn, null_remover
from calibre.ebooks.mobi import MAX_THUMB_DIMEN, MobiError
from calibre.ebooks.mobi.langcodes import iana2mobi
from calibre.ebooks.mobi.utils import rescale_image
from calibre.utils.date import now as nowf
from calibre.utils.imghdr import what
from calibre.utils.localization import _, canonicalize_lang, lang_as_iso639_1

if TYPE_CHECKING:
    import unittest
    from collections.abc import Collection, Iterable

    from calibre.ebooks.metadata.book.base import Metadata

'''
Retrieve and modify in-place Mobipocket book metadata.
'''


def is_image(ss: StreamSlicer | None) -> bool:
    if ss is None:
        return False
    return what(None, ss[:200]) is not None


class StreamSlicer:
    def __init__(self, stream: IO[bytes], start: int = 0, stop: int | None = None) -> None:
        self._stream = stream
        self.start = start
        if stop is None:
            stream.seek(0, 2)
            stop = stream.tell()
        self.stop = stop
        self._len = stop - start

    def __len__(self) -> int:
        return self._len

    def __getitem__(self, key: int | slice) -> bytes:
        stream = self._stream
        base = self.start
        if isinstance(key, numbers.Integral):
            stream.seek(base + key)
            return stream.read(1)
        if isinstance(key, slice):
            start, stop, stride = key.indices(self._len)
            if stride < 0:
                start, stop = stop, start
            size = stop - start
            if size <= 0:
                return b''
            stream.seek(base + start)
            data = stream.read(size)
            if stride != 1:
                data = data[::stride]
            return data
        raise TypeError('stream indices must be integers')

    def __setitem__(self, key: int | slice, value: bytes) -> int:
        stream = self._stream
        base = self.start
        if isinstance(key, numbers.Integral):
            if len(value) != 1:
                raise ValueError('key and value lengths must match')
            stream.seek(base + key)
            return stream.write(value)
        if isinstance(key, slice):
            start, stop, stride = key.indices(self._len)
            if stride < 0:
                start, stop = stop, start
            size = stop - start
            if stride != 1:
                value = value[::stride]
            if len(value) != size:
                raise ValueError('key and value lengths must match')
            stream.seek(base + start)
            return stream.write(value)
        raise TypeError('stream indices must be integers')

    def update(self, data_blocks: Iterable[bytes]) -> None:
        # Rewrite the stream
        stream = self._stream
        base = self.start
        stream.seek(base)
        stream.truncate()
        for block in data_blocks:
            stream.write(block)

    def truncate(self, value: int) -> None:
        self._stream.truncate(value)


class MetadataUpdater:
    DRM_KEY_SIZE = 48

    def __init__(self, stream: IO[bytes]) -> None:
        self.stream = stream
        data = self.data = StreamSlicer(stream)
        self.type = data[60:68]

        if self.type != b'BOOKMOBI':
            return

        (self.nrecs,) = unpack('>H', data[76:78])
        record0 = self.record0 = self.record(0)
        (mobi_header_length,) = unpack('>I', record0[0x14:0x18])
        if not mobi_header_length:
            raise MobiError("Non-standard file format.  Try 'Convert E-Books' with MOBI as Input and Output formats.")

        (self.encryption_type,) = unpack('>H', record0[12:14])
        (codepage,) = unpack('>I', record0[28:32])
        self.codec = 'utf-8' if codepage == 65001 else 'cp1252'

        (image_base,) = unpack('>I', record0[108:112])
        (flags,) = (self.flags,) = unpack('>I', record0[128:132])
        have_exth = self.have_exth = (flags & 0x40) != 0
        self.cover_record: StreamSlicer | None = None
        self.thumbnail_record: StreamSlicer | None = None
        self.timestamp: bytes | None = None
        self.pdbrecords = self.get_pdbrecords()

        self.drm_block: bytes | None = None
        if self.encryption_type != 0:
            if self.have_exth:
                self.drm_block = self.fetchDRMdata()
            else:
                raise MobiError('Unable to set metadata on DRM file without EXTH header')

        # An id can occur more than once, for example one record per subject
        self.original_exth_records: dict[int, list[bytes]] = {}
        if not have_exth:
            self.create_exth()
            self.have_exth = True
        # Fetch timestamp, cover_record, thumbnail_record
        self.fetchEXTHFields()

    def fetchDRMdata(self) -> bytes:
        """Fetch the DRM keys"""
        drm_offset = int(unpack('>I', self.record0[0xA8:0xAC])[0])
        self.drm_key_count = int(unpack('>I', self.record0[0xAC:0xB0])[0])
        drm_keys = b''
        for x in range(self.drm_key_count):
            base_addr = drm_offset + (x * self.DRM_KEY_SIZE)
            drm_keys += self.record0[base_addr : base_addr + self.DRM_KEY_SIZE]
        return drm_keys

    def fetchEXTHFields(self) -> None:
        stream = self.stream
        record0 = self.record0

        # 20:24 = mobiHeaderLength, 16=PDBHeader size
        exth_off = unpack('>I', record0[20:24])[0] + 16 + record0.start
        (image_base,) = unpack('>I', record0[108:112])

        # Fetch EXTH block
        exth = self.exth = StreamSlicer(stream, exth_off, record0.stop)
        (nitems,) = unpack('>I', exth[8:12])
        pos = 12
        # Store any EXTH fields not specifiable in GUI
        self.original_exth_records.clear()
        for i in range(nitems):
            id, size = unpack('>II', exth[pos : pos + 8])
            content = exth[pos + 8 : pos + size]
            pos += size

            self.original_exth_records.setdefault(id, []).append(content)

            if id == 106:
                self.timestamp = content
            elif id == 201:
                (rindex,) = (self.cover_rindex,) = unpack('>I', content)
                if rindex != 0xFFFFFFFF:
                    self.cover_record = self.record(rindex + image_base)
            elif id == 202:
                (rindex,) = (self.thumbnail_rindex,) = unpack('>I', content)
                if rindex > 0 and rindex != 0xFFFFFFFF:
                    self.thumbnail_record = self.record(rindex + image_base)

    def patch(self, off: int, new_record0: bytes) -> None:
        # Save the current size of each record
        record_sizes = [len(new_record0)]
        for i in range(1, self.nrecs - 1):
            record_sizes.append(self.pdbrecords[i + 1][0] - self.pdbrecords[i][0])
        # And the last one
        record_sizes.append(self.data.stop - self.pdbrecords[self.nrecs - 1][0])

        # pdbrecord[0] is the offset of record0.  It will not change
        # record1 offset will be offset of record0 + len(new_record0)
        updated_pdbrecords = [self.pdbrecords[0][0]]
        record0_offset = self.pdbrecords[0][0]
        updated_offset = record0_offset + len(new_record0)

        for i in range(1, self.nrecs - 1):
            updated_pdbrecords.append(updated_offset)
            updated_offset += record_sizes[i]
        # Update the last pdbrecord
        updated_pdbrecords.append(updated_offset)

        # Read in current records 1 to last
        data_blocks = [new_record0]
        for i in range(1, self.nrecs):
            data_blocks.append(self.data[self.pdbrecords[i][0] : self.pdbrecords[i][0] + record_sizes[i]])

        # Rewrite the stream
        self.record0.update(data_blocks)

        # Rewrite the pdbrecords
        self.update_pdbrecords(updated_pdbrecords)

        # Truncate if necessary
        if (updated_pdbrecords[-1] + record_sizes[-1]) < self.data.stop:
            self.data.truncate(updated_pdbrecords[-1] + record_sizes[-1])
        else:
            self.data.stop = updated_pdbrecords[-1] + record_sizes[-1]

    def patchSection(self, section: int, new: bytes) -> None:
        off = self.pdbrecords[section][0]
        self.patch(off, new)

    def create_exth(self, new_title: str | bytes | None = None, exth: bytes | None = None) -> None:
        # Add an EXTH block to record 0, rewrite the stream
        if isinstance(new_title, str):
            new_title = new_title.encode(self.codec, 'replace')

        # Fetch the existing title
        (title_offset,) = unpack('>L', self.record0[0x54:0x58])
        (title_length,) = unpack('>L', self.record0[0x58:0x5C])
        (title_in_file,) = unpack(f'{title_length}s', self.record0[title_offset : title_offset + title_length])

        # Adjust length to accommodate PrimaryINDX if necessary
        (mobi_header_length,) = unpack('>L', self.record0[0x14:0x18])
        if mobi_header_length == 0xE4:
            # Patch mobi_header_length to 0xE8
            self.record0[0x17] = b'\xe8'
            self.record0[0xF4:0xF8] = pack('>L', 0xFFFFFFFF)
            mobi_header_length = 0xE8

        # Set EXTH flag (0x40)
        self.record0[0x80:0x84] = pack('>L', self.flags | 0x40)

        if not exth:
            # Construct an empty EXTH block
            pad = b'\0' * 4
            exth = b''.join([b'EXTH', pack('>II', 12, 0), pad])

        # Update drm_offset(0xa8), title_offset(0x54)
        if self.encryption_type != 0:
            assert self.drm_block is not None
            self.record0[0xA8:0xAC] = pack('>L', 0x10 + mobi_header_length + len(exth))
            self.record0[0xB0:0xB4] = pack('>L', len(self.drm_block))
            self.record0[0x54:0x58] = pack('>L', 0x10 + mobi_header_length + len(exth) + len(self.drm_block))
        else:
            self.record0[0x54:0x58] = pack('>L', 0x10 + mobi_header_length + len(exth))

        if new_title:
            self.record0[0x58:0x5C] = pack('>L', len(new_title))

        # Create an updated Record0
        new_record0 = io.BytesIO()
        new_record0.write(self.record0[: 0x10 + mobi_header_length])
        new_record0.write(exth)
        if self.encryption_type != 0:
            assert self.drm_block is not None
            new_record0.write(self.drm_block)
        new_record0.write(new_title or title_in_file)

        # Pad to a 4-byte boundary
        trail = len(new_record0.getvalue()) % 4
        pad = b'\0' * (4 - trail)  # Always pad w/ at least 1 byte
        new_record0.write(pad)
        new_record0.write(b'\0' * (1024 * 8))

        # Rebuild the stream, update the pdbrecords pointers
        self.patchSection(0, new_record0.getvalue())

        # Update record0
        self.record0 = self.record(0)

    def hexdump(self, src: str, length: int = 16) -> None:
        # Diagnostic
        FILTER = ''.join([((len(repr(chr(x))) == 3) and chr(x)) or '.' for x in range(256)])
        N = 0
        result = ''
        while src:
            s, src = src[:length], src[length:]
            hexa = ' '.join([f'{ord(x):02X}' for x in s])
            s = s.translate(FILTER)
            result += '%04X   %-*s   %s\n' % (N, length * 3, hexa, s)  # ruff: ignore[printf-string-formatting]
            N += length
        print(result)

    def get_pdbrecords(self) -> list[list[int]]:
        pdbrecords: list[list[int]] = []
        for i in range(self.nrecs):
            offset, a1, a2, a3, a4 = unpack('>LBBBB', self.data[78 + i * 8 : 78 + i * 8 + 8])
            flags, val = a1, a2 << 16 | a3 << 8 | a4
            pdbrecords.append([offset, flags, val])
        return pdbrecords

    def update_pdbrecords(self, updated_pdbrecords: list[int]) -> None:
        for i, pdbrecord in enumerate(updated_pdbrecords):
            self.data[78 + i * 8 : 78 + i * 8 + 4] = pack('>L', pdbrecord)

        # Refresh local copy
        self.pdbrecords = self.get_pdbrecords()

    def dump_pdbrecords(self) -> None:
        # Diagnostic
        print('MetadataUpdater.dump_pdbrecords()')
        print(f"{'offset':>10} {'flags':>10} {'val':>10}")
        for i in range(len(self.pdbrecords)):
            pdbrecord = self.pdbrecords[i]
            print(f'{pdbrecord[0]:10X} {pdbrecord[1]:10X} {pdbrecord[2]:10X}')

    def record(self, n: int) -> StreamSlicer:
        if n >= self.nrecs:
            raise ValueError(f'non-existent record {n!r}')
        offoff = 78 + (8 * n)
        (start,) = unpack('>I', self.data[offoff + 0 : offoff + 4])
        stop = None
        if n < (self.nrecs - 1):
            (stop,) = unpack('>I', self.data[offoff + 8 : offoff + 12])
        return StreamSlicer(self.stream, start, stop)

    def update(self, mi: Metadata, asin: str | None = None, apply_null: bool = False, null_fields: Collection[str] = ()) -> None:
        mi.title = normalize(mi.title)
        remove_null = null_remover(apply_null, null_fields)

        def update_exth_record(rec: tuple[int, bytes]) -> None:
            recs.append(rec)
            self.original_exth_records.pop(rec[0], None)

        def remove_exth_record(code: int) -> None:
            self.original_exth_records.pop(code, None)

        if self.type != b'BOOKMOBI':
            raise MobiError(f"Setting metadata only supported for MOBI files of type 'BOOK'.\n\tThis is a {self.type[0:4]!r} file of type {self.type[4:8]!r}")

        recs: list[tuple[int, bytes]] = []
        added_501 = False
        try:
            from calibre.ebooks.conversion.config import load_defaults

            prefs = load_defaults('mobi_output')
            pas = prefs.get('prefer_author_sort', False)
            kindle_pdoc = prefs.get('personal_doc', None)
            share_not_sync = prefs.get('share_not_sync', False)
        except Exception:
            pas = False
            kindle_pdoc = None
            share_not_sync = False
        if mi.author_sort and pas:
            # We want an EXTH field per author...
            authors = mi.author_sort.split(' & ')
            for author in authors:
                update_exth_record((100, normalize(author).encode(self.codec, 'replace')))
        elif mi.authors:
            authors = mi.authors
            for author in authors:
                update_exth_record((100, normalize(author).encode(self.codec, 'replace')))
        if mi.publisher:
            update_exth_record((101, normalize(mi.publisher).encode(self.codec, 'replace')))
        elif remove_null('publisher'):
            remove_exth_record(101)
        comments = mi.comments or ''
        # Strip user annotations, comments that are only annotations are null
        for marker in ('<div class="user_annotations">', '<hr class="annotations_divider" />'):
            if (offset := comments.find(marker)) >= 0:
                comments = comments[:offset]
        if comments.strip():
            update_exth_record((103, normalize(comments).encode(self.codec, 'replace')))
        elif remove_null('comments'):
            remove_exth_record(103)
        # Invalid ISBNs are treated as null as they would be ignored when reading
        isbn = None if mi.is_null('isbn') else check_isbn(mi.isbn)
        if isbn:
            update_exth_record((104, isbn.encode(self.codec, 'replace')))
        elif remove_null('isbn'):
            remove_exth_record(104)
        if mi.tags:
            # FIXME: Keep a single subject per EXTH field?
            subjects = '; '.join(mi.tags)
            update_exth_record((105, normalize(subjects).encode(self.codec, 'replace')))
        elif remove_null('tags'):
            remove_exth_record(105)
        # * matches all books, including those without tags
        if kindle_pdoc and (kindle_pdoc == '*' or kindle_pdoc in (mi.tags or ())):
            added_501 = True
            update_exth_record((501, b'PDOC'))

        if mi.pubdate:
            update_exth_record((106, str(mi.pubdate).encode(self.codec, 'replace')))
        elif mi.timestamp:
            update_exth_record((106, str(mi.timestamp).encode(self.codec, 'replace')))
        elif self.timestamp:
            update_exth_record((106, self.timestamp))
        else:
            update_exth_record((106, nowf().isoformat().encode(self.codec, 'replace')))
        if self.cover_record is not None:
            update_exth_record((201, pack('>I', self.cover_rindex)))
            update_exth_record((203, pack('>I', 0)))
        if self.thumbnail_record is not None:
            update_exth_record((202, pack('>I', self.thumbnail_rindex)))
        # Add a 113 record if not present to allow Amazon syncing
        if 113 not in self.original_exth_records and set(self.original_exth_records.get(501, ())) == {b'EBOK'} and not added_501 and not share_not_sync:
            from uuid import uuid4

            update_exth_record((113, str(uuid4()).encode(self.codec)))

        if asin is not None:
            # Replace the sync record and cdetype added above, there must be
            # only one of each
            recs[:] = [r for r in recs if r[0] not in (113, 501)]
            update_exth_record((113, asin.encode(self.codec)))
            update_exth_record((501, b'EBOK'))
            update_exth_record((504, asin.encode(self.codec)))

        # Add a 112 record with actual UUID
        if getattr(mi, 'uuid', None):
            update_exth_record((112, (f'calibre:{mi.uuid}').encode(self.codec, 'replace')))
        if 503 in self.original_exth_records:
            update_exth_record((503, mi.title.encode(self.codec, 'replace')))

        # Update book producer
        if mi.book_producer:
            update_exth_record((108, mi.book_producer.encode(self.codec, 'replace')))

        # Set langcode in EXTH header, unrecognized languages are treated as
        # null so that the EXTH header and the locale do not disagree
        lang = None if mi.is_null('language') else canonicalize_lang(mi.language)
        if lang:
            lang = lang_as_iso639_1(lang) or lang
            update_exth_record((524, lang.encode(self.codec, 'replace')))
        elif remove_null('languages'):
            remove_exth_record(524)

        # Include remaining original EXTH fields
        for id in sorted(self.original_exth_records):
            recs.extend((id, content) for content in self.original_exth_records[id])
        recs = sorted(recs, key=lambda x: (x[0], x[0]))

        exth_buf = io.BytesIO()
        for code, data in recs:
            exth_buf.write(pack('>II', code, len(data) + 8))
            exth_buf.write(data)
        exth_body = exth_buf.getvalue()
        trail = len(exth_body) % 4
        pad = b'\0' * (4 - trail)  # Always pad w/ at least 1 byte
        exth = b''.join([b'EXTH', pack('>II', len(exth_body) + 12, len(recs)), exth_body, pad])

        if getattr(self, 'exth', None) is None:
            raise MobiError('No existing EXTH record. Cannot update metadata.')

        if lang:
            self.record0[92:96] = iana2mobi(mi.language)
        elif remove_null('languages'):
            # The language is read from the locale when there is no 524 record
            self.record0[92:96] = iana2mobi(None)
        self.create_exth(exth=exth, new_title=mi.title)

        # Fetch updated timestamp, cover_record, thumbnail_record
        self.fetchEXTHFields()

        if mi.cover_data[1] or mi.cover:
            try:
                data = mi.cover_data[1]
                if not data:
                    assert mi.cover is not None  # failures are ignored below
                    with open(mi.cover, 'rb') as f:
                        data = f.read()
            except Exception:
                pass
            else:
                if is_image(self.cover_record):
                    assert self.cover_record is not None
                    size = len(self.cover_record)
                    cover = rescale_image(data, size)
                    if len(cover) <= size:
                        cover += b'\0' * (size - len(cover))
                        self.cover_record[:] = cover
                if is_image(self.thumbnail_record):
                    assert self.thumbnail_record is not None
                    size = len(self.thumbnail_record)
                    thumbnail = rescale_image(data, size, dimen=MAX_THUMB_DIMEN)
                    if len(thumbnail) <= size:
                        thumbnail += b'\0' * (size - len(thumbnail))
                        self.thumbnail_record[:] = thumbnail
                return


def set_metadata(stream: IO[bytes], mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> None:
    mu = MetadataUpdater(stream)
    mu.update(mi, apply_null=apply_null, null_fields=null_fields)


def get_metadata(stream: IO[bytes]) -> Metadata:
    from calibre import CurrentDir
    from calibre.ebooks.metadata import MetaInformation
    from calibre.ebooks.mobi.reader.headers import MetadataHeader
    from calibre.ebooks.mobi.reader.mobi6 import MobiReader
    from calibre.ptempfile import TemporaryDirectory
    from calibre.utils.img import save_cover_data_to

    stream.seek(0)
    try:
        raw = stream.read(3)
    except Exception:
        raw = b''
    stream.seek(0)
    if raw == b'TPZ':
        from calibre.ebooks.metadata.topaz import get_metadata

        return get_metadata(stream)
    from calibre.utils.logging import Log

    log = Log()
    try:
        mi = MetaInformation(os.path.basename(stream.name), [_('Unknown')])
    except Exception:
        mi = MetaInformation(_('Unknown'), [_('Unknown')])
    mh = MetadataHeader(stream, log)
    if mh.title and mh.title != _('Unknown'):
        assert isinstance(mh.title, str)  # decoded in BookHeader.__init__()
        mi.title = mh.title

    if mh.exth is not None:
        if mh.exth.mi is not None:
            mi = mh.exth.mi
    else:
        size = 1024**3
        if hasattr(stream, 'seek') and hasattr(stream, 'tell'):
            pos = stream.tell()
            stream.seek(0, 2)
            size = stream.tell()
            stream.seek(pos)
        if size < 4 * 1024 * 1024:
            with TemporaryDirectory('_mobi_meta_reader') as tdir:
                with CurrentDir(tdir):
                    mr = MobiReader(stream, log)
                    parse_cache = {}
                    mr.extract_content(tdir, parse_cache)
                    if mr.embedded_mi is not None:
                        mi = mr.embedded_mi
    if hasattr(mh.exth, 'cover_offset'):
        cover_index = mh.first_image_index + mh.exth.cover_offset
        data = mh.section_data(int(cover_index))
    else:
        try:
            data = mh.section_data(mh.first_image_index)
        except Exception:
            data = b''
    if data and what(None, data) in {'jpg', 'jpeg', 'gif', 'png', 'bmp', 'webp'}:
        try:
            mi.cover_data = ('jpg', save_cover_data_to(data))
        except Exception:
            log.exception('Failed to read MOBI cover')
    return mi


def find_tests() -> unittest.TestSuite:
    import unittest
    from io import BytesIO
    from unittest.mock import patch

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.oeb.polish.create import create_book
    from calibre.ptempfile import TemporaryDirectory

    class Test(unittest.TestCase):
        @classmethod
        def setUpClass(cls) -> None:
            mi = Metadata('Old title', ['A B'])
            mi.tags = ['Alpha', 'Beta']
            mi.publisher = 'Old publisher'
            mi.comments = 'Old comments'
            mi.languages = ['fra']
            mi.isbn = '9780261102217'
            with TemporaryDirectory() as tdir:
                path = os.path.join(tdir, 'test.azw3')
                create_book(mi, path, fmt='azw3')
                with open(path, 'rb') as f:
                    cls.raw = f.read()

        def setUp(self) -> None:
            # Do not depend on the saved MOBI Output settings of the user
            patcher = patch('calibre.ebooks.conversion.config.load_defaults', return_value={})
            patcher.start()
            self.addCleanup(patcher.stop)

        def roundtrip(self, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> Metadata:
            stream = BytesIO(self.raw)
            set_metadata(stream, mi, apply_null=apply_null, null_fields=null_fields)
            return get_metadata(stream)

        def test_mobi_metadata_keeps_repeated_records(self) -> None:
            # There is one EXTH record per subject, all of them must be kept
            self.assertEqual(get_metadata(BytesIO(self.raw)).tags, ['Alpha', 'Beta'])
            o = self.roundtrip(Metadata('New title', ['A B']))
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, ['Alpha', 'Beta'])

        def test_mobi_metadata_empty_subjects(self) -> None:
            # Empty entries in a subject record must not become tags
            from calibre.ebooks.mobi.reader.headers import EXTHHeader

            subjects = b'Alpha; ;Beta;'
            exth = b'EXTH' + pack('>LLLL', len(subjects) + 20, 1, 105, len(subjects) + 8) + subjects
            self.assertEqual(EXTHHeader(exth, 'utf-8', 'Title').mi.tags, ['Alpha', 'Beta'])

        def test_mobi_metadata_clear(self) -> None:
            mi = Metadata('New title', ['A B'])
            # Null fields keep the values in the book without apply_null
            o = self.roundtrip(mi)
            self.assertEqual(o.tags, ['Alpha', 'Beta'])
            self.assertEqual(o.publisher, 'Old publisher')
            self.assertEqual(o.comments, 'Old comments')
            self.assertEqual(o.languages, ['fra'])
            # and are removed with apply_null, including the language in the
            # locale of the MOBI header
            o = self.roundtrip(mi, apply_null=True)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, [])
            self.assertIsNone(o.publisher)
            self.assertIsNone(o.comments)
            self.assertEqual(o.languages, [])
            self.assertIsNone(o.isbn)
            # The ASIN is kept as Kindles need it
            self.assertEqual(o.get_identifiers().keys(), {'mobi-asin'})
            # Fields that are not null are written
            mi.tags, mi.publisher, mi.comments, mi.languages = ['Gamma'], 'New publisher', 'New comments', ['deu']
            mi.isbn = '978-0-306-40615-7'
            o = self.roundtrip(mi, apply_null=True)
            self.assertEqual(o.tags, ['Gamma'])
            self.assertEqual(o.publisher, 'New publisher')
            self.assertEqual(o.comments, 'New comments')
            self.assertEqual(o.languages, ['deu'])
            self.assertEqual(o.isbn, '9780306406157')
            # Invalid ISBNs are treated as null, like when reading
            mi.isbn = '1234'
            self.assertEqual(self.roundtrip(mi).isbn, '9780261102217')
            self.assertIsNone(self.roundtrip(mi, apply_null=True).isbn)

        def test_mobi_metadata_clear_fields(self) -> None:
            # Only the null fields in null_fields are removed
            o = self.roundtrip(Metadata('New title', ['A B']), null_fields=('tags', 'publisher', 'isbn', 'languages'))
            self.assertEqual((o.tags, o.publisher, o.isbn, o.languages), ([], None, None, []))
            self.assertEqual(o.comments, 'Old comments')

        def test_mobi_metadata_null_edge_cases(self) -> None:
            mi = Metadata('New title', ['A B'])
            # Comments that are only user annotations are null
            mi.comments = '<div class="user_annotations">Note</div>'
            self.assertEqual(self.roundtrip(mi).comments, 'Old comments')
            self.assertIsNone(self.roundtrip(mi, apply_null=True).comments)
            self.assertEqual(mi.comments, '<div class="user_annotations">Note</div>')
            # Unrecognized languages are null in both the EXTH header and the locale
            mi.languages = ['xx-garbage']
            self.assertEqual(self.roundtrip(mi).languages, ['fra'])
            self.assertEqual(self.roundtrip(mi, apply_null=True).languages, [])

        def test_mobi_metadata_personal_doc(self) -> None:
            def cdetype(mi: Metadata, personal_doc: str) -> list[bytes]:
                stream = BytesIO(self.raw)
                with patch('calibre.ebooks.conversion.config.load_defaults', return_value={'personal_doc': personal_doc}):
                    set_metadata(stream, mi)
                return MetadataUpdater(stream).original_exth_records[501]

            mi = Metadata('Title', ['A B'])
            self.assertEqual(cdetype(mi, '[PDOC]'), [b'EBOK'])
            self.assertEqual(cdetype(mi, '*'), [b'PDOC'])
            mi.tags = ['[PDOC]']
            self.assertEqual(cdetype(mi, '[PDOC]'), [b'PDOC'])
            # The ASIN replaces the cdetype rather than adding a second one
            stream = BytesIO(self.raw)
            with patch('calibre.ebooks.conversion.config.load_defaults', return_value={'personal_doc': '*'}):
                MetadataUpdater(stream).update(mi, asin='B000000000')
            records = MetadataUpdater(stream).original_exth_records
            self.assertEqual(records[501], [b'EBOK'])
            self.assertEqual(records[113], [b'B000000000'])

        def test_mobi_metadata_sync_record(self) -> None:
            # The sync record is added even with repeated EBOK cdetype records
            mu = MetadataUpdater(BytesIO(self.raw))
            mu.original_exth_records.pop(113, None)
            mu.original_exth_records[501] = [b'EBOK', b'EBOK']
            with patch('calibre.ebooks.conversion.config.load_defaults', return_value={}):
                mu.update(Metadata('Title', ['A B']))
            self.assertIn(113, mu.original_exth_records)

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
