#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import io
import os
import struct
import unittest

from calibre.ebooks.chm.container import CONTENT, CONTROL_DATA, ITSF, ITSP, PMGL, RESET_TABLE, RESET_TABLE_HEADER, CHMError, CHMFile, Entry

BLOCK_SIZE = 0x8000


def encint(n: int) -> bytes:
    ans = [n & 0x7F]
    n >>= 7
    while n:
        ans.append(0x80 | (n & 0x7F))
        n >>= 7
    return bytes(reversed(ans))


def compress(content: bytes, reset_blocks: int) -> tuple[bytes, list[int]]:
    from calibre_extensions import lzx

    # Each reset interval is compressed independently, the reset table
    # contains the offset of the start of every block
    chunks, block_offsets, pos = [], [], 0
    chunk_size = reset_blocks * BLOCK_SIZE
    for i in range(0, len(content), chunk_size):
        cdata, rtable = lzx.Compressor(16, False).compress(content[i : i + chunk_size], flush=True)
        block_offsets.append(pos)
        block_offsets.extend(pos + comp_end for _, comp_end in rtable[:-1])
        chunks.append(cdata)
        pos += len(cdata)
    return b''.join(chunks), block_offsets


def build_chm(
    compressed: dict[bytes, bytes], uncompressed: dict[bytes, bytes], dirs: tuple[bytes, ...] = (), dir_block_len: int = 0x100, reset_blocks: int = 2
) -> bytes:
    entries: list[Entry] = [Entry(d, 0, 0, 0) for d in dirs]
    content, pos = [], 0
    for path, data in compressed.items():
        entries.append(Entry(path, 1, pos, len(data)))
        content.append(data)
        pos += len(data)
    ucontent = b''.join(content)
    cdata, block_offsets = compress(ucontent, reset_blocks)
    reset_table = RESET_TABLE_HEADER.pack(2, len(block_offsets), 8, RESET_TABLE_HEADER.size, len(ucontent), len(cdata), BLOCK_SIZE)
    reset_table += struct.pack(f'<{len(block_offsets)}Q', *block_offsets)
    control_data = struct.pack('<I4sIIIII', 6, b'LZXC', 2, reset_blocks, 2, 1, 0)
    section0, pos = [], 0
    for path, data in ({CONTENT: cdata, CONTROL_DATA: control_data, RESET_TABLE: reset_table} | uncompressed).items():
        entries.append(Entry(path, 0, pos, len(data)))
        section0.append(data)
        pos += len(data)

    # Build the directory listing chunks
    blocks: list[list[bytes]] = [[]]
    used = PMGL.size
    for e in sorted(entries, key=lambda e: e.path.lower()):
        raw = encint(len(e.path)) + e.path + encint(e.space) + encint(e.start) + encint(e.length)
        if used + len(raw) > dir_block_len:
            blocks.append([])
            used = PMGL.size
        blocks[-1].append(raw)
        used += len(raw)
    directory = []
    for i, items in enumerate(blocks):
        body = b''.join(items)
        free_space = dir_block_len - PMGL.size - len(body)
        next_block = -1 if i == len(blocks) - 1 else i + 1
        directory.append(PMGL.pack(b'PMGL', free_space, 0, i - 1, next_block) + body + b'\0' * free_space)
    uuid = b'\0' * 16
    itsp = ITSP.pack(b'ITSP', 1, ITSP.size, 10, dir_block_len, 2, 1, -1, 0, -1, len(blocks), -1, 0x409, uuid, uuid)
    dir_data = itsp + b''.join(directory)
    dir_offset = ITSF.size + 8
    data_offset = dir_offset + len(dir_data)
    itsf = ITSF.pack(b'ITSF', 3, ITSF.size + 8, 1, 0, 0x409, uuid, uuid, 0, 0, dir_offset, len(dir_data)) + struct.pack('<Q', data_offset)
    return itsf + dir_data + b''.join(section0)


def system_file(**entries: bytes) -> bytes:
    codes = {'topics': 0, 'home': 2, 'title': 3, 'lcid': 4, 'font': 16}
    ans = [struct.pack('<I', 3)]
    for name, val in entries.items():
        ans.append(struct.pack('<HH', codes[name], len(val)) + val)
    return b''.join(ans)


HOME = b'''<html><head><title>x</title></head><body>
<span class="author">Some Author</span><p>Hello <img src="images/pic.png"> world</p></body></html>'''
BIG = b''.join(b'line %d of a big file with value %d\n' % (i, i * i) for i in range(6000))


def sample_chm() -> bytes:
    return build_chm(
        {
            b'/index.html': HOME,
            b'/big.txt': BIG,
            b'/empty.txt': b'',
            b'/sub/Page.html': b'<html><body><p>page</p></body></html>',
            b'/#IDXHDR': b'special',
        },
        {
            b'/#SYSTEM': system_file(
                topics=b'toc.hhc\0',
                home=b'index.html\0',
                title='Заглавие'.encode('cp1251') + b'\0',
                font=b'Arial,8,204\0',
                lcid=struct.pack('<I', 0x419),
            ),
            b'/images/pic.png': b'\x89PNG not really',
            b'/toc.hhc': b'<html><body><ul><li><object type="text/sitemap"><param name="Name" value="Index"></object></ul></body></html>',
        },
        dirs=(b'/', b'/sub/', b'/images/'),
    )


