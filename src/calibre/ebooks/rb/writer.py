# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

import io
import struct
from compression import zlib
from typing import IO, TYPE_CHECKING

from PIL import Image

from calibre.constants import __appname__, __version__
from calibre.ebooks.rb import HEADER, unique_name
from calibre.ebooks.rb.rbml import RBMLizer

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.ebooks.oeb.base import Metadata as OEBMetadata
    from calibre.utils.logging import Log

TEXT_RECORD_SIZE = 4096


class TocItem:
    def __init__(self, name: bytes, size: int, flags: int) -> None:
        self.name = name
        self.size = size
        self.flags = flags


class RBWriter:
    def __init__(self, opts: Values, log: Log) -> None:
        self.opts = opts
        self.log = log
        self.name_map: dict[str, str] = {}

    def write_content(self, oeb_book: OEBBook, out_stream: IO[bytes], metadata: OEBMetadata | None = None) -> None:
        info = [('info.info', self._info_section(metadata).encode('utf-8'))]
        images = self._images(oeb_book.manifest)
        text_size, chunks = self._text(oeb_book)
        chunck_sizes = [len(x) for x in chunks]
        text = [('index.html', chunks)]
        hidx = [('index.hidx', ' ')]

        toc_items = []
        page_count = 0
        for name, data in info + text + hidx + images:
            page_count += 1
            size = len(data)
            if (name, data) in text:
                flags = 8
                size = 0
                for c in chunck_sizes:
                    size += c
                size += 8 + (len(chunck_sizes) * 4)
            elif (name, data) in info:
                flags = 2
            else:
                flags = 0
            # The name field is 32 bytes, so pad/truncate after encoding
            toc_items.append(TocItem(name.encode('utf-8')[:32].ljust(32, b'\x00'), size, flags))

        self.log.debug('Writing file header...')
        out_stream.write(HEADER)
        out_stream.write(struct.pack('<I', 0))
        out_stream.write(struct.pack('<IH', 0, 0))
        out_stream.write(struct.pack('<I', 0x128))
        out_stream.write(struct.pack('<I', 0))
        for i in range(0x20, 0x128, 4):
            out_stream.write(struct.pack('<I', 0))
        out_stream.write(struct.pack('<I', page_count))
        offset = out_stream.tell() + (len(toc_items) * 44)
        for item in toc_items:
            out_stream.write(item.name)
            out_stream.write(struct.pack('<I', item.size))
            out_stream.write(struct.pack('<I', offset))
            out_stream.write(struct.pack('<I', item.flags))
            offset += item.size

        out_stream.write(info[0][1])

        self.log.debug('Writing compressed RB HTHML...')
        # Compressed text with proper heading
        out_stream.write(struct.pack('<I', len(text[0][1])))
        out_stream.write(struct.pack('<I', text_size))
        for size in chunck_sizes:
            out_stream.write(struct.pack('<I', size))
        for chunk in text[0][1]:
            out_stream.write(chunk)

        self.log.debug('Writing images...')
        for item in hidx + images:
            w = item[1]
            if not isinstance(w, bytes):
                w = w.encode('utf-8')
            out_stream.write(w)

        total_size = out_stream.tell()
        out_stream.seek(0x1C)
        out_stream.write(struct.pack('<I', total_size))

    def _text(self, oeb_book: OEBBook) -> tuple[int, list[bytes]]:
        rbmlizer = RBMLizer(self.log, name_map=self.name_map)
        text = rbmlizer.extract_content(oeb_book, self.opts).encode('cp1252', 'xmlcharrefreplace')
        size = len(text)

        pages = []
        for i in range((len(text) + TEXT_RECORD_SIZE - 1) // TEXT_RECORD_SIZE):
            zobj = zlib.compressobj(9, zlib.DEFLATED, 13, 8, 0)
            pages.append(zobj.compress(text[i * TEXT_RECORD_SIZE : (i * TEXT_RECORD_SIZE) + TEXT_RECORD_SIZE]) + zobj.flush())

        return size, pages

    def _images(self, manifest: Manifest) -> list[tuple[str, bytes]]:
        from calibre.ebooks.oeb.base import OEB_RASTER_IMAGES

        images = []
        used_names = []

        for item in manifest:
            if item.media_type in OEB_RASTER_IMAGES:
                try:
                    data = b''

                    idata = item.data
                    assert isinstance(idata, bytes)  # raster images are unparsed bytes, errors are handled below
                    im = Image.open(io.BytesIO(idata)).convert('L')
                    data = io.BytesIO()
                    im.save(data, 'PNG')
                    data = data.getvalue()

                    name = f'{len(used_names)}.png'
                    name = unique_name(name, used_names)
                    used_names.append(name)
                    self.name_map[item.href] = name

                    images.append((name, data))
                except Exception as e:
                    self.log.error(f'Error: Could not include file {item.href} because {e}.')

        return images

    def _info_section(self, metadata: OEBMetadata | None) -> str:
        def single_line(val: str) -> str:
            # The info section is one KEY=VALUE per line, so line breaks in
            # values would truncate them and could inject spurious keys
            return ' '.join(val.splitlines())

        text = 'TYPE=2\n'
        if metadata:
            if len(metadata.title) >= 1:
                text += f'TITLE={single_line(metadata.title[0].value)}\n'
            if len(metadata.creator) >= 1:
                from calibre.ebooks.metadata import authors_to_string

                text += f'AUTHOR={single_line(authors_to_string([x.value for x in metadata.creator]))}\n'
        text += f'GENERATOR={__appname__} - {__version__}\n'
        text += 'PARSE=1\n'
        text += 'OUTPUT=1\n'
        text += 'BODY=index.html\n'

        return text


def find_tests() -> unittest.TestSuite:
    import unittest
    from pathlib import Path
    from tempfile import TemporaryDirectory
    from types import SimpleNamespace
    from typing import cast

    from calibre.customize.ui import output_profiles
    from calibre.ebooks.metadata.rb import get_metadata
    from calibre.ebooks.oeb.base import XHTML_MIME, XHTML_NS, OEBBook
    from calibre.ebooks.rb.reader import Reader
    from calibre.utils.logging import DevNull

    def write_rb(title: str = 'Title', author: str = 'Author', body: str = '<p>Hello world</p>') -> io.BytesIO:
        oeb = OEBBook(DevNull())
        oeb.metadata.add('title', title)
        oeb.metadata.add('creator', author)
        html = f'<html xmlns="{XHTML_NS}"><head><title>t</title></head><body>{body}</body></html>'
        oeb.spine.add(oeb.manifest.add('i0', 'index.html', XHTML_MIME, data=html))
        profile = next(x for x in output_profiles() if x.short_name == 'default')
        opts = SimpleNamespace(inline_toc=False, change_justification='original', output_profile=profile)
        stream = io.BytesIO()
        RBWriter(cast('Values', opts), DevNull()).write_content(oeb, stream, oeb.metadata)
        return stream

    class RBOutputTest(unittest.TestCase):
        def test_rb_non_ascii_metadata(self) -> None:
            # The info section is written as UTF-8, its recorded size must be
            # in bytes for the following sections to be found
            stream = write_rb('Café = Crème', 'Zoë Ünder')
            mi = get_metadata(stream)
            self.assertEqual(mi.title, 'Café = Crème')
            self.assertEqual(mi.authors, ['Zoë Ünder'])
            reader = Reader(stream, DevNull())
            self.assertEqual([x.name for x in reader.toc], [b'info.info', b'index.html', b'index.hidx'])
            with TemporaryDirectory() as tdir:
                reader.extract_content(tdir)
                self.assertIn('Hello world', (Path(tdir) / 'index.html').read_text(encoding='utf-8'))

        def test_rb_multiline_metadata(self) -> None:
            # Line breaks in values must not split the KEY=VALUE lines
            mi = get_metadata(write_rb('Foo\nBODY=evil.html', 'A\r\nB'))
            self.assertEqual(mi.title, 'Foo BODY=evil.html')
            self.assertEqual(mi.authors, ['A B'])

        def test_rb_text_after_comments_and_hidden_elements(self) -> None:
            body = '<p>a<!-- c --> 1 &lt; 2 &amp; b</p><p>c<span style="display:none">h</span> 3 &lt; 4 &amp; d</p>'
            reader = Reader(write_rb(body=body), DevNull())
            with TemporaryDirectory() as tdir:
                reader.extract_content(tdir)
                html = (Path(tdir) / 'index.html').read_text(encoding='utf-8')
            self.assertIn('<P>a 1 &lt; 2 &amp; b</P><P>c 3 &lt; 4 &amp; d</P>', html)

    return unittest.defaultTestLoader.loadTestsFromTestCase(RBOutputTest)
