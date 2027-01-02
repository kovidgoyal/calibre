#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from zipfile import ZipFile

from html5_parser import parse
from lxml import etree

from calibre.ebooks.docx.names import DOCXNamespace
from calibre.ebooks.docx.writer.container import DocumentRelationships
from calibre.ebooks.docx.writer.from_html import Block, Blocks, TextRun
from calibre.ebooks.docx.writer.links import LinksManager
from calibre.utils.logging import DevNull
from calibre.utils.resources import get_image_path as I

if TYPE_CHECKING:
    from calibre.ebooks.docx.images import Images
    from calibre.ebooks.docx.styles import Styles
    from calibre.ebooks.docx.writer.links import Link
    from calibre.ebooks.docx.writer.styles import DescendantTextStyle, StylesManager, TextStyle
    from calibre.ebooks.oeb.stylizer import Style
    from calibre.utils.logging import Log


class BaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.namespace = DOCXNamespace()
        self.relationships = DocumentRelationships(self.namespace)
        self.links = LinksManager(self.namespace, self.relationships, DevNull())
        self.item = SimpleNamespace(abshref=lambda href: href or 'test.html')
        self.body = etree.Element(self.namespace.expand('w:body'))

    def link(self, url: str = 'https://example.com', tooltip: str | None = None) -> Link:
        return cast('Link', (self.item, url, tooltip))  # self.item is a duck-typed stand-in for a manifest item

    def block(self) -> Block:
        styles = SimpleNamespace(create_block_style=lambda *args, **kwargs: SimpleNamespace(id=None))
        styles.create_text_style = lambda style, **kwargs: style.get('font-weight', 'normal')
        style = {'page-break-before': 'auto', 'page-break-inside': 'auto'}
        # duck-typed stand-ins for the styles manager and the CSS style
        return Block(self.namespace, cast('StylesManager', styles), self.links, etree.Element('p'), cast('Style', style))

    def add_text(self, block: Block, text: str, link: Link | None = None, bold: bool = False, lang: str | None = None, bookmark: str | None = None) -> None:
        style = {'white-space': 'normal', 'font-weight': 'bold' if bold else 'normal'}
        block.add_text(text, cast('Style', style), link=link, lang=lang, bookmark=bookmark)
        block.runs[-1].descendant_style = cast('DescendantTextStyle', SimpleNamespace(id='Bold' if bold else 'Normal'))

    def floating_drawing(self) -> etree._Element:
        ans = self.namespace.makeelement(self.body, 'w:drawing', append=False)
        anchor = self.namespace.makeelement(ans, 'wp:anchor')
        self.namespace.makeelement(anchor, 'wp:docPr')
        graphic_data = self.namespace.makeelement(self.namespace.makeelement(anchor, 'a:graphic'), 'a:graphicData')
        self.namespace.makeelement(self.namespace.makeelement(self.namespace.makeelement(graphic_data, 'pic:pic'), 'pic:nvPicPr'), 'pic:cNvPr')
        return ans

    def xpath(self, expression: str, root: etree._Element | None = None) -> list:  # XPath results can be elements or strings
        return self.namespace.XPath(expression)(self.body if root is None else root)

    def docx_to_html(self, body: str, relationships: str, media: dict[str, bytes] | None = None) -> etree._Element:
        "Convert a DOCX file with the specified document body to HTML, returning the root element"
        from calibre.ebooks.docx.to_html import Convert

        rel, pkg = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships', 'http://schemas.openxmlformats.org/package/2006'
        namespaces = ' '.join(f'xmlns:{prefix}="{self.namespace.namespaces[prefix]}"' for prefix in ('w', 'r', 'wp', 'a', 'pic'))
        files: dict[str, str | bytes] = {
            '[Content_Types].xml': (
                f'<Types xmlns="{pkg}/content-types"><Default Extension="xml" ContentType="application/xml"/>'
                '<Default Extension="png" ContentType="image/png"/></Types>'
            ),
            '_rels/.rels': (
                f'<Relationships xmlns="{pkg}/relationships"><Relationship Id="rId1" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>'
            ),
            'word/_rels/document.xml.rels': f'<Relationships xmlns="{pkg}/relationships">{relationships}</Relationships>',
            'word/document.xml': f'<w:document {namespaces}><w:body>{body}</w:body></w:document>',
        }
        files.update(media or {})
        with TemporaryDirectory() as tdir:
            path, dest = Path(tdir) / 'input.docx', Path(tdir) / 'output'
            with ZipFile(path, 'w') as zf:
                for name, data in files.items():
                    zf.writestr(name, data)
            dest.mkdir()
            Convert(str(path), dest_dir=str(dest), log=DevNull(), detect_cover=False)()
            self.output_css = (dest / 'docx.css').read_text(encoding='utf-8')
            return parse((dest / 'index.html').read_bytes(), return_root=True)


class TestFloatingImages(BaseTest):
    def test_position_of_floating_images(self) -> None:
        def run(text: str) -> str:
            return f'<w:r><w:t>{text}</w:t></w:r>'

        def image(offset: int, wrap: str = 'wrapSquare', relative_to: str = 'paragraph') -> str:
            return (
                f'<w:r><w:drawing><wp:anchor><wp:positionV relativeFrom="{relative_to}"><wp:posOffset>{offset}</wp:posOffset></wp:positionV>'
                f'<wp:{wrap}/><a:graphic><a:graphicData><pic:pic><pic:nvPicPr><pic:cNvPr id="1" name="x.png"/></pic:nvPicPr>'
                '<pic:blipFill><a:blip r:embed="rId2"/></pic:blipFill></pic:pic></a:graphicData></a:graphic></wp:anchor></w:drawing></w:r>'
            )

        page_break = '<w:r><w:br w:type="page"/></w:r>'
        begin, end = (f'<w:r><w:fldChar w:fldCharType="{x}"/></w:r>' for x in ('begin', 'end'))
        # (paragraph contents, expected order of text and images)
        tests = (
            (run('a') + image(0), 'Xa'),
            (run('b') + image(-254000), 'Xb'),
            (run('c') + image(152400, 'wrapTopAndBottom'), 'Xc'),
            (run('d') + image(254000), 'dX'),
            (run('e') + image(0, 'wrapNone'), 'eX'),
            (run('f') + image(0, relative_to='line'), 'fX'),
            (page_break + run('g') + image(0), 'gX'),
            (begin + run('h') + image(0) + end, 'hX'),
            (f'<w:hyperlink w:anchor="none">{run("i")}{image(0)}</w:hyperlink>', 'iX'),
            (run('j') + image(0) + run('k') + image(0), 'XXjk'),
        )
        rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
        root = self.docx_to_html(
            ''.join(f'<w:p>{xml}</w:p>' for xml, _ in tests),
            f'<Relationship Id="rId2" Type="{rel}/image" Target="media/x.png"/>',
            {'word/media/x.png': I('blank.png', data=True, allow_user_override=False)},
        )
        xpath = etree.XPath('descendant::text()|descendant::*[local-name()="img"]')
        order = [''.join(x.strip() if isinstance(x, str) else 'X' for x in xpath(p)) for p in root.iter('{*}p')]
        self.assertEqual(order, [expected for _, expected in tests])