class CHMTest(unittest.TestCase):
    def test_chm_container(self) -> None:
        raw = sample_chm()
        with CHMFile(io.BytesIO(raw)) as c:
            self.assertTrue(c.compression_enabled)
            self.assertGreater(len(c.block_offsets), 4)  # multiple reset intervals
            self.assertEqual(c.get('/index.html'), HOME)
            self.assertEqual(c.get('/INDEX.HTML'), HOME)
            self.assertEqual(c.get('/sub/../index.html'), HOME)
            self.assertEqual(c.get('/sub/page.html'), b'<html><body><p>page</p></body></html>')
            self.assertEqual(c.get('/images/pic.png'), b'\x89PNG not really')
            self.assertEqual(c.get('/empty.txt'), b'')
            self.assertEqual(c.get('/big.txt'), BIG)
            e = c.resolve('/big.txt')
            assert e is not None
            self.assertEqual(c.read(e, 60000, 10000), BIG[60000:70000])
            self.assertEqual(c.read(e, len(BIG) - 5), BIG[-5:])
            self.assertIsNone(c.resolve('/missing'))
            self.assertRaises(KeyError, c.get, '/missing')
            self.assertEqual(c.title, 'Заглавие'.encode('cp1251'))
            self.assertEqual(c.home, b'/index.html')
            self.assertEqual(c.topics, b'/toc.hhc')
            self.assertEqual(c.encoding_from_default_font, 'cp1251')
            self.assertEqual(c.lcid, 0x419)
            self.assertEqual(c.encoding_from_lcid, 'cp1251')
            # Directory entries are sorted case insensitively
            self.assertEqual([x.path for x in c.entries if x.path.startswith(b'/')][:3], [b'/', b'/#IDXHDR', b'/#SYSTEM'])

        self.assertRaises(CHMError, CHMFile, io.BytesIO(b'x' * 200))
        self.assertRaises(CHMError, CHMFile, io.BytesIO(raw[:200]))
        # Corrupt the compressed data
        self.assertNotIn(BIG[:20], raw)  # the data is actually compressed
        bad = bytearray(raw)
        with CHMFile(io.BytesIO(raw)) as c:
            content = c.resolve(CONTENT)
            assert content is not None
            pos = c.data_offset + content.start
        bad[pos : pos + 64] = b'\xff' * 64
        with CHMFile(io.BytesIO(bytes(bad))) as c:
            self.assertRaises(CHMError, c.get, '/index.html')

    def test_chm_reader(self) -> None:
        from calibre.ebooks.chm.metadata import get_metadata
        from calibre.ebooks.chm.reader import CHMReader
        from calibre.ptempfile import TemporaryDirectory
        from calibre.utils.logging import DevNull

        raw = sample_chm()
        mi = get_metadata(io.BytesIO(raw))
        self.assertEqual(mi.title, 'Заглавие')
        self.assertEqual(mi.authors, ['Some Author'])
        with TemporaryDirectory() as tdir, CHMReader(io.BytesIO(raw), DevNull()) as r:
            self.assertEqual(r.get_encoding(), 'cp1251')
            self.assertEqual(r.home, '/index.html')
            self.assertEqual(r.relpath_to_first_html_file(), 'index.html')
            expected = [b'/big.txt', b'/empty.txt', b'/images/pic.png', b'/index.html', b'/sub/Page.html', b'/toc.hhc']
            self.assertEqual(sorted(e.path for e in r.Contents()), expected)
            r.extract_content(tdir)
            self.assertEqual(r.hhc_path, 'toc.hhc')
            self.assertEqual(sorted(os.listdir(tdir)), ['big.txt', 'images', 'index.html', 'sub', 'toc.hhc'])
            with open(os.path.join(tdir, 'big.txt'), 'rb') as f:
                self.assertEqual(f.read(), BIG)
            with open(os.path.join(tdir, 'sub', 'Page.html'), 'rb') as f:
                self.assertIn(b'page', f.read())

    def test_chm_conversion_paths(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ptempfile import TemporaryDirectory
        from calibre.utils.logging import DevNull

        def text_after_conversion(topics: bytes, files: dict[bytes, bytes], home: bytes = b'./sub/start.html\0') -> str:
            system = system_file(topics=topics, home=home, title=b'Title\0', font=b'Arial,8,0\0', lcid=struct.pack('<I', 0x409))
            files[b'/sub/start.html'] = b'<html><body><p>start page</p></body></html>'
            with TemporaryDirectory() as tdir:
                src, dest = os.path.join(tdir, 'a.chm'), os.path.join(tdir, 'a.txt')
                with open(src, 'wb') as f:
                    f.write(build_chm(files, {b'/#SYSTEM': system}))
                Plumber(src, dest, DevNull()).run()
                with open(dest, encoding='utf-8') as f:
                    return f.read()

        # The HHC file is found using the path of the default topic
        names = (b'one', b'two')
        item = b'<li><object type="text/sitemap"><param name="Name" value="%b"><param name="Local" value="%b.html"></object></li>'
        files = {b'/sub/%b.html' % x: b'<html><body><p>page %b</p></body></html>' % x for x in names}
        files[b'/sub/start.hhc'] = b'<html><body><ul>%b</ul></body></html>' % b''.join(item % (x, x) for x in names)
        self.assertIn('page two', text_after_conversion(b'\0', files))
        # There is no usable HHC file, so the default topic is used
        self.assertIn('start page', text_after_conversion(b'toc.hhc\0', {b'/toc.hhc': b''}))
        # The default topic is relative to the top level folder, not to the folder of the missing HHC file
        for home in (b'sub/start.html\0', b'./sub/start.html\0'):
            self.assertIn('start page', text_after_conversion(b'\0', {}, home))
            self.assertIn('start page', text_after_conversion(b'./toc/book.hhc\0', {b'/toc/book.hhc': b''}, home))


def find_tests() -> unittest.TestSuite:
    return unittest.defaultTestLoader.loadTestsFromTestCase(CHMTest)


if __name__ == '__main__':
    unittest.TextTestRunner(verbosity=2).run(find_tests())
