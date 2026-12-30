# License: GPLv3 Copyright: 2010, Li Fanxi <lifanxi@freemindworld.com>

"""Read meta information from SNB files"""

import io
import os
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation
from calibre.ebooks.snb.snbfile import SNBFile
from calibre.utils.localization import _
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    """Return metadata as a L{MetaInfo} object"""
    mi = MetaInformation(_('Unknown'), [_('Unknown')])
    snbFile = SNBFile()

    try:
        if not hasattr(stream, 'write'):
            snbFile.Parse(io.BytesIO(stream), True)
        else:
            stream.seek(0)
            snbFile.Parse(stream, True)

        meta = snbFile.GetFileStream('snbf/book.snbf')

        if meta is not None:
            meta = safe_xml_fromstring(meta)
            _name = meta.find('.//head/name')
            assert _name is not None
            mi.set('title', _name.text)  # None is converted to the null value
            _author = meta.find('.//head/author')
            assert _author is not None
            if _author.text:
                mi.authors = [_author.text]
            _language = meta.find('.//head/language')
            assert _language is not None
            if _language.text:
                mi.language = _language.text.lower().replace('_', '-')
            _publisher = meta.find('.//head/publisher')
            assert _publisher is not None
            mi.publisher = _publisher.text

            if extract_cover:
                cover = meta.find('.//head/cover')
                if cover is not None and cover.text is not None:
                    root, ext = os.path.splitext(cover.text)
                    if ext == '.jpeg':
                        ext = '.jpg'
                    mi.cover_data = (ext[-3:], snbFile.GetFileStream('snbc/images/' + cover.text))

    except Exception:
        import traceback

        traceback.print_exc()

    return mi


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre.ptempfile import TemporaryDirectory

    class Test(unittest.TestCase):
        def test_snb_metadata_empty_language(self) -> None:
            raw = (
                b'<book-snbf version="1.0"><head><name>My Title</name><author>Jane Doe</author><language/>'
                b'<publisher>Some Publisher</publisher><cover>cover.jpg</cover></head></book-snbf>'
            )
            with TemporaryDirectory('_snb_test') as tdir:
                os.makedirs(os.path.join(tdir, 'snbf'))
                os.makedirs(os.path.join(tdir, 'snbc', 'images'))
                with open(os.path.join(tdir, 'snbf', 'book.snbf'), 'wb') as f:
                    f.write(raw)
                with open(os.path.join(tdir, 'snbc', 'images', 'cover.jpg'), 'wb') as f:
                    f.write(b'cover')
                snbFile = SNBFile()
                snbFile.FromDir(tdir)
                buf = io.BytesIO()
                snbFile.Output(buf)
            buf.seek(0)
            mi = get_metadata(buf)
            self.assertEqual(mi.title, 'My Title')
            self.assertEqual(mi.authors, ['Jane Doe'])
            self.assertEqual(mi.publisher, 'Some Publisher')
            self.assertEqual(mi.cover_data, ('jpg', b'cover'))

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
