# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into RB compatible markup.
"""

import re
from typing import TYPE_CHECKING, cast
from xml.sax.saxutils import escape

from lxml import etree

from calibre.ebooks.rb import unique_name
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Stylizer
    from calibre.utils.logging import Log

TAGS = [
    'b',
    'big',
    'blockquote',
    'br',
    'center',
    'code',
    'div',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'hr',
    'i',
    'li',
    'ol',
    'p',
    'pre',
    'small',
    'sub',
    'sup',
    'ul',
]

LINK_TAGS = [
    'a',
]

IMAGE_TAGS = [
    'img',
]

STYLES = [
    ('font-weight', {'bold': 'b', 'bolder': 'b'}),
    ('font-style', {'italic': 'i'}),
    ('text-align', {'center': 'center'}),
]


class RBMLizer:
    def __init__(self, log: Log, name_map: dict[str, str] | None = None) -> None:
        if name_map is None:
            name_map = {}
        self.log = log
        self.name_map = name_map
        self.link_hrefs = {}

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to RB markup...')
        self.oeb_book = oeb_book
        self.opts = opts
        return self.mlize_spine()

    def mlize_spine(self) -> str:
        self.link_hrefs = {}
        output = ['<HTML><HEAD><TITLE></TITLE></HEAD><BODY>']
        output.append(self.get_cover_page())
        output.append('ghji87yhjko0Caliblre-toc-placeholder-for-insertion-later8ujko0987yjk')
        output.append(self.get_text())
        output.append('</BODY></HTML>')
        output = ''.join(output).replace('ghji87yhjko0Caliblre-toc-placeholder-for-insertion-later8ujko0987yjk', self.get_toc())
        output = self.clean_text(output)
        return output

    def get_cover_page(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer

        output = ''
        if 'cover' in self.oeb_book.guide:
            if self.name_map.get(self.oeb_book.guide['cover'].href, None):
                output += '<IMG SRC="{}">'.format(self.name_map[self.oeb_book.guide['cover'].href])
        if 'titlepage' in self.oeb_book.guide:
            self.log.debug('Generating cover page...')
            href = self.oeb_book.guide['titlepage'].href
            item = self.oeb_book.manifest.hrefs[href]
            if item.spine_position is None:
                root = item.data
                assert isinstance(root, etree._Element)  # the titlepage is an (X)HTML document
                stylizer = Stylizer(root, item.href, self.oeb_book, self.opts, self.opts.output_profile)
                body = root.find(XHTML('body'))
                assert body is not None
                output += ''.join(self.dump_text(body, stylizer, item))
        return output

    def get_toc(self) -> str:
        toc = ['']
        if self.opts.inline_toc:
            self.log.debug('Generating table of contents...')
            toc.append('<H1>{}</H1><UL>\n'.format(_('Table of Contents:')))
            for item in self.oeb_book.toc:
                if item.href in self.link_hrefs.keys():
                    toc.append(f'<LI><A HREF="#{self.link_hrefs[item.href]}">{escape(item.title or '')}</A></LI>\n')
                else:
                    self.log.warn(f'Ignoring toc item: {item} not found in document.')
            toc.append('</UL>')
        return ''.join(toc)

    def get_text(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer

        output = ['']
        for item in self.oeb_book.spine:
            self.log.debug(f'Converting {item.href} to RocketBook HTML...')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            stylizer = Stylizer(root, item.href, self.oeb_book, self.opts, self.opts.output_profile)
            output.append(self.add_page_anchor(item))
            body = root.find(XHTML('body'))
            assert body is not None
            output += self.dump_text(body, stylizer, item)
        return ''.join(output)

    def add_page_anchor(self, page: Manifest.Item) -> str:
        return self.get_anchor(page, '')

    def get_anchor(self, page: Manifest.Item, aid: str) -> str:
        aid = f'{page.href}#{aid}'
        if aid not in self.link_hrefs.keys():
            self.link_hrefs[aid] = f'calibre_link-{len(self.link_hrefs.keys())}'
        aid = self.link_hrefs[aid]
        return f'<A NAME="{aid}"></A>'

    def clean_text(self, text: str) -> str:
        # Remove anchors that do not have links
        anchors = set(re.findall(r'(?<=<A NAME=").+?(?="></A>)', text))
        links = set(re.findall(r'(?<=<A HREF="#).+?(?=">)', text))
        for unused in anchors.difference(links):
            text = text.replace(f'<A NAME="{unused}"></A>', '')

        return text

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item, tag_stack: list[str] | None = None) -> list[str]:
        from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace

        if tag_stack is None:
            tag_stack = []
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                return [escape(elem.tail)]
            return ['']

        text = ['']
        style = stylizer.style(elem)

        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            if hasattr(elem, 'tail') and elem.tail:
                return [escape(elem.tail)]
            return ['']

        tag = barename(elem.tag)
        tag_count = 0

        # Process tags that need special processing and that do not have inner
        # text. Usually these require an argument
        if tag in IMAGE_TAGS:
            if elem.attrib.get('src', None):
                if page.abshref(elem.attrib['src']) not in self.name_map.keys():
                    self.name_map[page.abshref(elem.attrib['src'])] = unique_name(f'{len(self.name_map.keys())}', self.name_map.keys())
                text.append('<IMG SRC="{}">'.format(self.name_map[page.abshref(elem.attrib['src'])]))

        rb_tag = tag.upper() if tag in TAGS else None
        if rb_tag:
            tag_count += 1
            text.append(f'<{rb_tag}>')
            tag_stack.append(rb_tag)

        # Anchors links
        if tag in LINK_TAGS:
            href = elem.get('href')
            if href:
                href = page.abshref(href)
                if '://' not in href:
                    if '#' not in href:
                        href += '#'
                    if href not in self.link_hrefs.keys():
                        self.link_hrefs[href] = f'calibre_link-{len(self.link_hrefs.keys())}'
                    href = self.link_hrefs[href]
                    text.append(f'<A HREF="#{href}">')
                tag_count += 1
                tag_stack.append('A')

        # Anchor ids
        id_name = elem.get('id')
        if id_name:
            text.append(self.get_anchor(page, id_name))

        # Processes style information
        for s in STYLES:
            style_tag = s[1].get(style[s[0]], None)
            if style_tag:
                style_tag = style_tag.upper()
                tag_count += 1
                text.append(f'<{style_tag}>')
                tag_stack.append(style_tag)

        # Process tags that contain text.
        if hasattr(elem, 'text') and elem.text:
            text.append(escape(elem.text))

        for item in elem:
            text += self.dump_text(item, stylizer, page, tag_stack)

        close_tag_list = []
        for i in range(tag_count):
            close_tag_list.insert(0, tag_stack.pop())

        text += self.close_tags(close_tag_list)

        if hasattr(elem, 'tail') and elem.tail:
            text.append(escape(elem.tail))

        return text

    def close_tags(self, tags: list[str]) -> list[str]:
        text = ['']
        for i in range(len(tags)):
            tag = tags.pop()
            text.append(f'</{tag}>')

        return text


def find_tests() -> unittest.TestSuite:
    import unittest

    class RBMLTest(unittest.TestCase):
        def test_literal_entity_text(self) -> None:
            from lxml import etree

            from calibre.ebooks.oeb.base import XHTML_NS
            from calibre.utils.logging import DevNull

            root = etree.fromstring(f'<p xmlns="{XHTML_NS}"><!-- c -->&amp;lt;b&amp;gt; &lt;</p>')
            text = RBMLizer(DevNull()).dump_text(root[0], cast('Stylizer', None), cast('Manifest.Item', None))
            self.assertEqual(''.join(text), '&amp;lt;b&amp;gt; &lt;')

        def test_toc_literal_entity_text(self) -> None:
            from types import SimpleNamespace

            from calibre.utils.logging import DevNull

            mlizer = RBMLizer(DevNull())
            mlizer.opts = cast('Values', SimpleNamespace(inline_toc=True))
            mlizer.oeb_book = cast('OEBBook', SimpleNamespace(toc=[SimpleNamespace(href='a', title='&lt;b> <')]))
            mlizer.link_hrefs = {'a': '1'}
            self.assertIn('<A HREF="#1">&amp;lt;b&gt; &lt;</A>', mlizer.get_toc())

    return unittest.defaultTestLoader.loadTestsFromTestCase(RBMLTest)
