# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into RTF markup
"""

import os
import re
from binascii import hexlify
from bisect import bisect_left
from typing import TYPE_CHECKING, NamedTuple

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

# These are only seen for tables that are not output as RTF tables
TABLE_BLOCK_TAGS = [
    'caption',
    'tr',
]

BLOCK_STYLES = ['block']

# In twips
TABLE_WIDTH = 9000
# The maximum supported by Word
MAX_TABLE_COLUMNS = 63

'''
TODO:
    * Fonts
'''


def get_span(elem: _Element, attr: str) -> int:
    try:
        return max(0, int(elem.get(attr) or 1))
    except ValueError:
        return 1


# The elements that are output as part of a table, by the tag of their parent
TABLE_CHILDREN = {
    'table': {'caption', 'colgroup', 'thead', 'tbody', 'tfoot', 'tr'},
    'thead': {'tr'},
    'tbody': {'tr'},
    'tfoot': {'tr'},
    'tr': {'td', 'th'},
}


def has_content(text: str | None) -> bool:
    return bool(text and text.strip())


def has_content_outside_cells(elem: _Element) -> bool:
    # Invalid markup, but it occurs in books and its content must not be lost
    from calibre.ebooks.oeb.base import XHTML_NS, barename, namespace

    if has_content(elem.text):
        return True
    assert isinstance(elem.tag, str)  # only called for tables and their rows and row groups
    allowed = TABLE_CHILDREN[barename(elem.tag)]
    for child in elem:
        if has_content(child.tail):
            return True
        if isinstance(child.tag, str) and namespace(child.tag) == XHTML_NS:
            name = barename(child.tag)
            if name in allowed:
                if name in TABLE_CHILDREN and has_content_outside_cells(child):
                    return True
            # Empty elements, such as anchors, can be ignored
            elif has_content(''.join(child.itertext())) or next(child.iter('{*}img'), None) is not None:
                return True
    return False


class TableCell(NamedTuple):
    # None for the empty cells of rows with less cells than other rows
    elem: _Element | None
    column: int
    colspan: int
    rowspan: int = 1
    # Whether this is the first (start) or another (continue) row of a cell that
    # spans several rows
    merge: str = ''

    def definition(self, stylizer: Stylizer) -> str:
        ans = {'start': '\\clvmgf', 'continue': '\\clvmrg'}.get(self.merge, '')
        if self.elem is not None:
            style = stylizer.style(self.elem)
            for side in ('top', 'left', 'bottom', 'right'):
                if style[f'border-{side}-style'] not in {'none', 'hidden'}:
                    ans += f'\\clbrdr{side[0]}\\brdrs\\brdrw10'
        return ans


class RTFMLizer:
    def __init__(self, log: Log) -> None:
        self.log = log
        # True if text has been output in the current paragraph
        self.para_has_content = False
        # True if the current paragraph was ended by a break for a nested block
        # element, with no content written since
        self.nested_break_pending = False
        # True if line breaks or non-breaking spaces, which do not count as
        # content, have been output in the current paragraph
        self.para_has_spacing = False
        self.in_table_cell = False

    def note_content(self, text: str) -> None:
        if text.strip():
            self.para_has_content = True
            self.nested_break_pending = False
        elif text.strip(' \t\r\n'):
            self.para_has_spacing = True

    def nested_block_break(self) -> str:
        # End the current paragraph, used for block elements nested inside
        # other block elements, such as nested lists or paragraphs in list items
        if self.para_has_content:
            self.para_has_content = self.para_has_spacing = False
            self.nested_break_pending = True
            return '\\par '
        return ''

    def end_paragraph_before_table(self) -> str:
        # Anything left in the paragraph would become part of the next cell
        if self.para_has_spacing:
            self.para_has_content = True
        return self.nested_block_break()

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
                self.note_content(elem.tail)
                return txt2rtf(elem.tail)
            return ''

        text = ''
        style = stylizer.style(elem)

        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            if hasattr(elem, 'tail') and elem.tail:
                self.note_content(elem.tail)
                return txt2rtf(elem.tail)
            return ''

        tag = barename(elem.tag)
        tag_count = 0

        # Tables cannot be nested in RTF without Word specific extensions, so
        # the rows of a nested table become paragraphs
        if tag == 'table' and not self.in_table_cell:
            table = self.dump_table(elem, stylizer, tag_stack)
            if table:
                return table + self.dump_tail(elem, tag_stack)
        if tag in {'td', 'th'} and self.para_has_content:
            text += '\\tab '

        # Are we in a paragraph block?
        is_nested_block = False
        if tag in BLOCK_TAGS or tag in TABLE_BLOCK_TAGS or style['display'] in BLOCK_STYLES:
            if 'block' in tag_stack:
                is_nested_block = True
                text += self.nested_block_break()
            else:
                tag_count += 1
                tag_stack.append('block')
                self.para_has_content = self.nested_break_pending = self.para_has_spacing = False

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
            self.para_has_spacing = True

        rtf_tag = TAGS.get(tag)
        if rtf_tag and rtf_tag not in tag_stack and not (self.in_table_cell and rtf_tag == '\t'):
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
                if self.in_table_cell:
                    # The last paragraph of a cell is ended by the cell itself
                    text += (self.nested_block_break() if tag in BLOCK_TAGS else '') + '}'
                elif tag in BLOCK_TAGS:
                    # Avoid an empty paragraph if the paragraph was already
                    # ended by a nested block element
                    text += r'\pard\plain\hyphpar}' if self.nested_break_pending else r'\par\pard\plain\hyphpar}'
                    self.para_has_content = self.para_has_spacing = False
                else:
                    text += '}'

        if is_nested_block:
            text += self.nested_block_break()

        return text + self.dump_tail(elem, tag_stack)

    def dump_tail(self, elem: _Element, tag_stack: list[str]) -> str:
        if not elem.tail:
            return ''
        if 'block' in tag_stack:
            self.note_content(elem.tail)
            return txt2rtf(elem.tail)
        return rf'{{\par\pard\hyphpar {txt2rtf(elem.tail)}}}'

    def table_decorations(self, elem: _Element | None, table: _Element, stylizer: Stylizer) -> list[str]:
        # text-decoration is not inherited, so it has to be read from the
        # elements of the table that are not passed to dump_text()
        ans: list[str] = []
        tags = dict(STYLES)['text-decoration']
        while elem is not None:
            tag = tags.get(stylizer.style(elem)['text-decoration'])
            if tag and tag not in ans:
                ans.append(tag)
            elem = None if elem is table else elem.getparent()
        return ans

    def dump_table(self, table: _Element, stylizer: Stylizer, tag_stack: list[str]) -> str:
        rows, num_columns = self.layout_table(table, stylizer)
        # Such tables are output as paragraphs, which keeps all of their content
        if not 0 < num_columns <= MAX_TABLE_COLUMNS or has_content_outside_cells(table):
            return ''

        text = self.end_paragraph_before_table()
        for caption in table.iterchildren('{*}caption'):
            tags = [x for x in self.table_decorations(table, table, stylizer) if x not in tag_stack]
            content = self.dump_text(caption, stylizer, [*tag_stack, *tags]) + self.end_paragraph_before_table()
            text += self.in_groups(tags, content)
        for row in rows:
            text += '\n\\trowd\\trgaph108'
            for cell in row:
                text += cell.definition(stylizer) + f'\\cellx{round(TABLE_WIDTH * (cell.column + cell.colspan) / num_columns)}'
            text += '\n'
            for cell in row:
                text += '\\pard\\intbl ' + self.dump_table_cell(cell, table, stylizer) + '\n'
            text += '\\row\n'
        # Text after the table continues with the alignment of its block
        text += '\\pard\\hyphpar' + ''.join(x for x in tag_stack if x in {'\\qc', '\\ql', '\\qr'}) + ' '
        self.para_has_content = self.para_has_spacing = False
        self.nested_break_pending = True
        return text

    def in_groups(self, tags: list[str], content: str) -> str:
        return ''.join(f'{{{tag}\n' for tag in tags) + content + '}' * len(tags)

    def dump_table_cell(self, cell: TableCell, table: _Element, stylizer: Stylizer) -> str:
        if cell.elem is None or cell.merge == 'continue':
            return '\\cell '
        self.para_has_content = self.nested_break_pending = self.para_has_spacing = False
        self.in_table_cell = True
        tags = self.table_decorations(cell.elem.getparent(), table, stylizer)
        text = self.dump_text(cell.elem, stylizer, ['block', *tags])
        self.in_table_cell = False
        # The cell must end inside the groups of its last paragraph, as the
        # formatting of that paragraph is lost when they are closed. A paragraph
        # break with nothing after it is replaced, to avoid an empty paragraph.
        text = re.sub(r'(?<!\\)((?:\\\\)*)(?:\\par )?((?:\}|\s)*)$', lambda m: f'{m[1]}\\cell {m[2]}', text, count=1)
        return self.in_groups(tags, text)

    def layout_table(self, table: _Element, stylizer: Stylizer) -> tuple[list[list[TableCell]], int]:
        def is_visible(elem: _Element) -> bool:
            return stylizer.style(elem)['display'] != 'none'

        # The row groups of each type, rows that are direct children of the
        # table form a row group as well
        groups: dict[str, list[list[_Element]]] = {'thead': [], 'tbody': [], 'tfoot': []}
        direct_rows: list[_Element] | None = None
        for child in filter(is_visible, table.iterchildren('{*}thead', '{*}tbody', '{*}tfoot', '{*}tr')):
            assert isinstance(child.tag, str)  # comments are not matched by the names above
            name = child.tag.rpartition('}')[2]
            if name == 'tr':
                if direct_rows is None:
                    direct_rows = []
                    groups['tbody'].append(direct_rows)
                direct_rows.append(child)
            else:
                direct_rows = None
                groups[name].append(list(filter(is_visible, child.iterchildren('{*}tr'))))

        ans: list[list[TableCell]] = []
        # Cells cannot span more than one row group
        for section in (*groups['thead'], *groups['tbody'], *groups['tfoot']):
            # The cells from previous rows that extend into the current row
            spans: list[TableCell] = []
            for i, tr in enumerate(section):
                row = spans
                column = 0
                for elem in filter(is_visible, tr.iterchildren('{*}td', '{*}th')):
                    while covering := next((x for x in spans if x.column <= column < x.column + x.colspan), None):
                        column = covering.column + covering.colspan
                    colspan = min([max(1, get_span(elem, 'colspan'))] + [x.column - column for x in spans if x.column > column])
                    rows_left = len(section) - i
                    rowspan = min(get_span(elem, 'rowspan') or rows_left, rows_left)
                    row = [*row, TableCell(elem, column, colspan, rowspan, 'start' if rowspan > 1 else '')]
                    column += row[-1].colspan
                row = sorted(row, key=lambda cell: cell.column)
                spans = [x._replace(rowspan=x.rowspan - 1, merge='continue') for x in row if x.rowspan > 1]
                if row:
                    ans.append(row)

        # Columns in which no cell starts are removed, as they are not visible in
        # browsers, for example when colspan="100" is used to span all columns
        starts = sorted({cell.column for row in ans for cell in row})
        for row in ans:
            for i, cell in enumerate(row):
                column = bisect_left(starts, cell.column)
                row[i] = cell._replace(column=column, colspan=bisect_left(starts, cell.column + cell.colspan) - column)
        num_columns = len(starts)

        # Every row must have all columns
        for i, row in enumerate(ans):
            column, filled = 0, []
            for cell in [*row, TableCell(None, num_columns, 0)]:
                if cell.column > column:
                    filled.append(TableCell(None, column, cell.column - column))
                if cell.colspan:
                    filled.append(cell)
                column = cell.column + cell.colspan
            ans[i] = filled
        return ans, num_columns


def find_tests() -> unittest.TestSuite:
    import unittest
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull

    def convert(html: str, ext: str = 'html') -> str:
        with TemporaryDirectory() as tdir:
            src, dest = Path(tdir) / f'input.{ext}', Path(tdir) / 'output.rtf'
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

        def test_rtf_tables(self) -> None:
            def rows(table: str, before: str = '', after: str = '') -> list[tuple[list[int], list[str]]]:
                rtf = convert(f'<html><body>{before}<table>{table}</table>{after}</body></html>')
                self.assertEqual(rtf.count('{') - rtf.count(r'\{'), rtf.count('}') - rtf.count(r'\}'))
                ans = []
                for row in re.findall(r'\\trowd(.+?)\\row', rtf, flags=re.DOTALL):
                    definition, _, text = row.partition('\n')
                    text = re.sub(r'\\par ', '|', text)
                    text = re.sub(r'\\(?!cell |tab |clvm)[a-z]+-?\d* ?|(?<!\\)[{}]|\n', '', text).replace(r'\tab ', '>')
                    ans.append(([int(x) * 6 // 9000 for x in re.findall(r'\\cellx(\d+)', definition)], [x.strip() for x in text.split('\\cell ')[:-1]]))
                return ans

            self.assertEqual(rows('<tr><th>a</th><td>b</td></tr><tr><td>c</td><td>d</td></tr>'), [([3, 6], ['a', 'b']), ([3, 6], ['c', 'd'])])
            # paragraphs, line breaks and empty cells
            self.assertEqual(rows('<tr><td><p>a</p><p><b>b</b></p></td><td></td><td>c<div>d</div>e</td></tr>'), [([2, 4, 6], ['a|b', '', 'c|d|e'])])
            # sections, spans and missing cells
            self.assertEqual(
                rows('<tfoot><tr><td>f</td></tr></tfoot><tbody><tr><td rowspan="2">a</td><td colspan="2">b</td></tr><tr><td>c</td><td>d</td></tr></tbody>'),
                [([2, 6], ['a', 'b']), ([2, 4, 6], ['', 'c', 'd']), ([2, 6], ['f', ''])],
            )
            # nested tables
            self.assertEqual(rows('<tr><td>a<table><tr><td>b</td><td>c</td></tr><tr><td>d</td></tr></table></td></tr>'), [([6], ['a|b>c|d'])])
            # the text around a table
            rtf = convert('<html><body><div>one<table><caption>cap</caption><tr><td>a</td></tr></table>two</div><p>three</p></body></html>')
            self.assertEqual(paragraphs(re.sub(r'\\(cell|row|trowd)(?![a-z])', r'\\par', rtf)), ['one', 'cap', 'a', 'two', 'three'])

        def test_rtf_table_spacing(self) -> None:
            def body(html: str) -> str:
                rtf = convert(f'<html><body>{html}</body></html>').rpartition('heading 6;}}')[2]
                return re.sub(r'\s+', ' ', rtf)

            # line breaks, non-breaking spaces and text after a paragraph stay in their cell
            for after in ('<br/>', '&#160;', '<span style="display: none">x</span>y'):
                rtf = body(f'<table><tr><td><p>a</p>{after}</td><td>b</td></tr></table>')
                first, second = rtf.split(r'\intbl ')[1:]
                self.assertRegex(first, r'^a\\par .*(line|\\~|y).*\\cell')
                self.assertRegex(second, r'^b\\cell')
            # and before a table they are not moved into its first cell
            for before in ('<br/>', '<div>&#160;</div>', '<span style="display: none">x</span>y'):
                rtf = body(f'{before}<table><tr><td>a</td></tr></table>')
                self.assertRegex(rtf, r'(line \}|\\~|y) ?\\par \\trowd')
                self.assertIn(r'\intbl a\cell', rtf)

        def test_rtf_table_stray_content(self) -> None:
            rtf = convert(
                '<html xmlns="http://www.w3.org/1999/xhtml"><body><table>one<tbody><tr>two<td>three</td>four</tr><div>five</div></tbody></table></body></html>',
                'xhtml',
            )
            self.assertNotIn(r'\trowd', rtf)
            self.assertEqual(''.join(paragraphs(rtf)), 'onetwothreefourfive')
            # empty elements do not matter
            rtf = convert('<html xmlns="http://www.w3.org/1999/xhtml"><body><table><a id="x"/><tr><td>a</td></tr></table></body></html>', 'xhtml')
            self.assertIn(r'\trowd', rtf)

        def test_rtf_table_decorations(self) -> None:
            rtf = convert(
                '<html><body><table style="text-decoration: underline"><caption>c</caption>'
                '<tr style="text-decoration: line-through"><td>a</td></tr><tr><td>b</td></tr></table></body></html>'
            )
            rtf = re.sub(r'\s+', ' ', rtf)
            self.assertIn(r'{\ul {\qc c}', rtf)
            self.assertIn(r'\intbl {\strike {\ul a\cell }}', rtf)
            self.assertIn(r'\intbl {\ul b\cell }', rtf)

        def test_rtf_table_row_groups(self) -> None:
            rtf = convert(
                '<html><body><table><tbody><tr><td rowspan="0">a</td><td>b</td></tr></tbody><tbody><tr><td>c</td><td>d</td></tr></tbody></table></body></html>'
            )
            self.assertNotIn(r'\clvm', rtf)
            self.assertEqual(rtf.count(r'\cellx9000'), 2)
            self.assertEqual(rtf.count(r'\cellx4500'), 2)

        def test_rtf_table_wide_colspan(self) -> None:
            rtf = convert('<html><body><table><tr><td colspan="100">t</td></tr><tr><td>a</td><td>b</td></tr></table></body></html>')
            self.assertEqual(re.findall(r'\\cellx(\d+)', rtf), ['9000', '4500', '9000'])

    return unittest.defaultTestLoader.loadTestsFromTestCase(RTFOutputTest)
