#!/usr/bin/env python
# License: GPLv3 Copyright: 2014, Kovid Goyal <kovid at kovidgoyal.net>

import re
from typing import TYPE_CHECKING, cast
from urllib.parse import unquote_to_bytes

from lxml import etree

from calibre.ebooks.oeb.base import XPath

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from calibre.ebooks.conversion.plumber import OptionValues
    from calibre.ebooks.oeb.base import OEBBook


class DataURL:
    def __call__(self, oeb: OEBBook, opts: Values | OptionValues) -> None:
        from calibre.utils.imghdr import what

        self.log = oeb.log
        attr_path = XPath('//h:img[@src]')
        for item in oeb.spine:
            root = item.data
            if not isinstance(root, etree._Element):
                continue
            for img in attr_path(root):
                raw = img.get('src', '')
                if not raw.startswith('data:'):
                    continue
                header, data = raw.partition(',')[0::2]
                if not header.startswith('data:image/') or not data:
                    continue
                if ';base64' in header:
                    data = re.sub(r'\s+', '', data)
                    from polyglot.binary import from_base64_bytes

                    try:
                        data = from_base64_bytes(data)
                    except Exception:
                        self.log.error('Found invalid base64 encoded data URI, ignoring it')
                        continue
                else:
                    data = unquote_to_bytes(data)
                fmt = what(None, data)
                if not fmt:
                    self.log.warn('Image encoded as data URL has unknown format, ignoring')
                    continue
                img.set('src', item.relhref(self.convert_image_data_uri(data, fmt, oeb)))

    def convert_image_data_uri(self, data: bytes, fmt: str, oeb: OEBBook) -> str:
        self.log('Found image encoded as data URI converting it to normal image')
        from calibre import guess_type

        item_id, item_href = oeb.manifest.generate('data-url-image', 'data-url-image.' + fmt)
        oeb.manifest.add(item_id, item_href, cast('str', guess_type(item_href)[0]), data=data)
        return item_href


def find_tests() -> unittest.TestSuite:
    import unittest
    from base64 import standard_b64encode
    from io import BytesIO
    from optparse import Values
    from urllib.parse import quote_from_bytes

    from PIL import Image

    from calibre.ebooks.oeb.base import XHTML_MIME, OEBBook
    from calibre.utils.logging import DevNull

    class DataURLTest(unittest.TestCase):
        def test_data_url_images(self) -> None:
            for fmt in ('png', 'jpeg'):
                buf = BytesIO()
                Image.new('RGB', (2, 2), (10, 20, 30)).save(buf, fmt)
                raw = buf.getvalue()
                for param, data in (('', quote_from_bytes(raw)), (';base64', standard_b64encode(raw).decode('ascii'))):
                    with self.subTest(fmt=fmt, param=param):
                        oeb = OEBBook(DevNull())
                        src = f'data:image/{fmt}{param},{data}'
                        markup = f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><img src="{src}"/></body></html>'
                        page = oeb.manifest.add('page', 'page.html', XHTML_MIME, data=markup)
                        oeb.spine.add(page)
                        DataURL()(oeb, Values())
                        root = page.data
                        assert isinstance(root, etree._Element)
                        href = XPath('//h:img/@src')(root)[0]
                        self.assertFalse(href.startswith('data:'))
                        self.assertEqual(oeb.manifest.hrefs[href].data, raw)

    return unittest.defaultTestLoader.loadTestsFromTestCase(DataURLTest)
