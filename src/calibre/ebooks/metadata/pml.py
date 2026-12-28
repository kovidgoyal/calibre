# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Read meta information from TXT files
"""

import glob
import os
import re
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation
from calibre.ptempfile import TemporaryDirectory
from calibre.utils.cleantext import clean_xml_chars
from calibre.utils.localization import _
from calibre.utils.zipfile import ZipFile

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata


def decode_pml_code(match: re.Match[str]) -> str:
    if match['a'] is not None:
        # The number is a cp1252 byte value
        num = int(match['a'])
        return bytes((num,)).decode('cp1252', 'ignore') if num < 256 else ''
    if match['u'] is not None:
        return chr(int(match['u'], 16))
    return '\\'


def decode_value(raw: bytes) -> str:
    text = raw.strip().decode('cp1252', 'replace')
    text = re.sub(r'\\(?:a(?P<a>\d{3})|U(?P<u>[0-9a-fA-F]{4})|\\)', decode_pml_code, text)
    return re.sub(r'[\x00-\x1f]', '', clean_xml_chars(text))


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    """Return metadata as a L{MetaInfo} object"""
    mi = MetaInformation(_('Unknown'), [_('Unknown')])
    stream.seek(0)

    pml = b''
    if stream.name.endswith('.pmlz'):
        with TemporaryDirectory('_unpmlz') as tdir:
            zf = ZipFile(stream)
            zf.extractall(tdir)

            pmls = glob.glob(os.path.join(tdir, '*.pml'))
            for p in pmls:
                with open(p, 'r+b') as p_stream:
                    pml += p_stream.read()
            if extract_cover:
                mi.cover_data = get_cover(os.path.splitext(os.path.basename(stream.name))[0], tdir, True)
    else:
        pml = stream.read()
        if extract_cover:
            mi.cover_data = get_cover(os.path.splitext(os.path.basename(stream.name))[0], os.path.abspath(os.path.dirname(stream.name)))

    for comment in re.findall(rb'(?ms)\\v.*?\\v', pml):
        m = re.search(rb'TITLE="(.*?)"', comment)
        if m:
            mi.title = decode_value(m.group(1))
        m = re.search(rb'AUTHOR="(.*?)"', comment)
        if m:
            if mi.authors == [_('Unknown')]:
                mi.authors = []
            mi.authors.append(decode_value(m.group(1)))
        m = re.search(rb'PUBLISHER="(.*?)"', comment)
        if m:
            mi.publisher = decode_value(m.group(1))
        m = re.search(rb'COPYRIGHT="(.*?)"', comment)
        if m:
            mi.rights = decode_value(m.group(1))
        m = re.search(rb'ISBN="(.*?)"', comment)
        if m:
            mi.isbn = decode_value(m.group(1))

    return mi


def get_cover(name: str, tdir: str, top_level: bool = False) -> tuple[str, bytes | None]:
    cover_path = ''
    cover_data = None

    if top_level:
        cover_path = os.path.join(tdir, 'cover.png') if os.path.exists(os.path.join(tdir, 'cover.png')) else ''
    if not cover_path:
        cover_path = (
            os.path.join(tdir, name + '_img', 'cover.png')
            if os.path.exists(os.path.join(tdir, name + '_img', 'cover.png'))
            else os.path.join(os.path.join(tdir, 'images'), 'cover.png')
            if os.path.exists(os.path.join(os.path.join(tdir, 'images'), 'cover.png'))
            else ''
        )
    if cover_path:
        with open(cover_path, 'rb') as cstream:
            cover_data = cstream.read()

    return ('png', cover_data)


def find_tests() -> unittest.TestSuite:
    import unittest

    class Test(unittest.TestCase):
        def test_pml_metadata_special_characters(self) -> None:
            raw = b'\\v TITLE="Tom & Jerry <1>" AUTHOR="Smith & Wesson" PUBLISHER="A & B" COPYRIGHT="\xa9 X & Y" \\v\nText'
            with TemporaryDirectory('_pml_test') as tdir:
                path = os.path.join(tdir, 'book.pml')
                with open(path, 'wb') as f:
                    f.write(raw)
                with open(path, 'rb') as f:
                    mi = get_metadata(f, extract_cover=False)
            self.assertEqual(mi.title, 'Tom & Jerry <1>')
            self.assertEqual(mi.authors, ['Smith & Wesson'])
            self.assertEqual(mi.publisher, 'A & B')
            self.assertEqual(mi.rights, '\xa9 X & Y')

        def test_pml_metadata_character_codes(self) -> None:
            raw = rb'\v TITLE="Caf\a233 \U010Ca \a034x\a034 \\a233\a010\UD800" AUTHOR="Jos\a233 \a038 Co" \v'
            with TemporaryDirectory('_pml_test') as tdir:
                path = os.path.join(tdir, 'book.pml')
                with open(path, 'wb') as f:
                    f.write(raw)
                with open(path, 'rb') as f:
                    mi = get_metadata(f, extract_cover=False)
            self.assertEqual(mi.title, 'Café Ča "x" \\a233')
            self.assertEqual(mi.authors, ['José & Co'])

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
