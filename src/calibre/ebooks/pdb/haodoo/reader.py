# License: GPLv3 Copyright: 2012, Kan-Ru Chen <kanru@kanru.info>

"""
Read content from Haodoo.net pdb file.
"""

import os
import struct
from typing import IO, TYPE_CHECKING, cast

from calibre import prepare_string_for_xml
from calibre.ebooks.metadata import MetaInformation
from calibre.ebooks.pdb.formatreader import FormatReader
from calibre.ebooks.txt.processor import HTML_TEMPLATE, opf_writer

if TYPE_CHECKING:
    import io
    import unittest
    from optparse import Values

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.ebooks.pdb.header import PdbHeaderReader
    from calibre.utils.logging import Log

BPDB_IDENT = 'BOOKMTIT'
UPDB_IDENT = 'BOOKMTIU'

punct_table = {
    '︵': '（',
    '︶': '）',
    '︷': '｛',
    '︸': '｝',
    '︹': '〔',
    '︺': '〕',
    '︻': '【',
    '︼': '】',
    '︗': '〖',
    '︘': '〗',
    '﹇': '［］',
    '﹈': '［］',
    '︽': '《',
    '︾': '》',
    '︿': '〈',
    '﹀': '〉',
    '﹁': '「',
    '﹂': '」',
    '﹃': '『',
    '﹄': '』',
    '｜': '—',
    '︙': '…',
    'ⸯ': '～',
    '│': '…',
    '￤': '…',
    '　': '  ',
}


def fix_punct(line: str) -> str:
    for key, value in punct_table.items():
        line = line.replace(key, value)
    return line


class LegacyHeaderRecord:
    def __init__(self, raw: bytes) -> None:
        fields = raw.lstrip().replace(b'\x1b\x1b\x1b', b'\x1b').split(b'\x1b')
        self.title = fix_punct(fields[0].decode('cp950', 'replace'))
        self.num_records = int(fields[1])
        self.chapter_titles = [fix_punct(x.decode('cp950', 'replace').rstrip('\x00')) for x in fields[2:]]


class UnicodeHeaderRecord:
    def __init__(self, raw: bytes) -> None:
        fields = raw.lstrip().replace(b'\x1b\x00\x1b\x00\x1b\x00', b'\x1b\x00').split(b'\x1b\x00')
        self.title = fix_punct(fields[0].decode('utf_16_le', 'ignore'))
        self.num_records = int(fields[1])
        self.chapter_titles = [fix_punct(x.decode('utf_16_le', 'replace').rstrip('\x00')) for x in fields[2].split(b'\r\x00\n\x00')]


class Reader(FormatReader):
    def __init__(self, header: PdbHeaderReader, stream: IO[bytes], log: Log | None, options: Values | None) -> None:
        self.stream = stream
        # log is None only when constructed by metadata/haodoo.py, which never calls extract_content()
        self.log = cast('Log', log)

        self.sections = []
        for i in range(header.num_sections):
            self.sections.append(header.section_data(i))

        if header.ident == BPDB_IDENT:
            self.header_record = LegacyHeaderRecord(self.section_data(0))
            self.encoding = 'cp950'
        else:
            self.header_record = UnicodeHeaderRecord(self.section_data(0))
            self.encoding = 'utf_16_le'

    def author(self) -> str:
        self.stream.seek(35)
        version = struct.unpack('>b', self.stream.read(1))[0]
        if version == 2:
            self.stream.seek(0)
            author = self.stream.read(35).rstrip(b'\x00').decode(self.encoding, 'replace')
            return author
        else:
            return 'Unknown'

    def get_metadata(self) -> Metadata:
        mi = MetaInformation(self.header_record.title, [self.author()])
        mi.language = 'zh-tw'

        return mi

    def section_data(self, number: int) -> bytes:
        return self.sections[number]

    def decompress_text(self, number: int) -> str:
        return self.section_data(number).decode(self.encoding, 'replace').rstrip('\x00')

    def extract_content(self, output_dir: str) -> str:
        txt = ''

        self.log.info('Decompressing text...')
        for i in range(1, self.header_record.num_records + 1):
            self.log.debug(f'\tDecompressing text section {i}')
            title = self.header_record.chapter_titles[i - 1]
            lines = []
            title_added = False
            for line in self.decompress_text(i).splitlines():
                line = fix_punct(line)
                line = line.strip()
                if not title_added and title in line:
                    line = '<h1 class="chapter">' + prepare_string_for_xml(line) + '</h1>\n'
                    title_added = True
                else:
                    line = prepare_string_for_xml(line)
                lines.append(f'<p>{line}</p>')
            if not title_added:
                lines.insert(0, '<h1 class="chapter">' + prepare_string_for_xml(title) + '</h1>\n')
            txt += '\n'.join(lines)

        self.log.info('Converting text to OEB...')
        html = HTML_TEMPLATE % (prepare_string_for_xml(self.header_record.title), txt)
        with open(os.path.join(output_dir, 'index.html'), 'wb') as index:
            index.write(html.encode('utf-8'))

        mi = self.get_metadata()
        manifest = [('index.html', None)]
        spine = ['index.html']
        opf_writer(output_dir, 'metadata.opf', manifest, spine, mi)

        return os.path.join(output_dir, 'metadata.opf')


