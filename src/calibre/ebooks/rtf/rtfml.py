# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into RTF markup
"""

import os
import re
from binascii import hexlify
from typing import TYPE_CHECKING

from lxml import etree

from calibre.ebooks.metadata import authors_to_string
from calibre.ebooks.metadata.rtf import txt2rtf
from calibre.utils.img import save_cover_data_to
from calibre.utils.imghdr import identify

if TYPE_CHECKING:
    import unittest
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import OEBBook
    from calibre.ebooks.oeb.stylizer import Stylizer
    from calibre.utils.logging import Log

TAGS = {
    'b': '\\b',
    'del': '\\deleted',
    'h1': '\\s1 \\afs32',
    'h2': '\\s2 \\afs28',
    'h3': '\\s3 \\afs28',
    'h4': '\\s4 \\afs23',
    'h5': '\\s5 \\afs23',
    'h6': '\\s6 \\afs21',
    'i': '\\i',
    'li': '\t',
    'p': '\t',
    'sub': '\\sub',
    'sup': '\\super',
    'u': '\\ul',
}

SINGLE_TAGS = {
    'br': '\n{\\line }\n',
}

STYLES = [
    ('font-weight', {'bold': '\\b', 'bolder': '\\b'}),
    ('font-style', {'italic': '\\i'}),
    ('text-align', {'center': '\\qc', 'left': '\\ql', 'right': '\\qr'}),
    ('text-decoration', {'line-through': '\\strike', 'underline': '\\ul'}),
]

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
]

BLOCK_STYLES = ['block']

'''
TODO:
    * Tables
    * Fonts
'''


class RTFMLizer:
    def __init__(self, log: Log) -> None:
        self.log = log
        # True if text has been output in the current paragraph
        self.para_has_content = False
        # True if the current paragraph was ended by a break for a nested block
        # element, with no content written since
        self.nested_break_pending = False

    def note_content(self, text: str) -> None:
        if text.strip():
            self.para_has_content = True
            self.nested_break_pending = False

    def nested_block_break(self) -> str:
        # End the current paragraph, used for block elements nested inside
        # other block elements, such as nested lists or paragraphs in list items
        if self.para_has_content:
            self.para_has_content = False
            self.nested_break_pending = True
            return '\\par '
        return ''

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to RTF markup...')
        self.oeb_book = oeb_book
        self.opts = opts
        return self.mlize_spine()

    def mlize_spine(self) -> str:
        from calibre.ebooks.oeb.base import XHTML
        from calibre.ebooks.oeb.stylizer import Stylizer
        from calibre.utils.xml_parse import safe_xml_fromstring

        output = self.header()
        if 'titlepage' in self.oeb_book.guide:
            href = self.oeb_book.guide['titlepage'].href
            item = self.oeb_book.manifest.hrefs[href]
            if item.spine_position is None:
                root = item.data
                assert isinstance(root, etree._Element)  # the titlepage is an (X)HTML document
                stylizer = Stylizer(root, item.href, self.oeb_book, self.opts, self.opts.output_profile)
                self.currently_dumping_item = item
                body = root.find(XHTML('body'))
                assert body is not None
                output += self.dump_text(body, stylizer)
                output += r'{\page }'
        for item in self.oeb_book.spine:
            self.log.debug(f'Converting {item.href} to RTF markup...')
            # Removing comments is needed as comments with -- inside them can
            # cause fromstring() to fail
            root = item.data
            assert isinstance(root, etree._Element)  # spine items are parsed (X)HTML documents
            content = re.sub(r'<!--.*?-->', '', etree.tostring(root, encoding='unicode'), flags=re.DOTALL)
            content = self.remove_newlines(content)
            content = self.remove_tabs(content)
            content = safe_xml_fromstring(content)
            stylizer = Stylizer(content, item.href, self.oeb_book, self.opts, self.opts.output_profile)
            self.currently_dumping_item = item
            body = content.find(XHTML('body'))
            assert body is not None  # spine items always have a body, see parse_html()
            output += self.dump_text(body, stylizer)
            output += r'{\page }'
        output += self.footer()
        output = self.insert_images(output)
        output = self.clean_text(output)

        return output

    def remove_newlines(self, text: str) -> str:
        self.log.debug('\tRemove newlines for processing...')
        text = text.replace('\r\n', ' ')
        text = text.replace('\n', ' ')
        text = text.replace('\r', ' ')

        return text

    def remove_tabs(self, text: str) -> str:
        self.log.debug('Replace tabs with space for processing...')
        text = text.replace('\t', ' ')

        return text

    def header(self) -> str:
        title = txt2rtf(self.oeb_book.metadata.title[0].value)
        author = txt2rtf(authors_to_string([x.value for x in self.oeb_book.metadata.creator]))
        header = f'{{\\rtf1\\ansi\\ansicpg1252\\uc1\\deff0\\deflang1033{{\\info{{\\title {title}}}{{\\author {author}}}}}\n'
        return header + (
            '{\\fonttbl{\\f0\\froman\\fprq2\\fcharset0 Times New Roman;}}\n'
            '{\\stylesheet{\\ql \\li0\\ri0\\nowidctlpar\\wrapdefault\\faauto\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\af0\\afs24\\alang1033 \\ltrch\\fcs0 \\fs24\\lang1033\\cgrid\\langnp1033 \\snext0 Normal;}\n'  # ruff: ignore[line-too-long]
            '{\\s1\\ql \\li0\\ri0\\sb240\\sa120\\keepn\\nowidctlpar\\wrapdefault\\faauto\\outlinelevel0\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\ab\\af0\\afs32\\alang1033 \\ltrch\\fcs0 \\b\\fs32\\lang1033\\cgrid\\langnp1033 \\sbasedon0 \\snext0 heading 1;}\n'  # ruff: ignore[line-too-long]
            '{\\s2\\ql \\li0\\ri0\\sb240\\sa120\\keepn\\nowidctlpar\\wrapdefault\\faauto\\outlinelevel1\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\ab\\ai\\af0\\afs28\\alang1033 \\ltrch\\fcs0 \\b\\i\\fs28\\lang1033\\cgrid\\langnp1033 \\sbasedon0 \\snext0 heading 2;}\n'  # ruff: ignore[line-too-long]
            '{\\s3\\ql \\li0\\ri0\\sb240\\sa120\\keepn\\nowidctlpar\\wrapdefault\\faauto\\outlinelevel2\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\ab\\af0\\afs28\\alang1033 \\ltrch\\fcs0 \\b\\fs28\\lang1033\\cgrid\\langnp1033 \\sbasedon0 \\snext0 heading 3;}\n'  # ruff: ignore[line-too-long]
            '{\\s4\\ql \\li0\\ri0\\sb240\\sa120\\keepn\\nowidctlpar\\wrapdefault\\faauto\\outlinelevel3\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\ab\\ai\\af0\\afs23\\alang1033 \\ltrch\\fcs0 \\b\\i\\fs23\\lang1033\\cgrid\\langnp1033 \\sbasedon0 \\snext0 heading 4;}\n'  # ruff: ignore[line-too-long]
            '{\\s5\\ql \\li0\\ri0\\sb240\\sa120\\keepn\\nowidctlpar\\wrapdefault\\faauto\\outlinelevel4\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\ab\\af0\\afs23\\alang1033 \\ltrch\\fcs0 \\b\\fs23\\lang1033\\cgrid\\langnp1033 \\sbasedon0 \\snext0 heading 5;}\n'  # ruff: ignore[line-too-long]
            '{\\s6\\ql \\li0\\ri0\\sb240\\sa120\\keepn\\nowidctlpar\\wrapdefault\\faauto\\outlinelevel5\\rin0\\lin0\\itap0 \\rtlch\\fcs1 \\ab\\af0\\afs21\\alang1033 \\ltrch\\fcs0 \\b\\fs21\\lang1033\\cgrid\\langnp1033 \\sbasedon0 \\snext0 heading 6;}}\n'  # ruff: ignore[line-too-long]
        )

    def footer(self) -> str:
        return ' }'

    def insert_images(self, text: str) -> str:
        from calibre.ebooks.oeb.base import OEB_RASTER_IMAGES

        for item in self.oeb_book.manifest:
            if item.media_type in OEB_RASTER_IMAGES:
                src = item.href
                try:
                    idata = item.data
                    assert isinstance(idata, bytes)  # raster images are unparsed bytes, errors are logged below
                    data, width, height = self.image_to_hexstring(idata)
                except Exception:
                    self.log.exception(f'Image {item.href} is corrupted, ignoring')
                    repl = '\n\n'
                else:
                    repl = '\n\n{\\*\\shppict{\\pict\\jpegblip\\picw%i\\pich%i \n%s\n}}\n\n' % (width, height, data)  # ruff: ignore[printf-string-formatting]
                text = text.replace(f'SPECIAL_IMAGE-{src}-REPLACE_ME', repl)
        return text

    def image_to_hexstring(self, data: bytes) -> tuple[str, int, int]:
        # Images must be hex-encoded in 128 character lines
        data = save_cover_data_to(data)
        width, height = identify(data)[1:]
        lines = []
        v = memoryview(data)
        for i in range(0, len(data), 64):
            lines.append(hexlify(v[i : i + 64]))
        hex_string = b'\n'.join(lines).decode('ascii')
        return hex_string, width, height

    def clean_text(self, text: str) -> str:
        # Remove excessive newlines
        text = re.sub(rf'{os.linesep}{{3,}}', f'{os.linesep}{os.linesep}', text)

        # Remove excessive spaces
        text = re.sub(r'[ ]{2,}', ' ', text)
        text = re.sub(r'\t{2,}', '\t', text)
        text = text.replace('\t ', '\t')

        # Remove excessive line breaks
        text = re.sub(r'(\{\\line \}\s*){3,}', r'{\\line }{\\line }', text)

        # Remove non-breaking spaces
        text = text.replace('\xa0', ' ')
        text = text.replace('\n\r', '\n')

        return text

    def dump_text(self, elem: _Element, stylizer: Stylizer, tag_stack: list[str] | None = None) -> str:
        from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace, urlnormalize

        if tag_stack is None:
            tag_stack = []
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                return txt2rtf(elem.tail)
            return ''

        text = ''
        style = stylizer.style(elem)

        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            if hasattr(elem, 'tail') and elem.tail:
                return txt2rtf(elem.tail)
            return ''

        tag = barename(elem.tag)
        tag_count = 0

        # Are we in a paragraph block?
        is_nested_block = False
        if tag in BLOCK_TAGS or style['display'] in BLOCK_STYLES:
            if 'block' in tag_stack:
                is_nested_block = True
                text += self.nested_block_break()
            else:
                tag_count += 1
                tag_stack.append('block')
                self.para_has_content = self.nested_break_pending = False

        # Process tags that need special processing and that do not have inner
        # text. Usually these require an argument
        if tag == 'img':
            src = elem.get('src')
            if src:
                src = urlnormalize(self.currently_dumping_item.abshref(src))
                block_start = ''
                block_end = ''
                if 'block' not in tag_stack:
                    block_start = r'{\par\pard\hyphpar '
                    block_end = '}'
                text += f'{block_start} SPECIAL_IMAGE-{src}-REPLACE_ME {block_end}'
                self.note_content(src)

        single_tag = SINGLE_TAGS.get(tag)
        if single_tag:
            text += single_tag

        rtf_tag = TAGS.get(tag)
        if rtf_tag and rtf_tag not in tag_stack:
            tag_count += 1
            text += f'{{{rtf_tag}\n'
            tag_stack.append(rtf_tag)

        # Processes style information
        for s in STYLES:
            style_tag = s[1].get(style[s[0]], None)
            if style_tag and style_tag not in tag_stack:
                tag_count += 1
                text += f'{{{style_tag}\n'
                tag_stack.append(style_tag)

        # Process tags that contain text.
        if hasattr(elem, 'text') and elem.text:
            text += txt2rtf(elem.text)
            self.note_content(elem.text)

        for item in elem:
            text += self.dump_text(item, stylizer, tag_stack)

        for i in range(tag_count):
            end_tag = tag_stack.pop()
            if end_tag != 'block':
                if tag in BLOCK_TAGS:
                    # Avoid an empty paragraph if the paragraph was already
                    # ended by a nested block element
                    text += r'\pard\plain\hyphpar}' if self.nested_break_pending else r'\par\pard\plain\hyphpar}'
                    self.para_has_content = False
                else:
                    text += '}'

        if is_nested_block:
            text += self.nested_block_break()

        if hasattr(elem, 'tail') and elem.tail:
            if 'block' in tag_stack:
                text += f'{txt2rtf(elem.tail)}'
                self.note_content(elem.tail)
            else:
                text += rf'{{\par\pard\hyphpar {txt2rtf(elem.tail)}}}'

        return text


def find_tests() -> unittest.TestSuite:
    import unittest
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull

    def convert(html: str) -> str:
        with TemporaryDirectory() as tdir:
            src, dest = Path(tdir) / 'input.html', Path(tdir) / 'output.rtf'
            src.write_text(html, encoding='utf-8')
            Plumber(str(src), str(dest), DevNull()).run()
            return dest.read_text(encoding='ascii')

    def paragraphs(rtf: str) -> list[str]:
        body = rtf.rpartition('heading 6;}}')[2]
        body = re.sub(r'\\[a-z]+-?\d* ?|[{}\t]', lambda m: '\n' if m.group().startswith('\\par') else '', body)
        return [x.strip() for x in body.splitlines() if x.strip()]

    class RTFOutputTest(unittest.TestCase):
        def test_rtf_nested_blocks(self) -> None:
            html = '<html><body><ul><li>foo<ul><li>bar</li></ul></li><li>baz</li></ul><ul><li><p>a</p><ul><li><p>b</p></li></ul></li></ul></body></html>'
            rtf = convert(html)
            self.assertEqual(paragraphs(rtf), ['foo', 'bar', 'baz', 'a', 'b'])
            # no empty paragraphs
            self.assertIsNone(re.search(r'\\par(?![a-z])\s*\\par(?![a-z])', rtf))

    class RTFInputFootnoteUnitTest(unittest.TestCase):
        def run_footnotes(self, tokens: list[str]) -> tuple[list[str], list[str]]:
            from calibre.ebooks.rtf2xml.check_brackets import CheckBrackets
            from calibre.ebooks.rtf2xml.footnote import Footnote

            with TemporaryDirectory() as tdir:
                fpath = os.path.join(tdir, 'tokens.data')
                with open(fpath, 'w', encoding='utf-8', newline='') as f:
                    f.writelines(tokens)
                fn = Footnote(fpath, RuntimeError)
                fn.separate_footnotes()
                with open(fpath, encoding='utf-8') as f:
                    separated = f.readlines()
                ok, msg = CheckBrackets(file=fpath).check_brackets()
                self.assertTrue(ok, f'Unbalanced brackets after separate_footnotes: {msg}')
                fn.join_footnotes()
                with open(fpath, encoding='utf-8') as f:
                    joined = f.readlines()
                ok, msg = CheckBrackets(file=fpath).check_brackets()
                self.assertTrue(ok, f'Unbalanced brackets after join_footnotes: {msg}')
                return separated, joined

        def test_plain_footnotes_keep_surrounding_body_tokens(self) -> None:
            tokens = [
                'ob<nu<open-brack<0001\n',
                'cw<ri<rtf_______<nu<1\n',
                'cw<pf<par-def___<nu<true\n',
                'tx<nu<__________<Para1 before\n',
                'cw<nt<footnote__<nu<true\n',
                'ob<nu<open-brack<0002\n',
                'tx<nu<__________<Note one\n',
                'cb<nu<clos-brack<0002\n',
                'tx<nu<__________< Para1 middle\n',
                'cw<pf<par-end___<nu<true\n',
                'tx<nu<__________<Para2 between\n',
                'cw<pf<par-end___<nu<true\n',
                'tx<nu<__________<Para3 after\n',
                'cw<nt<footnote__<nu<true\n',
                'ob<nu<open-brack<0002\n',
                'tx<nu<__________<Note two\n',
                'cb<nu<clos-brack<0002\n',
                'tx<nu<__________< Para3 end\n',
                'cw<pf<par-end___<nu<true\n',
                'cb<nu<clos-brack<0001\n',
            ]
            separated, joined = self.run_footnotes(tokens)
            foot_beg = separated.index('mi<mk<footnt-beg\n')
            body_sep_texts = [x[17:-1] for x in separated[:foot_beg] if x.startswith('tx<') and not x[17:-1].strip().isdigit()]
            self.assertEqual(body_sep_texts, ['Para1 before', ' Para1 middle', 'Para2 between', 'Para3 after', ' Para3 end'])
            # Both separated notes exist in the footnote section
            self.assertIn('tx<nu<__________<Note one\n', separated[foot_beg:])
            self.assertIn('tx<nu<__________<Note two\n', separated[foot_beg:])
            # After joining, placeholders are gone and notes sit inline at reference positions
            self.assertFalse(any('footnt-ind' in x or 'footnt-beg' in x for x in joined))
            open_idxs = [i for i, x in enumerate(joined) if 'mi<tg<open-att__<footnote' in x]
            self.assertEqual(len(open_idxs), 2)
            self.assertLess(joined.index('tx<nu<__________<Para1 before\n'), open_idxs[0])
            self.assertLess(open_idxs[0], joined.index('tx<nu<__________< Para1 middle\n'))
            self.assertLess(joined.index('tx<nu<__________<Para3 after\n'), open_idxs[1])
            self.assertLess(open_idxs[1], joined.index('tx<nu<__________< Para3 end\n'))
            first_close = next(i for i, x in enumerate(joined) if 'close_____<footnote' in x and i > open_idxs[0])
            self.assertIn('tx<nu<__________<Note one\n', joined[open_idxs[0] : first_close])

        def test_nested_groups_in_footnote_stay_balanced_and_local(self) -> None:
            tokens = [
                'ob<nu<open-brack<0001\n',
                'tx<nu<__________<Start\n',
                'cw<nt<footnote__<nu<true\n',
                'ob<nu<open-brack<0002\n',
                'tx<nu<__________<Note\n',
                'ob<nu<open-brack<0003\n',
                'cw<ci<bold_______<nu<true\n',
                'tx<nu<__________<bold part\n',
                'cb<nu<clos-brack<0003\n',
                'cb<nu<clos-brack<0002\n',
                'tx<nu<__________< after note\n',
                'cb<nu<clos-brack<0001\n',
            ]
            separated, joined = self.run_footnotes(tokens)
            foot_beg = separated.index('mi<mk<footnt-beg\n')
            body_sep_texts = [x[17:-1] for x in separated[:foot_beg] if x.startswith('tx<') and not x[17:-1].strip().isdigit()]
            self.assertEqual(body_sep_texts, ['Start', ' after note'])
            self.assertIn('tx<nu<__________<bold part\n', separated[foot_beg:])
            self.assertIn('tx<nu<__________<bold part\n', joined)
            self.assertIn('tx<nu<__________< after note\n', joined)

        def test_group_form_with_chftn_has_no_duplicate_body_marker(self) -> None:
            tokens = [
                'ob<nu<open-brack<0001\n',
                'tx<nu<__________<Text\n',
                'ob<nu<open-brack<0002\n',
                'cw<ci<superscrip<nu<true\n',
                'cw<ci<footnot-mk<nu<true\n',
                'cb<nu<clos-brack<0002\n',
                'ob<nu<open-brack<0002\n',
                'cw<nt<footnote__<nu<true\n',
                'cw<ci<plain_____<nu<true\n',
                'tx<nu<__________<Custom footnote text\n',
                'cb<nu<clos-brack<0002\n',
                'cw<pf<par-end___<nu<true\n',
                'tx<nu<__________<Tail\n',
                'cb<nu<clos-brack<0001\n',
            ]
            separated, joined = self.run_footnotes(tokens)
            foot_beg = separated.index('mi<mk<footnt-beg\n')
            body_lines = separated[:foot_beg]
            self.assertEqual(sum(1 for x in body_lines if x.startswith('cw<ci<footnot-mk')), 1)
            self.assertEqual(sum(1 for x in separated if x.startswith('mi<mk<footnt-ope<')), 1)
            self.assertIn('tx<nu<__________<Custom footnote text\n', joined)
            self.assertIn('tx<nu<__________<Tail\n', joined)

    loader = unittest.defaultTestLoader
    return unittest.TestSuite(loader.loadTestsFromTestCase(x) for x in (RTFOutputTest, RTFInputFootnoteUnitTest))
