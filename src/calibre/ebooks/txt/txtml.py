# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into plain text
"""

import re
from typing import TYPE_CHECKING

from lxml import etree

from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterable
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import TOC, Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Stylizer
    from calibre.utils.logging import Log

BLOCK_TAGS = [
    'div',
    'p',
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
    'li',
    'tr',
]

BLOCK_STYLES = [
    'block',
]

HEADING_TAGS = [
    'h1',
    'h2',
    'h3',
    'h4',
    'h5',
    'h6',
]

SPACE_TAGS = [
    'td',
    'th',
    'br',
]


class TXTMLizer:
    def __init__(self, log: Log) -> None:
        self.log = log

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to TXT...')
        self.oeb_book = oeb_book
        self.opts = opts
        self.toc_titles = []
        self.toc_ids = []
        self.last_was_heading = False

        self.create_flat_toc(self.oeb_book.toc)

        return self.mlize_spine()

    def mlize_spine(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer
        from calibre.utils.xml_parse import safe_xml_fromstring

        output = ['']
        output.append(self.get_toc())
        for item in self.oeb_book.spine:
            self.log.debug(f'Converting {item.href} to TXT...')
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            for x in root.iterdescendants(etree.Comment):
                if x.text and '--' in x.text:
                    x.text = x.text.replace('--', '__')
            content = etree.tostring(root, encoding='unicode')
            content = self.remove_newlines(content)
            content = safe_xml_fromstring(content)
            stylizer = Stylizer(content, item.href, self.oeb_book, self.opts, self.opts.output_profile)
            body = content.find(XHTML('body'))
            assert body is not None  # spine items always have a body, see parse_html()
            output += self.dump_text(body, stylizer, item)
            output += '\n\n\n\n\n\n'
        output = ''.join(output)
        output = '\n'.join(l.rstrip() for l in output.splitlines())
        output = self.cleanup_text(output)

        return output

    def remove_newlines(self, text: str) -> str:
        self.log.debug('\tRemove newlines for processing...')
        text = text.replace('\r\n', ' ')
        text = text.replace('\n', ' ')
        text = text.replace('\r', ' ')
        # Condense redundant spaces created by replacing newlines with spaces.
        text = re.sub(r'[ ]{2,}', ' ', text)

        return text

    def get_toc(self) -> str:
        toc = ['']
        if getattr(self.opts, 'inline_toc', None):
            self.log.debug('Generating table of contents...')
            toc.append('{}\n\n'.format(_('Table of Contents:')))
            unihandecoder = None
            if getattr(self.opts, 'asciiize', False):
                from calibre.utils.localization import get_udc

                unihandecoder = get_udc()
            for item in self.toc_titles:
                if unihandecoder is not None:
                    item = unihandecoder.decode(item)
                toc.append(f'* {item}\n\n')
        return ''.join(toc)

    def create_flat_toc(self, nodes: Iterable[TOC]) -> None:
        """
        Turns a hierarchical list of TOC href's into a flat list.
        """
        for item in nodes:
            self.toc_titles.append(item.title)
            self.toc_ids.append(item.href)
            self.create_flat_toc(item.nodes)

    def cleanup_text(self, text: str) -> str:
        self.log.debug('\tClean up text...')
        # Replace bad characters.
        text = text.replace('\xa0', ' ')

        # Replace vertical tabs and form feeds with single space. Tabs are
        # kept as they are used for paragraph indentation.
        text = re.sub(r'[\v\f]+', ' ', text)

        # Single line paragraph.
        text = re.sub(r'(?<=.)\n(?=.)', ' ', text)

        # Remove multiple spaces.
        text = re.sub(r'[ ]{2,}', ' ', text)

        # Remove excessive newlines.
        text = re.sub(r'\n[ ]+\n', '\n\n', text)
        if self.opts.remove_paragraph_spacing:
            text = re.sub(r'\n{2,}', '\n', text)
            text = re.sub(r'(?msu)^(?P<t>[^\t\n]+?)$', lambda mo: '{}\n\n'.format(mo.group('t')), text)
            text = re.sub(
                r'(?msu)(?P<b>[^\n])\n+(?P<t>[^\t\n]+?)(?=\n)',
                lambda mo: '{}\n\n\n\n\n\n{}'.format(mo.group('b'), mo.group('t')),
                text,
            )
        else:
            text = re.sub(r'\n{7,}', '\n\n\n\n\n\n', text)

        # Replace spaces at the beginning and end of lines
        # We don't replace tabs because those are only added
        # when remove paragraph spacing is enabled.
        text = re.sub(r'(?imu)^[ ]+', '', text)
        text = re.sub(r'(?imu)[ ]+$', '', text)

        # Remove empty space and newlines at the beginning of the document.
        text = re.sub(r'(?u)^[ \n]+', '', text)

        if self.opts.max_line_length:
            max_length = int(self.opts.max_line_length)
            if max_length < 25 and not self.opts.force_max_line_length:
                max_length = 25
            short_lines = []
            lines = text.splitlines()
            for line in lines:
                while len(line) > max_length:
                    space = line.rfind(' ', 0, max_length + 1)
                    if space != -1:
                        # Space was found.
                        short_lines.append(line[:space])
                        line = line[space + 1 :]
                    # Space was not found.
                    elif self.opts.force_max_line_length:
                        # Force breaking at max_lenght.
                        short_lines.append(line[:max_length])
                        line = line[max_length:]
                    else:
                        # Look for the first space after max_length.
                        space = line.find(' ', max_length, len(line))
                        if space != -1:
                            # Space was found.
                            short_lines.append(line[:space])
                            line = line[space + 1 :]
                        else:
                            # No space was found cannot break line.
                            short_lines.append(line)
                            line = ''
                # Add the text that was less than max_lengh to the list
                short_lines.append(line)
            text = '\n'.join(short_lines)

        return text

    def is_block(self, elem: _Element, stylizer: Stylizer) -> bool:
        from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace

        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            return False
        return barename(elem.tag) in BLOCK_TAGS or stylizer.style(elem)['display'] in BLOCK_STYLES

    def needs_block_separator(self, text: list[str]) -> bool:
        # True if the text output so far ends with non-whitespace content
        # that is not already terminated by a newline
        for chunk in reversed(text):
            stripped = chunk.rstrip(' \t')
            if stripped:
                return not stripped.endswith('\n')
        return False

    def dump_text(self, elem: _Element, stylizer: Stylizer, page: Manifest.Item) -> list[str]:
        """
        @elem: The element in the etree that we are working on.
        @stylizer: The style information attached to the element.
        @page: OEB page used to determine absolute urls.
        """
        from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace

        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                return [elem.tail]
            return ['']

        text = ['']
        style = stylizer.style(elem)

        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            if hasattr(elem, 'tail') and elem.tail:
                return [elem.tail]
            return ['']

        tag = barename(elem.tag)
        tag_id = elem.attrib.get('id', None)
        in_block = False
        in_heading = False

        # Are we in a heading?
        # This can either be a heading tag or a TOC item.
        if tag in HEADING_TAGS or f'{page.href}#{tag_id}' in self.toc_ids:
            in_heading = True
            if not self.last_was_heading:
                text.append('\n\n\n\n\n\n')

        # Are we in a paragraph block?
        if tag in BLOCK_TAGS or style['display'] in BLOCK_STYLES:
            if self.opts.remove_paragraph_spacing and not in_heading:
                text.append('\t')
            in_block = True

        if tag in SPACE_TAGS:
            text.append(' ')

        # Hard scene breaks.
        if tag == 'hr':
            text.append('\n\n* * *\n\n')
        # Soft scene breaks.
        try:
            ems = round((float(style.marginTop) / style.fontSize) - 1)
            if ems >= 1:
                text.append('\n' * ems)
        except Exception:
            pass

        if self.opts.use_alt_text_for_images and tag == 'img' and (alt := elem.get('alt')):
            text.append(_('[Image: {}]').format(alt))
        # Process tags that contain text.
        if hasattr(elem, 'text') and elem.text:
            text.append(elem.text)

        # Recurse down into tags within the tag we are in.
        for item in elem:
            if self.is_block(item, stylizer) and self.needs_block_separator(text):
                # A block nested after inline content, for example:
                # <li>foo<ul><li>bar</li></ul></li> must start on a new line
                text.append('\n\n')
            text += self.dump_text(item, stylizer, page)

        if in_block:
            text.append('\n\n')
        if in_heading:
            text.append('\n')
            self.last_was_heading = True
        else:
            self.last_was_heading = False

        if hasattr(elem, 'tail') and elem.tail:
            text.append(elem.tail)

        return text


def find_tests() -> unittest.TestSuite:
    import unittest
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull

    def convert(html: str, *recommendations: tuple[str, object, int]) -> str:
        with TemporaryDirectory() as tdir:
            src, dest = Path(tdir) / 'input.html', Path(tdir) / 'output.txt'
            src.write_text(html, encoding='utf-8')
            plumber = Plumber(str(src), str(dest), DevNull())
            plumber.merge_ui_recommendations(list(recommendations))
            plumber.run()
            return dest.read_text(encoding='utf-8')

    class TXTOutputTest(unittest.TestCase):
        def test_txt_nested_block_after_text(self) -> None:
            html = '<html><body><ul><li>foo<ul><li>bar</li></ul></li><li>baz</li></ul><div>x<span>y</span><div>z</div></div></body></html>'
            lines = [l for l in convert(html).splitlines() if l.strip()]
            self.assertEqual(lines, ['foo', 'bar', 'baz', 'xy', 'z'])
            lines = [l.strip() for l in convert(html, ('remove_paragraph_spacing', True, 3)).splitlines() if l.strip()]
            self.assertEqual(lines, ['foo', 'bar', 'baz', 'xy', 'z'])

        def test_txt_table_header_cells(self) -> None:
            html = '<html><body><table><tr><th>City</th><th>Population</th></tr><tr><td>Example</td><td>1000</td></tr></table></body></html>'
            lines = [l.strip() for l in convert(html).splitlines() if l.strip()]
            self.assertEqual(lines, ['City Population', 'Example 1000'])

        def test_mathml(self) -> None:
            def m(body: str, attrs: str = '') -> str:
                return f'<math xmlns="http://www.w3.org/1998/Math/MathML" {attrs}>{body}</math>'

            def script(tag: str, *children: str) -> str:
                return f'<{tag}>' + ''.join(f'<mn>{x}</mn>' if x.isdigit() else f'<mi>{x}</mi>' for x in children) + f'</{tag}>'

            half = script('mfrac', '1', '2')
            katex = '<span><span>{}</span><span aria-hidden="true">x</span></span>'
            cases = {
                'The area is ' + m('<mi>A</mi><mo>=</mo><mi>a</mi><mi>b</mi>', 'alttext="A = a b"') + ' square metres.': 'The area is A = a b square metres.',
                m(f'<semantics>{half}<annotation encoding="application/x-tex">a/b</annotation></semantics>'): 'a/b',
                m(f'<mi>y</mi><mo>=</mo><semantics>{half}<annotation encoding="application/x-tex">a/b</annotation></semantics>'): 'y = 1/2',
                'So ' + m('<mi>f</mi><mo>(</mo><mi>x</mi><mo>)</mo><mo>=</mo><mn>1</mn>') + '.': 'So f (x) = 1.',
                m(f'<mn>2</mn>{half}'): '2 1/2',
                m('<msup><mi>e</mi><mrow><mn>2</mn><mi>x</mi></mrow></msup>'): 'e^(2 x)',
                m('<msup><mi>x</mi><mn>10</mn></msup>'): 'x^10',
                m('<msqrt><mn>2</mn><mi>g</mi><mi>h</mi></msqrt>'): '√(2 g h)',
                m(script('mroot', 'x', '3')): 'x^(1/3)',
                m('<msup><msqrt><mi>x</mi></msqrt><mn>2</mn></msup>'): '(√x)^2',
                m('<msqrt><msup><mi>x</mi><mn>2</mn></msup></msqrt>'): '√(x^2)',
                m('<msup><mn>-1</mn><mn>2</mn></msup>'): '(-1)^2',
                m('<msup><mfenced><mrow><mi>a</mi><mo>+</mo><mi>b</mi></mrow></mfenced><mn>2</mn></msup>'): '(a + b)^2',
                m('<msup><mrow><mo>(</mo><mi>a</mi><mo>)</mo><mo>(</mo><mi>b</mi><mo>)</mo></mrow><mn>2</mn></msup>'): '((a) (b))^2',
                m('<maction actiontype="toggle" selection="2"><mi>a</mi><mi>b</mi></maction>'): 'b',
                m('<maction actiontype="tooltip"><mi>a</mi><mtext>tip</mtext></maction>'): 'a',
                m(script('msub', 'log', '2') + '<mn>8</mn>'): 'log_2 8',
                m('<msubsup><mo>∫</mo><mn>0</mn><mn>1</mn></msubsup><mn>2</mn><mi>x</mi>'): '∫_0^1 2 x',
                m('<mover><mi>p</mi><mo>^</mo></mover><mi>q</mi>'): 'p\u0302 q',
                m('<mover><mn>36</mn><mo>―</mo></mover>'): '(36)\u0304',
                m('<mover><mi>x</mi><mo>\u0302</mo></mover><mi>y</mi>'): 'x\u0302 y',
                m('<munder><mi>x</mi><mo>―</mo></munder><mi>y</mi>'): 'x\u0332 y',
                m('<mover><mrow><mi>A</mi><mo>+</mo><mi>B</mi></mrow><mo>¯</mo></mover>'): '(A + B)\u0304',
                m('<mo>(</mo><mfrac linethickness="0"><mi>n</mi><mi>k</mi></mfrac><mo>)</mo>'): '(n; k)',
                m('<mi>P</mi><mfenced separators="|"><mi>A</mi><mi>B</mi></mfenced>'): 'P (A|B)',
                m('<mn>1</mn><mspace width="1em"/><mn>2</mn>'): '1 2',
                m('<mmultiscripts><mi>C</mi><mprescripts/><mn>6</mn><mn>14</mn></mmultiscripts>'): '_6^14 C',
                m('<mmultiscripts><mi>R</mi><mi>i</mi><none/></mmultiscripts>'): 'R_i',
                m('<mtable>' + ''.join(f'<mtr><mtd><mn>{i}</mn></mtd><mtd><mn>{i + 1}</mn></mtd></mtr>' for i in (1, 3)) + '</mtable>'): '1, 2; 3, 4',
                m('<mtable><mtr><mtd><mi>x</mi></mtd><mtd><mo>=</mo><mn>1</mn></mtd></mtr></mtable>'): 'x = 1',
                m('<munderover><mo>∑</mo><mi>n</mi><mrow/></munderover><mi>x</mi>'): '∑_n x',
                'Let ' + katex.format(m('<mi>x</mi>')) + ' be.': 'Let x be.',
                'SVG ' + katex.format(m('<mi>x</mi>')).replace('>x</span>', '><svg xmlns="http://www.w3.org/2000/svg"><title>x</title></svg></span>'): 'SVG x',
                'Copy ' + katex.format(m('<mi>y</mi>')).replace('aria-hidden="true"', 'aria-hidden="true" class="hide"') + ' hidden': 'Copy y hidden',
                '<span><span aria-hidden="true">*</span> star <span>' + m('<mi>x</mi>') + '</span></span>': '* star x',
                '<span><span>where ' + m('<mi>y</mi>') + '</span><span aria-hidden="true">#</span></span>': 'where y#',
                '<span>' + m('<mi>y</mi>') + '</span> <span aria-hidden="true">#</span>': 'y #',
                'Inline ' + m('<mi>x</mi>', 'style="display: none"') + 'style': 'Inline style',
                'Hidden ' + m('<mi>x</mi>', 'class="hide"') + 'formula': 'Hidden formula',
            }
            html = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title><style>.hide {{ display: none }}</style></head><body>{}</body></html>'
            html = html.format(
                ''.join(f'<p>{x}</p>' for x in cases)
                + '<p>Before'
                + m('<mi>y</mi>', 'display="block"')
                + 'after</p><ol><li>one'
                + m('<mi>y</mi>', 'display="block"')
                + 'item</li></ol>'
            )
            for fmt in ('plain', 'markdown', 'textile'):
                with self.subTest(fmt=fmt):
                    text = convert(html, ('txt_output_formatting', fmt, 3)).replace('\\', '').replace('==', '')
                    lines = [l.strip().removeprefix('p. ') for l in text.splitlines() if l.strip()]
                    self.assertEqual(lines, [*cases.values(), 'Before', 'y', 'after', {'plain': '', 'markdown': '1. ', 'textile': '# '}[fmt] + 'one y item'])

        def test_mathml_in_formats_using_txt(self) -> None:
            html = '<html><body><p>Area <math xmlns="http://www.w3.org/1998/Math/MathML" alttext="A = a b"><mi>A</mi></math> end</p></body></html>'
            with TemporaryDirectory() as tdir:
                src = Path(tdir) / 'input.html'
                src.write_text(html, encoding='utf-8')
                for ext, recs in (('tcr', ()), ('pdb', (('format', 'doc', 3),)), ('pdb', (('format', 'ztxt', 3),))):
                    with self.subTest(ext=ext, recs=recs):
                        paths = str(src), str(Path(tdir) / f'book.{ext}'), str(Path(tdir) / 'output.txt')
                        for i, r in enumerate((recs, ())):
                            plumber = Plumber(paths[i], paths[i + 1], DevNull())
                            plumber.merge_ui_recommendations(list(r))
                            plumber.run()
                        self.assertIn('Area A = a b end', Path(paths[-1]).read_text(encoding='utf-8'))

        def test_txt_plus_after_tab(self) -> None:
            html = '<html><body><p>+358 123</p><p>A&#9;+ B</p></body></html>'
            for recs in ((), (('remove_paragraph_spacing', True, 3),)):
                lines = [l.strip() for l in convert(html, *recs).splitlines() if l.strip()]
                self.assertEqual(lines, ['+358 123', 'A\t+ B'])

        def test_txt_max_line_length(self) -> None:
            html = '<html><body><p>ABCDE FGHIJ KLMNO</p></body></html>'
            text = convert(html, ('max_line_length', 5, 3), ('force_max_line_length', True, 3))
            self.assertEqual(text.strip().splitlines(), ['ABCDE', 'FGHIJ', 'KLMNO'])

        def test_textile_abbr(self) -> None:
            html = '<html><body><p>Ask <abbr>NASA</abbr> or <abbr title="Example">EX</abbr> today.</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3))
            self.assertIn('Ask NASA or EX(Example) today.', text)

        def test_missing_image_source(self) -> None:
            html = (
                '<html><body><p>See <img alt="Figure 1" srcset="graph.png 1x"> below.</p>'
                '<p><img>After.</p><p><img src="x.png" alt="Map"> legend.</p>'
                '<p>A<br><img alt="Figure"> below.<br><img src="x.png" alt="Map"> key.</p></body></html>'
            )
            for fmt in ('markdown', 'textile'):
                with self.subTest(fmt=fmt):
                    text = convert(html, ('txt_output_formatting', fmt, 3), ('keep_image_references', True, 3))
                    self.assertIn('See Figure 1 below.', text)
                    self.assertIn('After.', text)
                    self.assertIn('Figure below.', text)
                    image = '![Map](x.png)' if fmt == 'markdown' else '!x.png(Map)!'
                    self.assertIn(image + ' legend.', text)
                    self.assertIn(image + ' key.', text)

        def test_markdown_literal_entity_text(self) -> None:
            html = (
                '<html><body><p>&amp;#60; <code>&amp;copy;</code></p><ul><li><pre>&amp;#169;</pre></li></ul>'
                '<p><a href="http://a.com" title="&amp;copy;">l</a></p></body></html>'
            )
            md = convert(html, ('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3))
            self.assertIn('[l](http://a.com "&amp;copy;")', md)
            # Read the Markdown back
            with TemporaryDirectory() as tdir:
                src, dest = Path(tdir) / 'input.md', Path(tdir) / 'output.txt'
                src.write_text(f'title: T &copy;\n\n{md}', encoding='utf-8')
                plumber = Plumber(str(src), str(dest), DevNull())
                plumber.run()
                text = dest.read_text(encoding='utf-8')
            for expected in ('&#60; &copy;', '&#169;'):
                self.assertIn(expected, text)
            self.assertEqual(plumber.oeb.metadata.title[0].value, 'T ©')

        def test_markdown_link_destinations(self) -> None:
            html = (
                '<html><body>'
                '<p>See <a href="https://example.org/a)b#part" title="Source">one</a> and <a href="https://example.org/c(d">two</a>.</p>'
                '<p>See <img src="cover).png" alt="Cover"> or <img src="my file.png" alt="Photo"></p>'
                '<p><a href="https://example.org/one%29two">encoded</a> <img src="cover.png" alt=""></p>'
                '</body></html>'
            )
            text = convert(html, ('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3), ('keep_image_references', True, 3))
            self.assertEqual(
                [line for line in text.splitlines() if line],
                [
                    'See [one](<https://example.org/a)b#part> "Source") and [two](<https://example.org/c(d>).',
                    'See ![Cover](<cover).png>) or ![Photo](<my file.png>)',
                    '[encoded](https://example.org/one%29two) ![](cover.png)',
                ],
            )

        def test_markdown_link_quoted_titles(self) -> None:
            from html import escape

            from html5_parser import parse

            from calibre.ebooks.txt.processor import convert_markdown

            urls = (
                'http://x.com/a_(b)',
                'http://x.com/a(b',
                'http://x.com/a b',
                'http://x.com/a)(b',
                'http://x.com/a"b',
                "http://x.com/a'(b)",
                r'http://x.com/a\(b',
                'http://x.com/a\\',
            )
            body = ''.join(f'<p><a href="{escape(url)}" title="say &quot;hi&quot; &amp;amp;">t</a></p>' for url in urls)
            text = convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3))
            self.assertIn('[t](http://x.com/a_(b) "say &quot;hi&quot; &amp;amp;")', text)
            links = [(a.get('href'), a.get('title')) for a in parse(convert_markdown(text)).iter('a')]
            self.assertEqual(links, [(url, 'say "hi" &amp;') for url in urls])

        def test_markdown_image_alt(self) -> None:
            html = '<html><body><p>A <img src="x.png"> B <img src="x.png" alt="R ]"></p></body></html>'
            text = convert(html, ('txt_output_formatting', 'markdown', 3), ('keep_image_references', True, 3))
            self.assertIn(r'A ![](x.png) B ![R \]](x.png)', text)
            text = convert(html, ('txt_output_formatting', 'markdown', 3), ('use_alt_text_for_images', True, 3))
            self.assertIn(r' B R \]', text)

        def test_markdown_table(self) -> None:
            def md_lines(html: str) -> list[str]:
                text = convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3))
                return [l.rstrip() for l in text.splitlines() if l.strip()]

            self.assertEqual(
                md_lines(
                    '<table><caption>Cap</caption><tfoot><tr><td>F</td><td colspan="2">G</td></tr></tfoot>'
                    '<thead><tr><th>City</th><th>Pop</th><th>N</th></tr></thead>'
                    '<tbody><tr><td rowspan="2">A|B</td><td><b>1</b></td><td><p>x</p><p>y</p></td></tr>'
                    '<tr><td>2</td><td style="display:none">hidden</td><td>C<table><tr><td>i1</td><td>i2</td></tr></table></td></tr></tbody>'
                    '</table><p>After</p>'
                ),
                [
                    'Cap',
                    '| City | Pop   | N       |',
                    '| ---- | ----- | ------- |',
                    r'| A\|B | **1** | x y     |',
                    '|      | 2     | C i1 i2 |',
                    '| F    | G     |         |',
                    'After',
                ],
            )
            # Without th cells there is no header row, so an empty one is used
            self.assertEqual(
                md_lines('<blockquote><table><tr><td>a</td></tr><tr><td>b</td><td>c</td></tr></table></blockquote>'),
                [
                    '>',
                    '> |     |     |',
                    '> | --- | --- |',
                    '> | a   |     |',
                    '> | b   | c   |',
                ],
            )
            # Block level syntax is not used inside cells, rowspans end with
            # their row group and tables in lists are indented
            self.assertEqual(
                md_lines(
                    '<blockquote><table><tbody><tr><td rowspan="3"><h2>H</h2><ul><li>l1</li><li>l2</li></ul><hr/><p>x</p><p>y</p></td>'
                    '<td rowspan="²">b</td></tr></tbody><tfoot><tr><td>F</td><td>G</td></tr></tfoot></table></blockquote>'
                    '<ul><li>item<table><tr><th>t</th></tr></table></li></ul>'
                ),
                [
                    '>',
                    '> |                 |     |',
                    '> | --------------- | --- |',
                    '> | **H** l1 l2 x y | b   |',
                    '> | F               | G   |',
                    '+ item',
                    '\t| t   |',
                    '\t| --- |',
                ],
            )

        def test_markdown_emphasis(self) -> None:
            def md_lines(html: str) -> list[str]:
                text = convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3))
                return [l.rstrip() for l in text.splitlines() if l.strip()]

            # Emphasis does not span blocks, is never empty and is kept away from whitespace
            self.assertEqual(
                md_lines(
                    '<div style="font-weight:bold">x<p>a</p><ul><li>l</li></ul><blockquote><p>q</p></blockquote>y</div>'
                    '<p>A<b></b>B<i> </i>C <b>bold </b>text<span style="font-weight:bold">s</span><b>t</b></p>'
                ),
                [
                    '**x**',
                    '**a**',
                    '+ **l**',
                    '>',
                    '> **q**',
                    '**y**',
                    'AB C **bold** text**st**',
                ],
            )
            # Nesting with links and code, emphasis markers are literal in code
            self.assertEqual(
                md_lines(
                    '<p><a href="http://x.com"><b>l</b> k</a> <b>x <code>y</code></b> <code>a<b>b</b></code> <i>i <b>b</b></i></p>'
                    '<h2><i>T</i></h2><table><tr><th><i>h</i></th></tr></table>'
                ),
                [
                    '[**l** k](http://x.com) **x `y`** `ab` *i **b***',
                    '## *T*',
                    '| *h* |',
                    '| --- |',
                ],
            )
            # Emphasis outside a link is not closed inside its text, text after
            # comments is escaped, empty code is dropped and bold is only
            # omitted in headings when inherited from them
            self.assertEqual(
                md_lines(
                    '<p><b><a href="http://x.com">t<div>u</div></a></b> <b>x<!-- c -->y*z <code></code></b></p>'
                    '<h1>a <span style="font-weight:normal">n <span style="font-weight:bold">b</span></span></h1>'
                ),
                [
                    r'**[t u](http://x.com)**',
                    r'**xy\*z**',
                    '# a n **b**',
                ],
            )

        def test_markdown_blocks(self) -> None:
            def md(html: str) -> str:
                text = convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3))
                return re.sub(r'\n{3,}', '\n\n', text).rstrip()

            # Preformatted text keeps its lines and indentation
            self.assertEqual(
                md('<pre><b>def</b> f(x):\n    <i>return</i> x &lt; 1\n\n\tend</pre><p>a</p>'),
                '    def f(x):\n        return x < 1\n\n            end\n\na',
            )
            # All the blocks in list items and quotes are inside them
            self.assertEqual(
                md('<ul><li><p>a</p><p>b</p></li><li>c<ul><li>d<p>e</p></li></ul>f</li></ul>g'),
                '+ a\n\n\tb\n\n+ c\n\t+ d\n\n\t\te\n\n\tf\n\ng',
            )
            self.assertEqual(
                md('<ol><li>a<pre>b\n  c</pre></li><li>d</li></ol>'),
                '1.  a\n\n\t    b\n\t      c\n\n2. d',
            )
            self.assertEqual(
                md('<blockquote><p>a</p><ul><li><p>b</p><p>c</p></li></ul></blockquote><p>d</p>'),
                '>\n> a\n>\n> + b\n>\n>     c\n\nd',
            )
            # Text next to a block is not joined to it, headings are a single line
            self.assertEqual(md('x<p>a</p>y<h1>b<br/>c</h1>z<ul><li>d</li></ul>'), 'x\n\na\n\ny\n\n# b c\n\nz\n\n+ d')
            # Text that looks like Markdown or HTML
            self.assertEqual(
                md('<p>- a<br/>&gt; b</p><p>1984. c 1. -</p><p>---</p><p>&lt;p&gt; &amp;lt; 1 &lt; 2 &amp; 3</p><table><tr><td>- d</td></tr></table>'),
                '\\- a  \n\\> b\n\n1984\\. c 1. -\n\n\\---\n\n&lt;p> &amp;lt; 1 < 2 & 3\n\n|     |\n| --- |\n| - d |',
            )

        def test_markdown_inline_blocks(self) -> None:
            def md(html: str) -> str:
                recs = (('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3), ('keep_image_references', True, 3))
                return re.sub(r'\n{3,}', '\n\n', convert(f'<html><body>{html}</body></html>', *recs)).rstrip()

            # Links and headings containing blocks are a single line
            self.assertEqual(md('a<a href="http://x.com"><p>b</p><p>c</p></a>d'), 'a\n\n[b c](http://x.com)\n\nd')
            self.assertEqual(md('<h1><div>a</div><div>b</div></h1>'), '# a b')
            self.assertEqual(md('<h2><a href="http://x.com"><div>a</div></a></h2>'), '## [a](http://x.com)')
            # Links and images in pre blocks in tables are not escaped
            self.assertIn(
                r'| a\_b [l](http://x.com/a_b) ![i](a_b.png) |',
                md('<table><tr><td><pre>a_b <a href="http://x.com/a_b">l</a> <img src="a_b.png" alt="i"></pre></td></tr></table>'),
            )

        def test_markdown_code_spans(self) -> None:
            html = (
                '<html><body>'
                '<p>Run <code>echo `name`</code> here.</p>'
                '<p><code>`left</code> and <code>right`</code></p>'
                '<p><code>a`<span>`</span>b</code> or <code>`</code></p>'
                '<p><b><code>x`y</code></b> and <code>a*b</code></p>'
                '<p><code>a`b</code><code>c</code> or <code>`x`</code><code>y`</code></p>'
                '<p><code>x<br/>a``b</code></p><p>Still a paragraph.</p>'
                '<p><code>x&#x2028;a``b</code></p><p>After.</p>'
                '<p><b><code><span style="display:none">skip</span></code></b>visible</p>'
                '<p><code><span style="display:none">hidden</span></code><code>a`b</code></p>'
                '<p>along <code> a`b </code> now.</p>'
                '</body></html>'
            )
            text = convert(html, ('txt_output_formatting', 'markdown', 3))
            self.assertEqual(
                [line for line in text.splitlines() if line],
                [
                    'Run `` echo `name` `` here.',
                    '`` `left `` and `` right` ``',
                    '```a``b``` or `` ` ``',
                    '**``x`y``** and `a*b`',
                    '``a`b``<!-- -->`c` or `` `x` ``<!-- -->`` y` ``',
                    '```x a``b```',
                    'Still a paragraph.',
                    '```x a``b```',
                    'After.',
                    'visible',
                    '``a`b``',
                    'along ``  a`b  `` now.',
                ],
            )

            # A link inside a code span must not absorb the break before the span.
            html = '<html><body><p>Before</p><code><a href="https://example.org/">x`y</a></code></body></html>'
            text = convert(html, ('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3))
            self.assertIn('Before\n\n``[x`y](https://example.org/)``', text)

        def test_markdown_code_line_breaks(self) -> None:
            def md(html: str) -> str:
                return convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3))

            self.assertIn('`a  \nb`', md('<p><code>a<br/>b</code></p>'))
            for second_line in ('# b', '&gt; b', '---', '<br/>b'):
                self.assertNotIn('\n', md(f'<p><code>a<br/>{second_line}</code></p>').strip())
            # Code containing blocks cannot be a code span
            self.assertIn('    one\n    two', md('<p>x</p><code><pre>one\ntwo</pre></code>'))
            self.assertNotIn('`', md('<code><div>one</div><div>two</div></code>'))

        def test_markdown_pre_blocks(self) -> None:
            def md(html: str) -> str:
                recs = (('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3), ('keep_image_references', True, 3))
                return re.sub(r'\n{3,}', '\n\n', convert(f'<html><body>{html}</body></html>', *recs)).rstrip()

            self.assertEqual(md('<pre>a<div>b</div>c<div>d</div><div><br/></div><div>e</div></pre>'), '    a\n    b\n    c\n    d\n\n    e')

        def test_markdown_scene_breaks(self) -> None:
            gap = 'style="margin-bottom: 4em"'
            for html in (f'<blockquote><p {gap}>a</p></blockquote>b', f'<ul><li><p {gap}>a</p></li></ul>b'):
                text = convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3))
                self.assertIn('a\n\n\n\n', text)

        def test_markdown_list_item_start(self) -> None:
            def md(html: str) -> str:
                recs = (('txt_output_formatting', 'markdown', 3), ('keep_links', True, 3), ('keep_image_references', True, 3))
                return re.sub(r'\n{3,}', '\n\n', convert(f'<html><body>{html}</body></html>', *recs)).rstrip()

            self.assertEqual(md('<ul><li><pre>a\n  b</pre></li></ul>'), '+   <!-- -->\n\n\t    a\n\t      b')
            self.assertEqual(md('<ul><li><blockquote><p>a</p></blockquote></li></ul>'), '+ > a')
            self.assertEqual(md('<ul><li><blockquote><p>a</p><p>b</p></blockquote></li></ul>'), '+ <!-- -->\n\n\t> a\n\t>\n\t> b')
            self.assertEqual(md('<p>a<br/>===</p>'), 'a  \n&#61;==')

        def test_markdown_ordered_list_numbers(self) -> None:
            def md(html: str) -> str:
                text = convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3))
                return re.sub(r'\n{2,}', '\n', text).strip()

            self.assertEqual(md('<ol start="5"><li>a</li><li>b</li></ol>'), '5. a\n6. b')
            self.assertEqual(md('<ol start="0"><li>a</li></ol>'), '0. a')
            self.assertEqual(md('<ol><li>a</li><li value="7">b</li><li>c</li></ol>'), '1. a\n<!-- -->\n7. b\n8. c')
            self.assertEqual(md('<ol start="x"><li>a</li></ol>'), '1. a')
            self.assertEqual(md('<ol start="-2"><li>a</li></ol>'), '1. a')
            for start in ('+5', ' 5.', '5abc'):
                self.assertEqual(md(f'<ol start="{start}"><li>a</li></ol>'), '5. a')
            # Very large numbers are limited
            self.assertEqual(md('<ol start="999999999"><li>a</li><li>b</li></ol>'), '99999. a\n<!-- -->\n99999. b')

            # Reversed lists count down
            self.assertEqual(md('<ol reversed=""><li>a</li><li>b</li></ol>'), '2. a\n<!-- -->\n1. b')
            self.assertEqual(md('<ol reversed="" start="7"><li>a</li><li>b</li></ol>'), '7. a\n<!-- -->\n6. b')
            self.assertEqual(
                md('<ol reversed="" start="1"><li>a</li><li>b</li><li>c</li></ol>'),
                '1. a\n<!-- -->\n0. b\n<!-- -->\n0. c',
            )
            self.assertEqual(md('<ol reversed=""><li style="display:none">h</li><li>a</li></ol>'), '1. a')

        def test_markdown_nested_ordered_list_numbers(self) -> None:
            def md(html: str) -> str:
                text = convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'markdown', 3))
                return re.sub(r'\n{3,}', '\n\n', text).strip()

            self.assertEqual(md('<ul><li>a<ol start="5"><li>b</li><li>c</li></ol></li></ul>'), '+ a\n\n\t5. b\n\t6. c')
            self.assertEqual(md('<ol><li>a<ol start="0"><li>b</li></ol></li></ol>'), '1. a\n\n\t0. b')
            self.assertEqual(md('<ol><li>a<ol><li>b</li></ol></li></ol>'), '1. a\n\t1. b')
            self.assertEqual(
                md('<ol><li>a<ol><li>x</li><li value="7">y</li></ol></li><li>b</li></ol>'),
                '1. a\n\t1. x\n\n\t<!-- -->\n\n\t7. y\n\n2. b',
            )

        def test_markdown_ordered_list_numbers_round_trip(self) -> None:
            from calibre.ebooks.txt.processor import convert_markdown

            text = convert(
                '<html><body><ol start="5"><li>a<ol start="3"><li>b</li></ol></li><li value="9">c</li></ol></body></html>',
                ('txt_output_formatting', 'markdown', 3),
            )
            for extensions in ((), ('sane_lists',)):
                html = convert_markdown(text, extensions=extensions)
                self.assertEqual(re.findall(r'<ol start="(\d+)">', html), ['5', '3', '9'])

        def test_textile_text_after_comment(self) -> None:
            html = '<html><body><p>a<!-- c --> *b* c</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3))
            self.assertIn('a == *b* c==', text)

        def test_textile_text_after_hidden_element(self) -> None:
            html = '<html><body><p>a<span style="display:none">h</span> *b* c</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3))
            self.assertIn('a == *b* c==', text)

        def test_textile_markup_characters_in_text(self) -> None:
            def textile(html: str) -> str:
                return convert(f'<html><body>{html}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))

            self.assertIn('== the __init__ method with **kwargs==', textile('<p>a<i>b</i> the __init__ method with **kwargs</p>'))
            self.assertIn('my__var, 2**3 and 5%%.', textile('<p>my__var, 2**3 and 5%%.</p>'))
            self.assertIn('[**Note*] text', textile('<p><b>*Note</b> text</p>'))
            self.assertIn('"a":http://x.com/b__c', textile('<p><a href="http://x.com/b__c">a</a> d</p>'))

        def test_textile_links_without_target(self) -> None:
            html = '<html><body><p><a href="http://x.com">a</a> b <a href="#none">c</a> d <a href="#none">e</a>.</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))
            self.assertIn('"a":http://x.com b c d e.', text)

        def test_textile_text_after_pre(self) -> None:
            html = '<html><body><pre>def __init__(self):\n    return 2 ** 3</pre><p>a\nb</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3))
            self.assertIn('def __init__(self):\n    return 2 ** 3\n', text)
            self.assertIn('a b', text)

        def test_textile_unsmarten(self) -> None:
            from html import unescape

            from calibre.ebooks.textile import Textile
            from calibre.ebooks.textile.unsmarten import unsmarten

            html = '<html><body><p>À la carte, 5¢</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3), ('unsmarten_punctuation', True, 3))
            self.assertIn('{A`} la carte, 5{c|}', text)
            chars = '¢£¥©®¼½¾×ßÀÁÂÃÄÅÆÇÈÉÊËÌÍÎÏÐÑÒÓÔÕÖØÙÚÛÜÝàáâãäåæçèéêëìíîïðñòóôõöøùúûüýÿČčĎďĚěĹĺĽľŇňŒœŔŕŘřŜŝŠšŤťŮůŽž•₣₤₨€™♠♣♥♦'
            for char in chars:
                self.assertEqual(unescape(Textile().macros_only(unsmarten(char))), char)
            # Macros are not expanded between < and >, their | must not split a table cell even there
            self.assertIn('<td> x < &#162; > y </td>', Textile().textile('| x < {c|} > y |'))
            self.assertIn('<td> x < &#162; > y </td>', Textile().textile('| x < {|c} > y |'))

        def test_textile_angle_brackets(self) -> None:
            html = (
                '<html><body><p>&lt;a&gt; 1 &lt; 2</p><p><code>&lt;b&gt;</code> <code>c *&lt;d&gt;</code> &lt;/e&gt;</p>'
                '<pre>&lt;f&gt;</pre><p><a href="http://x.com" title="&lt;g&gt;">&lt;h&gt;</a></p></body></html>'
            )
            text = convert(html, ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))
            for expected in ('&lt;a> 1 < 2', '@<b>@ @c *<d>@ &lt;/e>', 'pre. <f>', '"&lt;h>(<g>)":http://x.com'):
                self.assertIn(expected, text)

        def test_textile_tags_after_markup(self) -> None:
            from calibre.ebooks.textile import Textile

            # The < of the tag is not an alignment marker
            self.assertIn('<strong><code>x</code></strong>', Textile().textile('[*<code>x</code>*]'))
            # Protected content does not stop the deleted text from being recognized
            self.assertIn('<del><code>x</code></del>', Textile().textile('a [-<code><notextile>x</notextile></code>-]'))

        def test_textile_code_and_entities(self) -> None:
            from calibre import xml_replace_entities
            from calibre.ebooks.textile import Textile

            def textile(body: str, *recs: tuple[str, object, int]) -> str:
                return convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), *recs)

            def html(body: str, *recs: tuple[str, object, int]) -> str:
                return Textile().textile(xml_replace_entities(textile(body, *recs)))

            # Literal entity text
            self.assertIn('a &amp;lt; &amp;copy; &amp;#60; b', html('<p>a &amp;lt; &amp;copy; &amp;#60; b</p>'))
            self.assertIn('<code><notextile>&amp;copy;</notextile></code>', textile('<p><code>&amp;copy;</code></p>'))
            self.assertIn('<pre>a &amp;copy;\n  \n  &lt;b></pre>', html('<pre>a &amp;copy;<br/><br/>  &lt;b&gt;</pre>'))

            # Code that Textile would not recognize between @ characters
            self.assertIn('word<code>&lt;y></code>s', html('<p>word<code>&lt;y&gt;</code>s</p>'))
            self.assertIn('<strong><code>x</code></strong>', html('<p>a <b><code>x</code></b></p>'))
            self.assertIn('<del><code>x</code></del>', html('<p>a <s><code>x</code></s></p>'))
            self.assertIn('<td> <code>a|b</code></td>', html('<table><tr><td><code>a|b</code></td></tr></table>'))
            self.assertIn('<code>a@b</code>', html('<p><code>a@b</code></p>'))
            self.assertIn('@¢@ {c|}', textile('<p><code>¢</code> ¢</p>', ('unsmarten_punctuation', True, 3)))

        def test_textile_links_next_to_text(self) -> None:
            from html import unescape

            from calibre.ebooks.textile import Textile

            def textile(body: str) -> str:
                return convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))

            link = '<a href="http://x.com/y">a</a>'
            # Brackets are only used when needed
            self.assertIn('p. "a":http://x.com/y, b ("a":http://x.com/y).', textile(f'<p>{link}, b ({link}).</p>'))
            self.assertIn('p. ["a":http://x.com/y]s b', textile(f'<p>{link}s b</p>'))
            self.assertRegex(textile('<p><a href="#c">1</a><i id="c">b</i></p>'), r'\["1":#[^\]]+\]\[_')
            for body in (
                f'{link}s',
                f'{link}; b',
                f'{link}\u2014b',
                f'{link}/b c',
                f'{link}{link}',
                f'{link}<b>b</b>',
                f'{link}<sup>1</sup>',
                f'<i>{link}</i> b',
                f'<b>b</b>/c {link}',
                '<a href="http://x.com/y(z)">a</a>) b',
                '<a href="http://x.com/y." title="t">a</a> b',
            ):
                html = Textile().textile(textile(f'<p>{body}</p>'))
                with self.subTest(body=body, html=html):
                    self.assertEqual(re.findall(r'href="([^"]+)"', html), re.findall(r'href="([^"]+)"', body))
                    self.assertEqual(''.join(unescape(re.sub(r'<[^>]+>', '', html)).split()), ''.join(re.sub(r'<[^>]+>', '', body).split()))

        def test_textile_links_and_quoted_text(self) -> None:
            def textile(body: str) -> str:
                return convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))

            a, b = '<a href="http://x.com/a">a</a>', '<a href="http://x.com/b">b</a>'
            self.assertIn('p. "a":http://x.com/a "c": d "b":http://x.com/b', textile(f'<p>{a} "c": d {b}</p>'))
            text = textile(f'<p>{a}</p><p>"c": d</p><p>{b}</p>')
            self.assertIn('p. "a":http://x.com/a\n', text)
            self.assertIn('p. "b":http://x.com/b', text)
            # Nested links, possible in XHTML, keep the quotes of both
            self.assertIn('"c "a":http://x.com/a d":http://x.com/o', textile(f'<div><a href="http://x.com/o">c {a} d</a></div>'))
            # Link syntax is literal in code, so no brackets are added
            self.assertIn('@"a":http://x.com/a@', textile(f'<p><code>{a}</code></p>'))
            self.assertIn('"a":http://x.com/as', textile(f'<pre>{a}s</pre>'))

        def test_textile_styled_text_and_quotes_in_links(self) -> None:
            from calibre import xml_replace_entities
            from calibre.ebooks.textile import Textile

            # The text of a link and its expected HTML
            cases = (
                ('a <b>b</b> c', 'a <strong>b</strong> c'),
                ('<b>a</b>', '<strong>a</strong>'),
                ('a<b>b</b>c', 'a<strong>b</strong>c'),
                ('<i>a</i>b', '<em>a</em>b'),
                ('<b><i>a</i>b</b>', '<strong><em>a</em>b</strong>'),
                ('a "b"', 'a &#8220;b&#8221;'),
                ('<b>"a" b</b>', '<strong>&#8220;a&#8221; b</strong>'),
                ('<code>a "b"</code> "c"', '<code>a "b"</code> &#8220;c&#8221;'),
            )
            # A single conversion for all the cases, as conversions are slow
            body = ''.join(f'<p><a href="http://x.com/{i}">{text}</a> d</p>' for i, (text, _) in enumerate(cases))
            body += '<p><a href="http://x.com/t" title="a &quot;b&quot; c">d</a></p>'
            txt = convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))
            # Brackets are only used when needed
            self.assertIn('"a *b* c":http://x.com/0', txt)
            self.assertIn('"*a*":http://x.com/1', txt)
            html = Textile().textile(xml_replace_entities(txt))
            for i, (text, expected) in enumerate(cases):
                with self.subTest(text=text):
                    self.assertIn(f'<a href="http://x.com/{i}">{expected}</a> d', html)
            self.assertIn('<a href="http://x.com/t" title="a &#34;b&#34; c">d</a>', html)

        def test_textile_quotes_in_image_alt_text(self) -> None:
            from calibre.ebooks.textile import Textile

            html = Textile().textile('!a.png(b "c" d)!')
            self.assertIn('title="b &#34;c&#34; d" alt="b &#34;c&#34; d"', html)

        def test_textile_link_aliases(self) -> None:
            from calibre.ebooks.textile import Textile

            for alias in ('x', '_x', '-x', 'x_'):
                html = Textile().textile(f'[{alias}]http://x.com/\n\n"a":{alias}')
                self.assertEqual(re.findall(r'href="([^"]+)"', html), ['http://x.com/'], alias)
            for markup in ('*b*', '_b_', '**b**'):
                self.assertIn('/c', Textile().textile(f'[{markup}]/c'), markup)

        def test_textile_super_and_sub_scripts(self) -> None:
            from html import unescape

            from calibre.ebooks.textile import Textile

            def textile(body: str) -> str:
                return convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))

            # Brackets are only used when needed
            self.assertIn('p. x ^2^, (~a b~) H[~2~]O', textile('<p>x <sup>2</sup>, (<sub>a b</sub>) H<sub>2</sub>O</p>'))
            # Markup is literal in code, so no brackets are added
            self.assertIn('@x^2^@', textile('<p><code>x<sup>2</sup></code></p>'))
            link = '<a href="http://x.com/y">1</a>'
            for body in (
                'a<sup>b c</sup> d',
                '<sup>n+1</sup>b',
                f'a<sup>{link}</sup> b',
                f'a<sup>{link}</sup>.',
                'a<sup><b>b</b></sup> c',
                'a <sub><i>b</i></sub>, c',
                'a<sup> 1 </sup>b',
                '<b>a</b><sup>2</sup>',
                '<i><sup>1</sup> a</i>',
                '<i><b>b</b> a</i>',
                '<b><sup>[2]</sup></b>',
                'a<sup>2</sup><sub>3</sub>b',
                'a<sup>b<sup>c</sup></sup> d',
                'a<sub><sub>b</sub> c</sub>',
                'a<sup>[note]</sup>^ d',
                'a<sup>b^c</sup> d',
                'a ^&gt;b c<sup>:%</sup>',
            ):
                html = Textile().textile(textile(f'<p>{body}</p>'))
                with self.subTest(body=body, html=html):
                    for tag in ('sup', 'sub', 'a'):
                        pat = rf'<{tag}\b[^>]*>(.*?)</{tag}>'
                        actual, expected = ([re.sub(r'<[^>]+>', '', x).strip() for x in re.findall(pat, h)] for h in (html, body))
                        self.assertEqual(actual, expected)
                    actual, expected = (''.join(unescape(re.sub(r'<[^>]+>', '', h)).split()) for h in (html, body))
                    self.assertEqual(actual, expected)

        def test_textile_colors_and_anchors(self) -> None:
            def textile(body: str) -> str:
                recs = (('txt_output_formatting', 'textile', 3), ('keep_links', True, 3), ('keep_color', True, 3))
                return convert(f'<html><body>{body}</body></html>', *recs).strip()

            red = 'style="color: red"'
            for html, expected in (
                (f'<p>a <span {red}>b</span>, c</p>', 'a %{color:red;}b%, c'),
                (f'<p><span {red}>O</span>nce</p>', '[%{color:red;}O%]nce'),
                (f'<p>a <span {red}>b </span>c</p>', 'a %{color:red;}b% c'),
                (f'<p>a <span {red}>b<br/>c</span></p>', 'a %{color:red;}b%\n%{color:red;}c%'),
                (f'<p><b {red}>a<br/>b</b></p>', '[*{color:red;}a*]\n[*{color:red;}b*]'),
                (f'<p><small {red}>a</small> b</p>', '%{color:red;}a% b'),
                (f'<p><span {red}>a <span style="color: blue">b</span></span></p>', '<span style="color:red;">a [%{color:blue;}b%]</span>'),
                (f'<p><code>a <span {red}>b</span></code></p>', '@a b@'),
                (f'<pre>a <span {red}>b</span></pre>', 'pre. a b'),
                ('<p>a<a name="x">b</a>c</p>', 'abc'),
            ):
                with self.subTest(html=html):
                    self.assertEqual(textile(html).removeprefix('p. '), expected)
            from calibre.ebooks.textile import Textile

            for html, expected in (
                (f'<p><span {red}><code>x<br/>z</code></span></p>', '<span style="color:red;"><code>x\nz</code></span>'),
                ('<p><b><code>x<br/>z</code></b></p>', '<strong><code>x\nz</code></strong>'),
                (f'<p><span {red}>%off%</span></p>', '<span style="color:red;">&#37;off&#37;</span>'),
                ('<p>a<a name="x">b</a>[1]</p>', 'ab&#91;1]'),
                ('<p>a[2] [3]</p>', 'a&#91;2] [3]'),
            ):
                with self.subTest(html=html):
                    self.assertIn(expected, Textile().textile(textile(html)))
            text = textile('<p>a<span id="x">b</span>c<a id="y"></a>d <a href="#x">e</a> <a href="#y">f</a></p>')
            self.assertRegex(text, r'a\[%\(#[^)]+\)b%\]c<span id="[^"]+"></span>d ')

        def test_textile_white_space_in_styles(self) -> None:
            from calibre.ebooks.textile import Textile

            def textile(body: str) -> str:
                return convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))

            self.assertIn('p. *Note* a _b_ c', textile('<p><b>Note </b>a<i> b </i>c</p>'))
            self.assertIn('p. a b', textile('<p>a<b> </b>b</p>'))
            for body, expected in (
                ('<b>a </b>b', '<strong>a</strong> b'),
                ('a<u> b</u>', 'a <ins>b</ins>'),
                ('a <s>b </s>c', 'a <del>b</del> c'),
                ('<b>a&#160;</b>b', '<strong>a</strong>\xa0b'),
                ('<b><i>a </i></b>b', '<strong><em>a</em></strong> b'),
                ('<b>a <i>b </i></b>c', '<strong>a <em>b</em></strong> c'),
                ('<b>a <i> </i></b>c', '<strong>a</strong> c'),
                ('<b>a<br/></b>b', '<strong>a</strong><br />b'),
                ('<b><i>a <br/></i>b</b>', '<strong><em>a</em></strong><br /><strong>b</strong>'),
                ('<a href="http://x.com/y"><b>a </b>b</a>', '<a href="http://x.com/y"><strong>a</strong> b</a>'),
            ):
                with self.subTest(body=body):
                    self.assertIn(expected, re.sub(r' {2,}', ' ', Textile().textile(textile(f'<p>{body}</p>'))))

        def test_textile_styled_lines(self) -> None:
            from calibre.ebooks.textile import Textile

            def html(body: str) -> str:
                txt = convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3))
                return re.sub(r'>[ \t\n]+<', '><', Textile().textile(txt))

            for body, expected in (
                # Indentation after a line break is kept
                ('<p><i>a<br/>&#160;&#160;b</i></p>', '<em>a</em><br />\xa0\xa0<em>b</em>'),
                ('<p><i>a&#160;<br/>&#8195;b</i></p>', '<em>a</em>\xa0<br />\u2003<em>b</em>'),
                ('<p>a<br/>&#160;&#160;b</p>', 'a<br />\xa0\xa0b'),
                ('<pre><b>a<br/>    <i>b</i></b></pre>', '<pre>a\n    b\n</pre>'),
                # Lines with no text get no markers
                ('<p><i>a<br/><br/>b</i></p>', '<p><em>a</em></p><p><em>b</em></p>'),
                ('<p><b><i>a <br/> </i> <br/> c</b></p>', '<p><strong><em>a</em></strong></p><p><strong>c</strong></p>'),
                # The markers follow the prefix of the block
                ('<ul><li style="font-weight:bold"> a </li></ul>', '<li><strong>a</strong></li>'),
                ('<blockquote style="font-style:italic">a</blockquote>', '<em>a</em></p></blockquote>'),
                ('<table><tr><td style="font-weight:bold"> a </td></tr></table>', '<td><strong>a</strong></td>'),
                ('<table><tr style="font-weight:bold"><td>a</td><td>b</td></tr></table>', '<td><strong>a</strong></td><td><strong>b</strong></td>'),
            ):
                with self.subTest(body=body):
                    self.assertIn(expected, html(f'{body}'))

        def test_textile_blocks(self) -> None:
            from calibre.ebooks.textile import Textile

            def html(body: str, keep_color: bool = False) -> str:
                recs = (('txt_output_formatting', 'textile', 3), ('keep_links', True, 3), ('keep_color', keep_color, 3))
                txt = convert(f'<html><body>{body}</body></html>', *recs)
                return re.sub(r'>[ \t\n]+<', '><', Textile().textile(txt)).strip()

            for body, expected in (
                # Lines ending in a period are not empty Textile block markers.
                ('<p>Dear Reader.<br/>please turn the page.</p>', '<p>Dear Reader.<br />please turn the page.</p>'),
                ('<p>First line.<br/>please.</p>', '<p>First line.<br />please.</p>'),
                ('<p>Line<br/>p.<br/>p{2.5cm}.</p>', '<p>Line<br />p.<br />p{2.5cm}.</p>'),
                ('<p>First<br/>pre.<br/>bc. Example</p>', '<p>First<br />pre.<br />bc. Example</p>'),
                ('<pre><code>word</code></pre>', '<pre><code>word\n</code></pre>'),
                ('<p>A</p><pre>\n  <code>word</code>\n</pre>', '<p>A</p><pre><code>word\n</code></pre>'),
                ('<p>A</p><pre>\n  word</pre>', '<p>A</p><pre>  word\n</pre>'),
                ('<pre>a <code>b</code> c</pre>', '<pre>a b c\n</pre>'),
                ('<p>A</p><pre>\n</pre><p>B</p>', '<p>A</p><p>B</p>'),
                ('<table><tr><td><pre><code>a</code></pre></td></tr></table>', '<table><tr><td>a</td></tr></table>'),
                ('<p>First</p><p style="text-align:center">Mr.<br/>Smith</p>', '<p>First</p><p style="text-align:center;">Mr.<br />Smith</p>'),
                ('<p>A</p><p style="text-align:center">&#160;Mr.<br/>B</p>', '<p>A</p><p style="text-align:center;">\xa0Mr.<br />B</p>'),
                # No literal block prefixes or bullets
                ('<p><br/>x</p>', '<p>x</p>'),
                ('<p></p><p>x</p>', '<p></p><p>x</p>'),
                ('<ul><li></li><li>b</li></ul>', '<ul><li>\xa0</li><li>b</li></ul>'),
                ('<ol><li><p>a</p></li><li><div><p>b</p></div></li></ol>', '<ol><li>a</li><li>b</li></ol>'),
                ('<blockquote><p>a</p></blockquote>', '<blockquote><p>a</p></blockquote>'),
                # Styled elements that contain blocks
                ('<div style="font-weight:bold"><p>a</p><p>b</p></div>', '<p><strong>a</strong></p><p><strong>b</strong></p>'),
                ('<blockquote style="font-style:italic"><p>a</p></blockquote>', '<blockquote><p><em>a</em></p></blockquote>'),
                ('<ul><li style="font-weight:bold"><p>a</p></li></ul>', '<ul><li><strong>a</strong></li></ul>'),
                ('<b><div>a</div>tail</b>', '<p><strong>a</strong><br /><strong>tail</strong></p>'),
                # Adjacent styles
                ('<p><i>a</i><i><b>b&#160;</b>c</i></p>', '<p><em>a<strong>b</strong>\xa0c</em></p>'),
                ('<p><s>a<b> b<br/>c</b></s></p>', '<p><del>a <strong>b</strong></del><br /><del><strong>c</strong></del></p>'),
                # Empty elements and links
                ('<p>a</p><h2><br/></h2><p>b</p>', '<p>a</p><h2></h2><p>b</p>'),
                ('<p>a</p><blockquote></blockquote>', '<p>a</p><blockquote><p>\xa0</p></blockquote>'),
                ('<p>a</p><p></p>', '<p>a</p>'),
                ('<ul><li><p></p></li></ul>', '<ul><li>\xa0</li></ul>'),
                ('<p><b><a href="http://x.com/"><br/></a></b>x</p>', '<p>x</p>'),
                # A block after loose text, and a <div> starting with a block
                ('a<p>b</p>', '<p>a</p><p>b</p>'),
                ('<div><div><p>a</p></div></div>', '<p>a</p>'),
                # A line break in the text of a link
                ('<p><b><a href="http://x.com/">a<br/>b</a></b></p>', '<p><strong><a href="http://x.com/">a b</a></strong></p>'),
                # Indentation after a blank line
                ('<p>a<br/><br/>&#160;&#160;b</p>', '<p>a</p><p>\xa0\xa0b</p>'),
            ):
                with self.subTest(body=body):
                    self.assertEqual(html(body), expected)

            # An otherwise empty wrapper can still be a link target.
            link, target = '<p><a href="#x">Jump</a></p>', '<div id="x"><p>Target.</p></div>'
            self.assertRegex(html(link + target), r'href="#([^"]+)".* id="\1"')
            self.assertRegex(html(target + link), r'id="([^"]+)".*href="#\1"')
            empty = '<p id="x" style="color:rgba(1,2,3,0.5)"> </p>'
            self.assertRegex(html(link + empty, keep_color=True), r'href="#([^"]+)".* id="\1"')
            # The anchor of a wrapper is moved into the block that follows it
            nested = '<div id="x"><div id="y"><p><a href="http://a.com">Target</a></p></div></div>'
            ans = html(link + '<p><a href="#y">Jump</a></p>' + nested)
            self.assertRegex(ans, r'<p><span id="[^"]+"></span><span id="[^"]+"></span><a href="http://a.com">Target</a></p>$')
            self.assertNotRegex(ans, r'<p[^>]*></p>')
            for before in ('', '<p>A</p>'):
                ans = html(before + '<blockquote><!----><p id="x">Quote</p></blockquote>' + link)
                self.assertRegex(ans, r'<blockquote><p><span id="[^"]+"></span>Quote</p></blockquote>')
            # A paragraph that writes no prefix of its own keeps its anchor
            for body in (
                '<ul><li><p id="x">(a) b</p></li></ul>', '<ol><li><div><h2 id="x">(a) b</h2></div></li></ol>',
                '<blockquote><p id="x">(a) b</p></blockquote>', '<table><tr><td><p id="x">(a) b</p></td></tr></table>',
            ):  # fmt: skip
                with self.subTest(body=body):
                    self.assertRegex(html(link + body), r'href="#([^"]+)".*<span id="\1"></span>\(a\) b<')
                    # An unused one changes nothing
                    self.assertEqual(html(body), html(body.replace(' id="x"', '')))
            body = '<ul><li><p id="x"><b>b</b> <code>c</code></p></li></ul>'
            self.assertEqual(html(body), html(body.replace(' id="x"', '')))
            self.assertIn('* *b* @c@', convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3)))
            # What precedes the first text of a list item or quote does not separate it from the marker
            for before in ('<div> </div> ', '<!---->', '<br/>', '<p style="margin-top:4em"></p>'):
                for tag, expected in (('ul><li', '<ul><li>Y</li></ul>'), ('blockquote', '<blockquote><p>Y</p></blockquote>')):
                    body = f'<{tag}>{before}<p>Y</p></{"li></ul" if "li" in tag else tag}>'
                    with self.subTest(body=body):
                        self.assertEqual(html(body), expected)
            self.assertEqual(html('<ul><li><div></div><ul><li>Y</li></ul></li></ul>'), '<ul><li>\xa0\n\t<ul><li>Y</li></ul></li></ul>')
            for body in ('<ul><li><p id="x"></p></li></ul>', '<blockquote><p id="x"> </p></blockquote>'):
                with self.subTest(body=body):
                    self.assertRegex(html(link + body), r'href="#([^"]+)".*<span id="\1"></span>')
                    self.assertEqual(html(body), html(body.replace(' id="x"', '')))

        def test_textile_tables(self) -> None:
            from calibre.ebooks.textile import Textile

            def html(body: str) -> str:
                txt = convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3))
                return re.sub(r'>[ \t\n]+<', '><', Textile().textile(txt)).strip()

            def table(*rows: str) -> str:
                return '<table>' + ''.join(f'<tr>{row}</tr>' for row in rows) + '</table>'

            for body, expected in (
                # A cell is a single line
                (table('<td><p>a</p><p>b</p></td><td><div>c</div></td>'), table('<td>a<br />b</td><td>c</td>')),
                (table('<td>a<br/>b</td><td><ol><li>c</li><li>d</li></ol></td>'), table('<td>a<br />b</td><td>1. c<br />2. d</td>')),
                (table('<td><b>a<br/>b</b></td>'), table('<td><strong>a</strong><br /><strong>b</strong></td>')),
                # | does not split cells
                (table('<td>a|b</td><td><code>c|d</code></td>'), table('<td>a<span></span>|b</td><td><code>c|d</code></td>')),
                # White space, empty rows and empty tables
                ('<table>\n <tbody>\n  <tr>\n   <td>a</td>\n   <td>b</td>\n  </tr>\n  <tr></tr>\n </tbody>\n</table>', table('<td>a</td><td>b</td>')),
                ('<table></table><p>a</p>', '<p>a</p>'),
                # Captions and loose text around a table
                ('<table><caption>a</caption><tr><td>b</td></tr></table>', '<p style="text-align:center;">a</p>' + table('<td>b</td>')),
                (f'a{table("<td>b</td>")}c', '<p>a</p>' + table('<td>b</td>') + '<p>c</p>'),
                # Text that looks like the attributes of a cell
                (table('<td>(a). b</td>'), table('<td>(a). b</td>')),
                # Tables that Textile cannot express are written as paragraphs
                (table(f'<td>{table("<td>a</td>")}</td><td>b</td>'), table('<td>a</td>') + '<p>b</p>'),
                (f'<ul><li>a{table("<td>b</td>")}</li></ul>', '<ul><li>a</li></ul><p>b</p>'),
                (table('a<td>b</td>'), '<p>a</p><p>b</p>'),
            ):
                with self.subTest(body=body):
                    self.assertEqual(html(body), expected)

        def test_textile_text_like_attributes(self) -> None:
            from html import escape, unescape

            from calibre.ebooks.textile import Textile

            def visible_text(body: str) -> str:
                txt = convert(f'<html><body>{body}</body></html>', ('txt_output_formatting', 'textile', 3), ('keep_links', True, 3))
                return unescape(re.sub(r'</?[a-z][^<>]*>', '', Textile().textile(txt))).strip()

            for text in ('(a). Item', '(1)-(3)', '(see), then', '[Note]: x', ':a b', '=5', '>10'):
                for template in ('<b>{}</b>', '<i>{}</i>', '<u>{}</u>', '<sup>{}</sup>', '<cite>{}</cite>', '<a href="http://x.com/">{}</a>'):
                    with self.subTest(text=text, template=template):
                        self.assertEqual(visible_text(f'<p>{template.format(escape(text, quote=False))}</p>'), text)
            # Links, where the text can also be read as a title, and table cells
            for body, text in (
                ('<p><a href="http://x.com/">(1) Introduction</a></p>', '(1) Introduction'),
                ('<p><a href="http://x.com/">Chapter (1)</a></p>', 'Chapter (1)'),
                ('<p><a href="http://x.com/"><b>Chapter (1)</b></a></p>', 'Chapter (1)'),
                ('<table><tr><td>. . .</td></tr></table>', '. . .'),
                ('<table><tr><td>_a</td></tr></table>', '_a'),
            ):
                with self.subTest(body=body):
                    self.assertEqual(visible_text(body), text)
            # Nothing is added where Textile keeps the text
            txt = convert('<html><body><p>(a). b <b>(a) c</b></p></body></html>', ('txt_output_formatting', 'textile', 3))
            self.assertIn('p. (a). b [*(a) c*]', txt)

        def test_textile_images_and_line_breaks_in_scripts(self) -> None:
            from calibre.ebooks.textile import Textile

            html = '<html><body><p>a<sup><img src="x.png"></sup> b<sub>c<br>d</sub></p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3), ('keep_image_references', True, 3))
            html = Textile().textile(text)
            self.assertRegex(html, r'a<sup><img [^>]*/></sup> b<sub>c<br />d</sub>')

        def test_textile_image_alt(self) -> None:
            html = '<html><body><p>Before <img src="x.png" alt="red square"> after.</p></body></html>'
            text = convert(html, ('txt_output_formatting', 'textile', 3), ('use_alt_text_for_images', True, 3))
            self.assertIn('Before red square after.', text)
            self.assertNotIn('!', text)
            text = convert(html, ('txt_output_formatting', 'textile', 3), ('keep_image_references', True, 3))
            self.assertIn('!x.png(red square)!', text)

    return unittest.defaultTestLoader.loadTestsFromTestCase(TXTOutputTest)