def find_tests() -> unittest.TestSuite:
    import io
    import unittest
    from tempfile import TemporaryDirectory

    from calibre.ebooks.pdb.header import PdbHeaderBuilder, PdbHeaderReader
    from calibre.utils.logging import DevNull
    from calibre.utils.xml_parse import safe_xml_fromstring

    def make_pdb(ident: str, records: list[bytes]) -> io.BytesIO:
        ans = io.BytesIO()
        PdbHeaderBuilder(ident, 'Book').build_header([len(r) for r in records], ans)
        ans.write(b''.join(records))
        return ans

    def unicode_pdb(title: str, chapters: list[tuple[str, str]]) -> io.BytesIO:
        esc = '\x1b\x1b\x1b'.encode('utf_16_le')
        header = b' ' * 8 + title.encode('utf_16_le') + esc + str(len(chapters)).encode() + esc
        header += '\r\n'.join(t for t, _ in chapters).encode('utf_16_le')
        return make_pdb(UPDB_IDENT, [header] + [text.encode('utf_16_le') for _, text in chapters])

    def legacy_pdb(title: str, chapters: list[tuple[str, str]]) -> io.BytesIO:
        header = b' ' * 8 + title.encode('cp950') + b'\x1b\x1b\x1b' + str(len(chapters)).encode() + b'\x1b\x1b\x1b'
        header += b'\x1b'.join(t.encode('cp950') for t, _ in chapters)
        return make_pdb(BPDB_IDENT, [header] + [text.encode('cp950') for _, text in chapters])

    class HaodooReaderTest(unittest.TestCase):
        def test_titles_are_escaped(self) -> None:
            title = 'Tom & Jerry: <A<B>'
            chapters = [
                ('Chapter 1: A<B & C', 'Chapter 1: A<B & C\r\nSome text & more <text>\r\n'),
                ('Chapter 2: <i>', 'Other text\r\n'),
            ]
            for make in (unicode_pdb, legacy_pdb):
                stream = make(title, chapters)
                reader = Reader(PdbHeaderReader(stream), stream, DevNull(), None)
                self.assertEqual(reader.get_metadata().title, title)
                with TemporaryDirectory() as tdir:
                    reader.extract_content(tdir)
                    with open(os.path.join(tdir, 'index.html'), 'rb') as f:
                        root = safe_xml_fromstring(f.read())
                self.assertEqual(root.findtext('head/title'), title + ' ')
                self.assertEqual([h.text for h in root.iter('h1')], [t for t, _ in chapters])
                self.assertIn('Some text & more <text>', [p.text for p in root.iter('p')])

    return unittest.defaultTestLoader.loadTestsFromTestCase(HaodooReaderTest)
