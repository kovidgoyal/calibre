#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Pure Python reader for the CHM (ITSF) container format. LZX decompression is
done by the lzx extension that is also used for LIT files.

See https://www.nongnu.org/chmspec/latest/ for a description of the format.
"""

import posixpath
import struct
from collections import OrderedDict
from typing import IO, NamedTuple, Self

from calibre_extensions import lzx

UNCOMPRESSED, COMPRESSED = 0, 1
RESET_TABLE = b'::DataSpace/Storage/MSCompressed/Transform/{7FC28940-9D31-11D0-9B27-00A0C91E9C7C}/InstanceData/ResetTable'
CONTROL_DATA = b'::DataSpace/Storage/MSCompressed/ControlData'
CONTENT = b'::DataSpace/Storage/MSCompressed/Content'
MAX_CACHED_BYTES = 16 * 1024 * 1024
LZX_FRAME_SIZE = 0x8000

ITSF = struct.Struct('<4siiiII16s16sQQQQ')
ITSP = struct.Struct('<4siiiIiiiiiIiI16s16s')
PMGL = struct.Struct('<4sIIii')
RESET_TABLE_HEADER = struct.Struct('<IIIIQQQ')
LZXC = struct.Struct('<I4sIIII')

# Map of the charset field of the default font in #SYSTEM to python codec names
CHARSETS = {
    0: 'iso8859_1',
    238: 'iso8859_2',
    178: 'iso8859_6',
    161: 'iso8859_7',
    177: 'iso8859_8',
    162: 'iso8859_9',
    222: 'iso8859_11',
    186: 'iso8859_13',
    204: 'cp1251',
    255: 'cp437',
    128: 'cp932',
    134: 'cp936',
    129: 'cp949',
    136: 'cp950',
}

# Map of Windows locale ids to python codec names
LCID_ENCODINGS = {
    lcid: enc
    for enc, lcids in {
        'iso8859_1': (
            0x403,
            0x406,
            0x407,
            0x409,
            0x40A,
            0x40B,
            0x40C,
            0x40F,
            0x410,
            0x413,
            0x414,
            0x416,
            0x41D,
            0x421,
            0x42D,
            0x436,
            0x438,
            0x43E,
            0x441,
            0x807,
            0x809,
            0x80A,
            0x80C,
            0x810,
            0x813,
            0x814,
            0x816,
            0x81D,
            0x83E,
            0xC07,
            0xC09,
            0xC0A,
            0xC0C,
            0x1007,
            0x1009,
            0x100A,
            0x100C,
            0x1407,
            0x1409,
            0x140A,
            0x140C,
            0x1809,
            0x180A,
            0x180C,
            0x1C09,
            0x1C0A,
            0x2009,
            0x200A,
            0x2409,
            0x240A,
            0x2809,
            0x280A,
            0x2C09,
            0x2C0A,
            0x3009,
            0x300A,
            0x3409,
            0x340A,
            0x380A,
            0x3C0A,
            0x400A,
            0x440A,
            0x480A,
            0x4C0A,
            0x500A,
        ),
        'iso8859_2': (0x405, 0x40E, 0x415, 0x418, 0x41A, 0x41B, 0x41C, 0x424, 0x81A),
        'iso8859_6': (
            0x401,
            0x420,
            0x429,
            0x801,
            0xC01,
            0x1001,
            0x1401,
            0x1801,
            0x1C01,
            0x2001,
            0x2401,
            0x2801,
            0x2C01,
            0x3001,
            0x3401,
            0x3801,
            0x3C01,
            0x4001,
        ),
        'iso8859_7': (0x408,),
        'iso8859_8': (0x40D,),
        'iso8859_9': (0x41F, 0x42C, 0x443),
        'iso8859_11': (0x41E,),
        'iso8859_13': (0x425, 0x426, 0x427),
        'cp1251': (0x402, 0x419, 0x422, 0x423, 0x42F, 0x43F, 0x444, 0x82C, 0x843, 0xC1A),
        'cp932': (0x411,),
        'cp936': (0x804, 0x1004),
        'cp949': (0x412,),
        'cp950': (0x404, 0xC04, 0x1404),
    }.items()
    for lcid in lcids
}


class CHMError(Exception):
    pass


class Entry(NamedTuple):
    path: bytes  # UTF-8 encoded path inside the CHM file
    space: int  # UNCOMPRESSED or COMPRESSED
    start: int  # offset into the section
    length: int


def read_encint(data: bytes, pos: int) -> tuple[int, int]:
    ans = 0
    while True:
        b = data[pos]
        pos += 1
        ans = (ans << 7) | (b & 0x7F)
        if b < 0x80:
            return ans, pos


def parse_pmgl_entries(data: bytes, pos: int, end: int) -> list[Entry]:
    ans: list[Entry] = []
    append = ans.append
    while pos < end:
        n, pos = read_encint(data, pos)
        path = data[pos : pos + n]
        pos += n
        space, pos = read_encint(data, pos)
        start, pos = read_encint(data, pos)
        length, pos = read_encint(data, pos)
        append(Entry(path, space, start, length))
    return ans


def null_terminated(data: bytes) -> bytes:
    return data.partition(b'\0')[0]


class CHMFile:
    """
    Read files from a CHM container. path_or_stream can be a path or a
    seekable binary file object. When passing a file object, it is not closed
    by close().
    """

    title: bytes = b''
    home: bytes = b'/'
    topics: bytes | None = None
    index: bytes | None = None
    default_font: bytes | None = None
    lcid: int | None = None

    def __init__(self, path_or_stream: str | IO[bytes]) -> None:
        if isinstance(path_or_stream, str):
            self.stream: IO[bytes] = open(path_or_stream, 'rb')  # ruff: ignore[open-file-without-context-manager] closed in close()
            self.owns_stream = True
            self.name = path_or_stream
        else:
            self.stream = path_or_stream
            self.owns_stream = False
            self.name = str(getattr(path_or_stream, 'name', '<stream>'))
        self.chunk_cache: OrderedDict[int, bytes] = OrderedDict()
        self.cached_bytes = 0
        try:
            self._read_headers()
            self._read_directory()
            self._init_compression()
            self._read_system_info()
        except Exception:
            self.close()
            raise

    def close(self) -> None:
        if self.owns_stream:
            self.stream.close()
        self.chunk_cache.clear()
        self.cached_bytes = 0

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _read_at(self, offset: int, length: int) -> bytes:
        self.stream.seek(offset)
        ans = self.stream.read(length)
        if len(ans) != length:
            raise CHMError(f'Truncated CHM file: could not read {length} bytes at offset {offset}')
        return ans

    def _read_headers(self) -> None:
        raw = self._read_at(0, ITSF.size + 8)
        (sig, version, header_len, _, _, self.lang_id, _, _, _, _, dir_offset, dir_len) = ITSF.unpack_from(raw)
        if sig != b'ITSF':
            raise CHMError('Not a CHM file, no ITSF signature found')
        if version == 2 and header_len >= ITSF.size:
            data_offset = dir_offset + dir_len
        elif version == 3 and header_len >= ITSF.size + 8:
            data_offset = struct.unpack_from('<Q', raw, ITSF.size)[0]
        else:
            raise CHMError(f'Unsupported CHM version: {version}')
        self.data_offset = data_offset
        raw = self._read_at(dir_offset, ITSP.size)
        sig, version, header_len, _, self.block_len, _, _, _, self.index_head = ITSP.unpack_from(raw)[:9]
        if sig != b'ITSP' or version != 1 or header_len != ITSP.size:
            raise CHMError('CHM file has an invalid directory header')
        if self.block_len <= PMGL.size:
            raise CHMError(f'CHM file has an invalid directory block size: {self.block_len}')
        self.dir_offset = dir_offset + header_len
        self.dir_len = dir_len - header_len

    def _read_directory(self) -> None:
        # Read all the listing (PMGL) chunks, following the linked list starting at index_head
        self.entries: list[Entry] = []
        self.entry_map: dict[bytes, Entry] = {}
        block_len = self.block_len
        num_blocks = self.dir_len // block_len
        directory = self._read_at(self.dir_offset, num_blocks * block_len)
        seen: set[int] = set()
        cur = self.index_head
        while cur != -1:
            if cur in seen or cur < 0 or cur >= num_blocks:
                raise CHMError(f'CHM file has an invalid directory chunk number: {cur}')
            seen.add(cur)
            pos = cur * block_len
            sig, free_space, _, _, next_block = PMGL.unpack_from(directory, pos)
            if sig != b'PMGL':
                raise CHMError(f'CHM file has an invalid directory chunk: {cur}')
            end = pos + block_len - free_space
            if end < pos + PMGL.size:
                raise CHMError(f'CHM file has an invalid free space value in directory chunk: {cur}')
            try:
                self.entries.extend(parse_pmgl_entries(directory, pos + PMGL.size, end))
            except IndexError:
                raise CHMError(f'CHM file has a truncated directory chunk: {cur}')
            cur = next_block
        for e in self.entries:
            # CHM path lookups are case insensitive (ASCII only)
            self.entry_map.setdefault(e.path.lower(), e)

    def _init_compression(self) -> None:
        self.compression_enabled = False
        rt, cn, cd = self.resolve(RESET_TABLE), self.resolve(CONTENT), self.resolve(CONTROL_DATA)
        if rt is None or cn is None or cd is None or COMPRESSED in (rt.space, cn.space, cd.space):
            return
        raw = self.read(rt)
        if len(raw) < RESET_TABLE_HEADER.size:
            return
        (version, block_count, _, table_offset, self.uncompressed_len, self.compressed_len, block_len) = RESET_TABLE_HEADER.unpack_from(raw)
        if version != 2 or block_len < 1 or block_count < 1:
            return
        table_end = table_offset + 8 * block_count
        if table_end > len(raw):
            return
        self.block_offsets = struct.unpack_from(f'<{block_count}Q', raw, table_offset)
        self.content_block_len = block_len
        raw = self.read(cd)
        if len(raw) < LZXC.size:
            return
        _, sig, version, reset_interval, window_size, windows_per_reset = LZXC.unpack_from(raw)
        if sig != b'LZXC':
            return
        if version == 2:
            reset_interval *= LZX_FRAME_SIZE
            window_size *= LZX_FRAME_SIZE
        if window_size < 2 or reset_interval == 0 or reset_interval % (window_size // 2) != 0:
            return
        window_bits = window_size.bit_length() - 1
        if (1 << window_bits) != window_size or not 15 <= window_bits <= 21:
            return
        self.window_bits = window_bits
        # The number of blocks between LZX resets. Note that the use of
        # windows_per_reset is from chmlib where it was found experimentally
        # to be needed to decompress some files.
        self.reset_block_count = max(1, reset_interval // (window_size // 2) * max(1, windows_per_reset))
        self.content_offset = self.data_offset + cn.start
        self.compression_enabled = True

    def _read_system_info(self) -> None:
        # See https://www.nongnu.org/chmspec/latest/Internal.html#SYSTEM
        if (system := self.resolve('/#SYSTEM')) is not None:
            data = self.read(system)
            pos = 4
            while pos + 4 <= len(data):
                code, length = struct.unpack_from('<HH', data, pos)
                pos += 4
                val = data[pos : pos + length]
                pos += length
                if code == 0:
                    self.topics = b'/' + null_terminated(val)
                elif code == 1:
                    self.index = b'/' + null_terminated(val)
                elif code == 2:
                    self.home = b'/' + null_terminated(val)
                elif code == 3:
                    self.title = null_terminated(val)
                elif code == 4 and len(val) >= 4:
                    self.lcid = struct.unpack_from('<I', val)[0] & 0xFFFF
                elif code == 6:
                    base = b'/' + null_terminated(val)
                    if not self.topics and self.resolve(base + b'.hhc') is not None:
                        self.topics = base + b'.hhc'
                    if not self.index and self.resolve(base + b'.hhk') is not None:
                        self.index = base + b'.hhk'
                elif code == 16:
                    self.default_font = null_terminated(val)
        self._read_windows_info()
        if not self.lcid:
            self.lcid = self.lang_id & 0xFFFF

    def _read_windows_info(self) -> None:
        # See https://www.nongnu.org/chmspec/latest/Internal.html#WINDOWS
        windows, strings = self.resolve('/#WINDOWS'), self.resolve('/#STRINGS')
        if windows is None or strings is None:
            return
        data = self.read(windows)
        if len(data) < 8:
            return
        num_entries, entry_size = struct.unpack_from('<II', data)
        if num_entries < 1 or entry_size < 0x6C or len(data) < 8 + 0x6C:
            return
        toc_index, idx_index, dft_index = struct.unpack_from('<III', data, 8 + 0x60)
        sdata = self.read(strings)

        def get_string(idx: int) -> bytes:
            if idx == 0xFFFFFFFF:
                idx = 0
            ans = null_terminated(sdata[idx:])
            return ans if ans.startswith(b'/') else b'/' + ans

        if not self.topics:
            self.topics = get_string(toc_index)
        if not self.index:
            self.index = get_string(idx_index)
        if dft_index not in (0, 0xFFFFFFFF):
            self.home = get_string(dft_index)

    @property
    def encoding_from_default_font(self) -> str | None:
        if self.default_font:
            vals = self.default_font.split(b',')
            if len(vals) > 2:
                try:
                    return CHARSETS.get(int(vals[2]))
                except ValueError:
                    pass
        return None

    @property
    def encoding_from_lcid(self) -> str | None:
        return LCID_ENCODINGS.get(self.lcid or 0)

    def resolve(self, path: str | bytes) -> Entry | None:
        """Return the entry for the specified path (case-insensitive) or None if no such entry exists."""
        if isinstance(path, str):
            path = path.encode('utf-8')
        if path.startswith(b'/'):
            path = posixpath.normpath(path)
            if path.startswith(b'//'):
                path = path[1:]
        return self.entry_map.get(path.lower())

    def read(self, entry: Entry, offset: int = 0, length: int = -1) -> bytes:
        """Return the contents of the specified entry"""
        offset = max(0, min(offset, entry.length))
        if length < 0 or offset + length > entry.length:
            length = entry.length - offset
        if length == 0:
            return b''
        if entry.space == UNCOMPRESSED:
            return self._read_at(self.data_offset + entry.start + offset, length)
        if entry.space != COMPRESSED:
            raise CHMError(f'{entry.path!r} is in an unknown section: {entry.space}')
        if not self.compression_enabled:
            raise CHMError(f'{entry.path!r} is compressed but the CHM file has no valid compression information')
        start = entry.start + offset
        end = start + length
        if end > self.uncompressed_len:
            raise CHMError(f'{entry.path!r} extends past the end of the compressed section')
        chunk_size = self.reset_block_count * self.content_block_len
        first, last = start // chunk_size, (end - 1) // chunk_size
        if first == last:
            pos = first * chunk_size
            return self._decompressed_chunk(first)[start - pos : end - pos]
        parts = []
        for chunk in range(first, last + 1):
            pos = chunk * chunk_size
            parts.append(self._decompressed_chunk(chunk)[max(0, start - pos) : end - pos])
        return b''.join(parts)

    def get(self, path: str | bytes) -> bytes:
        """Return the contents of the file at path, raises KeyError if not found"""
        if (e := self.resolve(path)) is None:
            raise KeyError(f'{path!r} not found in CHM file {self.name!r}')
        return self.read(e)

    def _decompressed_chunk(self, chunk: int) -> bytes:
        # A chunk is the data between two LZX reset points, which can be
        # decompressed independently
        if (ans := self.chunk_cache.get(chunk)) is not None:
            self.chunk_cache.move_to_end(chunk)
            return ans
        first_block = chunk * self.reset_block_count
        num_blocks = len(self.block_offsets)
        if first_block >= num_blocks:
            raise CHMError(f'Compressed block {first_block} out of range in CHM file {self.name!r}')
        end_block = first_block + self.reset_block_count
        cstart = self.block_offsets[first_block]
        cend = self.block_offsets[end_block] if end_block < num_blocks else self.compressed_len
        ustart = first_block * self.content_block_len
        ulen = min(self.reset_block_count * self.content_block_len, self.uncompressed_len - ustart)
        if cend < cstart or ulen <= 0:
            raise CHMError(f'Invalid reset table entries for compressed block {first_block} in CHM file {self.name!r}')
        cdata = self._read_at(self.content_offset + cstart, cend - cstart)
        try:
            ans = lzx.decompress(cdata, ulen, self.window_bits)
        except lzx.LZXError as err:
            raise CHMError(f'Failed to decompress block {first_block} in CHM file {self.name!r} with error: {err}') from err
        self.chunk_cache[chunk] = ans
        self.cached_bytes += len(ans)
        while self.cached_bytes > MAX_CACHED_BYTES and len(self.chunk_cache) > 1:
            self.cached_bytes -= len(self.chunk_cache.popitem(last=False)[1])
        return ans
