# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

import glob
import os
import re
import textwrap
from bisect import bisect_right
from typing import IO, TYPE_CHECKING

from calibre.customize.conversion import InputFormatPlugin, OptionRecommendation
from calibre.utils.localization import _

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import OEBBook
    from calibre.ebooks.rtf.input import Converter
    from calibre.utils.logging import Log

border_style_map = {
    'single': 'solid',
    'double-thickness-border': 'double',
    'shadowed-border': 'outset',
    'double-border': 'double',
    'dotted-border': 'dotted',
    'dashed': 'dashed',
    'hairline': 'solid',
    'inset': 'inset',
    'dash-small': 'dashed',
    'dot-dash': 'dotted',
    'dot-dot-dash': 'dotted',
    'outset': 'outset',
    'tripple': 'double',
    'triple': 'double',
    'thick-thin-small': 'solid',
    'thin-thick-small': 'solid',
    'thin-thick-thin-small': 'solid',
    'thick-thin-medium': 'solid',
    'thin-thick-medium': 'solid',
    'thin-thick-thin-medium': 'solid',
    'thick-thin-large': 'solid',
    'thin-thick-thin-large': 'solid',
    'wavy': 'ridge',
    'double-wavy': 'ridge',
    'striped': 'ridge',
    'emboss': 'inset',
    'engrave': 'inset',
    'frame': 'ridge',
}


class RTFInput(InputFormatPlugin):
    name = 'RTF Input'
    author = 'Kovid Goyal'
    description = _('Convert RTF files to HTML')
    file_types = {'rtf'}
    commit_name = 'rtf_input'

    options = {
        OptionRecommendation(
            name='ignore_wmf',
            recommended_value=False,
            help=_('Ignore WMF images instead of replacing them with a placeholder image.'),
        ),
    }

    def generate_xml(self, stream: str) -> bytes:
        from calibre.ebooks.rtf2xml.ParseRtf import ParseRtf

        ofile = 'dataxml.xml'
        run_lev, debug_dir, indent_out = 1, None, 0
        if getattr(self.opts, 'debug_pipeline', None) is not None:
            try:
                os.mkdir('rtfdebug')
                debug_dir = 'rtfdebug'
                run_lev = 4
                indent_out = 1
                self.log('Running RTFParser in debug mode')
            except Exception:
                self.log.warn('Impossible to run RTFParser in debug mode')
        parser = ParseRtf(
            in_file=stream,
            out_file=ofile,
            # Convert symbol fonts to unicode equivalents. Default
            # is 1
            convert_symbol=1,
            # Convert Zapf fonts to unicode equivalents. Default
            # is 1.
            convert_zapf=1,
            # Convert Wingding fonts to unicode equivalents.
            # Default is 1.
            convert_wingdings=1,
            # Convert RTF caps to real caps.
            # Default is 1.
            convert_caps=1,
            # Indent resulting XML.
            # Default is 0 (no indent).
            indent=indent_out,
            # Convert headings to sections. Default is 0.
            headings_to_sections=1,
            # Group paragraphs with the same style name. Default is 1.
            group_styles=1,
            # Group borders. Default is 1.
            group_borders=1,
            # Write or do not write paragraphs. Default is 0.
            empty_paragraphs=1,
            # Debug
            deb_dir=debug_dir,
            # Default encoding
            default_encoding=getattr(self.opts, 'input_encoding', 'cp1252') or 'cp1252',
            # Run level
            run_level=run_lev,
        )
        parser.parse_rtf()
        with open(ofile, 'rb') as f:
            return f.read()

    def extract_images(self, picts: str) -> dict[int, str]:
        from binascii import unhexlify

        from calibre.utils.imghdr import what

        self.log('Extracting images...')

        with open(picts, 'rb') as f:
            raw = f.read()
        pict_data = filter(len, re.findall(rb'\{\\pict([^}]+)\}', raw))
        hex_pat = re.compile(rb'[^a-fA-F0-9]')
        encs = [hex_pat.sub(b'', pict) for pict in pict_data]

        imap: dict[int, str] = {}
        for count, enc in enumerate(encs, 1):
            if len(enc) % 2 == 1:
                enc = enc[:-1]
            data = unhexlify(enc)
            fmt = what(None, data)
            if fmt is None:
                fmt = 'wmf'
            name = f'{count:04}.{fmt}'
            with open(name, 'wb') as f:
                f.write(data)
            imap[count] = name
            # with open(name+'.hex', 'wb') as f:
            #     f.write(enc)
        return self.convert_images(imap)

    def convert_images(self, imap: dict[int, str]) -> dict[int, str]:
        self.default_img = None
        for count, val in imap.items():
            try:
                imap[count] = self.convert_image(val)
            except Exception:
                self.log.exception('Failed to convert', val)
        return imap

    def convert_image(self, name: str) -> str:
        if not name.endswith('.wmf'):
            return name
        try:
            return self.rasterize_wmf(name)
        except Exception:
            self.log.exception(f'Failed to convert WMF image {name!r}')
        return self.replace_wmf(name)

    def replace_wmf(self, name: str) -> str:
        if self.opts.ignore_wmf:
            os.remove(name)
            return '__REMOVE_ME__'
        from calibre.ebooks.covers import message_image

        if self.default_img is None:
            self.default_img = message_image(
                'Conversion of WMF images is not supported. Use Microsoft Word or LibreOffice to save this RTF file as HTML and convert that in calibre.'
            )
        name = name.replace('.wmf', '.jpg')
        with open(name, 'wb') as f:
            f.write(self.default_img)
        return name

    def rasterize_wmf(self, name: str) -> str:
        from calibre.utils.wmf.parse import wmf_unwrap

        with open(name, 'rb') as f:
            data = f.read()
        data = wmf_unwrap(data)
        name = name.replace('.wmf', '.png')
        with open(name, 'wb') as f:
            f.write(data)
        return name

    def write_css(self, converter: Converter, border_styles: dict[str, str]) -> None:
        font_size_classes = [f'span.fs{i} {{ font-size: {x}pt }}' for i, x in enumerate(converter.font_sizes)]
        color_classes = [f'span.col{i} {{ color: {x} }}' for i, x in enumerate(converter.colors) if x != 'false']
        css = converter.stylesheet() + textwrap.dedent('''
        span.italics { font-style: italic }

        span.no-italics { font-style: normal }

        span.bold { font-weight: bold }

        span.no-bold { font-weight: normal }

        span.small-caps { font-variant: small-caps }

        span.no-small-caps { font-variant: normal }

        span.underlined { text-decoration: underline }

        span.strike-through { text-decoration: line-through }

        ''')
        css += '\n' + '\n'.join(font_size_classes)
        css += '\n' + '\n'.join(color_classes)

        for cls, val in border_styles.items():
            css += f'\n\n.{cls} {{\n{val}\n}}'

        with open('styles.css', 'wb') as f:
            f.write(css.encode('utf-8'))

    def merge_cells(self, doc: _Element) -> None:
        """
        Set the colspan and rowspan of table cells from the positions of their
        right edges and their merge flags, removing the cells merged into others.
        Also set the direction of rows.
        """
        for table in doc.xpath('//*[local-name()="table"]'):
            rows: list[list[tuple[float, str, _Element]]] = []
            for row in table.xpath('./*[local-name()="row"]'):
                cells = row.xpath('./*[local-name()="cell"]')
                layout: list[str] = []
                for x in row.xpath('./*[local-name()="row-layout"]'):
                    layout = x.get('cells').split(';')
                    if direction := x.get('direction'):
                        row.set('direction', direction)
                    row.remove(x)
                # Rows whose definition does not match their cells are unchanged
                if len(layout) != len(cells):
                    rows.append([])
                    continue
                entries: list[tuple[float, str, _Element]] = []
                for spec, cell in zip(layout, cells):
                    edge, _, flags = spec.partition(':')
                    if 'h' in flags and entries and 'H' in entries[-1][1]:
                        self.move_cell_content(cell, entries[-1][2])
                        entries[-1] = (float(edge), entries[-1][1], entries[-1][2])
                    else:
                        entries.append((float(edge), flags, cell))
                rows.append(entries)

            # The columns are delimited by the right edges of all cells, edges
            # that are very close together are the same column
            columns: list[float] = []
            for edge in sorted(edge for row in rows for edge, _, _ in row):
                if not columns or edge - columns[-1] > 1.5:
                    columns.append(edge)

            # The cells that can be continued by the row below, by their columns
            above: dict[tuple[int, int], _Element] = {}
            for row in rows:
                start, current = 0, {}
                for edge, flags, cell in row:
                    end = max(start + 1, bisect_right(columns, edge))
                    origin = above.get((start, end)) if 'v' in flags else None
                    if origin is not None:
                        origin.set('rowspan', str(int(origin.get('rowspan', '1')) + 1))
                        self.move_cell_content(cell, origin)
                        current[start, end] = origin
                    else:
                        if end - start > 1:
                            cell.set('colspan', str(end - start))
                        if 'V' in flags:
                            current[start, end] = cell
                    start = end
                above = current

    def move_cell_content(self, source: _Element, dest: _Element) -> None:
        # Merged cells are normally empty
        if ''.join(source.itertext()).strip() or source.xpath('.//*[local-name()="pict" or local-name()="field"]'):
            dest.extend(list(source))
        row = source.getparent()
        assert row is not None  # cells are always in a row
        row.remove(source)

    def convert_borders(self, doc: _Element) -> dict[str, str]:
        border_styles = []
        style_map = {}
        for elem in doc.xpath(r'//*[local-name()="cell"]'):
            style = ['border-style: hidden', 'border-width: 1px', 'border-color: black']
            # In right-to-left tables left is the side where the row starts. The
            # first row sets the direction of the table.
            table = elem.getparent().getparent()
            sides = {'left': 'right', 'right': 'left'} if table[0].get('direction') == 'rtl' else {}
            for x in ('bottom', 'top', 'left', 'right'):
                side = sides.get(x, x)
                bs = elem.get(f'border-cell-{x}-style', None)
                if bs:
                    cbs = border_style_map.get(bs, 'solid')
                    style.append(f'border-{side}-style: {cbs}')
                bw = elem.get(f'border-cell-{x}-line-width', None)
                if bw:
                    style.append(f'border-{side}-width: {bw}pt')
                bc = elem.get(f'border-cell-{x}-color', None)
                if bc:
                    style.append(f'border-{side}-color: {bc}')
            style = ';\n'.join(style)
            if style not in border_styles:
                border_styles.append(style)
            idx = border_styles.index(style)
            cls = f'border_style{idx}'
            style_map[cls] = style
            elem.set('class', cls)
        return style_map

    def convert(self, stream: IO[bytes], options: Values, file_ext: str, log: Log, accelerators: dict[str, str]) -> str:
        from lxml import etree

        from calibre.ebooks.metadata.meta import get_metadata
        from calibre.ebooks.metadata.opf2 import OPFCreator
        from calibre.ebooks.rtf.input import Converter
        from calibre.ebooks.rtf.lists import form_lists
        from calibre.ebooks.rtf2xml.ParseRtf import RtfInvalidCodeException
        from calibre.utils.xml_parse import safe_xml_fromstring

        self.opts = options
        self.log = log
        self.log('Converting RTF to XML...')
        try:
            xml = self.generate_xml(stream.name)
        except RtfInvalidCodeException as e:
            self.log.exception('Unable to parse RTF')
            raise ValueError(_('This RTF file has a feature calibre does not support. Convert it to HTML first and then try it.\n%s') % e)

        d = glob.glob(os.path.join('*_rtf_pict_dir', 'picts.rtf'))
        if d:
            imap = {}
            try:
                imap = self.extract_images(d[0])
            except Exception:
                self.log.exception('Failed to extract images...')

        self.log('Parsing XML...')
        doc = safe_xml_fromstring(xml)
        self.merge_cells(doc)
        form_lists(doc)
        border_styles = self.convert_borders(doc)
        for pict in doc.xpath('//rtf:pict[@num]', namespaces={'rtf': 'http://rtf2xml.sourceforge.net/'}):
            num = int(pict.get('num'))
            name = imap.get(num, None)
            if name is not None:
                pict.set('num', name)

        self.log('Converting XML to HTML...')
        converter = Converter(doc)
        result = converter.convert()
        html = 'index.xhtml'
        with open(html, 'wb') as f:
            res = etree.tostring(result, encoding='utf-8', xml_declaration=True)
            # res = res[:100].replace('xmlns:html', 'xmlns') + res[100:]
            # clean multiple \n
            res = re.sub(rb'\n+', b'\n', res)
            # Replace newlines inserted by the 'empty_paragraphs' option in rtf2xml with html blank lines
            # res = re.sub(br'\s*<body>', '<body>', res)
            # res = re.sub(br'(?<=\n)\n{2}',
            # '<p>\u00a0</p>\n'.encode('utf-8'), res)
            f.write(res)
        self.write_css(converter, border_styles)
        stream.seek(0)
        mi = get_metadata(stream, 'rtf')
        if not mi.title:
            mi.title = _('Unknown')
        if not mi.authors:
            mi.authors = [_('Unknown')]
        opf = OPFCreator(os.getcwd(), mi)
        opf.create_manifest([('index.xhtml', None)])
        opf.create_spine(['index.xhtml'])
        with open('metadata.opf', 'wb') as f:
            opf.render(f)
        return os.path.abspath('metadata.opf')

    def postprocess_book(self, oeb: OEBBook, opts: Values, log: Log) -> None:
        from lxml import etree

        for item in oeb.spine:
            root = item.data
            assert isinstance(root, etree._Element)
            for img in root.xpath('//*[local-name()="img" and @src="__REMOVE_ME__"]'):
                p = img.getparent()
                idx = p.index(img)
                p.remove(img)
                if img.tail:
                    if idx == 0:
                        p.text = (p.text or '') + img.tail
                    else:
                        p[idx - 1].tail = (p[idx - 1].tail or '') + img.tail


