#!/usr/bin/env python
# License: GPL v3 Copyright: 2019, Kovid Goyal <kovid at kovidgoyal.net>

import sys
from typing import TYPE_CHECKING

from lxml import etree, html

if TYPE_CHECKING:
    import unittest

    from lxml.etree._docloader import _InputDocument

# resolving of SYSTEM entities is turned off as entities can cause
# reads of local files, for example:
# <!DOCTYPE foo [ <!ENTITY passwd SYSTEM "file:///etc/passwd" >]>

fs = etree.fromstring
hfs = html.fromstring


class Resolver(etree.Resolver):
    def resolve(self, url: str | None, id: str | None, context: object) -> _InputDocument:
        return self.resolve_string('', context)


def create_parser(recover: bool, encoding: str | None = None) -> etree.XMLParser:
    parser = etree.XMLParser(recover=recover, no_network=True, encoding=encoding)
    parser.resolvers.add(Resolver())
    return parser


def create_html_parser(recover: bool, encoding: str | None = None) -> html.HTMLParser:
    parser = html.HTMLParser(recover=recover, no_network=True, encoding=encoding)
    parser.resolvers.add(Resolver())
    return parser


def prepare_for_parsing(string_or_bytes: str | bytes) -> tuple[bytes, str | None]:
    encoding = None
    if isinstance(string_or_bytes, str):
        # libxml2 anyway converts to UTF-8 to parse internally
        # and does so with bugs, see
        # https://bugs.launchpad.net/lxml/+bug/2125756
        string_or_bytes = string_or_bytes.encode('utf-8')
        encoding = 'utf-8'
    return string_or_bytes, encoding


def safe_xml_fromstring(string_or_bytes: str | bytes, recover: bool = True) -> etree.Element:
    raw, encoding = prepare_for_parsing(string_or_bytes)
    return fs(raw, parser=create_parser(recover, encoding=encoding))


def safe_html_fromstring(string_or_bytes: str | bytes, recover: bool = True) -> etree.Element:
    raw, encoding = prepare_for_parsing(string_or_bytes)
    return hfs(raw, parser=create_html_parser(recover, encoding=encoding))


def fragment_fromstring(string_or_bytes: str | bytes) -> etree.Element:
    raw, encoding = prepare_for_parsing(string_or_bytes)
    return html.fragment_fromstring(raw, parser=create_html_parser(True, encoding=encoding))


def document_fromstring(string_or_bytes: str | bytes, ensure_head_body: bool = False) -> etree.Element:
    raw, encoding = prepare_for_parsing(string_or_bytes)
    return html.document_fromstring(raw, parser=create_html_parser(True, encoding=encoding), ensure_head_body=ensure_head_body)


def append_text(parent: etree._Element, text: str) -> None:
    "Add text at the end of the content of parent"
    if len(parent) > 0:
        parent[-1].tail = (parent[-1].tail or '') + text
    else:
        parent.text = (parent.text or '') + text


def unsafe_xml_fromstring(string_or_bytes: str | bytes) -> etree.Element:
    parser = etree.XMLParser(resolve_entities=True)
    return fs(string_or_bytes, parser=parser)


def find_tests() -> unittest.TestSuite:
    import os
    import tempfile
    import unittest

    from calibre.constants import iswindows

    class TestXMLParse(unittest.TestCase):
        def setUp(self) -> None:
            with tempfile.NamedTemporaryFile(delete=False) as tf:
                tf.write(b'external')
                self.temp_file = os.path.abspath(tf.name)
            if iswindows:
                from calibre_extensions.winutil import get_long_path_name

                self.temp_file = get_long_path_name(self.temp_file)

        def tearDown(self) -> None:
            os.remove(self.temp_file)

        def test_safe_xml_fromstring(self) -> None:
            templ = '''<!DOCTYPE foo [ <!ENTITY e {id} "{val}" > ]><r>&e;</r>'''
            external = 'file:///' + self.temp_file.replace(os.sep, '/')

            def t(tid: str, val: str, expected: str | None, safe: bool = True) -> None:
                raw = templ.format(id=tid, val=val)
                err = None
                try:
                    root = safe_xml_fromstring(raw) if safe else unsafe_xml_fromstring(raw)
                except Exception as e:
                    err = str(e)
                    root = None
                got = getattr(root, 'text', object())
                self.assertEqual(
                    got,
                    expected,
                    f'Unexpected result parsing: {raw!r}, got: {got!r} expected: {expected!r} with XML parser error: {err}',
                )

            t('SYSTEM', external, 'external', safe=False)

            for eid, val, expected in (
                ('', 'normal entity', 'normal entity'),
                ('', external, external),
                ('SYSTEM', external, None),
                ('SYSTEM', 'http://example.com', None),
                ('PUBLIC', external, None),
                ('PUBLIC', 'http://example.com', None),
            ):
                t(eid, val, expected)

        def test_lxml_unicode_parsing(self) -> None:
            from calibre.ebooks.chardet import xml_to_unicode
            from calibre.utils.resources import get_path as P

            with open(P('test-data/unicode-test.opf'), 'rb') as f:
                raw = f.read()
            text = xml_to_unicode(raw, strip_encoding_pats=True, resolve_entities=True, assume_utf8=True)[0]
            self.assertIsNotNone(safe_xml_fromstring(text))

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestXMLParse)


def develop() -> None:
    from calibre.ebooks.chardet import xml_to_unicode

    # print(etree.tostring(fs('<r/>')).decode())
    with open(sys.argv[-1], 'rb') as f:
        data = xml_to_unicode(f.read(), strip_encoding_pats=True, assume_utf8=True, resolve_entities=True)[0]
    print(etree.tostring(safe_xml_fromstring(data)).decode())


if __name__ == '__main__':
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