class TestHyperlinks(BaseTest):
    def test_styled_hyperlink(self) -> None:
        block, link = self.block(), self.link(tooltip='Example')
        self.add_text(block, 'Before ')
        self.add_text(block, 'oddities linktext ', link)
        self.add_text(block, '&', link, bold=True, lang='it')
        self.add_text(block, ' ampersands', link)
        self.add_text(block, ' after')
        block.serialize(self.body)
        hyperlinks = self.xpath('./w:p/w:hyperlink')
        self.assertEqual(len(hyperlinks), 1)
        hyperlink = hyperlinks[0]
        self.assertEqual(self.xpath('./w:r/w:t/text()', hyperlink), ['oddities linktext ', '&', ' ampersands'])
        self.assertEqual(self.xpath('./w:r/w:rPr/w:rStyle/@w:val', hyperlink), ['Normal', 'Bold', 'Normal'])
        self.assertEqual(self.xpath('./w:r/w:rPr/w:lang/@w:val', hyperlink), ['it'])
        self.assertEqual(self.xpath('./w:r/w:t/@xml:space', hyperlink), ['preserve', 'preserve'])
        self.assertEqual(self.xpath('./w:p/w:r/w:t/text()'), ['Before ', ' after'])
        self.assertEqual(hyperlink.get(self.namespace.expand('w:tooltip')), 'Example')
        rid = self.relationships.get_relationship_id('https://example.com', self.namespace.names['LINKS'], 'External')
        self.assertEqual(hyperlink.get(self.namespace.expand('r:id')), rid)

    def test_distinct_source_anchors(self) -> None:
        for second in (self.link(), self.link(tooltip='Different'), self.link(url='https://example.org')):
            with self.subTest(second=second):
                self.body.clear()
                block = self.block()
                self.add_text(block, 'one', self.link())
                self.add_text(block, 'two', second)
                self.assertEqual(len(block.runs), 2)
                block.serialize(self.body)
                self.assertEqual(len(self.xpath('./w:p/w:hyperlink')), 2)

    def test_link_interrupted_by_plain_text(self) -> None:
        block, link = self.block(), self.link()
        self.add_text(block, 'one', link)
        self.add_text(block, ' between ')
        self.add_text(block, 'two', link)
        block.serialize(self.body)
        self.assertEqual(len(self.xpath('./w:p/w:hyperlink')), 2)
        self.assertEqual(self.xpath('./w:p/w:r/w:t/text()'), [' between '])

    def test_separate_blocks(self) -> None:
        link = self.link()
        for parent in (self.body, self.namespace.makeelement(self.body, 'w:tc')):
            for text in ('one', 'two'):
                block = self.block()
                self.add_text(block, text, link)
                self.add_text(block, ' bold', link, bold=True)
                block.serialize(parent)
        self.assertEqual(len(self.xpath('.//w:p/w:hyperlink')), 4)
        self.assertTrue(all(len(self.xpath('./w:hyperlink', p)) == 1 for p in self.xpath('.//w:p')))

    def test_internal_link_and_fallback(self) -> None:
        self.links.document_hrefs.add('test.html')
        self.links.anchor_map[('test.html', 'target')] = 'Target'
        for url, expected in (('#target', 1), ('missing.html#target', 0), ('mailto:test@example.com', 0)):
            with self.subTest(url=url):
                self.body.clear()
                block, link = self.block(), self.link(url)
                self.add_text(block, 'one', link)
                self.add_text(block, 'two', link, bold=True)
                block.serialize(self.body)
                self.assertEqual(len(self.xpath('./w:p/w:hyperlink')), expected)
                self.assertEqual(self.xpath('.//w:t/text()'), ['one', 'two'])
                if expected:
                    self.assertEqual(self.xpath('./w:p/w:hyperlink/@w:anchor'), ['Target'])

    def test_run_contents_and_legacy_serialization(self) -> None:
        block, link = self.block(), self.link()
        self.add_text(block, 'one', link, bookmark='bookmark')
        block.add_break()
        drawing = etree.Element(self.namespace.expand('w:drawing'))
        block.add_image(drawing, link=link)
        self.add_text(block, 'two', link, bold=True)
        block.serialize(self.body)
        self.assertEqual(len(self.xpath('./w:p/w:hyperlink')), 1)
        self.assertEqual(len(self.xpath('./w:p/w:hyperlink/w:r/w:br')), 1)
        self.assertEqual(self.xpath('./w:p/w:hyperlink/w:r/w:drawing'), [drawing])
        self.assertEqual(self.xpath('.//w:bookmarkStart/@w:name'), ['bookmark'])
        self.assertEqual(self.xpath('.//w:bookmarkStart/@w:id'), self.xpath('.//w:bookmarkEnd/@w:id'))
        p = self.namespace.makeelement(self.body, 'w:p')
        run = TextRun(self.namespace, cast('TextStyle', None), cast('etree._Element', None))  # not needed for serialization
        run.add_text('legacy', False, link=link)
        run.serialize(p, self.links)
        self.assertEqual(self.xpath('./w:hyperlink/w:r/w:t/text()', p), ['legacy'])

    def test_linked_images(self) -> None:
        block, link = self.block(), self.link()
        drawings = [etree.Element(self.namespace.expand('w:drawing')) for _ in range(3)]
        self.add_text(block, 'text', link)
        block.add_image(drawings[0])
        block.add_image(drawings[1], link=link)
        block.add_image(drawings[2], link=self.link())
        block.serialize(self.body)
        self.assertEqual(self.xpath('./w:p/w:r/w:drawing'), drawings[:1])
        self.assertEqual([self.xpath('./w:r/w:drawing', h) for h in self.xpath('./w:p/w:hyperlink')], [[], drawings[1:2], drawings[2:]])

    def test_linked_floating_images(self) -> None:
        self.links.document_hrefs.add('test.html')
        self.links.anchor_map[('test.html', 'target')] = 'Target'
        block, link = self.block(), self.link(tooltip='Tip')

        self.add_text(block, 'text', link)
        block.add_image(self.floating_drawing(), link=link, floating=True)
        block.add_image(self.floating_drawing(), link=self.link('#target'), floating=True)
        block.add_image(self.floating_drawing(), floating=True)
        block.serialize(self.body)
        # Word ignores <w:hyperlink> around floating images, the link must be on the image itself
        self.assertEqual(self.xpath('./w:p/w:hyperlink/w:r/w:t/text()'), ['text'])
        self.assertFalse(self.xpath('.//w:hyperlink//w:drawing'))
        external = self.relationships.get_relationship_id('https://example.com', self.namespace.names['LINKS'], 'External')
        internal = self.relationships.get_relationship_id('#Target', self.namespace.names['LINKS'])
        for pr in ('wp:docPr', 'pic:cNvPr'):
            hlinks = self.xpath(f'.//{pr}/a:hlinkClick')
            self.assertEqual([self.namespace.get(h, 'r:id') for h in hlinks], [external, internal], pr)
            self.assertEqual([h.get('tooltip') for h in hlinks], ['Tip', None], pr)

    def test_floating_image_does_not_split_link(self) -> None:
        block, link = self.block(), self.link()
        drawings = [self.floating_drawing() for _ in range(2)]
        self.add_text(block, 'before ', link)
        block.add_image(drawings[0], link=link, floating=True)
        self.add_text(block, ' middle ', link)
        block.add_image(drawings[1], link=link, floating=True)
        self.add_text(block, ' after', link)
        block.serialize(self.body)
        hyperlinks = self.xpath('./w:p/w:hyperlink')
        self.assertEqual(len(hyperlinks), 1)
        self.assertEqual(self.xpath('./w:r/w:t/text()', hyperlinks[0]), ['before ', ' middle ', ' after'])
        self.assertEqual(self.xpath('./w:p/w:r/w:drawing'), drawings)
        self.assertEqual(len(self.xpath('.//wp:docPr/a:hlinkClick')), 2)

    def test_unsupported_scheme_is_logged(self) -> None:
        messages: list[str] = []
        self.links.log = cast('Log', SimpleNamespace(warn=messages.append))
        block = self.block()
        block.add_image(self.floating_drawing(), link=self.link('mailto:test@example.com'), floating=True)
        block.serialize(self.body)
        self.assertFalse(self.xpath('.//a:hlinkClick'))
        self.assertEqual(len(messages), 1)
        self.assertIn('mailto:test@example.com', messages[0])

    def test_image_runs_do_not_affect_language(self) -> None:
        block, link = self.block(), self.link()
        for _ in range(2):
            block.add_image(etree.Element(self.namespace.expand('w:drawing')), link=self.link())
        self.add_text(block, 'texte', link, lang='fr')
        blocks = Blocks(self.namespace, cast('StylesManager', SimpleNamespace(document_lang='en')), self.links)
        blocks.all_blocks.append(block)
        blocks.resolve_language()
        self.assertEqual(block.block_lang, 'fr')
        self.assertEqual([r.lang for r in block.runs], [None, None, None])

    def test_fragments_of_external_links(self) -> None:
        rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'

        def field(instr: str, text: str) -> str:
            return (
                f'<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>{instr}</w:instrText></w:r>'
                f'<w:r><w:fldChar w:fldCharType="separate"/></w:r><w:r><w:t>{text}</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
            )

        # (XML, link text, expected href)
        tests = (
            ('<w:p><w:hyperlink r:id="rId1" w:anchor="part"><w:r><w:t>one</w:t></w:r></w:hyperlink></w:p>', 'one', 'https://example.com/page?a=b#part'),
            ('<w:p><w:hyperlink r:id="rId1"><w:r><w:t>two</w:t></w:r></w:hyperlink></w:p>', 'two', 'https://example.com/page?a=b'),
            ('<w:p><w:hyperlink r:id="rId2" w:anchor="part"><w:r><w:t>three</w:t></w:r></w:hyperlink></w:p>', 'three', 'https://example.com/#has'),
            ('<w:p><w:hyperlink w:anchor="mark"><w:r><w:t>four</w:t></w:r></w:hyperlink></w:p>', 'four', '#id_mark'),
            (field(r'HYPERLINK "https://example.com/page" \l "part"', 'five'), 'five', 'https://example.com/page#part'),
            (field(r'HYPERLINK "https://example.com/page"', 'six'), 'six', 'https://example.com/page'),
            (field(r'HYPERLINK \l "mark"', 'seven'), 'seven', '#id_mark'),
            (field(r'HYPERLINK "" \l "mark"', 'eight'), 'eight', '#id_mark'),
            ('<w:p><w:hyperlink r:id="rId3" w:anchor="part"><w:r><w:t>nine</w:t></w:r></w:hyperlink></w:p>', 'nine', 'https://example.com/#part'),
        )
        root = self.docx_to_html(
            f'<w:p><w:bookmarkStart w:id="0" w:name="mark"/><w:r><w:t>Target</w:t></w:r><w:bookmarkEnd w:id="0"/></w:p>{"".join(xml for xml, _, _ in tests)}',
            f'<Relationship Id="rId1" Type="{rel}/hyperlink" Target="https://example.com/page?a=b" TargetMode="External"/>'
            f'<Relationship Id="rId2" Type="{rel}/hyperlink" Target="https://example.com/#has" TargetMode="External"/>'
            f'<Relationship Id="rId3" Type="{rel}/hyperlink" Target="https://example.com/#" TargetMode="External"/>',
        )
        hrefs = {''.join(a.itertext()): a.get('href') for a in root.iter('{*}a')}
        self.assertEqual(hrefs, {text: href for _, text, href in tests})

    def test_html_docx_html_roundtrip(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        source = '''<html><head><title>Hyperlinks</title></head><body>
        <p>Styled: <a href="https://example.com" title="Example">oddities linktext <span style="font-weight:bold">&amp;</span> ampersands</a> outside.</p>
        <p>Adjacent: <a href="https://example.com">one</a><a href="https://example.com">two</a></p>
        <p>Nested: <a href="https://example.com">one<span lang="it"><b>due</b></span>three</a></p>
        <p>Internal: <a href="#target">go <b>there</b></a></p>
        <p id="target">Destination</p>
        <p>Image: <a href="https://example.com"><img src="image.png" alt="image"/></a> after</p>
        <p>Floats: <a href="https://example.com/float" title="Tip"><img src="image.png" style="float:right"/></a>
        <a href="#target"><img src="image.png" style="float:left"/></a> around</p>
        <p>Wrapped: <a href="https://example.com/wrapped">before <img src="image.png" style="float:right"/> after</a></p>
        <table><tr><td><p>Cell one: <a href="https://example.com">one<b>two</b></a></p></td>
        <td><p>Cell two: <a href="https://example.com">three<b>four</b></a></p></td></tr></table>
        </body></html>'''
        with TemporaryDirectory() as tdir:
            base = Path(tdir)
            html, docx, htmlz = (base / name for name in ('input.html', 'output.docx', 'output.htmlz'))
            html.write_text(source, encoding='utf-8')
            (base / 'image.png').write_bytes(I('blank.png', data=True, allow_user_override=False))
            plumber = Plumber(str(html), str(docx), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            with ZipFile(docx) as zf:
                document = etree.fromstring(zf.read('word/document.xml'))
            paragraphs = {''.join(self.xpath('.//w:t/text()', p)).split(':')[0]: p for p in self.xpath('.//w:p', document)}
            for label, count in (
                ('Styled', 1),
                ('Adjacent', 2),
                ('Nested', 1),
                ('Internal', 1),
                ('Cell one', 1),
                ('Cell two', 1),
                ('Image', 1),
                ('Wrapped', 1),
            ):
                self.assertEqual(len(self.xpath('./w:hyperlink', paragraphs[label])), count, label)
            self.assertEqual(len(self.xpath('./w:hyperlink/w:r/w:drawing', paragraphs['Image'])), 1)
            self.assertFalse(self.xpath('//w:hyperlink//wp:anchor', document))
            self.assertEqual(len(self.xpath('//wp:anchor/wp:docPr/a:hlinkClick', document)), 3)
            self.assertEqual(self.xpath('./w:hyperlink/w:r/w:t/text()', paragraphs['Styled']), ['oddities linktext ', '&', ' ampersands'])
            plumber = Plumber(str(docx), str(htmlz), DevNull())
            plumber.merge_ui_recommendations([('docx_inline_subsup', True, 3)])
            plumber.run()
            with ZipFile(htmlz) as zf:
                result = etree.fromstring(zf.read('index.html'))
            paragraphs = {''.join(p.itertext()).split(':')[0]: p for p in result.iter('p')}
            for label, count in (
                ('Styled', 1),
                ('Adjacent', 2),
                ('Nested', 1),
                ('Internal', 1),
                ('Cell one', 1),
                ('Cell two', 1),
                ('Image', 1),
                ('Wrapped', 2),
            ):
                self.assertEqual(len(paragraphs[label].xpath('.//a')), count, label)
            self.assertEqual(len(paragraphs['Image'].xpath('.//a[@href="https://example.com"]//img')), 1)
            self.assertEqual(len(result.xpath('//a[@href="https://example.com/float" and @title="Tip"]/img')), 1)
            float_target = result.xpath('//a[starts-with(@href, "#")][img]/@href')
            self.assertEqual(len(float_target), 1)
            self.assertTrue(result.xpath('//*[@id=$target]', target=float_target[0][1:]))
            a = paragraphs['Styled'].find('a')
            assert a is not None
            self.assertEqual(''.join(a.itertext()), 'oddities linktext & ampersands')
            self.assertEqual(a.get('href'), 'https://example.com')
            self.assertEqual(a.get('title'), 'Example')
            self.assertEqual(''.join(paragraphs['Styled'].itertext()), 'Styled: oddities linktext & ampersands outside.')
            a = paragraphs['Internal'].find('a')
            assert a is not None
            href = a.get('href')
            assert href is not None
            self.assertTrue(href.startswith('#'))
            self.assertTrue(result.xpath('//*[@id=$target]', target=href[1:]))


class TestWhitespace(BaseTest):
    """Non-breaking spaces must survive HTML -> DOCX, see https://bugs.launchpad.net/calibre/+bug/2167710"""

    def texts(self, text: str, white_space: str = 'normal', ignore_leading_whitespace: bool = False) -> list:
        block = self.block()
        block.add_text(text, cast('Style', {'white-space': white_space}), ignore_leading_whitespace=ignore_leading_whitespace)
        block.serialize(self.body)
        return self.xpath('.//w:t/text()')

    def test_nbsp_is_not_collapsible_whitespace(self) -> None:
        for ch in ('\xa0', '\u2007', '\u202f'):
            with self.subTest(ch=ch):
                self.body.clear()
                self.assertEqual(self.texts(f'one{ch}two  three{ch}{ch}four'), [f'one{ch}two three{ch}{ch}four'])

    def test_leading_nbsp_is_preserved(self) -> None:
        # ignore_leading_whitespace must not eat a leading NBSP
        self.assertEqual(self.texts(' \t\n\xa0 indented', ignore_leading_whitespace=True), ['\xa0 indented'])

    def test_ascii_whitespace_is_still_collapsed(self) -> None:
        # In particular the form feed, which lxml refuses to serialize
        self.assertEqual(self.texts('one \t\r\n\f\vtwo'), ['one two'])

    def test_preserved_whitespace_is_untouched(self) -> None:
        self.assertEqual(self.texts('  one\xa0 two  ', white_space='pre'), ['  one\xa0 two  '])
        self.assertEqual(self.xpath('.//w:t/@xml:space'), ['preserve'])

    def test_html_docx_html_roundtrip(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        source = (
            '<html><head><title>Whitespace</title></head><body>'
            '<p>Inline: one&#160;two  three&#160;&#160;four</p>'
            '<p>&#160;Leading: indented</p>'
            '<p>Trailing: text&#160;</p>'
            '</body></html>'
        )
        with TemporaryDirectory() as tdir:
            base = Path(tdir)
            html, docx, htmlz = (base / name for name in ('input.html', 'output.docx', 'output.htmlz'))
            html.write_text(source, encoding='utf-8')
            plumber = Plumber(str(html), str(docx), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            with ZipFile(docx) as zf:
                document = etree.fromstring(zf.read('word/document.xml'))
            paragraphs = [''.join(self.xpath('.//w:t/text()', p)) for p in self.xpath('.//w:p', document)]
            self.assertIn('Inline: one\xa0two three\xa0\xa0four', paragraphs)
            self.assertIn('\xa0Leading: indented', paragraphs)
            self.assertIn('Trailing: text\xa0', paragraphs)
            plumber = Plumber(str(docx), str(htmlz), DevNull())
            plumber.merge_ui_recommendations([('docx_inline_subsup', True, 3)])
            plumber.run()
            with ZipFile(htmlz) as zf:
                # html5_parser rather than etree as the NBSP comes back as an &nbsp; entity
                result = parse(zf.read('index.html').decode('utf-8'))
            paragraphs = [''.join(p.itertext()) for p in result.iter('{*}p')]
            self.assertIn('Inline: one\xa0two three\xa0\xa0four', paragraphs)
            self.assertIn('\xa0Leading: indented', paragraphs)
            self.assertIn('Trailing: text\xa0', paragraphs)

    def test_line_breaks_in_inline_elements(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        # | is a line break
        tests = (
            ('one<br/>two', 'one|two'),
            ('one<br/>', 'one'),
            ('one<br/>\n', 'one'),
            ('<b>one<br/></b>two', 'one|two'),
            ('<span>one<br/></span><span>two<br/></span><span>three</span>', 'one|two|three'),
            ('<i><b>one<br/></b></i> <i>two</i>', 'one|two'),
            ('one<br/>\ntwo', 'one|two'),
            ('<b>one<br/></b>\n<b> two</b>', 'one|two'),
            ('<b>one<br/><!-- comment -->two</b>', 'one|two'),
            ('<b>one<br/><!-- comment --></b>', 'one'),
            ('<b>one<br/></b><span><span style="display: none">x</span><!-- comment --></span>', 'one'),
            ('<b>one<br/></b><span><i>two</i></span>', 'one|two'),
            ('<b>one<br/></b><img src="i.png"/>', 'one|'),
            ('<b>one<br/></b><img src="i.png" style="display: block; float: left"/>two', 'one|two'),
            ('<b>one<br/></b><!-- comment -->two', 'one|two'),
            ('<b>one<br/></b><br/>two', 'one||two'),
            ('<b>one<br/></b>', 'one'),
            ('<i><b>one<br/></b></i> <a id="x"></a> ', 'one'),
        )
        body = ''.join(f'<p>{html}</p>' for html, expected in tests) + '<div><b>one<br/></b><p>two</p></div>'
        # A block image is in its own paragraph
        body += '<p><b>one<br/></b><img src="i.png" style="display: block"/></p>'
        body += '<p>one<br/>\n<img src="i.png" style="display: block"/></p>'
        body += '<div>one<br/>\n<p>two</p></div>'
        with TemporaryDirectory() as tdir:
            html, docx = Path(tdir) / 'input.html', Path(tdir) / 'output.docx'
            (Path(tdir) / 'i.png').write_bytes(I('blank.png', data=True, allow_user_override=False))
            html.write_text(f'<html><head><title>Breaks</title></head><body>{body}</body></html>', encoding='utf-8')
            plumber = Plumber(str(html), str(docx), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            with ZipFile(docx) as zf:
                document = etree.fromstring(zf.read('word/document.xml'))

        def text(p: etree._Element) -> str:
            return ''.join('|' if x.tag.endswith('}br') else x.text or '' for x in self.xpath('.//w:t|.//w:br', p)).strip()

        paragraphs = [text(p) for p in self.xpath('.//w:p', document)]
        self.assertEqual(paragraphs, [expected for html, expected in tests] + ['one', 'two', 'one', '', 'one', '', 'one', 'two'])

    def test_clear_of_line_breaks_roundtrip(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ebooks.docx.to_html import Convert

        styles = ('clear:both', 'clear:left', 'clear:right', None)
        body = ''.join(f'<p>a<br style="{style or ""}"/>b</p>' for style in styles)
        with TemporaryDirectory() as tdir:
            html, docx, dest = Path(tdir) / 'input.html', Path(tdir) / 'output.docx', Path(tdir) / 'output'
            html.write_text(f'<html><head><title>Clear</title></head><body>{body}</body></html>', encoding='utf-8')
            plumber = Plumber(str(html), str(docx), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            dest.mkdir()
            Convert(str(docx), dest_dir=str(dest), log=DevNull(), detect_cover=False)()
            root = parse((dest / 'index.html').read_bytes(), return_root=True)
        self.assertEqual(tuple(br.get('style') for br in root.iter('{*}br')), styles)


class TestStyles(BaseTest):
    def test_css_font_family_to_docx(self) -> None:
        from calibre.ebooks.docx.writer.styles import css_font_family_to_docx as c

        self.assertEqual(c('"Helvetica Neue", Arial, sans-serif'), 'Helvetica Neue')
        # Unquoted names with spaces are one family
        self.assertEqual(c('Times New Roman, serif'), 'Times New Roman')
        self.assertEqual(c(r'Hawaii\ 5-0'), 'Hawaii 5-0')
        # Generic families are mapped to fonts Word has
        self.assertEqual(c('serif'), 'Cambria')
        self.assertEqual(c('SANS-SERIF, Arial'), 'Candara')
        self.assertEqual(c('cursive'), 'Segoe Script')
        self.assertIsNone(c('inherit'))
        self.assertIsNone(c(''))

    def test_html_docx_html_roundtrip(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        source = (
            '<html><head><title>Styles</title></head><body>'
            '<p>Spaced: <span style="letter-spacing: 2pt">wide</span> text</p>'
            '<p>Border: <span style="border: 1pt solid red">one</span><span style="border: 1pt solid red; font-weight: bold">two</span> after</p>'
            '<table><tr><td style="vertical-align: top">cell<sup>sup</sup></td></tr></table>'
            '<p style="vertical-align: top">block</p>'
            '</body></html>'
        )
        with TemporaryDirectory() as tdir:
            base = Path(tdir)
            html, docx, htmlz = (base / name for name in ('input.html', 'output.docx', 'output.htmlz'))
            html.write_text(source, encoding='utf-8')
            plumber = Plumber(str(html), str(docx), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            with ZipFile(docx) as zf:
                styles = etree.fromstring(zf.read('word/styles.xml'))
                document = etree.fromstring(zf.read('word/document.xml'))
            self.assertIn('40', self.xpath('//w:rPr/w:spacing/@w:val', styles))

            def vert_align(text: str) -> str:
                run = self.xpath(f'//w:r[w:t="{text}"]', document)[0]
                para = run.getparent()
                for style_id in self.xpath('w:rPr/w:rStyle/@w:val', run) + self.xpath('w:pPr/w:pStyle/@w:val', para):
                    if vals := self.xpath(f'//w:style[@w:styleId="{style_id}"]/w:rPr/w:vertAlign/@w:val', styles):
                        return vals[0]
                return 'baseline'

            # vertical-align on table cells and blocks must not make their text superscript
            self.assertEqual(vert_align('cell'), 'baseline')
            self.assertEqual(vert_align('block'), 'baseline')
            self.assertEqual(vert_align('sup'), 'superscript')
            plumber = Plumber(str(docx), str(htmlz), DevNull())
            plumber.run()
            with ZipFile(htmlz) as zf:
                result = etree.fromstring(zf.read('index.html'))
            wrappers = result.xpath('//*[local-name()="span" and starts-with(@class, "text_border")]')
            self.assertEqual(len(wrappers), 1)
            self.assertEqual(''.join(wrappers[0].itertext()), 'onetwo')

    def test_indent_chars_zero(self) -> None:
        # w:leftChars="0" next to w:left means use the twips value, as written by Word and calibre
        from calibre.ebooks.docx.block_styles import ParagraphStyle, read_indent

        w = self.namespace.namespaces['w']
        ppr = etree.fromstring(f'<w:pPr xmlns:w="{w}"><w:ind w:left="720" w:leftChars="0" w:firstLine="360" w:firstLineChars="0"/></w:pPr>')
        style = ParagraphStyle(self.namespace)
        read_indent(ppr, style, self.namespace.XPath, self.namespace.get)
        self.assertEqual((style.margin_left, style.text_indent), ('36pt', '18pt'))
        ppr = etree.fromstring(f'<w:pPr xmlns:w="{w}"><w:ind w:left="720" w:leftChars="200"/></w:pPr>')
        style = ParagraphStyle(self.namespace)
        read_indent(ppr, style, self.namespace.XPath, self.namespace.get)
        self.assertEqual(style.margin_left, '2em')

    def test_rtl_indents(self) -> None:
        from calibre.ebooks.docx.block_styles import ParagraphStyle
        from calibre.ebooks.docx.styles import Styles
        from calibre.ebooks.docx.tables import Tables

        w = self.namespace.namespaces['w']
        styles = Styles(self.namespace, Tables(self.namespace))
        for attrs in ('w:left="720" w:right="240"', 'w:start="720" w:end="240"', 'w:leftChars="200" w:rightChars="100"'):
            p = etree.fromstring(f'<w:p xmlns:w="{w}"><w:pPr><w:bidi/><w:ind {attrs} w:hanging="360"/></w:pPr></w:p>')
            style = styles.resolve_paragraph(p)
            margins = ('1em', '2em') if 'Chars' in attrs else ('12pt', '36pt')
            self.assertEqual((style.margin_left, style.margin_right), margins)
            self.assertEqual(style.text_indent, '-18pt')

        # The same indent can be inherited by paragraphs in both directions.
        ppr = etree.fromstring(f'<w:pPr xmlns:w="{w}"><w:bidi/><w:ind w:left="720" w:right="240"/></w:pPr>')
        styles.default_paragraph_style = ParagraphStyle(self.namespace, ppr)
        p = etree.fromstring(f'<w:p xmlns:w="{w}"><w:pPr><w:bidi w:val="0"/></w:pPr></w:p>')
        style = styles.resolve_paragraph(p)
        self.assertEqual((style.margin_left, style.margin_right), ('36pt', '12pt'))

    def test_complex_script_formatting(self) -> None:
        from calibre.ebooks.docx.fonts import Family, Fonts
        from calibre.ebooks.docx.settings import Settings
        from calibre.ebooks.docx.styles import Styles
        from calibre.ebooks.docx.tables import Tables
        from calibre.ebooks.docx.theme import Theme

        w, a = self.namespace.namespaces['w'], self.namespace.namespaces['a']
        styles = Styles(self.namespace, Tables(self.namespace))
        styles.theme, styles.fonts = Theme(self.namespace), Fonts(self.namespace)
        for name in ('Latin', 'Complex', 'Minor', 'Naskh', 'David', 'Times New Roman'):
            font = etree.fromstring(f'<w:font xmlns:w="{w}" w:name="{name}"/>')
            styles.fonts.fonts[name] = Family(font, {}, self.namespace.XPath, self.namespace.get)

        def resolve(rpr: str) -> tuple[object, ...]:
            style = styles.resolve_run(etree.fromstring(f'<w:r xmlns:w="{w}"><w:rPr>{rpr}</w:rPr></w:r>'))
            return style.b, style.i, style.font_size, str(style.font_family).split('"')[1]

        rpr = '<w:rFonts w:ascii="Latin" w:cs="Complex"/><w:b/><w:iCs/><w:sz w:val="20"/><w:szCs w:val="40"/>'
        self.assertEqual(resolve(rpr), (True, False, 10, 'Latin'))
        for prop in ('<w:rtl/>', '<w:cs/>'):
            self.assertEqual(resolve(rpr + prop), (False, True, 20, 'Complex'))
        self.assertEqual(resolve('<w:rFonts w:ascii="Latin"/><w:bCs/><w:sz w:val="20"/><w:rtl/>'), (True, False, 10, 'Latin'))

        fonts = '<a:latin typeface="Minor"/><a:cs typeface="{}"/><a:font script="Arab" typeface="Naskh"/><a:font script="Hebr" typeface="David"/>'
        for cs, lang, expected in (
            ('', 'ar-SA', 'Naskh'),
            ('', 'he-IL', 'David'),
            ('Complex', 'ar-SA', 'Naskh'),
            ('Complex', 'xx', 'Complex'),
            ('', '', 'Times New Roman'),
        ):
            theme = f'<a:t xmlns:a="{a}"><a:fontScheme><a:minorFont>{fonts.format(cs)}</a:minorFont></a:fontScheme></a:t>'
            styles.theme(etree.fromstring(theme), lang)
            rpr = '<w:sz w:val="20"/><w:rtl/><w:rFonts w:ascii="Latin" w:cstheme="{}"/>'
            self.assertEqual(resolve(rpr.format('minorBidi'))[-1], expected)
            self.assertEqual(resolve(rpr.format('minorHAnsi'))[-1], 'Minor')

        settings = Settings(self.namespace)
        settings(etree.fromstring(f'<w:settings xmlns:w="{w}"><w:themeFontLang w:val="en-US" w:bidi="he-IL"/></w:settings>'))
        self.assertEqual(settings.bidi_lang, 'he-IL')

        # The number of a list item is formatted like the paragraph mark, even when the runs differ
        size = '<w:rPr><w:sz w:val="{}"/></w:rPr>'
        p = etree.fromstring(
            f'<w:p xmlns:w="{w}" calibre_num_id="0:1"><w:pPr>{size.format(28)}</w:pPr><w:r>{size.format(28)}</w:r><w:r>{size.format(20)}</w:r></w:p>'
        )
        styles.cascade({p: p.findall(self.namespace.expand('w:r'))})
        self.assertEqual(styles.body_font_size, '14pt')
        # Only elements get classes, not the paragraph mark, which is also resolved
        p = etree.fromstring(f'<w:p xmlns:w="{w}" calibre_num_id="0:1"><w:pPr><w:rPr><w:i/></w:rPr></w:pPr></w:p>')
        styles.run_cache.clear()
        styles.cascade({p: []})
        styles.generate_classes()
        self.assertNotIn('italic', [css.get('font-style') for _, css in styles.classes.values()])

        # In a right-to-left paragraph the number has the complex script size
        mark = '<w:bidi/><w:rPr><w:sz w:val="48"/><w:szCs w:val="32"/></w:rPr>'
        p = etree.fromstring(f'<w:p xmlns:w="{w}" calibre_num_id="0:1"><w:pPr>{mark}</w:pPr><w:r>{size.format(28)}</w:r><w:r>{size.format(20)}</w:r></w:p>')
        styles.cascade({p: p.findall(self.namespace.expand('w:r'))})
        self.assertEqual(styles.body_font_size, '16pt')

    def list_to_html(
        self, lvl_text: str, directions: str, suffix: str = 'tab', content: str = '<w:t>item</w:t>', justification: str = 'left'
    ) -> etree._Element:
        "Convert a list with one item per character in directions, r for right-to-left and l for left-to-right"
        w = self.namespace.namespaces['w']
        numbering = (
            f'<w:numbering xmlns:w="{w}"><w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/>'
            f'<w:numFmt w:val="decimal"/><w:suff w:val="{suffix}"/><w:lvlText w:val="{lvl_text}"/>'
            f'<w:lvlJc w:val="{justification}"/><w:pPr><w:ind w:left="720" w:hanging="360"/></w:pPr>'
            '</w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num></w:numbering>'
        )
        body = ''.join(
            f'<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>{"<w:bidi/>" if d == "r" else ""}</w:pPr><w:r>{content}</w:r></w:p>'
            for d in directions
        )
        rel = f'<Relationship Id="rId2" Type="{self.namespace.names["NUMBERING"]}" Target="numbering.xml"/>'
        return self.docx_to_html(body, rel, {'word/numbering.xml': numbering.encode()})

    def test_rtl_list_direction(self) -> None:
        lists = self.list_to_html('%1.', 'rrlr').xpath('//ol')
        self.assertEqual([(x.get('dir'), len(x)) for x in lists], [('rtl', 2), (None, 1), ('rtl', 1)])
        # Splitting the list must not restart the numbering
        self.assertEqual([x[0].get('value') for x in lists], [None, '3', '4'])

    def test_custom_list_labels(self) -> None:
        def items(directions: str, suffix: str = 'tab') -> list[tuple[str | None, str, str]]:
            root = self.list_to_html('%1)', directions, suffix)
            return [(x.getparent().get('dir'), x.get('style'), x.text) for x in root.xpath('//body/div/div/span[1]')]

        style = 'display:inline-block; text-indent:0'
        hanging = f'{style}; min-width:18pt'
        self.assertEqual(items('lr'), [(None, hanging, '1)\xa0'), ('rtl', hanging, '2)\xa0')])
        # Without a tab after the label, the text follows it directly
        self.assertEqual(items('l', 'space'), [(None, style, '1)\xa0')])
        self.assertEqual(items('l', 'nothing'), [(None, style, '1)')])
        # The label must not be forced to the left of the text
        self.assertIsNone(self.list_to_html('%1)', 'r').xpath('//body/div/div/span[1]')[0].get('dir'))

    def test_list_label_justification(self) -> None:
        def item(justification: str, direction: str = 'l', suffix: str = 'tab') -> tuple[str, str, str]:
            root = self.list_to_html('%1)', direction, suffix, justification=justification)
            label = root.xpath('//body/div/div/span[1]')[0]
            css = root.xpath('//body/div/div')[0].get('class')
            text_indent = re.search(rf'\.{css} {{[^}}]*text-indent: ([^;\n]+)', self.output_css)
            assert text_indent is not None
            return (
                text_indent.group(1),
                label.get('style').partition('text-indent:0; ')[2],
                label.text + '|' + ''.join(label.getparent().itertext())[len(label.text) :],
            )

        # The indent is 36pt and the hanging indent 18pt, so labels are aligned 18pt from the margin
        self.assertEqual(item('left'), ('-18pt', 'min-width:18pt', '1)\xa0|item'))
        self.assertEqual(item('right'), ('-36pt', 'text-align:right; min-width:18pt; margin-right:18pt', '1)|item'))
        self.assertEqual(item('end', 'r'), ('-36pt', 'text-align:left; min-width:18pt; margin-left:18pt', '1)|item'))
        self.assertEqual(item('right', suffix='space'), ('-36pt', 'text-align:right; min-width:18pt', '1)|\xa0item'))
        self.assertEqual(item('center'), ('-36pt', 'text-align:center; min-width:36pt', '1)\xa0|item'))

    def test_list_item_leading_tab(self) -> None:
        root = self.list_to_html('%1)', 'l', content='<w:tab/><w:t>item</w:t>')
        self.assertEqual(len(root.xpath('//body/div/div//span[@class="tab"]')), 1)

    def test_drop_cap_side(self) -> None:
        # The side depends only on w:xAlign, as in Word
        for ppr, align, side, padding in (
            ('', '', 'left', 'right'),
            ('<w:bidi/>', '', 'left', 'right'),
            ('<w:bidi/>', 'right', 'right', 'left'),
            ('', 'right', 'right', 'left'),
        ):
            x_align = f' w:xAlign="{align}"' if align else ''
            frame_pr = f'<w:framePr w:dropCap="drop" w:lines="3" w:wrap="around" w:vAnchor="text" w:hAnchor="text"{x_align}/>'
            body = f'<w:p><w:pPr>{frame_pr}{ppr}</w:pPr><w:r><w:t>A</w:t></w:r></w:p><w:p><w:pPr>{ppr}</w:pPr><w:r><w:t>bc</w:t></w:r></w:p>'
            root = self.docx_to_html(body, '')
            css = root.xpath('//body/div')[0].get('class')
            rule = re.search(rf'\.{css} {{([^}}]*)}}', self.output_css)
            assert rule is not None
            self.assertIn(f'float: {side}', rule.group(1))
            self.assertIn(f'padding-{padding}: 0.2em', rule.group(1))

    def test_index_field(self) -> None:
        def run(text: str) -> str:
            return f'<w:r><w:t>{text}</w:t></w:r>'

        def fld(kind: str) -> str:
            return f'<w:r><w:fldChar w:fldCharType="{kind}"/></w:r>'

        def instr(text: str) -> str:
            return f'<w:r><w:instrText>{text}</w:instrText></w:r>'

        def p(content: str) -> str:
            return f'<w:p>{content}</w:p>'

        def texts(*paragraphs: str, instructions: str = 'INDEX \\c "1"') -> list[str]:
            xe = p(run('word') + fld('begin') + instr('XE "entry"') + fld('end'))
            body = ''.join(paragraphs).replace('BEGIN', fld('begin') + instr(instructions) + fld('separate')).replace('END', fld('end'))
            root = self.docx_to_html(xe + body, '')
            return [t for x in root.xpath('//body/*') if (t := ''.join(x.itertext()).strip())]

        # The layout Word uses, with and without text around the field
        self.assertEqual(texts(p('BEGIN' + run('old1')), p(run('old2')), p('END')), ['word', 'entry'])
        self.assertEqual(texts(p(run('a') + 'BEGIN' + run('old1')), p('END' + run('z'))), ['word', 'a', 'entry', 'z'])
        # The whole field in a single paragraph
        self.assertEqual(texts(p('BEGIN' + run('old') + 'END')), ['word', 'entry'])
        self.assertEqual(texts(p(run('a') + 'BEGIN' + run('old') + 'END')), ['word', 'a', 'entry'])
        self.assertEqual(texts(p('BEGIN' + run('old') + 'END' + run('z'))), ['word', 'entry', 'z'])
        simple = f'<w:fldSimple w:instr="INDEX \\c 1">{run("old")}</w:fldSimple>'
        self.assertEqual(texts(p(simple)), ['word', 'entry'])
        # With no matching entries, what Word generated is kept
        self.assertEqual(texts(p('BEGIN' + run('none')), p('END'), instructions='INDEX \\b missing'), ['word', 'none'])

    def test_rtl_toc_levels(self) -> None:
        from lxml.html.builder import A

        from calibre.ebooks.docx.styles import Styles
        from calibre.ebooks.docx.tables import Tables
        from calibre.ebooks.docx.toc import from_toc

        w = self.namespace.namespaces['w']
        entries = ''.join(f'<w:p><w:pPr><w:bidi/><w:ind w:left="{start}" w:right="{end}"/></w:pPr><w:hyperlink/></w:p>' for start, end in ((0, 720), (720, 0)))
        doc = etree.fromstring(
            f'<w:body xmlns:w="{w}"><w:p><w:r><w:fldChar w:fldCharType="begin"/><w:instrText>TOC \\h</w:instrText></w:r></w:p>{entries}</w:body>'
        )
        links = {x: A(text, href=f'#{text}') for x, text in zip(self.xpath('//w:hyperlink', doc), ('parent', 'child'))}
        styles = Styles(self.namespace, Tables(self.namespace))
        toc = from_toc(doc, links, styles, {}, DevNull(), self.namespace)
        assert toc is not None
        self.assertEqual([(x.text, [y.text for y in x]) for x in toc], [('parent', ['child'])])

    def test_line_height_at_least(self) -> None:
        # atLeast line heights must scale with the font size, otherwise lines
        # overlap when the font size is changed, for example by PDF Output
        from calibre.ebooks.docx.block_styles import ParagraphStyle, read_spacing
        from calibre.ebooks.docx.char_styles import RunStyle
        from calibre.ebooks.docx.styles import resolve_line_height_at_least

        w = self.namespace.namespaces['w']

        def line_height(spacing: str, font_size: float | None = None, run_font_sizes: tuple[float, ...] = ()) -> str | None:
            ppr = etree.fromstring(f'<w:pPr xmlns:w="{w}"><w:spacing {spacing}/></w:pPr>')
            style = ParagraphStyle(self.namespace)
            read_spacing(ppr, style, self.namespace.XPath, self.namespace.get)
            if font_size is not None:
                style.font_size = font_size
            run_styles = []
            for sz in run_font_sizes:
                rs = RunStyle(self.namespace)
                rs.font_size = sz
                run_styles.append(rs)
            resolve_line_height_at_least(style, 12, run_styles)
            return style.css.get('line-height')

        self.assertIsNone(line_height('w:line="288" w:lineRule="atLeast"'))
        self.assertEqual(line_height('w:line="384" w:lineRule="atLeast"'), '1.6')
        self.assertEqual(line_height('w:line="384" w:lineRule="atLeast"', font_size=8), '2.4')
        self.assertEqual(line_height('w:line="288" w:lineRule="exact"'), '14.4pt')
        self.assertEqual(line_height('w:line="360"'), '1.5')
        # Runs with different font sizes cannot use a relative line height
        self.assertEqual(line_height('w:line="480" w:lineRule="atLeast"', run_font_sizes=(16,)), '24pt')
        self.assertIsNone(line_height('w:line="480" w:lineRule="atLeast"', run_font_sizes=(20,)))

    def test_table_without_properties(self) -> None:
        # Tables without a tblPr element must be the same as tables with an empty one
        from calibre.ebooks.docx.tables import CellStyle, RowStyle, Table

        w = self.namespace.namespaces['w']
        styles = cast('Styles', SimpleNamespace(get=lambda style_id: None))

        def css(tblPr: str) -> list[dict[str, str]]:
            row = '<w:tr><w:tc><w:p/></w:tc><w:tc><w:p/></w:tc></w:tr>'
            nested = f'<w:tr><w:tc><w:tbl>{tblPr}{row}</w:tbl><w:p/></w:tc></w:tr>'
            tbl = etree.fromstring(f'<w:tbl xmlns:w="{w}">{tblPr}<w:tblGrid/>{row}{row}{nested}</w:tbl>')
            table = Table(self.namespace, tbl, styles, {})
            ans = []
            for t in (table, *table.sub_tables.values()):
                ans.append(t.table_style.css)
                ans.extend(x.css for x in t.style_map.values() if isinstance(x, (RowStyle, CellStyle)))
            return ans

        ans = css('')
        self.assertEqual(len(ans), 13)  # two tables, four rows and seven cells
        self.assertEqual(ans, css('<w:tblPr/>'))

    def test_table_invalid_band_size(self) -> None:
        from calibre.ebooks.docx.block_styles import inherit
        from calibre.ebooks.docx.tables import TableStyle

        w = self.namespace.namespaces['w']
        for val in ('0', '-1', 'x'):
            tblPr = etree.fromstring(f'<w:tblPr xmlns:w="{w}"><w:tblStyleRowBandSize w:val="{val}"/><w:tblStyleColBandSize w:val="{val}"/></w:tblPr>')
            style = TableStyle(self.namespace, tblPr)
            # invalid values are ignored, so that the value from the table style or the default is used
            self.assertEqual((style.row_band_size, style.col_band_size), (inherit, inherit), val)

    def test_table_style_inheritance(self) -> None:
        # Values not specified in a tblPr element must not replace the values from the table style
        from calibre.ebooks.docx.tables import Table, TableStyle

        w = self.namespace.namespaces['w']

        def table_style(tblPr: str) -> TableStyle:
            return TableStyle(self.namespace, etree.fromstring(f'<w:style xmlns:w="{w}" w:type="table">{tblPr}</w:style>')[0])

        parent = table_style('<w:tblPr><w:tblStyleRowBandSize w:val="2"/><w:tblStyleColBandSize w:val="3"/><w:tblLook w:val="0620"/></w:tblPr>')
        child = table_style('<w:tblPr/>')
        child.resolve_based_on(parent)
        styles = cast('Styles', SimpleNamespace(get=lambda style_id: SimpleNamespace(table_style=child, paragraph_style=None, character_style=None)))

        def values(direct: str) -> tuple[object, ...]:
            tbl = etree.fromstring(f'<w:tbl xmlns:w="{w}"><w:tblPr><w:tblStyle w:val="s"/>{direct}</w:tblPr></w:tbl>')
            ts = Table(self.namespace, tbl, styles, {}).table_style
            return ts.row_band_size, ts.col_band_size, ts.look

        self.assertEqual(values(''), (2, 3, 0x620))
        self.assertEqual(values('<w:tblStyleRowBandSize w:val="4"/><w:tblLook w:val="0000"/>'), (4, 3, 0))

    def test_table_look_attributes(self) -> None:
        from calibre.ebooks.docx.tables import TableStyle

        w = self.namespace.namespaces['w']

        def look(attrs: str) -> object:
            tblPr = etree.fromstring(f'<w:tblPr xmlns:w="{w}"><w:tblLook {attrs}/></w:tblPr>')
            return TableStyle(self.namespace, tblPr).look

        names = ('firstRow', 'lastRow', 'firstColumn', 'lastColumn', 'noHBand', 'noVBand')
        for i, name in enumerate(names):
            self.assertEqual(look(f'w:{name}="1"'), 0x20 << i, name)
        self.assertEqual(look(' '.join(f'w:{name}="true"' for name in names)), 0x7E0)
        self.assertEqual(look('w:val="04A0"'), 0x4A0)
        # the separate attributes take precedence over w:val
        self.assertEqual(look('w:val="04A0" w:firstRow="0" w:lastRow="1"'), 0x4C0)

    def test_bidi_table_borders_swapped(self) -> None:
        from calibre.ebooks.docx.tables import CellStyle, Table

        w = self.namespace.namespaces['w']
        styles = cast('Styles', SimpleNamespace(get=lambda style_id: None))
        tbl = etree.fromstring(
            f'<w:tbl xmlns:w="{w}"><w:tblPr><w:bidiVisual/><w:tblBorders>'
            '<w:left w:val="single" w:sz="8" w:color="FF0000"/>'
            '</w:tblBorders></w:tblPr><w:tr>'
            '<w:tc><w:tcPr><w:tcBorders>'
            '<w:left w:val="single" w:sz="8" w:space="6" w:color="FF0000"/>'
            '</w:tcBorders></w:tcPr><w:p/></w:tc>'
            '<w:tc><w:tcPr><w:tcBorders>'
            '<w:left w:val="single" w:sz="8" w:color="FF0000"/>'
            '<w:right w:val="dashed" w:sz="16" w:color="0000FF"/>'
            '</w:tcBorders></w:tcPr><w:p/></w:tc>'
            '</w:tr></w:tbl>'
        )
        table = Table(self.namespace, tbl, styles, {})
        one_sided, two_sided = [x.css for x in table.style_map.values() if isinstance(x, CellStyle)]
        self.assertEqual(table.table_style.css.get('border-right-color'), '#FF0000')
        self.assertNotIn('border-left-color', table.table_style.css)

        self.assertEqual(one_sided.get('border-right-style'), 'solid')
        self.assertEqual(one_sided.get('border-right-color'), '#FF0000')
        self.assertEqual(one_sided.get('border-right-width'), '1pt')
        self.assertNotIn('border-left-style', one_sided)
        self.assertNotIn('border-left-color', one_sided)
        self.assertNotIn('border-left-width', one_sided)
        self.assertEqual(one_sided.get('padding-right'), '6pt')
        self.assertEqual(one_sided.get('padding-left'), '5.75pt')

        self.assertEqual(two_sided.get('border-right-style'), 'solid')
        self.assertEqual(two_sided.get('border-right-color'), '#FF0000')
        self.assertEqual(two_sided.get('border-right-width'), '1pt')
        self.assertEqual(two_sided.get('border-left-style'), 'dashed')
        self.assertEqual(two_sided.get('border-left-color'), '#0000FF')
        self.assertEqual(two_sided.get('border-left-width'), '2pt')

    def test_numbering_overrides(self) -> None:
        from calibre.ebooks.docx.numbering import Numbering

        w = self.namespace.namespaces['w']
        root = etree.fromstring(f'''<w:numbering xmlns:w="{w}">
        <w:abstractNum w:abstractNumId="0">
        <w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/></w:lvl>
        <w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/></w:lvl>
        </w:abstractNum>
        <w:num w:numId="1"><w:abstractNumId w:val="0"/>
        <w:lvlOverride w:ilvl="0"><w:startOverride w:val="5"/></w:lvlOverride>
        <w:lvlOverride w:ilvl="1"><w:startOverride w:val="7"/></w:lvlOverride>
        <w:lvlOverride><w:lvl w:ilvl="2"><w:start w:val="3"/><w:numFmt w:val="upperRoman"/><w:lvlText w:val="%3."/></w:lvl></w:lvlOverride>
        </w:num></w:numbering>''')
        numbering = Numbering(self.namespace)
        styles = cast('Styles', SimpleNamespace(numbering_style_links={}))  # only numbering_style_links is used
        numbering(root, styles, {})
        self.assertEqual(numbering.starts['1'], {0: 5, 1: 7, 2: 3})
        self.assertEqual(numbering.instances['1'].levels[2].fmt, 'upper-roman')

    def test_numbering_override_replaces_level(self) -> None:
        from calibre.ebooks.docx.numbering import Numbering

        w = self.namespace.namespaces['w']
        root = etree.fromstring(f'''<w:numbering xmlns:w="{w}">
        <w:abstractNum w:abstractNumId="0">
        <w:lvl w:ilvl="0"><w:start w:val="5"/><w:numFmt w:val="decimal"/><w:lvlRestart w:val="0"/>\
<w:pStyle w:val="S"/><w:suff w:val="space"/><w:lvlText w:val="%1)"/></w:lvl>
        <w:lvl w:ilvl="1"><w:numFmt w:val="bullet"/><w:lvlText w:val="-"/><w:lvlPicBulletId w:val="0"/></w:lvl>
        <w:lvl w:ilvl="2"><w:numFmt w:val="decimal"/><w:lvlText w:val="%3)"/></w:lvl>
        <w:lvl w:ilvl="3"><w:numFmt w:val="decimal"/></w:lvl>
        <w:lvl w:ilvl="4"><w:lvlText w:val="(%5)"/></w:lvl>
        </w:abstractNum>
        <w:num w:numId="1"><w:abstractNumId w:val="0"/>
        <w:lvlOverride w:ilvl="0"><w:lvl w:ilvl="0"><w:numFmt w:val="bullet"/><w:lvlText w:val="*"/></w:lvl></w:lvlOverride>
        <w:lvlOverride w:ilvl="1"><w:lvl w:ilvl="1"><w:lvlText w:val="%2."/></w:lvl></w:lvlOverride>
        <w:lvlOverride w:ilvl="2"><w:lvl w:ilvl="2"><w:numFmt w:val="decimal"/></w:lvl></w:lvlOverride>
        </w:num></w:numbering>''')
        numbering = Numbering(self.namespace)
        styles = cast('Styles', SimpleNamespace(numbering_style_links={}))
        numbering(root, styles, {})
        bullet, number, unlabelled, no_text, no_format = (numbering.instances['1'].levels[i] for i in range(5))
        self.assertEqual((bullet.is_numbered, bullet.num_template, bullet.bullet_template), (False, None, '*'))
        self.assertEqual((bullet.start, bullet.restart, bullet.para_link, bullet.suffix), (0, 0, 'S', 'tab'))
        self.assertEqual((number.is_numbered, number.fmt, number.bullet_template, number.pic_id), (True, 'decimal', None, None))
        for level in (unlabelled, no_text):
            self.assertEqual((level.fmt, level.num_template, level.bullet_template), ('none', None, None))
        self.assertEqual((no_format.is_numbered, no_format.num_template), (True, '(%5)'))
        # the instance must not modify the abstract definition
        self.assertEqual(numbering.definitions['0'].levels[0].bullet_template, None)

    def test_list_number_formats(self) -> None:
        from lxml.html import fromstring

        from calibre.ebooks.docx.numbering import Numbering

        w = self.namespace.namespaces['w']

        def lvl(ilvl: int, fmt: str, text: str, extra: str) -> str:
            return f'<w:lvl w:ilvl="{ilvl}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>{extra}<w:lvlText w:val="{text}"/></w:lvl>'

        def convert(levels: tuple[tuple[str, str, str], ...], items: tuple[int, ...], override: str = '') -> tuple[Numbering, list[str]]:
            lvls = ''.join(lvl(i, *x) for i, x in enumerate(levels))
            root = etree.fromstring(
                f'<w:numbering xmlns:w="{w}"><w:abstractNum w:abstractNumId="0">{lvls}</w:abstractNum>'
                f'<w:num w:numId="1"><w:abstractNumId w:val="0"/>{override}</w:num></w:numbering>'
            )
            numbering = Numbering(self.namespace)
            body = fromstring('<body>' + '<p>x</p>' * len(items) + '</body>')
            paras = body.findall('.//p')
            # a duck-typed stand-in, with only the attributes needed for lists
            styles = cast(
                'Styles', SimpleNamespace(numbering_style_links={}, para_cache={p: SimpleNamespace(css={}, numbering_text_indent=None) for p in paras})
            )
            numbering(root, styles, {})
            numbering.apply_markup([(p, '1', ilvl) for p, ilvl in zip(paras, items)], body, styles, {p: p for p in paras}, cast('Images', None))
            return numbering, [(p[0].text or '').rstrip('\xa0') for p in paras]

        def numbers(levels: tuple[tuple[str, str, str], ...], items: tuple[int, ...], override: str = '') -> list[str]:
            return convert(levels, items, override)[1]

        items = (0, 1, 1, 2, 0, 1, 2)
        # Every number uses the format of its own level
        levels = (('upperRoman', 'Article %1.', ''), ('decimal', '%1.%2', ''), ('lowerLetter', '%1.%2(%3)', ''))
        self.assertEqual(numbers(levels, items), ['Article I.', 'I.1', 'I.2', 'I.2(a)', 'Article II.', 'II.1', 'II.1(a)'])
        # Legal numbering uses decimal numbers for all levels, except for zero padded levels
        legal = '<w:isLgl/>'
        levels = (('upperRoman', 'Article %1.', ''), ('decimalZero', 'Section %1.%2', legal), ('lowerLetter', '%1.%2.%3', legal))
        self.assertEqual(numbers(levels, items), ['Article I.', 'Section 1.01', 'Section 1.02', '1.02.1', 'Article II.', 'Section 2.01', '2.01.1'])
        levels = (('upperRoman', 'Article %1.', ''), ('decimalZero', 'Section %1.%2', '<w:isLgl w:val="0"/>'))
        self.assertEqual(numbers(levels, (0, 1)), ['Article I.', 'Section I.01'])
        # Levels without numbers add nothing to the numbers of the levels below them
        for fmt in ('none', 'bullet'):
            for extra in ('', legal):
                levels = ((fmt, 'x', ''), ('decimal', '%1.%2)', extra))
                self.assertEqual(numbers(levels, (0, 1)), ['x', '.1)'])
        # Legal numbering also applies to simple lists, which are numbered using CSS
        levels = (('upperRoman', '%1.', legal), ('decimalZero', '%2.', legal), ('none', '%3.', legal), ('lowerLetter', '%4.', ''))
        numbering = convert(levels, ())[0]
        css = [x.css(cast('Images', None), {}, {})['list-style-type'] for x in numbering.instances['1'].levels.values()]
        self.assertEqual(css, ['decimal', 'decimal-leading-zero', 'none', 'lower-alpha'])
        # An override replaces legal numbering along with the rest of the level
        levels = (('upperRoman', '(%1)', ''), ('lowerLetter', '%1.%2', legal))
        for extra, expected in (('', 'I.a'), ('<w:isLgl w:val="0"/>', 'I.a'), (legal, '1.1')):
            override = f'<w:lvlOverride w:ilvl="1">{lvl(1, "lowerLetter", "%1.%2", extra)}</w:lvlOverride>'
            self.assertEqual(numbers(levels, (0, 1), override), ['(I)', expected])
        # Numbers with more than one digit or letter
        self.assertEqual(numbers((('lowerLetter', '(%1)', ''),), (0,) * 28)[24:], ['(y)', '(z)', '(aa)', '(bb)'])
        self.assertEqual(numbers((('decimalZero', '(%1)', ''),), (0,) * 10)[8:], ['(09)', '(10)'])

    def test_list_numbering_state(self) -> None:
        from lxml.html import fromstring

        from calibre.ebooks.docx.numbering import Numbering

        w = self.namespace.namespaces['w']
        templates = ('%1', '%1.%2', '%1.%2.%3', '%1.%2.%3.%4')

        def abstract(an_id: int = 0, restarts: tuple[str, ...] = ('', '', '', ''), starts: tuple[int, ...] = (1, 1, 1, 1)) -> str:
            levels = ''.join(
                f'<w:lvl w:ilvl="{i}"><w:start w:val="{start}"/><w:numFmt w:val="decimal"/>'
                f'{f'<w:lvlRestart w:val="{restart}"/>' if restart else ""}<w:lvlText w:val="{template}"/></w:lvl>'
                for i, (template, restart, start) in enumerate(zip(templates, restarts, starts, strict=True))
            )
            return f'<w:abstractNum w:abstractNumId="{an_id}">{levels}</w:abstractNum>'

        def num(num_id: int, an_id: int = 0, overrides: dict[int, int] | None = None) -> str:
            ov = ''.join(f'<w:lvlOverride w:ilvl="{i}"><w:startOverride w:val="{v}"/></w:lvlOverride>' for i, v in (overrides or {}).items())
            return f'<w:num w:numId="{num_id}"><w:abstractNumId w:val="{an_id}"/>{ov}</w:num>'

        def check(definitions: str, items: str, expected: str) -> None:
            "items are numId:level pairs, the expected labels are what Microsoft Word shows"
            body = fromstring('<body>' + '<p>x</p>' * len(items.split()) + '</body>')
            paras = list(body)
            # a duck-typed stand-in, with only the attributes needed for lists
            para_cache = {p: SimpleNamespace(css={}, numbering_text_indent=None) for p in paras}
            styles = cast('Styles', SimpleNamespace(numbering_style_links={'MyList': '1'}, para_cache=para_cache))
            numbering = Numbering(self.namespace)
            numbering(etree.fromstring(f'<w:numbering xmlns:w="{w}">{definitions}</w:numbering>'), styles, {})
            numbered = [(p, num_id, int(ilvl)) for p, (num_id, _, ilvl) in zip(paras, (x.partition(':') for x in items.split()), strict=True)]
            numbering.apply_markup(numbered, body, styles, {p: p for p in paras}, cast('Images', None))
            self.assertEqual(' '.join((p[0].text or '').strip() if len(p) else '-' for p in paras), expected)

        with self.subTest('restart after any higher level'):
            check(abstract() + num(1), '1:0 1:1 1:2 1:0 1:2 1:1', '1 1.1 1.1.1 2 2.1.1 2.2')
            check(abstract(restarts=('', '', '1', '')) + num(1), '1:0 1:1 1:2 1:1 1:2 1:0 1:2', '1 1.1 1.1.1 1.2 1.2.2 2 2.1.1')
        with self.subTest('skipped levels'):
            check(abstract(starts=(1, 5, 1, 1)) + num(1), '1:0 1:2 1:1', '1 1.5.1 1.6')
            check(abstract() + num(1), '1:3 1:2 1:1 1:0', '1.1.1.1 1.1.2 1.2 2')
            never = abstract(restarts=('', '0', '', ''), starts=(1, 3, 1, 1)) + num(1)
            check(never, '1:2 1:1', '1.3.1 1.4')
            check(never, '1:0 1:2 1:2 1:0 1:2 1:1', '1 1.2.1 1.2.2 2 2.2.1 2.3')
        with self.subTest('instances share numbering'):
            check(abstract() + num(1) + num(2), '1:0 1:1 2:1 2:0 1:1', '1 1.1 1.2 2 2.1')
        with self.subTest('start overrides'):
            definitions = abstract() + num(1) + num(2, overrides={0: 5})
            check(definitions, '1:0 1:0 2:0 1:0 2:0', '1 2 5 6 7')
            check(definitions, '1:0 1:1 2:1 2:0 2:1', '1 1.1 1.2 5 5.1')
            # A restart uses the overridden start of the instance that causes it
            definitions = abstract() + num(1) + num(2, overrides={0: 1, 1: 1, 2: 7})
            check(definitions, '1:0 1:1 1:2 2:0 1:2 2:2 1:0 2:2 1:2', '1 1.1 1.1.1 1 1.1.7 1.1.8 2 2.1.1 2.1.2')
            # An override also uses up the overrides of higher levels
            definitions = abstract() + num(1) + num(2, overrides={0: 1, 1: 1})
            check(definitions, '1:0 1:0 2:1 2:0 2:1', '1 2 2.1 3 3.1')
            check(definitions, '1:0 1:1 1:1 2:1 2:1 2:0 2:1 1:1', '1 1.1 1.2 1.1 1.2 2 2.1 2.2')
            # Overrides are ignored for levels that are skipped before being restarted
            check(abstract() + num(2, overrides={0: 3, 1: 5}), '2:2 2:1 2:1', '1.1.1 1.5 1.6')

        def level(i: int, start: int | None = None, extra: str = '') -> str:
            s = '' if start is None else f'<w:start w:val="{start}"/>'
            return f'<w:lvl w:ilvl="{i}">{s}<w:numFmt w:val="decimal"/>{extra}<w:lvlText w:val="%{i + 1}"/></w:lvl>'

        def replacing(num_id: int, start: int | None = None, start_override: int | None = None, extra: str = '') -> str:
            so = '' if start_override is None else f'<w:startOverride w:val="{start_override}"/>'
            ov = ''.join(f'<w:lvlOverride w:ilvl="{i}">{so}{level(i, start, extra)}</w:lvlOverride>' for i in (0, 1))
            return f'<w:num w:numId="{num_id}"><w:abstractNumId w:val="0"/>{ov}</w:num>'

        with self.subTest('replaced levels'):
            base = abstract(starts=(5, 5, 1, 1))
            items = '1:0 1:1 1:1 1:0 1:1'
            # The start of a replacing level is used only after a restart
            check(base + replacing(1, 9), items, '5 9 10 6 9')
            check(base + replacing(1), items, '5 0 1 6 0')
            check(base + replacing(1, 9), '1:1 1:0 1:1', '5 10 9')
            check(base + num(2) + replacing(1, 9), '2:0 1:1 1:1 2:0 1:1', '5 5 6 6 5')
            # Except with w:startOverride, which it takes precedence over
            check(base + replacing(1, 9, 3), items, '9 9 10 10 9')
            check(base + replacing(1, start_override=3), items, '3 3 4 4 3')
            check(base + replacing(1, start_override=3), '1:1 1:0 1:1', '3 4 3')
            # A w:startOverride on any level makes all replacing levels use their start
            one = replacing(1, 9).replace('<w:lvlOverride w:ilvl="1">', '<w:lvlOverride w:ilvl="1"><w:startOverride w:val="3"/>')
            check(base + one, items, '9 9 10 10 9')
            check(base + num(2) + one, '2:0 2:0 1:0 1:0 2:0', '5 6 9 10 11')
            # w:lvlRestart in a replacing level is ignored
            check(base + replacing(1, 5, extra='<w:lvlRestart w:val="0"/>'), items, '5 5 6 6 5')
            never = abstract(restarts=('', '0', '', ''), starts=(5, 5, 1, 1))
            check(never + replacing(1, 5), items, '5 5 6 6 7')
        with self.subTest('separate definitions'):
            check(abstract(0) + abstract(1) + num(1, 0) + num(2, 1), '1:0 2:0 1:0 2:0', '1 1 2 2')
            # A definition linked to a list style is numbered separately from the style
            link = ''.join(f'<w:abstractNum w:abstractNumId="{i}"><w:numStyleLink w:val="MyList"/></w:abstractNum>' for i in (1, 2))
            check(abstract() + link + num(1) + num(2, 1) + num(3, 2), '2:0 2:0 3:0 1:0 2:0', '1 2 1 1 3')
        with self.subTest('missing list style'):
            # Paragraphs are not numbered if the style or the list of the style is missing
            for style in ('Nope', 'MyList'):
                link = f'<w:abstractNum w:abstractNumId="1"><w:numStyleLink w:val="{style}"/></w:abstractNum>'
                check(abstract() + link + num(2) + num(3, 1), '2:0 3:0 2:0', '1 - 2')


NOTES_SOURCE = '''<?xml version="1.0" encoding="utf-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>Notes</title></head><body>
<h1>Chapter One</h1>
<p>Aside<a epub:type="noteref" href="#fn1" id="fr1">[1]</a> endnote<a role="doc-noteref" href="#en1"
id="er1"><sup>2</sup></a> heuristic<sup><a href="#hn1" id="hr1">3</a></sup>.</p>
<p>Repeat<a role="doc-noteref" href="#en1"><sup>2</sup></a> and see <a href="#plain">4</a>.</p>
<aside epub:type="footnote" id="fn1"><p><a href="#fr1">1.</a> Aside note with <i>italics</i> and a <a
href="https://calibre-ebook.com">link</a>.</p><p>Second aside para.</p></aside>
<p id="hn1"><a href="#hr1">3</a> Heuristic note.</p>
<p id="plain">Plain paragraph, not a note.</p>
<h1>Chapter Two</h1>
<p>Body of chapter two.</p>
<section epub:type="endnotes"><h2>Endnotes</h2>
<ol><li id="en1"><p>Endnote text. <a href="#er1" role="doc-backlink">\u21a9</a></p></li></ol>
</section>
</body></html>'''

FALSE_POSITIVES_SOURCE = '''<html><head><title>Not notes</title></head><body>
<h1>Contents</h1>
<p id="t1"><a href="#c1">1</a></p>
<h2 id="c1"><a href="#t1">1</a></h2>
<p>Chapter text that must stay.</p>
<p>Two notes in one paragraph<sup><a href="#m1" id="mr1">1</a></sup><sup><a href="#m2" id="mr2">2</a></sup>
and a not superscript cross reference <a href="#x1" id="xr1">3</a>.</p>
<p><a id="m1" href="#mr1">1</a> First note in shared paragraph.<br/><a id="m2" href="#mr2">2</a> Second note in shared paragraph.</p>
<p id="x1"><a href="#xr1">back</a> Cross referenced paragraph.</p>
<p>Superscript link without a link back<sup><a href="#y1">4</a></sup>.</p>
<p id="y1">Paragraph without a link back.</p>
</body></html>'''


class TestNotes(BaseTest):
    def convert(self, source: str, notes: str = 'footnotes', suffix: str = 'xhtml') -> tuple[Path, TemporaryDirectory]:
        from calibre.ebooks.conversion.plumber import Plumber

        tdir = TemporaryDirectory()
        base = Path(tdir.name)
        src, docx = base / f'input.{suffix}', base / 'output.docx'
        src.write_text(source, encoding='utf-8')
        plumber = Plumber(str(src), str(docx), DevNull())
        plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3), ('docx_notes', notes, 3)])
        plumber.run()
        return docx, tdir

    def parts(self, docx: Path) -> dict[str, etree._Element]:
        with ZipFile(docx) as zf:
            return {name: etree.fromstring(zf.read(name)) for name in zf.namelist() if name.endswith(('.xml', '.rels'))}

    def paragraphs(self, root: etree._Element) -> list[str]:
        return [''.join(self.xpath('.//w:t/text()', p)) for p in self.xpath('.//w:p', root)]

    def notes(self, root: etree._Element, tag: str = 'footnote') -> dict[str, list[str]]:
        return {n.get(self.namespace.expand('w:id')): self.paragraphs(n) for n in self.xpath(f'./w:{tag}[not(@w:type)]', root)}

    def test_notes(self) -> None:
        docx, tdir = self.convert(NOTES_SOURCE)
        with tdir:
            parts = self.parts(docx)
            document, footnotes = parts['word/document.xml'], parts['word/footnotes.xml']
            body = self.paragraphs(document)
            self.assertEqual(
                self.notes(footnotes),
                {
                    '1': [' Aside note with italics and a link.', 'Second aside para.'],
                    '2': [' Endnote text. '],
                    '3': [' Heuristic note.'],
                },
            )
            self.assertEqual(self.xpath('//w:footnoteReference/@w:id', document), ['1', '2', '3'])
            self.assertIn('Aside endnote heuristic.', body)
            self.assertIn('Repeat2 and see 4.', body)
            self.assertIn('Plain paragraph, not a note.', body)
            self.assertNotIn('Endnotes', body)
            self.assertFalse([p for p in body if 'Heuristic note' in p or 'Aside note' in p or 'Endnote text' in p])
            # The second reference to a note is a NOTEREF field pointing to the first reference
            fields = self.xpath('//w:fldSimple/@w:instr', document)
            self.assertEqual(len(fields), 1)
            bmark = fields[0].split()[1]
            self.assertIn(bmark, self.xpath('//w:bookmarkStart[following-sibling::w:r[1]/w:footnoteReference[@w:id="2"]]/@w:name', document))
            # Links inside notes need the relationships for the notes part
            rels = parts['word/_rels/footnotes.xml.rels']
            rid = self.xpath('//w:footnote//w:hyperlink/@r:id', footnotes)[0]
            self.assertEqual(rels.xpath('//*[@Id=$rid]/@Target', rid=rid), ['https://calibre-ebook.com'])
            self.assertTrue(self.xpath('//w:style[@w:styleId="FootnoteReference"]', parts['word/styles.xml']))
            ctypes = parts['[Content_Types].xml']
            self.assertTrue(ctypes.xpath('//*[@PartName="/word/footnotes.xml"]'))

    def test_endnotes_and_links(self) -> None:
        docx, tdir = self.convert(NOTES_SOURCE, notes='endnotes')
        with tdir:
            parts = self.parts(docx)
            self.assertNotIn('word/footnotes.xml', parts)
            self.assertEqual(len(self.notes(parts['word/endnotes.xml'], 'endnote')), 3)
            self.assertEqual(self.xpath('//w:endnoteReference/@w:id', parts['word/document.xml']), ['1', '2', '3'])
            self.assertEqual(self.xpath('//w:sectPr/w:endnotePr/w:numFmt/@w:val', parts['word/document.xml']), ['decimal'])
        docx, tdir = self.convert(NOTES_SOURCE, notes='links')
        with tdir:
            parts = self.parts(docx)
            self.assertNotIn('word/footnotes.xml', parts)
            self.assertNotIn('word/endnotes.xml', parts)
            self.assertIn('Endnotes', self.paragraphs(parts['word/document.xml']))

    def test_false_positives(self) -> None:
        docx, tdir = self.convert(FALSE_POSITIVES_SOURCE, suffix='html')
        with tdir:
            parts = self.parts(docx)
            self.assertNotIn('word/footnotes.xml', parts)
            body = self.paragraphs(parts['word/document.xml'])
            for text in ('Chapter text that must stay.', 'Cross referenced paragraph.', 'Paragraph without a link back.'):
                self.assertTrue([p for p in body if text in p], text)
            self.assertTrue([p for p in body if 'First note in shared paragraph' in p and 'Second note' in p])

    def test_leading_decimal_in_note(self) -> None:
        docx, tdir = self.convert(
            '<html><body><p>Measurement <a role="doc-noteref" id="r1" href="#n1">1</a></p>'
            '<p role="doc-footnote" id="n1"><a role="doc-backlink" href="#r1">1</a> .75 mm at the centre.</p></body></html>',
            suffix='html',
        )
        with tdir:
            self.assertEqual(self.notes(self.parts(docx)['word/footnotes.xml']), {'1': [' .75 mm at the centre.']})

    def test_superscript_backlink(self) -> None:
        docx, tdir = self.convert(
            '<html><body><p>Main story<sup><a role="doc-noteref" id="r1" href="#n1">1</a></sup> continues.</p>'
            '<p role="doc-footnote" id="n1"><sup><a role="doc-backlink" href="#r1">1</a></sup> Note text.</p></body></html>',
            suffix='html',
        )
        with tdir:
            parts = self.parts(docx)
            self.assertEqual(self.notes(parts['word/footnotes.xml']), {'1': [' Note text.']})
            self.assertIn('Main story continues.', self.paragraphs(parts['word/document.xml']))

    def test_docx_html_docx_roundtrip(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        docx, tdir = self.convert(NOTES_SOURCE)
        with tdir:
            base = Path(tdir.name)
            htmlz, docx2 = base / 'roundtrip.htmlz', base / 'roundtrip.docx'
            Plumber(str(docx), str(htmlz), DevNull()).run()
            with ZipFile(htmlz) as zf:
                html = zf.read('index.html')
            self.assertEqual(html.count(b'role="doc-noteref"'), 3)
            plumber = Plumber(str(htmlz), str(docx2), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            parts = self.parts(docx2)
            document = parts['word/document.xml']
            self.assertEqual(self.xpath('//w:footnoteReference/@w:id', document), ['1', '2', '3'])
            notes = self.notes(parts['word/footnotes.xml'])
            self.assertEqual(
                [[x.strip() for x in v] for v in notes.values()],
                [
                    ['Aside note with italics and a link.', 'Second aside para.'],
                    ['Endnote text.'],
                    ['Heuristic note.'],
                ],
            )
            body = self.paragraphs(document)
            # The Notes section created by DOCX Input must not be present
            self.assertNotIn('Notes', body)
            self.assertFalse([p for p in body if '\u2190' in p])


def note_pr(tag: str, restart: str | None = None, start: int | None = None, fmt: str | None = None) -> str:
    ans = '' if fmt is None else f'<w:numFmt w:val="{fmt}"/>'
    ans += '' if start is None else f'<w:numStart w:val="{start}"/>'
    ans += '' if restart is None else f'<w:numRestart w:val="{restart}"/>'
    return f'<w:{tag}>{ans}</w:{tag}>' if ans else ''


def fpr(restart: str | None = None, start: int | None = None, fmt: str | None = None) -> str:
    return note_pr('footnotePr', restart, start, fmt)


def epr(restart: str | None = None, start: int | None = None, fmt: str | None = None) -> str:
    return note_pr('endnotePr', restart, start, fmt)


class TestNoteNumbering(unittest.TestCase):
    W = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
    R = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'

    def convert(self, *sections: str | tuple[str, str], settings: str = '') -> tuple[list[str], list[str]]:
        """Convert a DOCX file with the specified sections. Each section is a
        string of note references, f for a footnote, e for an endnote, c for a
        footnote with a custom mark and n for a footnote that references an endnote,
        optionally paired with the XML for the section's note properties.
        settings is the XML for the document wide note properties. Returns
        the text of the note references and the note bodies in the notes
        section, in order."""
        from calibre.ebooks.docx.to_html import Convert

        ns = f'xmlns:w="{self.W}" xmlns:r="{self.R}"'
        body: list[str] = []
        notes: dict[str, list[str]] = {'f': [], 'e': []}
        for i, section in enumerate(sections):
            refs, props = (section, '') if isinstance(section, str) else section
            for kind in refs:
                tag = 'endnote' if kind == 'e' else 'footnote'
                fid = sum(map(len, notes.values())) + 1
                ref, note_text = f'<w:{tag}Reference w:id="{fid}"/>', f'<w:t>{tag} {fid}</w:t>'
                if kind == 'c':  # custom mark in the same run as the reference
                    ref = f'<w:{tag}Reference w:customMarkFollows="1" w:id="{fid}"/><w:t>*</w:t>'
                elif kind == 'n':  # a note that references an endnote
                    nid = fid + 1
                    notes['e'].append(f'<w:endnote w:id="{nid}"><w:p><w:r><w:t>endnote {nid}</w:t></w:r></w:p></w:endnote>')
                    note_text += f'<w:endnoteReference w:id="{nid}"/>'
                body.append(f'<w:p><w:r><w:t>Text {fid}</w:t></w:r><w:r>{ref}</w:r></w:p>')
                notes['f' if tag == 'footnote' else 'e'].append(f'<w:{tag} w:id="{fid}"><w:p><w:r>{note_text}</w:r></w:p></w:{tag}>')
            sect = f'<w:sectPr>{props}</w:sectPr>'
            body.append(sect if i == len(sections) - 1 else f'<w:p><w:pPr>{sect}</w:pPr></w:p>')
        rel = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'
        files = {
            '[Content_Types].xml': (
                '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                '<Default Extension="xml" ContentType="application/xml"/></Types>'
            ),
            '_rels/.rels': (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="word/document.xml"/></Relationships>'
            ),
            'word/_rels/document.xml.rels': (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{rel}/footnotes" Target="footnotes.xml"/>'
                f'<Relationship Id="rId2" Type="{rel}/endnotes" Target="endnotes.xml"/>'
                f'<Relationship Id="rId3" Type="{rel}/settings" Target="settings.xml"/></Relationships>'
            ),
            'word/document.xml': f'<w:document {ns}><w:body>{"".join(body)}</w:body></w:document>',
            'word/footnotes.xml': f'<w:footnotes {ns}>{"".join(notes["f"])}</w:footnotes>',
            'word/endnotes.xml': f'<w:endnotes {ns}>{"".join(notes["e"])}</w:endnotes>',
            'word/settings.xml': f'<w:settings {ns}>{settings}</w:settings>',
        }
        with TemporaryDirectory() as tdir:
            path = Path(tdir) / 'input.docx'
            with ZipFile(path, 'w') as zf:
                for name, data in files.items():
                    zf.writestr(name, data)
            dest = Path(tdir) / 'output'
            dest.mkdir()
            Convert(str(path), dest_dir=str(dest), log=DevNull(), detect_cover=False)()
            root = parse((dest / 'index.html').read_bytes(), return_root=True)
        refs = root.xpath('//*[local-name()="a" and @role="doc-noteref"]')
        anchors = [a.get('href') for a in refs]
        self.assertEqual(len(set(anchors)), len(anchors), 'Note anchors must be unique')
        # Every note links back to its reference, and shows the same text
        texts = {a.get('href')[1:]: ''.join(a.itertext()) for a in refs}
        listed = []
        for dl in root.xpath('//*[local-name()="dl" and @id]'):
            backlink = dl.xpath('./*[local-name()="dt"]/*[local-name()="a"]')[0]
            self.assertEqual(''.join(backlink.itertext()), '←' + texts[dl.get('id')])
            listed.append(''.join(dl.xpath('./*[local-name()="dd"]')[0].itertext()).strip())
        return [''.join(a.itertext()) for a in refs], listed

    def numbers(self, *sections: str | tuple[str, str], settings: str = '') -> list[str]:
        return self.convert(*sections, settings=settings)[0]

    def test_footnote_numbering(self) -> None:
        # Continuous numbering by default
        self.assertEqual(self.numbers('ff', 'ff'), ['1', '2', '3', '4'])
        # Document wide restart in every section
        self.assertEqual(self.numbers('ff', 'fff', settings=fpr('eachSect')), ['1', '2', '1', '2', '3'])
        # Section level properties override document wide ones
        self.assertEqual(self.numbers(('ff', fpr('eachSect')), ('ff', fpr('eachSect')), ('f', fpr('continuous'))), ['1', '2', '1', '2', '3'])
        self.assertEqual(self.numbers('ff', ('ff', fpr('continuous')), settings=fpr('eachSect')), ['1', '2', '3', '4'])
        # Restarting on every page is not possible in reflowable output, so
        # restart in every section, since sections start on a new page
        self.assertEqual(self.numbers('ff', 'ff', settings=fpr('eachPage')), ['1', '2', '1', '2'])
        # Tracked changes to section properties are ignored
        changed = f'<w:sectPrChange w:id="1" w:author="x"><w:sectPr>{fpr("continuous")}</w:sectPr></w:sectPrChange>'
        self.assertEqual(self.numbers(('f', fpr('eachSect')), ('f', fpr('eachSect') + changed), 'f'), ['1', '1', '2'])
        # Numbering starts at numStart, both initially and when restarting
        self.assertEqual(self.numbers('ff', 'ff', settings=fpr(start=5)), ['5', '6', '7', '8'])
        self.assertEqual(self.numbers('ff', 'ff', settings=fpr('eachSect', 3)), ['3', '4', '3', '4'])
        # Number formats, which can change per section
        self.assertEqual(self.numbers('ff', ('ff', fpr(fmt='upperLetter')), settings=fpr(fmt='lowerRoman')), ['i', 'ii', 'C', 'D'])

    def test_endnote_numbering(self) -> None:
        # Footnotes and endnotes are numbered independently, endnotes use
        # lower case roman numerals by default and are listed after footnotes
        refs, listed = self.convert('fef', 'ef')
        self.assertEqual(refs, ['1', 'i', '2', 'ii', '3'])
        self.assertEqual(listed, ['footnote 1', 'footnote 3', 'footnote 5', 'endnote 2', 'endnote 4'])
        # Endnote properties are independent of footnote properties
        self.assertEqual(self.numbers('fe', 'fe', settings=fpr('eachSect') + epr(fmt='decimal')), ['1', '1', '1', '2'])
        self.assertEqual(self.numbers('fe', ('fe', epr('eachSect', fmt='upperRoman'))), ['1', 'i', '2', 'I'])
        self.assertEqual(self.numbers('ee', settings=epr(start=4, fmt='lowerLetter')), ['d', 'e'])
        # Notes with custom marks do not use up a number and the custom mark
        # is not duplicated in the text
        refs, listed = self.convert('fcf')
        self.assertEqual(refs, ['1', '*', '2'])
        self.assertEqual(listed, ['footnote 1', 'footnote 2', 'footnote 3'])
        # A note referenced from inside another note is not lost
        refs, listed = self.convert('fnf')
        self.assertEqual(refs, ['1', '2', '3', 'i'])
        self.assertEqual(listed, ['footnote 1', 'footnote 2i', 'footnote 4', 'endnote 3'])

    def test_number_formats(self) -> None:
        from calibre.ebooks.docx.footnotes import format_note_number as f

        self.assertEqual([f(n, 'lowerLetter') for n in (1, 26, 27, 53)], ['a', 'z', 'aa', 'aaa'])
        self.assertEqual([f(n, 'chicago') for n in (1, 2, 3, 4, 5, 8)], ['*', '†', '‡', '§', '**', '§§'])
        self.assertEqual([f(n, 'decimalZero') for n in (1, 10)], ['01', '10'])
        self.assertEqual([f(n, 'upperRoman') for n in (4, 0)], ['IV', '0'])
        self.assertEqual([f(n, 'decimalEnclosedCircle') for n in (1, 20, 21)], ['\u2460', '\u2473', '21'])
        self.assertEqual(f(10, 'decimalFullWidth'), '\uff11\uff10')
        self.assertEqual(f(7, 'ordinalText'), '7')


class TestDocProps(unittest.TestCase):
    def setUp(self) -> None:
        self.namespace = DOCXNamespace()

    def read_tags(self, root: etree._Element) -> list[str]:
        from calibre.ebooks.docx.container import read_doc_props
        from calibre.ebooks.metadata.book.base import Metadata

        mi = Metadata('Title')
        read_doc_props(etree.tostring(root), mi, self.namespace.XPath)
        return mi.tags

    def core_properties(self, keywords: str | None = None) -> etree._Element:
        cp = self.namespace.namespaces['cp']
        root = etree.Element(f'{{{cp}}}coreProperties', nsmap={'cp': cp})
        if keywords is not None:
            etree.SubElement(root, f'{{{cp}}}keywords').text = keywords
        return root

    def test_keywords_round_trip(self) -> None:
        from calibre.ebooks.docx.writer.container import update_doc_props
        from calibre.ebooks.metadata.book.base import Metadata

        for tags, expected in (
            (['Science fiction', 'Space opera', 'One'], ['Science fiction', 'Space opera', 'One']),
            (['Science fiction'], ['Science fiction']),
            # Separators inside a tag must not split it
            (['Romance; Historical', '小说；科幻'], ['Romance_ Historical', '小说_科幻']),
        ):
            with self.subTest(tags=tags):
                mi = Metadata('Title', ['Author'])
                mi.tags = tags
                root = self.core_properties()
                update_doc_props(root, mi, self.namespace)
                self.assertEqual(self.read_tags(root), expected)

    def test_keywords_separators(self) -> None:
        for keywords, expected in (
            ('Science fiction, Space opera', ['Science fiction', 'Space opera']),
            # Word and Windows Explorer separate tags with semicolons
            ('Science fiction; Space opera;', ['Science fiction', 'Space opera']),
            (' One ,, Two words ; Three ', ['One', 'Two words', 'Three']),
            # Full width separators used in CJK locales
            ('小说；科幻，奇幻', ['小说', '科幻', '奇幻']),
        ):
            with self.subTest(keywords=keywords):
                self.assertEqual(self.read_tags(self.core_properties(keywords)), expected)

    def test_no_cover_option_docx_to_docx(self) -> None:
        # docx_no_cover is an option for both DOCX input and output
        from calibre.ebooks.conversion.plumber import Plumber

        with TemporaryDirectory() as tdir:
            src = Path(tdir) / 'input.docx'
            src.write_bytes(b'')
            plumber = Plumber(str(src), str(Path(tdir) / 'output.docx'), DevNull())
            plumber.merge_ui_recommendations([('docx_no_cover', True, 3)])
            plumber.setup_options()
            self.assertTrue(plumber.opts.docx_no_cover)


class TestConversion(BaseTest):
    def convert(self, source: str) -> etree._Element:
        from calibre.ebooks.conversion.plumber import Plumber

        with TemporaryDirectory() as tdir:
            base = Path(tdir)
            src, docx = base / 'input.xhtml', base / 'output.docx'
            src.write_text(source, encoding='utf-8')
            (base / 'image.png').write_bytes(I('blank.png', data=True, allow_user_override=False))
            plumber = Plumber(str(src), str(docx), DevNull())
            plumber.merge_ui_recommendations([('docx_no_toc', True, 3), ('docx_no_cover', True, 3)])
            plumber.run()
            with ZipFile(docx) as zf:
                self.styles = etree.fromstring(zf.read('word/styles.xml'))
                return etree.fromstring(zf.read('word/document.xml'))

    def test_docx_block_image_auto_margins(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>Images</title></head><body>
            <img src="image.png" style="display: block; margin-right: auto"/>
            <img src="image.png" style="display: block; margin-left: auto"/>
            <img src="image.png" style="display: block; margin: 0 auto"/>
            </body></html>''')
        self.assertEqual(self.xpath('//wp:positionH/wp:align/text()', root), ['left', 'right', 'center'])

    def test_docx_floated_image_alone_in_block(self) -> None:
        # The float of the image is used, unless its parent is also floated
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>Floats</title></head><body>
            <div><img src="image.png" style="float: right"/></div>
            <div style="float: right"><img src="image.png" style="float: left"/></div>
            </body></html>''')
        self.assertEqual(self.xpath('//wp:positionH/wp:align/text()', root), ['right', 'right'])
        self.assertEqual([len(self.xpath('//wp:' + x, root)) for x in ('wrapSquare', 'wrapTopAndBottom')], [1, 1])

    def test_docx_float_auto_margins(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>Floats</title></head><body>
            <p>Text</p>
            <div style="float: left; margin: auto">Floated left</div>
            <div style="float: right; margin: 5pt auto">Floated right</div>
            </body></html>''')
        attrs = tuple(self.namespace.expand('w:' + x) for x in ('xAlign', 'hSpace', 'vSpace'))
        frames = [tuple(x.get(a) for a in attrs) for x in self.xpath('//w:framePr', root)]
        self.assertEqual(frames, [('left', '0', '0'), ('right', '0', '100')])

    def test_document_without_blocks(self) -> None:
        # A body with only a comment has no text blocks, the same as an empty
        # body, so a single conversion covers both cases.
        root = self.convert('<html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body><!-- nothing to see here --></body></html>')
        self.assertEqual(self.xpath('./w:body/w:p', root), [])
        self.assertEqual(len(self.xpath('./w:body/w:sectPr', root)), 1)

    def test_content_outside_table_cells(self) -> None:
        # Paragraphs become strings and tables become lists of rows, which are lists of cells
        def content(parent: etree._Element) -> list[object]:
            ans: list[object] = []
            for x in self.xpath('./w:p|./w:tbl', parent):
                if x.tag == self.namespace.expand('w:tbl'):
                    ans.append([[content(tc) for tc in self.xpath('./w:tc', tr)] for tr in self.xpath('./w:tr', x)])
                elif self.xpath('.//pic:pic', x):
                    ans.append('image')
                elif text := ''.join(self.xpath('.//w:t/text()', x)).strip():
                    ans.append(text)
            return ans

        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body>
            <table><caption>one</caption><tr><td>a</td><td>b</td></tr></table>
            <table><tr><td>c<table><caption><b>two</b> three</caption><tr><td>d</td></tr></table></td><td>e</td></tr></table>
            <h1 style="display: table; margin: auto">four</h1>
            <img style="display: table; margin: auto" src="image.png"/>
            <div style="display: table">five
                <div style="display: table-row">six<div style="display: table-cell">seven</div></div>eight
                <div style="display: table-row">nine</div>
            </div>
            <table>
                <!-- comments, empty tags and blank blocks must not add cells or rows -->
                <tr><td>f</td><!-- x --> <td>g</td><span></span> </tr>
                <a id="marker"></a>
                <!-- x -->
                <div></div>
                <tr><img style="display: table-cell" src="image.png"/> <td><a href="#marker">h</a></td></tr>
            </table>
            <div style="display: table"><img style="display: table-cell" src="image.png"/><div style="display: table-cell">i</div></div>
            <table style="border: 1px solid black; margin-left: 40pt">j<tr><td>k</td><td>l</td></tr>m</table>
            <table style="white-space: pre"><tr><td>n</td></tr><!-- x -->  <tr><td>o</td></tr></table>
            </body></html>''')
        self.assertEqual(
            content(self.xpath('./w:body', root)[0]),
            [
                'one',
                [[['a'], ['b']]],
                [[['c', 'two three', [[['d']]]], ['e']]],
                'four',
                'image',
                'five',
                [[['six'], ['seven']], [['eight'], []], [['nine']]],
                [[['f'], ['g']], [['image'], ['h']]],
                [[['image']], [['i']]],  # cells without a row element get one each
                'j',
                [[['k'], ['l']], [['m'], []]],
                [[['n']], [['o']]],
            ],
        )
        # The link target between the rows is not lost
        anchor = self.xpath('//w:hyperlink/@w:anchor', root)[0]
        self.assertIn(anchor, self.xpath('//w:bookmarkStart/@w:name', root))
        # Loose text does not get the borders and margins of its table
        for text in 'jm':
            p = self.xpath(f'//w:p[descendant::w:t="{text}"]', root)[0]
            style_id = self.xpath('string(./w:pPr/w:pStyle/@w:val)', p)
            style = self.xpath(f'//w:style[@w:styleId="{style_id}"]', self.styles)[0]
            self.assertEqual(self.xpath('.//w:pBdr/*[@w:val!="none"]|.//w:ind[@w:left!="0"]', style), [])

    def merged_rows(self, root: etree._Element) -> list[list[str]]:
        # The text of every cell, cells merged with the one above are shown as ^
        # and cells merged with the one to the left as <
        def cell(tc: etree._Element) -> str:
            if self.xpath('./w:tcPr/w:vMerge[@w:val="continue"]', tc):
                return '^'
            if self.xpath('./w:tcPr/w:hMerge[@w:val="continue"]', tc):
                return '<'
            return ''.join(self.xpath('.//w:t/text()', tc))

        return [[cell(tc) for tc in self.xpath('./w:tc', tr)] for tr in self.xpath('//w:tbl/w:tr', root)]

    def test_row_span(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body><table>
            <tr><td rowspan="2">a</td><td>b</td></tr>
            <tr><td>c</td></tr>
            <tr><td>d</td><td>e</td></tr>
            </table></body></html>''')
        self.assertEqual(self.merged_rows(root), [['a', 'b'], ['^', 'c'], ['d', 'e']])

    def test_row_and_column_span(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body><table>
            <tr><td>a</td><td rowspan="3" colspan="2">b</td></tr>
            <tr><td>c</td><td>d</td></tr>
            <tr></tr>
            <tr><td>e</td><td colspan="2">f</td></tr>
            </table></body></html>''')
        self.assertEqual(self.merged_rows(root), [['a', 'b', '<'], ['c', '^', '<', 'd'], ['e', 'f', '<']])
        # The merged cell starts in the same column in every row
        self.assertEqual(len(self.xpath('//w:tbl/w:tr[2]/w:tc[2]/w:tcPr/w:hMerge[@w:val="restart"]', root)), 1)

    def test_borders_of_vertically_merged_cells(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body>
            <table style="border: 1px solid black">
            <tr><td rowspan="3">a</td><td>b</td><td rowspan="3" colspan="2">c</td></tr>
            <tr><td>d</td></tr>
            <tr><td>e</td></tr>
            </table></body></html>''')

        def borders(row: int, column: int) -> set[str]:
            tc = self.xpath(f'//w:tbl/w:tr[{row}]/w:tc[{column}]', root)[0]
            return {etree.QName(x).localname for x in self.xpath('./w:tcPr/w:tcBorders/*', tc)}

        # The first part has the borders of the whole cell, the others the edges they touch
        self.assertEqual([borders(row, 1) for row in (1, 2, 3)], [{'left', 'top', 'bottom'}, {'left'}, {'left', 'bottom'}])
        self.assertEqual([borders(row, 3) for row in (1, 2, 3)], [{'right', 'top', 'bottom'}, {'right'}, {'right', 'bottom'}])
        self.assertEqual([borders(row, 4) for row in (1, 2, 3)], [{'right'}, {'right'}, {'right', 'bottom'}])

    def test_row_span_over_empty_row(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body><table>
            <tr><td>a</td><td rowspan="3">b</td></tr>
            <tr></tr>
            <tr><td>c</td></tr>
            </table></body></html>''')
        self.assertEqual(self.merged_rows(root), [['a', 'b'], ['c', '^']])

    def test_empty_anchor_in_preformatted_text(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body>
            <p style="white-space: pre">one <a id="pre"></a>two</p>
            <p style="white-space: pre-line">three <a id="preline"></a>four</p>
            <p><a href="#pre">a</a> <a href="#preline">b</a></p>
            </body></html>''')
        anchors = self.xpath('//w:hyperlink/@w:anchor', root)
        self.assertEqual(len(anchors), 2)
        self.assertLessEqual(set(anchors), set(self.xpath('//w:bookmarkStart/@w:name', root)))

    def test_docx_nested_page_breaks(self) -> None:
        doc = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>Breaks</title></head><body>
            <p>First</p>
            <div><div><p style="page-break-before: always; page-break-after: always"><em>Middle</em></p></div></div>
            <p>Next</p>
            <div style="page-break-after: always"><p>One</p><p>Two</p></div>
            <p>Last</p>
            <div style="page-break-before: always"><p>Start</p>Continued</div>
            </body></html>''')
        self.assertEqual(self.xpath('//w:p[w:pPr/w:pageBreakBefore[@w:val="on"]]//w:t/text()', doc), ['Middle', 'Next', 'Last', 'Start'])

    def test_docx_page_breaks_around_tables(self) -> None:
        pba = 'style="page-break-after: always"'
        doc = self.convert(f'''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>Breaks</title></head><body>
            <div {pba}><p>A</p></div>
            <table><tr><td>B</td><td>C</td></tr></table>
            <p>D</p>
            <div {pba}><table><tr><td {pba}>E</td></tr><tr><td>F</td></tr></table></div>
            <p>G</p>
            <table {pba}><tr><td>H</td></tr></table>
            <table><tr><td><table {pba}><tr><td>I</td></tr></table>J</td></tr></table>
            <p {pba}>K</p>
            <div {pba}><table><tr><td>L</td></tr></table><p>M</p></div>
            <p>N</p>
            </body></html>''')
        paragraphs = ' '.join(
            ('|' if self.xpath('./w:pPr/w:pageBreakBefore[@w:val="on"]', p) else '') + (''.join(self.xpath('.//w:t/text()', p)) or '_')
            for p in self.xpath('//w:p', doc)
        )
        # The empty paragraphs are those of the elements that contain only a table
        self.assertEqual(paragraphs, 'A |B C D _ E F |G H |_ I J K |_ L M |N')

    def test_docx_collapsed_page_breaks(self) -> None:
        pbb = 'style="page-break-before: always"'
        doc = self.convert(f'''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>Breaks</title></head><body>
            <div {pbb}><a id="start"></a><h2>One</h2></div>
            <div {pbb}><a id="x"></a><h2>Two</h2></div>
            <div {pbb}><h2>Chapter 3</h2></div>
            <hr {pbb}/>
            <p {pbb}>Four</p>
            <div {pbb}></div>
            <p {pbb}>&#160;</p>
            <p {pbb}>Five</p>
            <p><a href="#start">1</a><a href="#x">2</a></p>
            </body></html>''')
        paragraphs = [
            (''.join(self.xpath('.//w:t/text()', p)), bool(self.xpath('./w:pPr/w:pageBreakBefore[@w:val="on"]', p))) for p in self.xpath('//w:p', doc)
        ]
        # The horizontal rule and the non-breaking space are visible, so they get pages of their own
        self.assertEqual(
            paragraphs, [('One', False), ('Two', True), ('Chapter 3', True), ('', True), ('Four', True), ('\xa0', True), ('Five', True), ('12', False)]
        )
        self.assertLessEqual(set(self.xpath('//w:hyperlink/@w:anchor', doc)), set(self.xpath('//w:bookmarkStart/@w:name', doc)))

    def test_line_breaks_in_preformatted_text(self) -> None:
        root = self.convert('''
            <html xmlns="http://www.w3.org/1999/xhtml"><head><title>T</title></head><body>
            <p style="white-space: pre">a<b>b</b>c <a id="x"></a>d</p>
            <p style="white-space: pre">e\n<b>f</b>\n\n<i>g\n</i></p>
            <p style="white-space: pre">h\n\n</p>
            <p style="white-space: pre">i\n<br/></p>
            <p style="white-space: pre-line">j <b>k</b>\n<i>\nl</i>\n</p>
            </body></html>''')
        paragraphs = [
            ''.join(x.text or '' if x.tag == self.namespace.expand('w:t') else '\n' for x in self.xpath('.//w:t|.//w:br', p))
            for p in self.xpath('//w:body/w:p', root)
        ]
        self.assertEqual(paragraphs, ['abc d', 'e\nf\n\ng', 'h\n', 'i\n', 'j k\n\nl'])


class TestInput(BaseTest):
    def test_descendants_in_document_order(self) -> None:
        m = self.namespace.makeelement
        table = m(self.body, 'w:tbl')
        nested = m(table, 'w:p')
        m(nested, 'w:bookmarkStart')  # has no name so is not matched
        named = m(nested, 'w:bookmarkStart', w_name='x')
        last = m(self.body, 'w:p')
        self.assertEqual(self.namespace.descendants(self.body, 'w:p', 'w:bookmarkStart[@w:name]', 'w:tbl'), [table, nested, named, last])
        self.assertEqual(self.namespace.descendants(nested, 'w:p', 'w:bookmarkStart'), list(nested))

    def convert(self, body: str, numbering: str = '') -> etree._Element:
        from calibre.ebooks.docx.to_html import Convert

        w, r = self.namespace.namespaces['w'], self.namespace.namespaces['r']
        files = {
            '[Content_Types].xml': '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"/>',
            '_rels/.rels': (
                '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                f'<Relationship Id="rId1" Type="{r}/officeDocument" Target="word/document.xml"/></Relationships>'
            ),
            'word/document.xml': f'<w:document xmlns:w="{w}" xmlns:r="{r}"><w:body>{body}</w:body></w:document>',
            'word/numbering.xml': f'<w:numbering xmlns:w="{w}">{numbering}</w:numbering>',
        }
        with TemporaryDirectory() as tdir:
            path = Path(tdir) / 'input.docx'
            with ZipFile(path, 'w') as zf:
                for name, data in files.items():
                    zf.writestr(name, data)
            dest = Path(tdir) / 'output'
            dest.mkdir()
            Convert(str(path), dest_dir=str(dest), log=DevNull(), detect_cover=False)()
            toc = dest / 'toc.ncx'
            self.toc = toc.read_bytes() if toc.exists() else b''
            self.opf = (dest / 'metadata.opf').read_bytes()
            self.raw_html = (dest / 'index.html').read_bytes()
            return parse(self.raw_html, return_root=True)

    def test_docx_text_after_horizontal_rule(self) -> None:
        rule = '<w:pict><v:rect xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" o:hr="t" o:hrpct="100"/></w:pict>'
        root = self.convert(f'<w:p><w:r><w:t>Before</w:t>{rule}<w:t>After</w:t></w:r></w:p>')
        (hr,) = root.iter('{*}hr')
        self.assertIn('Before', ''.join(hr.xpath('preceding::text()')))
        self.assertIn('After', ''.join(hr.xpath('following::text()')))

        # Check the file before HTML parsing implicitly closes the paragraph.
        self.convert(f'<w:p><w:r><w:t>Heading</w:t>{rule}</w:r></w:p>')
        self.assertRegex(self.raw_html, rb'</p>\s*<hr\b')

    def test_docx_text_after_span_enclosing_horizontal_rule(self) -> None:
        from lxml.html import XHTMLParser, fromstring

        from calibre.ebooks.docx.cleanup import cleanup_markup
        from calibre.ebooks.docx.styles import Styles
        from calibre.ebooks.docx.tables import Tables

        styles = Styles(self.namespace, Tables(self.namespace))
        for tail, moved in {'After': False, ' \n': True}.items():
            with self.subTest(tail=tail):
                root = fromstring(f'<html><body><p>Before<span class="a"><span class="b"><hr/></span>{tail}</span></p></body></html>', parser=XHTMLParser())
                cleanup_markup(DevNull(), root, styles, '', False, self.namespace.XPath, '')
                (hr,) = root.iter('hr')
                self.assertEqual(hr in root.iterfind('body/hr'), moved)
                self.assertEqual(''.join(root.itertext()).split(), ['Before'] if moved else ['BeforeAfter'])

    def test_docx_paragraph_with_horizontal_rule(self) -> None:
        # The text on both sides of a rule must keep the formatting of its
        # paragraph after the HTML is parsed, with no extra paragraphs created
        rule = '<w:pict><v:rect xmlns:v="urn:schemas-microsoft-com:vml" xmlns:o="urn:schemas-microsoft-com:office:office" o:hr="t"/></w:pict>'
        before, after = '<w:t>Before</w:t>', '<w:t>After</w:t>'
        bold = '<w:rPr><w:b/></w:rPr>'
        for runs, expected in {
            f'<w:r>{before}{rule}{after}</w:r>': 'BeforeAfter',
            f'<w:r>{before}{rule}</w:r><w:r>{after}</w:r>': 'BeforeAfter',
            f'<w:r>{bold}{before}{rule}</w:r><w:r>{after}</w:r>': 'BeforeAfter',
            f'<w:r>{before}{rule}<w:t>\xa0</w:t></w:r>': 'Before\xa0',
        }.items():
            with self.subTest(runs=runs):
                root = self.convert(f'<w:p><w:pPr><w:jc w:val="right"/></w:pPr>{runs}</w:p>')
                (hr,) = root.iter('{*}hr')
                (block,) = root.iterfind('{*}body/*')
                self.assertIn(block, hr.iterancestors())
                self.assertTrue(block.get('class'))
                self.assertEqual(''.join(block.itertext()), expected)

    def test_field_namespace_prefixes(self) -> None:
        w = self.namespace.namespaces['w']
        root = self.convert(
            f'<x:p xmlns:x="{w}"><x:fldSimple x:instr=\'HYPERLINK "https://example.com/simple"\'><x:r><x:t>Simple</x:t></x:r></x:fldSimple></x:p>'
            f'<x:p xmlns:x="{w}"><x:r><x:fldChar x:fldCharType="begin"/></x:r><x:r><x:instrText>HYPERLINK "https://example.com/complex"</x:instrText></x:r>'
            '<x:r><x:fldChar x:fldCharType="separate"/></x:r><x:r><x:t>Complex</x:t></x:r><x:r><x:fldChar x:fldCharType="end"/></x:r></x:p>'
        )
        links = {''.join(a.itertext()): a.get('href') for a in root.iter('{*}a')}
        self.assertEqual(links, {'Simple': 'https://example.com/simple', 'Complex': 'https://example.com/complex'})

    def test_docx_trailing_bookmark(self) -> None:
        root = self.convert(
            '<w:p><w:bookmarkStart w:id="1" w:name="start"/><w:r><w:t>First</w:t></w:r><w:bookmarkEnd w:id="1"/>'
            '<w:bookmarkStart w:id="2" w:name="last"/><w:r><w:t>Last</w:t></w:r><w:bookmarkEnd w:id="2"/>'
            '<w:bookmarkStart w:id="3" w:name="tail"/><w:bookmarkEnd w:id="3"/>'
            '<w:bookmarkStart w:id="4" w:name="end"/><w:bookmarkEnd w:id="4"/></w:p>'
            '<w:p><w:bookmarkStart w:id="5" w:name="id_end"/><w:r><w:t>Next</w:t></w:r><w:bookmarkEnd w:id="5"/></w:p>'
            '<w:p><w:hyperlink w:anchor="tail"><w:r><w:t>Tail link</w:t></w:r></w:hyperlink></w:p>'
            '<w:p><w:hyperlink w:anchor="end"><w:r><w:t>End link</w:t></w:r></w:hyperlink></w:p>'
            '<w:p><w:hyperlink w:anchor="id_end"><w:r><w:t>Next link</w:t></w:r></w:hyperlink></w:p>'
        )
        targets = {'#' + x.attrib['id']: ''.join(x.itertext()) for x in root.xpath('//*[@id]')}
        self.assertEqual([targets.get(a.get('href')) for a in root.iter('{*}a')], ['Last', 'Last', 'Next'])

    def test_docx_bookmark_after_last_run(self) -> None:
        root = self.convert(
            '<w:p><w:r><w:t>First </w:t></w:r><w:r><w:t>Last</w:t></w:r><w:bookmarkStart w:id="1" w:name="tail"/><w:bookmarkEnd w:id="1"/></w:p>'
            '<w:p><w:hyperlink w:anchor="tail"><w:r><w:t>Tail link</w:t></w:r></w:hyperlink></w:p>'
        )
        (link,) = root.iter('{*}a')
        self.assertEqual([x.text for x in root.xpath('//*[@id=$i]', i=link.attrib['href'][1:])], ['Last'])

    def test_docx_toc_anchor_replaced_by_bookmark(self) -> None:
        root = self.convert(
            '<w:p><w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText>TOC \\o "1-3"</w:instrText></w:r>'
            '<w:bookmarkStart w:id="1" w:name="contents"/><w:r><w:fldChar w:fldCharType="separate"/></w:r>'
            '<w:r><w:t>Entry</w:t></w:r><w:r><w:fldChar w:fldCharType="end"/></w:r></w:p>'
        )
        (href,) = re.findall(rb'href="index.html#([^"]+)"[^>]*type="toc"|type="toc"[^>]*href="index.html#([^"]+)"', self.opf)
        self.assertEqual(len(root.xpath('//*[@id=$i]', i=b''.join(href).decode())), 1)

    def test_toc_namespace_prefixes(self) -> None:
        w = self.namespace.namespaces['w']
        self.convert(
            f'<x:p xmlns:x="{w}"><x:r><x:fldChar x:fldCharType="begin"/><x:instrText>TOC \\h</x:instrText><x:fldChar x:fldCharType="separate"/></x:r></x:p>'
            f'<x:p xmlns:x="{w}"><x:hyperlink x:anchor="chapter"><x:r><x:t>Contents entry</x:t></x:r></x:hyperlink></x:p>'
            f'<x:p xmlns:x="{w}"><x:r><x:fldChar x:fldCharType="end"/></x:r></x:p>'
            '<w:p><w:bookmarkStart w:id="1" w:name="chapter"/><w:r><w:t>Chapter</w:t></w:r><w:bookmarkEnd w:id="1"/></w:p>'
        )
        self.assertIn(b'Contents entry', self.toc)
        self.assertIn(b'index.html#id_chapter', self.toc)

    def test_ruby(self) -> None:
        def ruby(base: str, text: str | None) -> str:
            base = ''.join(f'<w:r><w:t>{x}</w:t></w:r>' for x in base.split())
            text = '' if text is None else f'<w:r><w:t>{text}</w:t></w:r>'
            return f'<w:r><w:ruby><w:rubyPr><w:hps w:val="10"/></w:rubyPr><w:rt>{text}</w:rt><w:rubyBase>{base}</w:rubyBase></w:ruby></w:r>'

        root = self.convert(
            f'<w:p><w:r><w:t>a</w:t></w:r>{ruby("漢 字", "かんじ")}{ruby("b", "c")}<w:r><w:t>d</w:t></w:r></w:p>'
            f'<w:p><w:hyperlink w:anchor="x"><w:r><w:t>e</w:t></w:r>{ruby("f", "g")}</w:hyperlink>'
            f'<w:bookmarkStart w:id="0" w:name="x"/><w:r><w:t>h</w:t></w:r></w:p>'
            f'<w:p>{ruby("i", None)}{ruby("j", "")}</w:p>'
        )

        def text(e: etree._Element) -> str:
            # Show the markup of the ruby elements and only the text of everything else
            ans = f'<{e.tag}>' if e.tag in ('ruby', 'rt') else ''
            ans += (e.text or '') + ''.join(text(c) for c in e)
            ans += f'</{e.tag}>' if e.tag in ('ruby', 'rt') else ''
            return ans + (e.tail or '')

        self.assertEqual(
            [text(p).strip() for p in root.xpath('//*[local-name()="p"]')],
            ['a<ruby>漢字<rt>かんじ</rt></ruby><ruby>b<rt>c</rt></ruby>d', 'e<ruby>f<rt>g</rt></ruby>h', 'ij'],
        )
        self.assertEqual(len(root.xpath('//*[local-name()="a" and @href]//*[local-name()="ruby"]')), 1)

    def test_link_in_ruby_base(self) -> None:
        def run(x: str) -> str:
            return f'<w:r><w:t>{x}</w:t></w:r>'

        def ruby(base: str) -> str:
            return f'<w:r><w:ruby><w:rt>{run("r")}</w:rt><w:rubyBase>{base}</w:rubyBase></w:ruby></w:r>'

        link = f'<w:hyperlink w:anchor="x">{run("b")}{run("c")}</w:hyperlink>'
        root = self.convert(f'<w:p><w:bookmarkStart w:id="0" w:name="x"/>{ruby(run("a") + link + run("d"))}</w:p><w:p>{ruby(link)}</w:p>')
        links = root.xpath('//*[local-name()="ruby"]//*[local-name()="a" and @href]')
        self.assertEqual([''.join(a.itertext()) for a in links], ['bc', 'bc'])
        self.assertEqual([''.join(r.itertext()) for r in root.xpath('//*[local-name()="ruby"]')], ['abcdr', 'bcr'])

    def test_ruby_in_toc(self) -> None:
        from lxml.html import document_fromstring

        from calibre.ebooks.docx.toc import from_headings

        body = document_fromstring('<body><h1 data-heading-level="1"><ruby>漢字<rt>かんじ</rt></ruby>x</h1><h1 data-heading-level="1">y</h1></body>').body
        assert body is not None
        toc = from_headings(body, DevNull(), self.namespace)
        assert toc is not None
        self.assertEqual([x.text for x in toc], ['漢字x', 'y'])
        self.assertEqual(len(body.xpath('//rt')), 1)

    def test_last_consecutive_span_run_is_merged(self) -> None:
        root = self.convert(
            '<w:p><w:r><w:t xml:space="preserve">x </w:t></w:r>'
            '<w:r><w:rPr><w:b/></w:rPr><w:t xml:space="preserve">a </w:t></w:r>'
            '<w:r><w:rPr><w:b/></w:rPr><w:t>b</w:t></w:r></w:p>'
        )
        bold = root.xpath('//*[local-name()="b"]')
        self.assertEqual(len(bold), 1)
        self.assertEqual(''.join(bold[0].itertext()), 'a b')

    def test_table_vmerge_with_gridspan(self) -> None:
        def tc(text: str = '', span: int = 1, vmerge: str | None = None, hmerge: str | None = None) -> str:
            props = f'<w:gridSpan w:val="{span}"/>' if span > 1 else ''
            for attr, val in (('vMerge', vmerge), ('hMerge', hmerge)):
                if val is not None:
                    props += f'<w:{attr} w:val="{val}"/>' if val else f'<w:{attr}/>'
            content = f'<w:p><w:r><w:t>{text}</w:t></w:r></w:p>' if text else '<w:p/>'
            return f'<w:tc><w:tcPr>{props}</w:tcPr>{content}</w:tc>'

        def tr(*cells: str, skip: int = 0) -> str:
            before = f'<w:trPr><w:gridBefore w:val="{skip}"/></w:trPr>' if skip else ''
            return f'<w:tr>{before}{"".join(cells)}</w:tr>'

        def convert(cols: int, *rows: str) -> list[list[tuple[str, int, int]]]:
            grid = '<w:gridCol w:w="1200"/>' * cols
            root = self.convert(f'<w:tbl><w:tblGrid>{grid}</w:tblGrid>{"".join(rows)}</w:tbl>')
            self.assertFalse(root.xpath('//*[local-name()="body"]/*[local-name()="p"]'))
            (table,) = root.xpath('//*[local-name()="table"]')
            return [
                [(' '.join(td.itertext()).strip(), int(td.get('colspan', '1')), int(td.get('rowspan', '1'))) for td in row.xpath('./*[local-name()="td"]')]
                for row in table.xpath('.//*[local-name()="tr"]')
            ]

        # The cells to the left of the two vertical merges change from
        # one wide cell to two narrow ones and back again.
        self.assertEqual(
            convert(
                4,
                tr(tc('Group', 2), tc('Cost', vmerge='restart'), tc('Unit', vmerge='restart')),
                tr(tc('A'), tc('B'), tc('USD', vmerge=''), tc(vmerge='continue')),
                tr(tc('Total', 2), tc(vmerge=''), tc('End')),
            ),
            [
                [('Group', 2, 1), ('Cost USD', 1, 3), ('Unit', 1, 2)],
                [('A', 1, 1), ('B', 1, 1)],
                [('Total', 2, 1), ('End', 1, 1)],
            ],
        )
        # Legacy horizontal merges, a multi-column vertical merge and a
        # row that skips leading grid columns.
        self.assertEqual(
            convert(
                5,
                tr(tc('Name', hmerge='restart'), tc(hmerge=''), tc('Details', 2, 'restart'), tc('X')),
                tr(tc(span=2, vmerge=''), tc('Y'), skip=2),
            ),
            [[('Name', 2, 1), ('Details', 2, 2), ('X', 1, 1)], [('', 2, 1), ('Y', 1, 1)]],
        )
        # Skipped columns are honored even without a table grid
        self.assertEqual(
            convert(0, tr(tc('A'), tc('V', vmerge='restart')), tr(tc(vmerge=''), skip=1)),
            [[('A', 1, 1), ('V', 1, 2)], [('', 1, 1)]],
        )
        # An invalid continuation with a different width must retain its contents.
        self.assertEqual(
            convert(2, tr(tc('Top', 2, 'restart')), tr(tc('Keep', vmerge=''), tc('Right'))),
            [[('Top', 2, 1)], [('Keep', 1, 1), ('Right', 1, 1)]],
        )
        self.assertEqual(
            convert(
                3,
                tr(tc('First', vmerge='restart', hmerge='restart'), tc('Second', vmerge='restart', hmerge=''), tc('A')),
                tr(tc('Third', vmerge='', hmerge='restart'), tc(vmerge='', hmerge=''), tc('B')),
            ),
            [[('First Second Third', 2, 2), ('A', 1, 1)], [('B', 1, 1)]],
        )
        # Continuations with no restart above them are merged with each other
        self.assertEqual(
            convert(
                2,
                tr(tc('A'), tc('X', vmerge='')),
                tr(tc('B'), tc('Y', vmerge='')),
                tr(tc('C'), tc('D')),
                tr(tc('E'), tc('Z', vmerge='')),
            ),
            [[('A', 1, 1), ('X Y', 1, 2)], [('B', 1, 1)], [('C', 1, 1), ('D', 1, 1)], [('E', 1, 1), ('Z', 1, 1)]],
        )

        # As in Word, empty continuations do not use up list numbers, while
        # those with text do
        def item(text: str, vmerge: str | None = None) -> str:
            numbered = '<w:p><w:pPr><w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr></w:pPr>'
            return tc(text, vmerge=vmerge).replace('<w:p>', numbered).replace('<w:p/>', f'{numbered}</w:p>')

        numbering = (
            '<w:abstractNum w:abstractNumId="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
            '<w:lvlText w:val="%1."/></w:lvl></w:abstractNum><w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
        )
        rows = (tr(item('one', 'restart')), tr(item('', '')), tr(item('two')), tr(item('a', 'restart')), tr(item('b', '')), tr(item('c')))
        root = self.convert(f'<w:tbl><w:tblGrid><w:gridCol w:w="1200"/></w:tblGrid>{"".join(rows)}</w:tbl>', numbering)
        items = root.xpath('//*[local-name()="li"]')
        self.assertEqual([''.join(li.itertext()).strip() for li in items], ['one', 'two', 'a', 'b', 'c'])
        self.assertEqual([li.get('value') for li in items if li.get('value')], ['2', '3', '5'])

        # Continuations that only look empty are removed, others are not
        def cont(content: str) -> str:
            return tc(vmerge='').replace('<w:p/>', content)

        root = self.convert(
            '<w:tbl><w:tblGrid><w:gridCol w:w="1200"/></w:tblGrid>'
            + tr(tc('M', vmerge='restart'))
            + tr(cont('<w:p><w:r><w:rPr><w:b/></w:rPr></w:r></w:p>'))
            + tr(cont('<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr></w:p>'))
            + tr(cont('<w:p><w:r><w:br/></w:r></w:p>'))
            + '</w:tbl>'
        )
        (td,) = root.xpath('//*[local-name()="td"]')
        self.assertEqual([x.tag.rpartition('}')[-1] for x in td], ['p', 'p'])
        self.assertEqual(len(td.xpath('.//*[local-name()="br"]')), 1)
        # The frame pass needs a parent even for an empty continuation.
        framed = tc(vmerge='').replace('<w:p/>', '<w:p><w:pPr><w:framePr/></w:pPr></w:p>')
        self.assertEqual(
            convert(3, tr(tc('Header', 2), tc('Total', vmerge='restart')), tr(tc('A'), tc('B'), framed)),
            [[('Header', 2, 1), ('Total', 1, 2)], [('A', 1, 1), ('B', 1, 1)]],
        )

    def test_moved_text(self) -> None:
        def run(text: str) -> str:
            return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'

        def moved(text: str) -> str:  # a paragraph moved from before First to after Second
            mark = '<w:pPr><w:rPr><w:{0} w:id="1" w:author="x"/></w:rPr></w:pPr><w:{0} w:id="2" w:author="x">' + run(text) + '</w:{0}>'
            return (
                f'<w:p>{mark.format("moveFrom")}</w:p>'
                f'<w:p>{run("First")}<w:moveFrom w:id="3" w:author="x">{run(" part")}</w:moveFrom></w:p>'
                f'<w:p>{run("Second")}<w:moveTo w:id="4" w:author="x">{run(" part")}</w:moveTo></w:p>'
                f'<w:p>{mark.format("moveTo")}</w:p>'
            )

        body = moved('Para') + '<w:p><w:r><w:footnoteReference w:id="2"/></w:r></w:p>'
        footnotes = f'<w:footnotes xmlns:w="{self.namespace.namespaces["w"]}"><w:footnote w:id="2">{moved("Note")}</w:footnote></w:footnotes>'
        root = self.docx_to_html(body, '', {'word/footnotes.xml': footnotes.encode()})
        paras = [''.join(p.itertext()) for p in root.xpath('//*[local-name()="p"]')]
        self.assertEqual(paras, ['First', 'Second part', 'Para', '1', 'First', 'Second part', 'Note'])

        # A bookmark that was not moved must remain a working link destination
        mark = '<w:bookmarkStart w:id="5" w:name="dest"/><w:bookmarkEnd w:id="5"/>'
        for bookmark in (mark, f'<w:ins w:id="6" w:author="x">{mark}</w:ins>', f'<w:sdt><w:sdtContent>{mark}</w:sdtContent></w:sdt>'):
            with self.subTest(bookmark=bookmark):
                root = self.docx_to_html(
                    '<w:p><w:pPr><w:rPr><w:moveFrom w:id="1" w:author="x"/></w:rPr></w:pPr>'
                    f'<w:moveFrom w:id="2" w:author="x">{run("Gone")}</w:moveFrom>{bookmark}</w:p>'
                    f'<w:p><w:hyperlink w:anchor="dest">{run("Link")}</w:hyperlink></w:p>',
                    '',
                )
                self.assertNotIn('Gone', ''.join(root.itertext()))
                (href,) = root.xpath('//@href[starts-with(., "#")]')
                self.assertEqual(len(root.xpath('//*[@id=$id]', id=href[1:])), 1)

    def test_moved_ranges(self) -> None:
        # Word 2007 marks only the moved runs, not the paragraphs and table
        # rows that were moved with them, which are instead inside a range
        start, end = '<w:moveFromRangeStart w:id="1" w:name="move1"/>', '<w:moveFromRangeEnd w:id="1"/>'

        def run(text: str) -> str:
            return f'<w:r><w:t>{text}</w:t></w:r>'

        def gone(text: str = 'Gone') -> str:
            return f'<w:moveFrom w:id="2" w:author="x">{run(text)}</w:moveFrom>'

        def row(*cells: str) -> str:
            return '<w:tr>' + ''.join(f'<w:tc>{cell}</w:tc>' for cell in cells) + '</w:tr>'

        def table(*rows: str) -> str:
            return '<w:tbl>' + ''.join(rows) + '</w:tbl>'

        def p(content: str) -> str:
            return f'<w:p>{content}</w:p>'

        keep, other = row(p(run('a')), p(run('b'))), row(p(gone()), p(gone()))
        deleted = '<w:del w:id="3" w:author="x"><w:r><w:delText>Deleted</w:delText></w:r></w:del>'
        mark = '<w:pPr><w:rPr><w:moveFrom w:id="4" w:author="x"/></w:rPr></w:pPr>'
        go_back = '<w:bookmarkStart w:id="5" w:name="_GoBack"/><w:bookmarkEnd w:id="5"/>'
        for name, body, paras, rows in (
            ('paragraphs, one of them blank', p(start + gone()) + p('') + p(gone()) + end, 0, 0),
            ('only the text of a paragraph', p(start + gone() + end), 1, 0),
            ('blank paragraph after the range', p(start + gone()) + end + p(''), 1, 0),
            ('range without an end', p(start + gone()) + p(''), 2, 0),
            ('with deleted text', p(mark + deleted + gone()), 0, 0),
            ('with the last edit location', p(start + go_back + gone()) + end, 0, 0),
            ('table', table(row(p(start + gone()), p(gone())), other) + end, 0, 0),
            ('row', table(keep, row(p(start + gone()), p(gone())) + end, keep), 4, 2),
            ('only the text of a cell', table(keep, row(p(start + gone() + end), p(run('b')))), 4, 2),
            ('all but one of the cells in a row', table(row(p(start + gone()) + p(gone()) + end, p(run('b')))), 2, 1),
        ):
            with self.subTest(name=name):
                root = self.docx_to_html(p(run('First')) + body + p(run('Last')), '')
                self.assertNotIn('Gone', ''.join(root.itertext()))
                self.assertEqual(len(root.xpath('//*[local-name()="p"]')), paras + 2)
                self.assertEqual(len(root.xpath('//*[local-name()="tr"]')), rows)

    def test_justification(self) -> None:
        for val in ('both', 'distribute', 'thaiDistribute', 'lowKashida', 'mediumKashida', 'highKashida'):
            with self.subTest(val=val):
                self.docx_to_html(f'<w:p><w:pPr><w:jc w:val="{val}"/></w:pPr><w:r><w:t>x</w:t></w:r></w:p>', '')
                self.assertIn('text-align: justify', self.output_css)

    def test_symbol_font_names_are_case_insensitive(self) -> None:
        for font in ('Symbol', 'symbol'):
            with self.subTest(font=font):
                body = f'<w:p><w:r><w:rPr><w:rFonts w:ascii="{font}"/></w:rPr><w:t>{chr(0xF061)}</w:t></w:r></w:p>'
                fonts = f'<w:fonts xmlns:w="{self.namespace.namespaces["w"]}"><w:font w:name="{font}"/></w:fonts>'
                root = self.docx_to_html(body, '', {'word/fontTable.xml': fonts.encode()})
                self.assertEqual(root.xpath('string(//*[local-name()="p"])'), 'α')


def find_tests() -> unittest.TestSuite:
    loader = unittest.defaultTestLoader
    return unittest.TestSuite(
        loader.loadTestsFromTestCase(cls)
        for cls in (TestHyperlinks, TestFloatingImages, TestWhitespace, TestStyles, TestNotes, TestNoteNumbering, TestDocProps, TestConversion, TestInput)
    )