def find_tests() -> unittest.TestSuite:
    import unittest
    from optparse import Values
    from unittest.mock import patch

    from lxml import etree

    from calibre import CurrentDir
    from calibre.ebooks.rtf.input import Converter
    from calibre.ptempfile import TemporaryDirectory
    from calibre.utils.logging import DevNull
    from calibre.utils.xml_parse import safe_xml_fromstring

    def rtf(code_page: str, body: str, fonts: str = '{\\f0\\fnil Font;}', deff: int = 0) -> str:
        cpg = f'\\ansicpg{code_page}' if code_page else ''
        return '{\\rtf1\\ansi' + cpg + f'\\deff{deff}{{\\fonttbl' + fonts + '}\n\\pard ' + body + '\\par\n}\n'

    def hex_escapes(text: str, codec: str) -> str:
        # As written by WordPad: bytes above 0x7f as hex escapes, the others as
        # plain text
        ans = []
        for b in text.encode(codec):
            c = chr(b)
            ans.append(f"\\'{b:02x}" if b > 0x7F else ('\\' + c if c in '\\{}' else c))
        return ''.join(ans)

    def unicode_escapes(text: str, codec: str) -> str:
        # As written by Word: \uN followed by the bytes of the character in the
        # code page, for readers that do not understand \uN
        ans = []
        for c in text:
            if ord(c) < 0x80:
                ans.append(c)
            else:
                fallback = c.encode(codec)
                ans.append(f'\\uc{len(fallback)}\\u{ord(c)}' + ''.join(f"\\'{b:02x}" for b in fallback))
        return ''.join(ans)

    def convert_xml(rtf: str | bytes, input_encoding: str | None = None) -> bytes:
        with TemporaryDirectory() as tdir, CurrentDir(tdir):
            with open('input.rtf', 'wb') as f:
                f.write(rtf if isinstance(rtf, bytes) else rtf.encode('ascii'))
            plugin = RTFInput(None)
            plugin.opts = Values({'input_encoding': input_encoding, 'debug_pipeline': None})
            return plugin.generate_xml('input.rtf')

    def convert(rtf: str | bytes, input_encoding: str | None = None) -> str:
        root = safe_xml_fromstring(convert_xml(rtf, input_encoding))
        return ''.join(root.xpath('//*[local-name()="para"]//text()')).strip()

    def pictures(test: unittest.TestCase, body: str) -> list[str]:
        with TemporaryDirectory() as tdir, CurrentDir(tdir):
            with open('input.rtf', 'w') as f:
                f.write(rtf('1252', body))
            plugin = RTFInput(None)
            plugin.opts = Values({'input_encoding': None, 'debug_pipeline': None})
            root = safe_xml_fromstring(plugin.generate_xml('input.rtf'))
            test.assertEqual(''.join(root.xpath('//*[local-name()="para"]//text()')).strip(), 'ab', body)
            found: list[str] = []
            if os.path.exists(picts := os.path.join('input_rtf_pict_dir', 'picts.rtf')):
                with open(picts) as f:
                    found = re.findall(r'\{\\pict\s*([0-9a-f]+)', f.read())
            test.assertEqual(len(root.xpath('//*[local-name()="pict"]')), len(found), body)
            return found

    class RTFInputTest(unittest.TestCase):
        def test_shape_pictures(self) -> None:
            # the data of the pictures identifies them
            def pict(data: str, blip: str = 'jpegblip') -> str:
                return f'{{\\pict{{\\*\\blipuid ff}}\\{blip} {data}}}'

            def shape(picture: str, fallback: str = '', word: str = 'shp') -> str:
                inst = '{\\*\\shpinst\\shpleft0 {\\sp{\\sn shapeType}{\\sv 75}}{\\sp{\\sn pib}{\\sv ' + picture + '}}}'
                if fallback:
                    inst += '{\\shprslt\\par\\pard ' + fallback + '\\par}'
                return f'{{\\{word}{inst}}}'

            def check(shapes: str, *expected: str) -> None:
                self.assertEqual(pictures(self, f'a{shapes}b'), list(expected), shapes)

            fallback = pict('0f', 'wmetafile8')
            # floating pictures without and with the fallback written by Word
            check(shape(pict('01')), '01')
            check(shape(pict('01', 'pngblip'), fallback), '01')
            check(shape(pict('01')) + shape(pict('02')), '01', '02')
            # a group of shapes
            group = '{\\shpgrp{\\*\\shpinst ' + shape(pict('01')) + shape(pict('02')) + '}{\\shprslt ' + fallback + '}}'
            check(group, '01', '02')
            # the fallback is preferred to metafiles, when present
            check(shape(pict('01', 'emfblip')), '01')
            check(shape(pict('01', 'emfblip'), fallback), '0f')
            # shapes that are not pictures
            check('{\\shp{\\*\\shpinst{\\sp{\\sn shapeType}{\\sv 1}}}}')

        def test_shape_text_boxes(self) -> None:
            def paragraphs(body: str) -> list[tuple[str, str]]:
                root = safe_xml_fromstring(convert_xml(rtf('1252', body)))
                return [
                    (''.join(p.itertext()) + '[pict]' * len(p.xpath('.//*[local-name()="pict"]')), p.getparent().get('align', ''))
                    for p in root.xpath('//*[local-name()="para"]')
                ]

            def box(text: str) -> str:
                fallback = '{\\shprslt{\\*\\do\\dptxbx{\\dptxbxtext\\pard fallback\\par}}}'
                return '{\\shp{\\*\\shpinst{\\sp{\\sn shapeType}{\\sv 202}}{\\shptxt ' + text + '}}' + fallback + '}'

            def check(body: str, *expected: tuple[str, str]) -> None:
                self.assertEqual(paragraphs(body), list(expected), body)

            right = box('\\pard\\plain\\qr{box\\par}')
            # after the anchor paragraph, without changing the formatting of the text
            check(f'\\qc a{right} b\\par c', ('a b', 'cent'), ('box', 'right'), ('c', 'cent'))
            # no empty paragraph for a paragraph that only anchors
            check(f'one\\par\\pard\\qc {right}\\par two', ('one', ''), ('box', 'right'), ('two', 'cent'))
            # several boxes and nested boxes, at the end of the document
            check(
                'a' + box('\\pard one\\par two\\par') + box('\\pard three' + box('\\pard four') + '\\par'),
                ('a', ''),
                ('one', ''),
                ('two', ''),
                ('three', ''),
                ('four', ''),
            )
            # a picture in a text box, which Word writes without \nonshppict
            check('a' + box('\\pard{\\*\\shppict{\\pict\\pngblip 00}}b\\par'), ('a', ''), ('b[pict]', ''))
            # empty text boxes are ignored
            check('a' + box('\\pard\\par') + 'b', ('ab', ''))

            # the text stays in the table cell or footnote of the anchor
            def containers(body: str) -> list[str]:
                root = safe_xml_fromstring(convert_xml(rtf('1252', body)))
                return [''.join(x.itertext()).strip() for x in root.xpath('//*[local-name()="cell" or local-name()="footnote"]')]

            row = '\\trowd\\cellx1000\\cellx2000\\pard\\intbl a' + right + '\\cell b\\cell\\row\\pard c'
            self.assertEqual(containers(row), ['abox', 'b'])
            self.assertEqual(containers('a{\\footnote\\pard note' + right + '}z'), ['notebox'])

        def test_shppict(self) -> None:
            def check(picture: str, *expected: str) -> None:
                self.assertEqual(pictures(self, f'a{picture}b'), list(expected), picture)

            def shppict(data: str, blip: str = 'pngblip') -> str:
                return f'{{\\*\\shppict{{\\pict{{\\*\\picprop}}\\{blip} {data}}}}}'

            copy = '{\\nonshppict{\\pict\\wmetafile8 0f}}'
            # as written by calibre
            check(shppict('01'), '01')
            # as written by Word
            check(shppict('01') + copy + shppict('02', 'jpegblip') + copy, '01', '02')
            # the copy is preferred to metafiles, when present
            check(shppict('01', 'emfblip'), '01')
            check(shppict('01', 'emfblip') + copy, '0f')
            check(copy, '0f')

        def test_code_pages_without_table(self) -> None:
            for code_page, codec, text in (
                ('932', 'cp932', '日本語の文章'),
                ('936', 'gbk', '简体中文'),
                ('949', 'cp949', '한국어 문장'),
                ('874', 'cp874', 'ภาษาไทย'),
                ('1258', 'cp1258', 'Xin chào'),
            ):
                self.assertEqual(convert(rtf(code_page, 'Hello ' + unicode_escapes(text, codec))), 'Hello ' + text, code_page)
                self.assertEqual(convert(rtf(code_page, 'Hello')), 'Hello', code_page)

        def test_double_byte_hex_escapes(self) -> None:
            # trail bytes below 0x80 are written as plain text, including \ { }
            for code_page, codec, text in (
                ('932', 'cp932', 'こんにちは、表示ソフトのアイコン'),
                ('936', 'gbk', '你好，世界'),
                ('949', 'cp949', '안녕하세요 똠방각하'),
                ('950', 'cp950', '許功蓋你好，世界'),
            ):
                self.assertEqual(convert(rtf(code_page, 'Hello ' + hex_escapes(text, codec) + ' end')), f'Hello {text} end', code_page)
            # a lead byte without a trail byte
            self.assertEqual(convert(rtf('932', "a\\'82 b")), 'a' + chr(0xFFFD) + ' b')

        def test_multibyte_control_bytes(self) -> None:
            # bytes that are not lead bytes are converted with the character map,
            # which leaves out control characters
            self.assertEqual(convert(rtf('932', "x\\'00y a\\'0bb \\'80")), 'xy ab')

        def test_utf8_code_page(self) -> None:
            self.assertEqual(convert(rtf('65001', "caf\\'c3\\'a9 \\'e2\\'82\\'ac")), 'café €')
            self.assertEqual(convert(rtf('65001', "a\\'c3x")), 'a' + chr(0xFFFD) + 'x')

        def test_font_charset(self) -> None:
            fonts = (
                '{\\f0\\fnil\\fcharset128 Mincho;}{\\f1\\fswiss\\fcharset0 Arial;}{\\f2\\fnil\\fcharset204 Cyr;}'
                '{\\f3\\fnil\\fcharset134 Song;}{\\f4\\fnil\\fcharset2 Webdings;}'
            )
            latin = "{\\f1 caf\\'e9t\\'e9}"

            def all_hex(text: str, codec: str) -> str:
                # As written by Word: all bytes of multibyte characters as hex escapes
                return ''.join(f"\\'{b:02x}" if c > '\x7f' else c for c in text for b in c.encode(codec))

            japanese = '{\\f0 ' + all_hex('日本語', 'cp932') + '}'
            chinese = '{\\f3 ' + all_hex('你好', 'gbk') + '}'
            # the text of a Latin font in a document with a multibyte code page
            self.assertEqual(convert(rtf('932', f'x{latin}y {japanese}', fonts)), 'xcafétéy 日本語')
            # Word writes double byte characters in runs of a Latin font, with
            # the trail bytes as hex escapes
            self.assertEqual(convert(rtf('932', '{\\f1 ' + all_hex('表示', 'cp932') + '}', fonts)), '表示')
            self.assertEqual(convert(rtf('932', "{\\f4 x\\'e0abc}", fonts)), 'xàabc')
            # the text of multibyte fonts in a document with a single byte code page
            self.assertEqual(convert(rtf('1252', f'{latin} {japanese} {chinese}', fonts)), 'cafété 日本語 你好')
            # text in the default font
            self.assertEqual(convert(rtf('1252', all_hex('日本語', 'cp932') + f' {latin}', fonts, deff=0)), '日本語 cafété')
            # single byte characters in a multibyte font in a document with a
            # single byte code page are converted as before
            self.assertEqual(convert(rtf('1252', "caf\\'e9 na\\'efve", fonts, deff=0)), 'café naïve')
            # fonts for a script use their code page in single byte documents
            # too, unlike Latin fonts
            self.assertEqual(convert(rtf('1252', "{\\f2 \\'e9} {\\f1 \\'e9}", fonts)), 'й é')
            self.assertEqual(convert(rtf('1251', "{\\f1 \\'e9}", fonts)), 'й')
            hebrew = '{\\f0\\fswiss\\fcharset177 Arial;}'
            self.assertEqual(convert(rtf('1252', hex_escapes('שלום', 'cp1255'), hebrew)), 'שלום')
            # all characters of the Windows code pages
            for charset, code_page in ((238, 1250), (204, 1251), (0, 1252), (161, 1253), (162, 1254), (177, 1255), (178, 1256), (186, 1257)):
                codec = f'cp{code_page}'
                text = bytes(range(0x80, 0x100)).decode(codec, 'ignore')
                self.assertEqual(convert(rtf(str(code_page), hex_escapes(text, codec), f'{{\\f0\\fcharset{charset} Arial;}}')), text, codec)
            # UTF-8 documents with Latin fonts
            self.assertEqual(convert(rtf('65001', "caf\\'c3\\'a9 \\'e2\\'82\\'ac", '{\\f0\\fswiss\\fcharset0 Helvetica;}')), 'café €')
            # fonts with the same name and different code pages
            same_name = '{\\f0\\froman\\fcharset0 Times;}{\\f1\\froman\\fcharset128 Times;}'
            self.assertEqual(convert(rtf('1252', "{\\f0 caf\\'e9} {\\f1 I\\'81\\'66ll}", same_name)), 'café I’ll')
            root = safe_xml_fromstring(convert_xml(rtf('1252', "{\\f1 I\\'81\\'66ll}", same_name)))
            self.assertEqual({x.get('font-style') for x in root.xpath('//*[@font-style]')}, {'Times'})

        def test_code_page_extras(self) -> None:
            self.assertEqual(convert(rtf('936', "a\\'80b")), 'a€b')
            self.assertEqual(convert(rtf('1255', "\\'e5\\'ca")), '\u05d5\u05ba')

        def test_caps(self) -> None:
            for code_page, text in ((1252, 'été'), (1251, 'мир'), (1253, 'αβ')):
                body = f"{{\\caps {hex_escapes(text, f'cp{code_page}')}}}"
                self.assertEqual(convert(rtf(str(code_page), body)), text.upper())
            self.assertEqual(convert(rtf('10001', hex_escapes('日本語', 'cp932'))), '日本語')

        def test_input_encoding(self) -> None:
            self.assertEqual(convert(rtf('', hex_escapes('日本語', 'cp932')), input_encoding='shift_jis'), '日本語')

        def test_raw_8bit_text(self) -> None:
            # bytes above 0x7f that are not written as hex escapes are decoded
            # with the code page of the document
            self.assertEqual(convert(rtf('1251', 'Привет, мир').encode('cp1251')), 'Привет, мир')
            self.assertEqual(convert(rtf('1252', 'café naïve').encode('cp1252')), 'café naïve')
            # except runs of bytes that are valid UTF-8
            self.assertEqual(convert(rtf('1252', 'café €').encode('utf-8')), 'café €')
            self.assertEqual(convert(rtf('1252', 'a \ufffd b').encode('utf-8')), 'a \ufffd b')
            self.assertEqual(convert(rtf('1252', 'café € x').encode('utf-8').replace(b'x', b'\xff')), 'café € ÿ')
            self.assertEqual(convert(rtf('1252', 'é x').encode('cp1252').replace(b'x', '€'.encode('utf-8'))), 'é €')
            # characters of multibyte code pages whose second byte is a
            # backslash or a brace
            for text, code_page, codec in (('ソース 表示 日本語', '932', 'cp932'), ('中文 testing', '936', 'gbk')):
                self.assertEqual(convert(rtf(code_page, text).encode(codec)), text)
            self.assertEqual(convert(rtf('', 'ソース').encode('cp932'), input_encoding='shift_jis'), 'ソース')
            # binary data is not changed
            from calibre.ebooks.rtf2xml.line_endings import escape_raw_bytes

            self.assertEqual(escape_raw_bytes(b'\\bin3 \xe9\\\xff\xe9', frozenset()), b"\\bin3 \xe9\\\xff\\'e9")
            self.assertEqual(escape_raw_bytes(b'\\\\bin3 \xe9', frozenset()), b"\\\\bin3 \\'e9")

        def test_footnotes_without_pard(self) -> None:
            # the text of a footnote that does not start with \pard must stay in
            # the footnote and not move the text that follows it
            body = 'Alpha{\\up6 \\chftn}{\\footnote Note A.}after one.\\par\n\\pard Beta{\\up6 \\chftn}{\\footnote Note B.}after two.'
            root = safe_xml_fromstring(convert_xml(rtf('1252', body)))
            outside_notes = 'not(ancestor::*[local-name()="footnote"])'
            paras = root.xpath(f'//*[local-name()="para"][{outside_notes}]')
            self.assertEqual([''.join(p.xpath(f'.//text()[{outside_notes}]')) for p in paras], ['Alpha1after one.', 'Beta2after two.'])
            self.assertEqual([''.join(n.itertext()) for n in root.xpath('//*[local-name()="footnote"]')], ['Note A.', 'Note B.'])

        def footnotes(self, body: str) -> tuple[list[str], list[str]]:
            # the text of the body paragraphs and of the footnotes, with
            # reference markers shown as ^number
            root = safe_xml_fromstring(convert_xml(rtf('1252', body)))
            for x in root.xpath('//*[@footnote-marker]'):
                x.text = '^' + (x.text or '')
            outside = 'not(ancestor::*[local-name()="footnote"])'
            paras = [''.join(p.xpath(f'.//text()[{outside}]')) for p in root.xpath(f'//*[local-name()="para"][{outside}]')]
            return paras, [''.join(n.itertext()) for n in root.xpath('//*[local-name()="footnote"]')]

        def test_footnotes_in_following_group(self) -> None:
            body = 'Alpha\\footnote{Note A.} after one.\\par\n\\pard Beta\\footnote{\\pard\\plain Note B.\\par More.} after two.\\par\n\\pard C\\footnote{}.'
            self.assertEqual(self.footnotes(body), (['Alpha^1 after one.', 'Beta^2 after two.', 'C^3.'], ['^1 Note A.', '^2 Note B.More.', '^3 ']))

        def test_footnotes_marked_by_source(self) -> None:
            body = 'A{\\super\\chftn}\\footnote{Note.} B\\footnote{\\chftn  Own.} C'
            self.assertEqual(self.footnotes(body), (['A^1 B^2 C'], ['^1 Note.', '^2 Own.']))
            body = 'A*{\\footnote * Note.} B'
            self.assertEqual(self.footnotes(body), (['A* B'], ['* Note.']))

        def test_footnotes_starting_with_group(self) -> None:
            for note, expected in (
                ('{\\i Ibid}, p. 4.', 'Ibid, p. 4.'),
                ('{\\super\\chftn} Note.', '^1 Note.'),
                ('{\\pard One\\par}{\\pard Two}', 'OneTwo'),
            ):
                for prefix in ('', '\\cs1\\super\\up6 ', '\\fs16\\lang1033 '):
                    self.assertEqual(self.footnotes('A{' + prefix + '\\footnote ' + note + '} B'), (['A B'], [expected]), prefix + note)

        def test_footnote_group_formatting(self) -> None:
            for body in ('A\\footnote{\\i Note {\\b bold} tail} B', 'A{\\super\\chftn}\\footnote{\\i\\chftn  Note {\\b bold} tail} B'):
                root = safe_xml_fromstring(convert_xml(rtf('1252', body)))
                italic = ''.join(root.xpath('//*[local-name()="footnote"]//*[@italics="true"]//text()'))
                self.assertTrue(italic.endswith('Note bold tail'), italic)
                self.assertEqual(self.footnotes(body)[0], ['A^1 B'], body)

        def test_footnote_marker_without_group(self) -> None:
            # \chftn must not turn the text that follows it into a marker
            for note in ('{\\footnote\\chftn  N {x} y}', '\\footnote{\\chftn  N {x} y}'):
                body = 'A\\chftn' + note + ' B{x} C'
                self.assertEqual(self.footnotes(body), (['A^1 Bx C'], ['^1 N x y']), body)

        def test_footnote_separation_brackets(self) -> None:
            from calibre.ebooks.rtf2xml.check_brackets import CheckBrackets
            from calibre.ebooks.rtf2xml.footnote import Footnote

            separate_footnotes = Footnote.separate_footnotes
            results: list[tuple[bool, str]] = []

            def separate_and_check(self: Footnote) -> None:
                separate_footnotes(self)
                results.append(CheckBrackets(file=getattr(self, '_Footnote__file')).check_brackets())

            # unbalanced brackets here do not necessarily change the output
            with patch.object(Footnote, 'separate_footnotes', separate_and_check):
                convert(rtf('1252', 'A\\footnote{\\i N {\\b x}} B{\\footnote M {y}} C'))
            self.assertEqual(results, [(True, 'Brackets match!')])

        def test_footnote_in_table(self) -> None:
            body = '\\trowd\\cellx2000\\intbl\\clbrdrt\\brdrs A\\footnote{Note.} B\\cell\\row\\pard C\\footnote{Other.}'
            self.assertEqual(self.footnotes(body), (['A^1 B', 'C^2'], ['^1 Note.', '^2 Other.']))

        def test_endnotes(self) -> None:
            for body in ('A{\\footnote\\ftnalt N.}', 'A\\footnote{\\ftnalt N.}', 'A\\footnote\\ftnalt{N.}', 'A\\footnote{\\pard\\ftnalt N.}'):
                root = safe_xml_fromstring(convert_xml(rtf('1252', body + ' B')))
                self.assertEqual([n.get('type') for n in root.xpath('//*[local-name()="footnote"]')], ['endnote'], body)

        def test_body_starting_with_nested_groups(self) -> None:
            for body in (
                '{\\b {\\line }a} b',
                '{{\\i }a} b',
                '{{\\b }\\pard a} b',
                '{{\\b }\\trowd\\cellx2000\\pard\\intbl a\\cell\\row}\\pard b',
            ):
                root = safe_xml_fromstring(convert_xml('{\\rtf1\\ansi{\\fonttbl{\\f0\\fnil Font;}}\n' + body + '\\par\n}'))
                self.assertEqual(' '.join(root.xpath('//*[local-name()="body"]//text()')).split(), ['a', 'b'], body)
            # the formatting of the first paragraph when there are no groups before it
            root = safe_xml_fromstring(convert_xml('{\\rtf1\\ansi\\pard\\qc a\\par}'))
            self.assertEqual(root.xpath('//*[local-name()="body"]//*[local-name()="paragraph-definition"]/@align'), ['cent'])

        def test_header_groups_before_the_body(self) -> None:
            # paragraph and row definitions in unknown groups of the header
            # must not start the body
            for group in ('{\\foo{\\bar }\\pard}', '{\\foo{\\bar{\\baz }}\\pard}', '{\\foo{\\bar }\\trowd}'):
                rtf_text = '{\\rtf1\\ansi{\\fonttbl{\\f0 Font;}}' + group + '{\\info{\\title T}}\\pard a\\par}'
                root = safe_xml_fromstring(convert_xml(rtf_text), recover=False)
                self.assertEqual(root.xpath('//*[local-name()="title"]//text()'), ['T'], group)
                self.assertEqual(''.join(root.xpath('//*[local-name()="body"]//text()')).strip(), 'a', group)

        def test_lists(self) -> None:
            def levels(nfc: int, start: int = 1) -> str:
                return ''.join(f"{{\\listlevel\\levelnfc{nfc}\\levelstartat{start}{{\\leveltext\\'01-;}}\\li{720 * x}}}" for x in range(1, 4))

            def li(ls: int, marker: str, text: str, level: int = 0) -> str:
                listtext = f'{{\\listtext {marker}\\tab}}' if marker else ''
                return f'\\pard\\ls{ls}\\ilvl{level}\\fi-360\\li{720 * (level + 1)} {listtext}{{{text}}}\\par\n'

            # decimal, bullet, lower roman and lower letter lists, the last
            # override is a second one for the decimal list
            lists = ''.join(f'{{\\list{levels(nfc)}\\listid{i}}}' for i, nfc in enumerate((0, 23, 2, 4), 1))
            overrides = ''.join(f'{{\\listoverride\\listid{i}\\listoverridecount0\\ls{ls}}}' for ls, i in enumerate((1, 2, 3, 4, 1), 1))
            preamble = f'{{\\rtf1\\ansi{{\\fonttbl{{\\f0 A;}}}}{{\\*\\listtable{lists}}}{{\\*\\listoverridetable{overrides}}}\n'

            def html(body: str) -> str:
                with TemporaryDirectory() as tdir, CurrentDir(tdir):
                    with open('input.rtf', 'w') as f:
                        f.write(preamble + body + '}')
                    plugin = RTFInput(None)
                    with open('input.rtf', 'rb') as stream:
                        plugin.convert(stream, Values({'input_encoding': None, 'debug_pipeline': None}), 'rtf', DevNull(), {})
                    with open('index.xhtml', 'rb') as f:
                        root = safe_xml_fromstring(f.read())
                for elem in root.iter('{*}*'):
                    for attr in ('class', 'id'):
                        elem.attrib.pop(attr, None)
                elem = root.find('{*}body')
                assert elem is not None
                ans = etree.tostring(elem, encoding='unicode')
                ans = re.sub(r'<br[^>]*/>|</?(body|span)[^>]*>| xmlns(:\w+)?="[^"]*"', '', ans)
                # the section and paragraph wrappers
                return re.sub(r'\s*\n\s*', '', ans).removeprefix('<div>').removesuffix('</div>')

            def items(*texts: str) -> str:
                return ''.join(f'<li><div>{x}</div></li>' for x in texts)

            def para(text: str) -> str:
                return f'<div><p>{text}</p></div>'

            # nesting and text after a list
            self.assertEqual(
                html(li(1, '1.', 'a') + li(2, '-', 'b', 1) + li(2, '-', 'c', 1) + li(1, '2.', 'd') + '\\pard e\\par'),
                '<ol><li><div>a</div><ul style="list-style-type: &quot;- &quot;">' + items('b', 'c') + '</ul></li>' + items('d') + '</ol>' + para('e'),
            )
            # paragraphs and tables inside items
            table = '\\trowd\\cellx5000\\pard\\intbl c\\cell\\row\n'
            self.assertEqual(
                html(li(1, '1.', 'a') + '\\pard\\li720 b\\par' + table + '\\pard\\li720 d\\par' + li(1, '2.', 'e')),
                f'<ol><li><div>a</div>{para("b")}<table><tr><td>{para("c")}</td></tr></table>{para("d")}</li>{items("e")}</ol>',
            )
            # numbering continues after a paragraph that is not part of the list
            self.assertEqual(
                html(li(1, '1.', 'a') + '\\pard b\\par' + li(1, '2.', 'c') + li(1, '7.', 'd')),
                f'<ol>{items("a")}</ol>{para("b")}<ol start="2">{items("c")}<li value="7"><div>d</div></li></ol>',
            )
            # reversed lists and lists that start again
            self.assertEqual(html(li(1, '2.', 'a') + li(5, '1.', 'b')), f'<ol reversed="reversed">{items("a", "b")}</ol>')
            self.assertEqual(html(li(1, '1.', 'a') + li(5, '1.', 'b')), f'<ol>{items("a")}</ol><ol>{items("b")}</ol>')
            # number formats
            self.assertEqual(
                html(li(3, '(iv)', 'a') + li(4, 'aa)', 'b')),
                f'<ol style="list-style-type: lower-roman" start="4">{items("a")}</ol><ol style="list-style-type: lower-alpha" start="27">{items("b")}</ol>',
            )
            # without the marker text the numbers are counted
            self.assertEqual(
                html(li(1, '', 'a') + li(1, '', 'b') + '\\pard c\\par' + li(1, '', 'd')),
                f'<ol>{items("a", "b")}</ol>{para("c")}<ol start="3">{items("d")}</ol>',
            )
            # LibreOffice writes the paragraph formatting after the marker text
            self.assertEqual(html('\\pard\\plain{\\listtext 1.\\tab}\\ilvl0\\ls1\\li720{a}\\par'), f'<ol>{items("a")}</ol>')

        def test_right_to_left(self) -> None:
            item_styles: list[str | None] = []

            def convert(body: str) -> tuple[list[tuple[str, str | None]], str]:
                with TemporaryDirectory() as tdir, CurrentDir(tdir):
                    with open('input.rtf', 'w') as f:
                        f.write('{\\rtf1\\ansi{\\fonttbl{\\f0 A;}}' + body + '}')
                    with open('input.rtf', 'rb') as stream:
                        RTFInput(None).convert(stream, Values({'input_encoding': None, 'debug_pipeline': None}), 'rtf', DevNull(), {})
                    with open('index.xhtml', 'rb') as f, open('styles.css') as f2:
                        root = safe_xml_fromstring(f.read())
                        css = f2.read()
                tags = {'ul', 'li', 'table', 'div'}
                elems = list(root.xpath('//*[local-name()="body"]/*')[0].iterdescendants())
                item_styles[:] = [x.get('style') for x in elems if etree.QName(x).localname == 'li']
                return [(tag, x.get('dir')) for x in elems if (tag := etree.QName(x).localname) in tags], css

            # Word writes the left side as \li, LibreOffice the start of the line
            for li, ri in ((0, 720), (720, 0)):
                directions, css = convert(f'\\pard\\rtlpar\\li{li}\\ri{ri}\\lin720\\rin0 a\\par\\pard b\\par')
                self.assertEqual(directions, [('div', 'rtl'), ('div', 'ltr')])
                self.assertIn('padding-right:36.00pt;padding-left:0.00pt;', css)
            # WordPad writes only the left and right side
            self.assertIn('padding-right:0pt;padding-left:36.00pt;', convert('\\pard\\rtlpar\\li720 a\\par')[1])
            css = convert('\\trowd\\cellx2000\\cellx4000\\pard\\rtlpar\\intbl\\li720 a\\cell b\\cell\\row')[1]
            self.assertEqual((css.count('padding-left:36.00pt'), css.count('padding-right:36.00pt')), (1, 0))
            self.assertEqual(
                convert('\\trowd\\rtlrow\\cellx2000\\pard\\rtlpar\\intbl a\\cell\\row \\pard\\rtlpar\\ls1 b\\par')[0],
                [('table', 'rtl'), ('div', 'rtl'), ('ul', 'rtl'), ('li', 'rtl'), ('div', 'rtl')],
            )
            # The row can be defined after its cells only
            directions, _ = convert('\\pard\\intbl\\rtlpar a\\cell{\\trowd\\rtlrow\\cellx2000\\row}')
            self.assertEqual(directions[0], ('table', 'rtl'))
            # Lists with both directions, and the borders of cells
            directions, css = convert(
                '\\pard\\rtlpar\\ls1 a\\par \\pard\\ltrpar\\ls1 b\\par \\trowd\\rtlrow\\clbrdrl\\brdrs\\brdrw80\\cellx2000\\pard\\intbl c\\cell\\row'
            )
            self.assertEqual(directions[:5], [('ul', 'rtl'), ('li', 'rtl'), ('div', 'rtl'), ('li', 'ltr'), ('div', 'ltr')])
            self.assertIn('border-right-width: 4', css)
            # Only items in the other direction than their list override how browsers align them
            self.assertEqual(item_styles, [None, 'text-align: inherit; margin-left: 2.5em'])
            # The direction changes without \pard
            directions, css = convert('\\pard\\rtlpar\\qc a\\par\\ltrpar b\\par c\\par\\rtlpar d\\par')
            self.assertEqual(directions, [('div', 'rtl'), ('div', 'ltr'), ('div', 'rtl')])
            self.assertEqual(css.count('text-align: center'), 2)
            # and after cells and rows
            directions, _ = convert(
                '\\trowd\\cellx2000\\cellx4000\\pard\\intbl\\rtlpar a\\cell \\ltrpar b\\cell\\row \\pard\\rtlpar c\\par'
                '\\trowd\\cellx2000\\pard\\intbl\\rtlpar d\\cell\\row \\ltrpar e\\par'
            )
            self.assertEqual([d for tag, d in directions if tag == 'div'], ['rtl', 'ltr', 'rtl', 'rtl', 'ltr'])
            css = convert('\\pard\\li720 a\\par\\rtlpar b\\par\\ltrpar c\\par')[1]
            self.assertNotIn('padding-right:36.00pt', css)
            # Left-to-right is the default and does not make another style
            _, css = convert('\\pard a\\par\\pard\\ltrpar b\\par')
            self.assertEqual(css.count('div.s'), 1)
            directions, css = convert('\\pard\\ltrpar\\li720\\ri0\\lin720\\rin0 a\\par')
            self.assertEqual(directions, [('div', None)])
            self.assertIn('padding-left:36.00pt;padding-right:0.00pt;', css)

        def body_of(self, body: str) -> _Element:
            # parsed strictly, as a lenient parser hides mis-nested tags
            root = safe_xml_fromstring(convert_xml('{\\rtf1\\ansi{\\fonttbl{\\f0 Font;}}' + body + '\\par}'), recover=False)
            return root.xpath('//*[local-name()="body"]')[0]

        def test_formatting_of_groups_starting_the_body(self) -> None:
            body = self.body_of('{\\b {\\line }a} b')
            self.assertEqual(body.xpath('.//*[@bold="true"]//text()'), ['a'])
            self.assertEqual(len(body.xpath('.//*[local-name()="hardline-break"]')), 1)
            body = self.body_of('{{\\b }{\\i\\pard\\qc a}} b')
            self.assertEqual(body.xpath('.//*[@italics="true"]//text()'), ['a'])
            self.assertEqual(body.xpath('.//*[local-name()="paragraph-definition"]/@align'), ['cent'])

        def test_formatting_without_groups(self) -> None:
            # as in files from WordPad
            def formatting(body: str) -> str:
                ans = []
                for x in self.body_of(body).xpath('//*[local-name()="inline"]'):
                    names = [k for k, v in sorted(x.attrib.items()) if k != 'font-size' and v != 'false']
                    ans.append(' '.join([(x.text or '').strip(), x.get('font-size', '12.00').partition('.')[0]] + names))
                return ', '.join(ans)

            self.assertEqual(
                formatting(
                    '\\pard\\b\\fs40 a\\par\\b0\\fs22 b \\b c\\i  d\\b0  e\\i0\\par '
                    '\\pard f {\\fs40 g} \\ul h\\ulnone  i\\super j\\nosupersub  k\\up6 l\\up0  m'
                ),
                'a 20 bold, b 11, c 11 bold, d 11 bold italics, e 11 italics, '
                'f 11, g 20, h 11 underlined, i 11, j 11 superscript, k 11, l 11 superscript, m 11',
            )
            self.assertEqual(
                formatting('\\pard\\fs22\\ul a\\ul0  b\\b  c\\uldb  d\\uldb0  e'), 'a 11 underlined, b 11, c 11 bold, d 11 bold underlined, e 11 bold'
            )
            # \plain resets everything
            self.assertEqual(formatting('\\pard\\b\\fs22 a\\plain\\i  b\\fs40\\plain\\b c'), 'a 11 bold, b 12 italics, c 12 bold')
            # also in groups
            self.assertEqual(
                formatting('\\pard\\fs22 a\\b b{\\plain c}d{{\\plain\\i e}}f\\b0  g'),
                'a 11, b 11 bold, d 11 bold, e 12 italics, f 11 bold, g 11',
            )
            body = self.body_of('\\pard\\fs22 a\\b b{\\plain c\\par}d\\b0')
            self.assertEqual(body.xpath('//*[local-name()="para"]/text()'), ['c'])
            self.assertEqual(body.xpath('//*[local-name()="inline" and @bold="true"]/text()'), ['b', 'd'])
            # but not the markers of list items
            self.assertEqual(
                formatting('\\pard\\fs22{\\listtext\\pard\\plain -}\\ls1\\ilvl0 a\\par{\\listtext -}b\\par\\fs22{\\listtext -}c\\par\\pard d'),
                'a 11, b 11, c 11, d 11',
            )
            # only one of superscript and subscript is in effect
            self.assertEqual(
                formatting('\\pard\\fs22 a\\super b\\sub c\\up6 d\\dn6 e\\nosupersub  f'),
                'a 11, b 11 superscript, c 11 subscript, d 11 superscript, e 11 subscript, f 11',
            )
            # black is the default
            self.assertEqual(
                formatting('{\\colortbl;\\red0\\green0\\blue0;\\red255\\green0\\blue0;}\\pard\\fs22\\cf1 a\\cf2 b\\cf1  c'), 'a 11, b 11 font-color, c 11'
            )
            colors = '{\\colortbl;\\red255\\green0\\blue0;}'
            self.assertEqual(
                formatting(colors + '\\pard\\fs22\\cf1 a\\b b{\\cf0 c}d'), 'a 11 font-color, b 11 bold font-color,  11 bold, c 12, d 11 bold font-color'
            )
            # \plain with other control words in groups
            for group in ('\\plain\\lang1033 c', '\\plain c\\line', '\\pard\\plain c\\par'):
                self.assertEqual(formatting(f'\\pard\\fs22 a\\b b{{{group}}}d'), 'a 11, b 11 bold, d 11 bold', group)
            for group in ('\\plain c{\\*\\bkmkstart x}d{\\*\\bkmkend x}', '\\plain c{\\field{\\*\\fldinst HYPERLINK "u"}{\\fldrslt d}}'):
                self.assertEqual(formatting(f'\\pard\\fs22 a\\b b{{{group}}}e'), 'a 11, b 11 bold, e 11 bold', group)
            # \up0 and \dn0 do not end \super and \sub
            self.assertEqual(
                formatting('\\pard\\fs22 a\\super\\up0 b\\nosupersub\\sub\\dn0 c\\nosupersub  d{\\super\\up0 e}'),
                'a 11, b 11 superscript, c 11 subscript, d 11, e 12 superscript',
            )
            # formatting ends with the body and with every footnote
            self.assertEqual(formatting('\\pard\\fs22 a\\b b\\b0'), 'a 11, b 11 bold')
            for note in ('\\pard\\plain c', '\\pard\\plain\\fs22 c \\b d\\b0'):
                self.assertTrue(formatting(f'\\pard\\fs22 a\\b b\\b0{{\\footnote {note}}}\\par').startswith('a 11, b 11 bold'))
            # the paragraph formatting after \\plain is not lost
            body = self.body_of('\\pard\\fs22 a\\b  a\\par\\pard\\plain\\fs20\\qc\\li720\\b b\\par\\pard\\b0\\qr c\\par')
            self.assertEqual(body.xpath('//*[local-name()="paragraph-definition"]/@align'), ['cent', 'right'])
            self.assertEqual(body.xpath('//*[local-name()="paragraph-definition"]/@left-indent'), ['36.00'])

        def test_nested_formatting(self) -> None:
            def formatting(body: str, stylesheet: str = '') -> tuple[list[tuple[str, str]], str]:
                with TemporaryDirectory() as tdir, CurrentDir(tdir):
                    with open('input.rtf', 'w') as f:
                        f.write('{\\rtf1\\ansi{\\fonttbl{\\f0 A;}}{\\colortbl;\\red255\\green0\\blue0;}' + stylesheet + '\\pard\\plain' + body + '\\par}')
                    with open('input.rtf', 'rb') as stream:
                        RTFInput(None).convert(stream, Values({'input_encoding': None, 'debug_pipeline': None}), 'rtf', DevNull(), {})
                    with open('index.xhtml', 'rb') as f, open('styles.css') as f2:
                        root = safe_xml_fromstring(f.read())
                        css = f2.read()
                rules = dict(re.findall(r'span\.((?:fs|col)\d+) \{ \S+ (\S+) \}', css))
                spans = [(x.text or '', ' '.join(rules.get(c, c) for c in x.get('class').split())) for x in root.xpath('//*[local-name()="span"]')]
                return spans, ''.join(re.findall(r'^div\.s0001.*\{(.*)\}$', css, flags=re.MULTILINE))

            # formatting is inherited by groups, unless they change it
            self.assertEqual(formatting(' {\\b a{\\i b{\\fs40 c}}{\\b0 d}}')[0], [('a', 'bold'), ('b', 'italics'), ('c', '20.00pt'), ('d', 'no-bold')])
            # \plain resets what is inherited
            self.assertEqual(
                formatting(' {\\b\\fs40\\cf1 a{\\i\\plain b}{\\plain\\i c{\\ul d}}}')[0],
                [('a', 'bold 20.00pt #FF0000'), ('b', 'no-bold 12.00pt #000000'), ('c', 'italics no-bold 12.00pt #000000'), ('d', 'underlined')],
            )
            # changes after the start of a group
            for body, expected in (
                ('{\\b a\\b0  b}', [('a', 'bold'), ('b', 'no-bold')]),
                ('{\\b a\\b0{\\i b}c}', [('a', 'bold'), ('', 'no-bold'), ('b', 'italics')]),
                ('{\\b a{\\i b\\plain c}d}', [('a', 'bold'), ('b', 'italics'), ('c', 'no-bold')]),
                ('{\\b a\\b b{\\i }c}', [('abc', 'bold')]),
                ('{a\\fs40 b\\par c\\fs20 d}', [('b', '20.00pt'), ('c', '20.00pt'), ('d', '10.00pt')]),
                ('{\\b a\\par\\pard\\plain\\i b}', [('a', 'bold')]),
                ('{\\b a\\par\\pard\\plain\\i b\\plain c}', [('a', 'bold'), ('c', 'no-italics')]),
                ('{\\b a\\par\\pard\\i b}', [('a', 'bold'), ('b', 'bold')]),
                ('{\\super a\\sub b\\nosupersub c}', [('', 'none'), ('', 'none'), ('c', 'none')]),
            ):
                self.assertEqual([(t.strip(), c) for t, c in formatting(' ' + body)[0]], expected, body)
            self.assertEqual(formatting('{\\pard\\plain\\b a} b')[0], [(' b', 'no-bold')])
            self.assertEqual(formatting('\\b a\\plain b')[0], [('b', 'no-bold')])
            self.assertEqual(convert(rtf('1252', "{\\caps \\'e9\\caps0 \\'e9}")), 'Éé')
            # the formatting of paragraphs
            self.assertEqual(
                formatting('\\b\\fs30\\cf1 a{\\b0 b}{\\cf0 c}{\\plain d}'),
                ([('b', 'no-bold'), ('c', '#000000'), ('d', 'no-bold 12.00pt #000000')], 'font-weight:bold;font-size:15.00pt;color:#FF0000;'),
            )
            self.assertEqual(formatting('\\cf1\\cf0\\strike\\ul a')[1], 'text-decoration:underline line-through;')
            # headings are bold by default and bigger than their paragraph
            headings = '{\\stylesheet{\\s0 Normal;}{\\s1 heading 1;}}'
            self.assertEqual(formatting('\\s1\\fs32 {\\i a}', headings), ([('a', 'italics no-bold')], 'font-size:16.00pt;font-size:1em'))
            self.assertEqual(formatting('\\s1\\b\\fs32 {\\i a}', headings)[0], [('a', 'italics')])

        def test_blank_lines(self) -> None:
            for blank in ('', ' ', '{\\b  }'):
                doc = safe_xml_fromstring(convert_xml(rtf('1252', f'\\fs22 a\\b b\\b0  c\\par {blank}\\par d')))
                root = Converter(doc).convert()
                self.assertEqual([''.join(x.itertext()) for x in root.xpath('//*[local-name()="p"]')], ['ab c', '\xa0', 'd'], blank)

        def test_content_before_the_first_text(self) -> None:
            for before, xpath in (
                ('{\\b {\\field{\\*\\fldinst HYPERLINK "u"}{\\fldrslt a}}}', './/*[local-name()="field"][@type="hyperlink"]'),
                ('{{\\*\\bkmkstart k}{\\*\\bkmkend k}a}', './/*[local-name()="field"][@type="bookmark-start"]'),
                ('{\\tab a}', './/*[local-name()="para"]'),
                ('{\\footnote n}a', './/*[local-name()="footnote"]'),
            ):
                self.assertTrue(self.body_of(before + ' b').xpath(xpath), before)

        def test_internal_hyperlinks(self) -> None:
            # with and without a space after the anchor, quoted or not
            for instruction in ('"a_1"', '"a_1" ', 'a_1', 'a_1 ', '"a_1" \\\\o "tip" \\\\t "_blank"'):
                body = self.body_of('{\\field{\\*\\fldinst {HYPERLINK \\\\l ' + instruction + '}}{\\fldrslt go}}')
                field = body.xpath('.//*[local-name()="field"][@type="hyperlink"]')[0]
                self.assertEqual((field.get('link'), field.get('argument')), ('a_1', None), instruction)

        def test_section_before_the_body(self) -> None:
            for before in ('{{\\b }\\sectd a}', '{\\b }\\sect\\tab a', '{\\b }\\sect{\\footnote n}a', '\\sectd a'):
                body = self.body_of(before + ' b')
                self.assertEqual(len(body.xpath('.//*[local-name()="section"]')), 1, before)
                self.assertEqual(''.join(body.xpath('.//text()[not(ancestor::*[local-name()="footnote"])]')).split(), ['a', 'b'], before)

        def test_footnotes_and_unterminated_tables(self) -> None:
            # footnotes must not inherit \intbl from the last body paragraph
            row = '\\trowd\\cellx2000\\pard\\intbl a\\cell\\row'
            for body in (row + ' {\\footnote n}', '{' + row + ' b}{\\footnote n}', '\\trowd\\cellx2000\\pard\\intbl a{\\footnote n}\\cell\\row'):
                root = self.body_of(body)
                self.assertEqual(len(root.xpath('.//*[local-name()="table"]')), 1, body)
                self.assertEqual(root.xpath('.//*[local-name()="footnote"]//text()'), ['n'], body)

        def test_spaces_before_a_table(self) -> None:
            row = '\\trowd\\cellx2000\\pard\\intbl a\\cell\\row'
            for before in ('T\\par\\pard  ', '{T\\par\\pard} ', '{T\\par\\pard} {\\b ', row + '  '):
                body = self.body_of(before + row + ('}' if before.endswith('{\\b ') else '') + '\\pard b')
                cells = body.xpath('.//*[local-name()="cell"]')
                self.assertEqual([''.join(x.itertext()).strip() for x in cells], ['a'] * (before.count('a\\cell') + 1), before)
            # other spaces are kept
            for text in ('a\\par  b', 'a\\par {\\b  }b', 'a\\par  {\\b b}'):
                body = self.body_of(text)
                self.assertEqual(''.join(body.xpath('(.//*[local-name()="para"])[2]//text()')), ' b', text)

        def spans(self, rtf_body: str) -> list[list[tuple[str, str | None, str | None]]]:
            plugin = RTFInput(None)
            body = self.body_of(rtf_body + '\\pard ')
            plugin.merge_cells(body)
            self.assertFalse(body.xpath('.//*[local-name()="row-layout"]'))
            return [
                [(''.join(c.itertext()).strip(), c.get('colspan'), c.get('rowspan')) for c in row.xpath('./*[local-name()="cell"]')]
                for row in body.xpath('.//*[local-name()="row"]')
            ]

        def test_merged_table_cells(self) -> None:
            def row(definition: str, *cells: str) -> str:
                return '\\trowd' + definition + ''.join(f'\\pard\\intbl {x}\\cell ' for x in cells) + '\\row '

            three = '\\cellx1000\\cellx2000\\cellx3000'
            # horizontally merged cells, as one wide cell or as several cells
            for first in (row('\\cellx2000\\cellx3000', 'a', 'b'), row('\\clmgf\\cellx1000\\clmrg\\cellx2000\\cellx3000', 'a', '', 'b')):
                self.assertEqual(self.spans(first + row(three, 'c', 'd', 'e'))[0], [('a', '2', None), ('b', None, None)], first)
            # vertically merged cells, including a wide one
            wide = row('\\clvmgf\\cellx2000\\cellx3000', 'a', 'b') + row('\\clvmrg\\cellx2000\\cellx3000', '', 'c')
            self.assertEqual(
                self.spans(wide + row(three, 'd', 'e', 'f')),
                [[('a', '2', '2'), ('b', None, None)], [('c', None, None)], [('d', None, None), ('e', None, None), ('f', None, None)]],
            )
            # text in a continued cell is kept
            merged = row('\\clvmgf\\cellx1000', 'a') + row('\\clvmrg\\cellx1000', 'b')
            self.assertEqual(self.spans(merged), [[('ab', None, '2')], []])
            # a row definition after the cells replaces the one before them
            after = '\\trowd' + three + '\\pard\\intbl a\\cell b\\cell {\\trowd\\cellx2000\\cellx3000\\row}'
            self.assertEqual(self.spans(after + row(three, 'c', 'd', 'e'))[0], [('a', '2', None), ('b', None, None)])
            # very small differences in position are not separate columns
            uneven = row('\\cellx1000\\cellx2000', 'a', 'b') + row('\\cellx1010\\cellx2000', 'c', 'd')
            self.assertEqual(self.spans(uneven), [[('a', None, None), ('b', None, None)], [('c', None, None), ('d', None, None)]])

        def test_rows_without_cells(self) -> None:
            empty = '\\trowd\\cellx2000\\row '
            table = '\\trowd\\cellx2000\\pard\\intbl a\\cell\\row '
            for body in (empty, '\\row ', '{' + empty + '}', table + '\\pard b\\par ' + empty):
                root = self.body_of(body + '\\pard c')
                self.assertIn('c', ''.join(root.itertext()), body)
                # no rows outside tables
                self.assertFalse(root.xpath('.//*[local-name()="row"][not(parent::*[local-name()="table"])]'), body)

        def test_unbalanced_braces(self) -> None:
            from calibre.ebooks.rtf2xml.ParseRtf import InvalidRtfException

            for body in ('a}} b\\u8364 ? c', 'a}} \\uc1 b', 'a}} {b}'):
                with self.assertRaises(InvalidRtfException, msg=body):
                    convert('{\\rtf1\\ansi ' + body + '}')

        def test_xml_to_html(self) -> None:
            def converter(body: str, preamble: str = '') -> Converter:
                return Converter(safe_xml_fromstring(f'<doc xmlns="http://rtf2xml.sourceforge.net/"><preamble>{preamble}</preamble><body>{body}</body></doc>'))

            def html(body: str) -> str:
                ans = converter(body).convert()[1]
                return (ans.text or '') + html_tostring(ans)

            def head(preamble: str) -> str:
                return html_tostring(converter('', preamble).convert()[0])

            def html_tostring(elem: _Element) -> str:
                return ''.join(etree.tostring(x, encoding='unicode') for x in elem).replace(' xmlns="http://www.w3.org/1999/xhtml"', '')

            generator = '<meta name="generator" content="http://calibre-ebook.com"/>'
            css = '<link rel="stylesheet" type="text/css" href="styles.css"/>'
            self.assertEqual(head('<font-table>x</font-table>'), generator + '<title>unnamed</title>' + css)
            self.assertEqual(
                head('<doc-information><author>a</author><operator>b</operator></doc-information>'),
                generator + css + '<title>unnamed</title><meta name="author" content="a"/>',
            )
            self.assertEqual(
                head('<doc-information><title>t</title><creation-time year="2001" month="2" day="3"/><doc-notes>n</doc-notes></doc-information>'),
                generator + css + '<title>t</title><meta name="creation-time" content="2001-2-3"/><meta name="doc-notes" content="n"/>',
            )

            for xml, expected in (
                # Unknown and ignored elements
                (
                    'a<x>b</x><list-text>c</list-text><!-- d -->e<section>f</section>',
                    'abe<div>f</div>',
                ),
                (
                    '<para>a</para><para> <inline> </inline></para>',
                    '<p>a</p><p>\xa0</p>',
                ),
                (
                    '<page-break/><hardline-break/><pict num="i.png"/>',
                    '<br style="page-break-after:always"/><br/><img src="i.png"/>',
                ),
                (
                    '<paragraph-definition name="heading 2" style-number="s1"><para>a</para></paragraph-definition>',
                    '<div class="s1"><h2>a</h2></div>',
                ),
                # Character formatting
                (
                    (
                        '<inline italics="true" bold="false" strike-through="false" underlined="x" font-size="12" font-color="#f00">a</inline>'
                        '<inline font-size="12">b</inline>'
                    ),
                    '<span class="italics no-bold underlined fs0 col0">a</span><span class="fs0">b</span>',
                ),
                (
                    (
                        '<inline superscript="true" font-size="8">a</inline><inline superscript="4.00" font-size="8">b</inline>'
                        '<inline superscript="false">c</inline>'
                    ),
                    '<span class="fs0"><sup>a</sup></span><span class="fs0"><sup style="font-size: 1em">b</sup></span><span class="none">c</span>',
                ),
                (
                    '<inline subscript="true">a</inline><inline subscript="2.00" font-size="8">b</inline><inline underscript="true" font-size="8">c</inline>',
                    '<span class="none"><sub>a</sub></span><span class="fs0"><sub style="font-size: 1em">b</sub></span><span class="fs0"><sub>c</sub></span>',
                ),
                # Footnotes are moved to the end
                (
                    (
                        '<para>a<inline footnote-marker="true"/><footnote>b</footnote></para><para><inline footnote-marker="true">c</inline>'
                        '<footnote>d</footnote></para>'
                    ),
                    '<p>a[1]</p><p>[2]</p><hr/><div class="footnote">b</div><div class="footnote">d</div>',
                ),
                (
                    (
                        '<field type="hyperlink" argument="http://a/b">a</field><field type="hyperlink" link="b">b</field>'
                        '<field type="hyperlink" link="c/d">c</field><field type="bookmark-start" number="b"/><field type="x">d</field>'
                    ),
                    '<a href="http://a/b">a</a><a href="#b">b</a><a href="c/d">c</a><a id="b"/>d',
                ),
                (
                    (
                        '<list list-type="ordered" start="2" x="y"><item value="3"><paragraph-definition style-number="s"><para>a</para><para>b</para>'
                        '</paragraph-definition></item></list><list list-type="unordered" start="2"><item/></list>'
                    ),
                    '<ol start="2"><li value="3"><div class="s">a<p>b</p></div></li></ol><ul><li/></ul>',
                ),
                (
                    '<table><row><cell class="c" colspan="2" rowspan="3">a</cell></row></table><table/>',
                    '<table id="calibre-table-1"><tr><td class="c" colspan="2" rowspan="3">a</td></tr></table><table id="calibre-table-2"/>',
                ),
                # Direction is only output if there is right-to-left text
                (
                    (
                        '<paragraph-definition direction="rtl" style-number="a"/><paragraph-definition style-number="b"/><table><row direction="rtl"/>'
                        '</table><list list-type="unordered"><item><paragraph-definition direction="rtl"/></item><item/></list>'
                    ),
                    (
                        '<div class="a" dir="rtl"/><div class="b" dir="ltr"/><table id="calibre-table-1" dir="rtl"><tr/></table><ul dir="rtl">'
                        '<li dir="rtl"><div class="" dir="rtl"/></li><li dir="ltr" style="text-align: inherit; margin-left: 2.5em"/></ul>'
                    ),
                ),
            ):
                self.assertEqual(html(xml), expected, xml)

            c = converter(
                '<paragraph-definition style-number="s1" name="heading 3" font-size="14" left-indent="1" right-indent="2" first-line-indent="3" bold="true"'
                ' italics="true" small-caps="true" underlined="true" strike-through="true" font-color="#ff0000" align="cent"/>'
                '<paragraph-definition style-number="s1" bold="true"/><paragraph-definition bold="true"/>'
                '<paragraph-definition style-number="s2" direction="rtl" left-indent="1" right-indent="2" font-color="#000000"'
                ' underlined="false" align="just"/>'
                '<inline font-size="10"/><inline font-color="#00f"/>'
            )
            self.assertEqual(
                c.stylesheet().splitlines()[:4],
                [
                    (
                        'div.s1{padding-left:1pt;padding-right:2pt;text-indent:3pt;font-weight:bold;font-style:italic;font-variant:small-caps;'
                        'text-decoration:underline line-through;font-size:14pt;color:#ff0000;text-align: center;}'
                    ),
                    'div.s1 > h3{font-size:1em}',
                    'div.s2{padding-right:1pt;padding-left:2pt;text-align: justify;}',
                    'span.italic{font-style:italic}',
                ],
            )
            c.convert()
            self.assertEqual((c.font_sizes, c.colors), (['10'], ['#00f']))

    return unittest.defaultTestLoader.loadTestsFromTestCase(RTFInputTest)


if __name__ == '__main__':
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
