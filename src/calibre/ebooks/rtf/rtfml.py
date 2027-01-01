# License: GPLv3 Copyright: 2009, John Schember <john@nachtimwald.com>

"""
Transform OEB content into RTF markup
"""

import os
import re
from array import array
from binascii import hexlify
from bisect import bisect_left
from typing import TYPE_CHECKING, NamedTuple
from urllib.parse import quote, unquote, urldefrag, urlparse

from lxml import etree

from calibre.ebooks.metadata import authors_to_string
from calibre.ebooks.metadata.rtf import txt2rtf
from calibre.ebooks.oeb.base import XHTML, XHTML_NS, barename, namespace, urlnormalize
from calibre.ebooks.oeb.lists import LIST_FORMATS, LIST_TAGS, MAX_LIST_NUMBER, OpenList, bullet_marker, number_marker
from calibre.utils.img import save_cover_data_to
from calibre.utils.imghdr import identify

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterable, Iterator
    from optparse import Values

    from lxml.etree import _Element

    from calibre.ebooks.oeb.base import Manifest, OEBBook
    from calibre.ebooks.oeb.stylizer import Style, Stylizer
    from calibre.utils.logging import Log

TAGS = {
    'b': '\\b',
    'del': '\\deleted',
    'h1': '\\s1 \\sb240\\sa120 \\afs32',
    'h2': '\\s2 \\sb240\\sa120 \\afs28',
    'h3': '\\s3 \\sb240\\sa120 \\afs28',
    'h4': '\\s4 \\sb240\\sa120 \\afs23',
    'h5': '\\s5 \\sb240\\sa120 \\afs23',
    'h6': '\\s6 \\sb240\\sa120 \\afs21',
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

BULLET_FORMAT = 23
MAX_LIST_LEVELS = 9
# The largest number of \ls values Word supports, it cannot open files that have more
MAX_LISTS = 1999
# In twips
LIST_INDENT = 720
LIST_MARKER_WIDTH = 360

LINK_SCHEMES = {'http', 'https', 'ftp', 'mailto'}
# Marks the end of a link or bookmark, so that they are not changed when a cell
# is ended after them, removed from the output
GROUP_END = '\x01'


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


class ListDefinition(NamedTuple):
    number_format: int
    start: int = 1
    bullet: str = ''

    def as_rtf(self, num: int) -> str:
        levels = ''
        for level in range(MAX_LIST_LEVELS):
            if self.number_format == BULLET_FORMAT:
                # Word does not skip the fallback characters of \u here and
                # misreads escaped braces, so all characters are written as \u
                # with no fallback. The length is in UTF-16 code units.
                units = array('h', self.bullet.encode('utf-16-le'))
                chars = ''.join(f'\\u{x} ' for x in units)
                text = f"{{\\leveltext\\'{len(units):02x}\\uc0{chars};}}{{\\levelnumbers;}}"
            else:
                text = f"{{\\leveltext\\'02\\'0{level}.;}}{{\\levelnumbers\\'01;}}"
            levels += (
                f'{{\\listlevel\\levelnfc{self.number_format}\\leveljc0\\levelfollow0\\levelstartat{self.start}'
                f'\\levelspace0\\levelindent0{text}{list_indent(level + 1, True)}}}\n'
            )
        return f'{{\\list\\listtemplateid{num}\\listhybrid\n{levels}{{\\listname ;}}\\listid{num}}}\n'


class ListOverride(NamedTuple):
    # What paragraphs refer to with \ls
    list_id: int
    level: int = 0
    # The number to restart the list at, if any
    restart: int | None = None

    def as_rtf(self, num: int) -> str:
        levels = ''
        if self.restart is not None:
            # The levels before the one being restarted are not changed
            levels = '{\\lfolevel}' * self.level + f'{{\\lfolevel\\listoverridestartat\\levelstartat{self.restart}}}'
        count = 0 if self.restart is None else self.level + 1
        return f'{{\\listoverride\\listid{self.list_id}\\listoverridecount{count}{levels}\\ls{num}}}\n'


class RTFList(OpenList):
    def __init__(self, elem: _Element, stylizer: Stylizer) -> None:
        super().__init__(elem, stylizer)
        # The RTF list used for the previous item, its \ls value and the number
        # that the next item in it will have
        self.definition: ListDefinition | None = None
        self.list_id = 0
        self.ls = 0
        self.next_number = 0


def list_indent(level: int, has_marker: bool = False) -> str:
    left = LIST_INDENT * min(level, MAX_LIST_LEVELS)
    return f'\\fi{-LIST_MARKER_WIDTH if has_marker else 0}\\li{left}\\lin{left}'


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
        # The field instruction for the link being converted, if any
        self.link = ''
        # True if converting the contents of a field, that is, a link
        self.in_field = False
        # Maps the targets of internal links, (href, id) or (href, '') for the
        # start of a file, to the names of their bookmarks
        self.link_targets: dict[tuple[str, str], str] = {}
        # The names of the bookmarks to be output before the next content
        self.pending_bookmarks: list[str] = []
        self.used_bookmarks: set[str] = set()
        # The lists that contain the current element, innermost last
        self.open_lists: list[RTFList] = []
        # True if nothing has been output after the marker of a list item
        self.marker_pending = False
        # All lists in the document, a list can be used more than once if it has
        # bullets. The \listid of a list is its position, starting at one.
        self.list_definitions: list[ListDefinition] = []
        # The \ls value of an override is its position, starting at one
        self.list_overrides: list[ListOverride] = []
        # Track paragraph changes across nested blocks and their formatting groups.
        self.paragraph_count = 0

    def note_content(self, text: str) -> None:
        if text.strip():
            self.para_has_content = True
            self.nested_break_pending = self.marker_pending = False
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
        return self.end_marker_paragraph() + self.nested_block_break()

    def end_marker_paragraph(self) -> str:
        # An item with only a marker is a paragraph as well
        if not self.marker_pending:
            return ''
        self.marker_pending = False
        self.para_has_content = True
        return self.nested_block_break()

    def paragraph_format(self, tag_stack: list[str], extra: str = '') -> str:
        # Start a paragraph that is not a list item, unless that is added by extra
        self.paragraph_count += 1
        ans = '\\pard' + ('\\intbl' if self.in_table_cell else '\\hyphpar')
        if extra or self.open_lists:
            ans += extra or list_indent(len(self.open_lists))
        return ans + ''.join(x for x in tag_stack if x in {'\\qc', '\\ql', '\\qr'}) + ' '

    def add_list_override(self, override: ListOverride) -> int:
        """The \\ls value for override, zero if there are too many lists"""
        if len(self.list_overrides) >= MAX_LISTS:
            return 0
        self.list_overrides.append(override)
        return len(self.list_overrides)

    def add_list(self, definition: ListDefinition) -> tuple[int, int]:
        """The \\listid and \\ls values for a new list, zeros if there are too many lists"""
        list_id = len(self.list_definitions) + 1
        ls = self.add_list_override(ListOverride(list_id))
        if not ls:
            return 0, 0
        self.list_definitions.append(definition)
        return list_id, ls

    def bullet_list(self, current: RTFList, definition: ListDefinition) -> int:
        if definition != current.definition:
            current.definition = definition
            if definition in self.list_definitions:
                list_id = self.list_definitions.index(definition) + 1
                current.ls = next(i for i, x in enumerate(self.list_overrides, 1) if x.list_id == list_id)
            else:
                current.list_id, current.ls = self.add_list(definition)
        return current.ls

    def numbered_list(self, current: RTFList, number_format: int, number: int) -> int:
        level = min(len(self.open_lists), MAX_LIST_LEVELS) - 1
        if current.definition is None or current.definition.number_format != number_format:
            current.definition = ListDefinition(number_format, number)
            current.list_id, current.ls = self.add_list(current.definition)
        elif current.next_number != number:
            # Restart the numbering of the same list
            current.ls = self.add_list_override(ListOverride(current.list_id, level, number))
        current.next_number = number + 1
        if not current.ls:
            # Nothing was added, the next item cannot continue the numbering
            current.definition = None
        return current.ls

    def start_list_item(self, item: _Element, style: Style, tag_stack: list[str]) -> str:
        ans = self.end_marker_paragraph()
        if style['display'] != 'list-item':
            return ans + self.paragraph_format(tag_stack)
        current = self.open_lists[-1]
        number = current.number_item(item)
        name = str(style['list-style-type'])
        bullet = bullet_marker(name)
        if bullet == '':
            return ans + self.paragraph_format(tag_stack)
        if bullet:
            marker = bullet
            ls = self.bullet_list(current, ListDefinition(BULLET_FORMAT, bullet=marker))
        else:
            number_format = LIST_FORMATS.get(name.lower(), LIST_FORMATS['decimal'])[0]
            # There are no negative numbers in RTF lists
            number = min(max(0, number), MAX_LIST_NUMBER)
            marker = number_marker(name, number)
            ls = self.numbered_list(current, number_format, number)
        self.marker_pending = True
        level = len(self.open_lists)
        extra = list_indent(level, True)
        if ls:
            extra = f'\\ls{ls}\\ilvl{min(level, MAX_LIST_LEVELS) - 1}{extra}'
            # The text of the marker is used only by programs that do not support lists
            marker_text = f'{{\\listtext {txt2rtf(marker)}\\tab }}'
        else:
            # There are too many lists, so the marker is written as normal text
            marker_text = f'{txt2rtf(marker)}\\tab '
        return ans + self.paragraph_format(tag_stack, extra) + marker_text

    def list_tables(self) -> str:
        if not self.list_definitions:
            return ''
        lists = ''.join(x.as_rtf(i) for i, x in enumerate(self.list_definitions, 1))
        overrides = ''.join(x.as_rtf(i) for i, x in enumerate(self.list_overrides, 1))
        return f'{{\\*\\listtable\n{lists}}}\n{{\\*\\listoverridetable\n{overrides}}}\n'

    def dump_string(self, text: str) -> str:
        # Spaces at the start of a paragraph are not displayed, and those before
        # a table can be read as the start of a paragraph
        if not (text.strip(' \t\r\n') or self.para_has_content or self.para_has_spacing):
            return ''
        self.note_content(text)
        ans = txt2rtf(text)
        if not text.strip():
            return ans
        return self.take_bookmarks() + self.link_content(ans)

    def link_content(self, content: str) -> str:
        # Links cannot be nested
        if not self.link or self.in_field:
            return content
        return f'{{\\field{{\\*\\fldinst {{{self.link}}}}}{{\\fldrslt {{\\ul\\cf1\n{content}}}}}}}{GROUP_END}'

    def anchors(self, elem: _Element) -> Iterator[str]:
        for attr in ('id', 'name'):
            if (attr == 'id' or elem.tag == f'{{{XHTML_NS}}}a') and (val := elem.get(attr)):
                yield val

    def link_target(self, href: str) -> tuple[str, str] | None:
        """The file and anchor href links to, None if it is not a link to a file in the book"""
        try:
            if urlparse(href).scheme:
                return None
            href, frag = urldefrag(urlnormalize(self.currently_dumping_item.abshref(href)))
        except ValueError:
            return None
        return href, unquote(frag)

    def collect_link_targets(self, items: Iterable[Manifest.Item]) -> None:
        links: dict[tuple[str, str], None] = {}
        anchors: dict[str, set[str]] = {}
        for item in items:
            root = item.data
            assert isinstance(root, etree._Element)  # these are parsed (X)HTML documents
            self.currently_dumping_item = item
            anchors[item.href] = {x for elem in root.iter(etree.Element) for x in self.anchors(elem)}
            for a in root.iter(XHTML('a')):
                href = a.get('href')
                if href and (target := self.link_target(href)):
                    links[target] = None
        for i, (href, anchor) in enumerate(links):
            if href in anchors:
                if anchor in anchors[href]:
                    self.link_targets[href, anchor] = f'link{i}'
                else:
                    # Link to the start of the file if the anchor does not exist
                    self.link_targets.setdefault((href, ''), f'link{i}')
                    self.link_targets[href, anchor] = self.link_targets[href, '']

    def link_instruction(self, href: str) -> str:
        if target := self.link_target(href):
            name = self.link_targets.get(target)
            return f'HYPERLINK \\\\l "{name}"' if name else ''
        if href.strip().partition(':')[0].lower() in LINK_SCHEMES:
            # Quotes and backslashes are special in fields
            url = re.sub(r'[^!#-;=?-\[\]_a-z~]', lambda m: quote(m.group()), href.strip())
            return f'HYPERLINK "{url}"'
        return ''

    def add_bookmarks(self, *elems: _Element) -> None:
        href = self.currently_dumping_item.href
        for elem in elems:
            for anchor in self.anchors(elem):
                self.add_bookmark(href, anchor)

    def add_bookmark(self, href: str, anchor: str) -> None:
        if (name := self.link_targets.get((href, anchor))) and name not in self.used_bookmarks:
            self.used_bookmarks.add(name)
            self.pending_bookmarks.append(name)

    def take_bookmarks(self) -> str:
        ans = ''.join(f'{{\\*\\bkmkstart {x}}}{{\\*\\bkmkend {x}}}{GROUP_END}' for x in self.pending_bookmarks)
        self.pending_bookmarks.clear()
        return ans

    def add_table_bookmarks(self, table: _Element, rows: list[list[TableCell]]) -> None:
        # Elements of a table that are not passed to dump_text(), such as hidden
        # rows, are bookmarked at the start of the table
        dumped = {cell.elem for row in rows for cell in row if cell.elem is not None}
        dumped.update(table.iterchildren('{*}caption'))
        # The rows and row groups of the cells are bookmarked at their first cell
        containers = {x for elem in dumped for x in elem.iterancestors() if x is not table}
        stack = [table]
        while stack:
            elem = stack.pop()
            if elem not in dumped:
                if elem not in containers:
                    self.add_bookmarks(elem)
                stack.extend(reversed(tuple(elem.iterchildren(etree.Element))))

    def dump_body(self, body: _Element, stylizer: Stylizer) -> str:
        href = self.currently_dumping_item.href
        self.add_bookmark(href, '')
        text = self.dump_text(body, stylizer)
        # The targets that have no content after them
        for item_href, anchor in self.link_targets:
            if item_href == href:
                self.add_bookmark(href, anchor)
        return text + self.take_bookmarks()

    def has_blocks(self, elem: _Element, stylizer: Stylizer, tag_stack: list[str]) -> bool:
        for child in elem.iterdescendants(etree.Element):
            assert isinstance(child.tag, str)
            if namespace(child.tag) == XHTML_NS:
                tag = barename(child.tag)
                if tag in {'table', 'td', 'th', *BLOCK_TAGS, *TABLE_BLOCK_TAGS} or stylizer.style(child)['display'] in BLOCK_STYLES:
                    return True
                # Images outside a block are put in a paragraph
                if tag == 'img' and 'block' not in tag_stack:
                    return True
        return False

    def extract_content(self, oeb_book: OEBBook, opts: Values) -> str:
        self.log.info('Converting XHTML to RTF markup...')
        self.oeb_book = oeb_book
        self.opts = opts
        return self.mlize_spine()

    def mlize_spine(self) -> str:
        from calibre.ebooks.oeb.stylizer import Stylizer
        from calibre.utils.xml_parse import safe_xml_fromstring

        output = ''
        titlepage = None
        if 'titlepage' in self.oeb_book.guide:
            titlepage = self.oeb_book.manifest.hrefs[self.oeb_book.guide['titlepage'].href]
            if titlepage.spine_position is not None:
                titlepage = None
        self.collect_link_targets((*((titlepage,) if titlepage else ()), *self.oeb_book.spine))
        if titlepage is not None:
            root = titlepage.data
            assert isinstance(root, etree._Element)  # the titlepage is an (X)HTML document
            stylizer = Stylizer(root, titlepage.href, self.oeb_book, self.opts, self.opts.output_profile)
            self.currently_dumping_item = titlepage
            body = root.find(XHTML('body'))
            assert body is not None
            output += self.dump_body(body, stylizer)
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
            output += self.dump_body(body, stylizer)
            output += r'{\page }'
        output = self.header() + self.list_tables() + output + self.footer()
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
            '{\\colortbl;\\red0\\green0\\blue255;}\n'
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
        text = text.replace(GROUP_END, '')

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
        if tag_stack is None:
            tag_stack = []
        if not isinstance(elem.tag, str) or namespace(elem.tag) != XHTML_NS:
            self.add_bookmarks(*elem.iter(etree.Element))
            p = elem.getparent()
            if p is not None and isinstance(p.tag, str) and namespace(p.tag) == XHTML_NS and elem.tail:
                return self.dump_string(elem.tail)
            return ''

        text = ''
        style = stylizer.style(elem)

        if style['display'] in ('none', 'oeb-page-head', 'oeb-page-foot') or style['visibility'] == 'hidden':
            # Links to hidden content go to the content that follows it
            self.add_bookmarks(*elem.iter(etree.Element))
            if hasattr(elem, 'tail') and elem.tail:
                return self.dump_string(elem.tail)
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
        # A line break already emits its own RTF control, even when styled as a block.
        if tag not in SINGLE_TAGS and (tag in BLOCK_TAGS or tag in TABLE_BLOCK_TAGS or style['display'] in BLOCK_STYLES):
            if 'block' in tag_stack:
                is_nested_block = True
                text += self.nested_block_break()
            else:
                tag_count += 1
                tag_stack.append('block')
                self.para_has_content = self.nested_break_pending = self.para_has_spacing = False
        is_list = tag in LIST_TAGS
        if is_list:
            self.open_lists.append(RTFList(elem, stylizer))
        is_list_item = tag == 'li' and bool(self.open_lists)
        if is_list_item:
            text += self.start_list_item(elem, style, tag_stack)
        elif self.open_lists and self.nested_break_pending and not self.marker_pending:
            text += self.paragraph_format(tag_stack)

        # Bookmarks are written before the next content, as LibreOffice ignores
        # them at the end of a paragraph that has links
        self.add_bookmarks(elem)
        outer_link = self.link
        if tag == 'a' and (href := elem.get('href')):
            self.link = self.link_instruction(href)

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
                image = self.take_bookmarks() + self.link_content(f' SPECIAL_IMAGE-{src}-REPLACE_ME ')
                text += f'{block_start}{image}{block_end}'
                self.note_content(src)

        single_tag = SINGLE_TAGS.get(tag)
        if single_tag:
            text += single_tag
            self.para_has_spacing = True

        rtf_tag = TAGS.get(tag)
        if rtf_tag and rtf_tag not in tag_stack and not ((self.in_table_cell or self.open_lists) and rtf_tag == '\t'):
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

        # A link that contains block elements is converted to separate links for
        # the content of each of them
        is_field = bool(self.link) and not self.in_field and not self.has_blocks(elem, stylizer, tag_stack)
        if is_field:
            # Put the bookmarks before the link and not in it
            self.add_bookmarks(*elem.iterdescendants(etree.Element))
            bookmarks = self.pending_bookmarks
            self.pending_bookmarks = []
            self.in_field = True

        # Process tags that contain text.
        paragraph_count = self.paragraph_count
        content = self.dump_string(elem.text) if elem.text else ''
        for item in elem:
            content += self.dump_text(item, stylizer, tag_stack)

        if is_field:
            self.in_field = False
            if content.strip():
                self.pending_bookmarks, bookmarks = bookmarks, []
                content = self.take_bookmarks() + self.link_content(content)
            # A bookmark with nothing after it would prevent the removal of a
            # paragraph break at the end of a table cell
            self.pending_bookmarks += bookmarks
        text += content

        for i in range(tag_count):
            end_tag = tag_stack.pop()
            if end_tag != 'block':
                if self.in_table_cell or self.open_lists:
                    # The last paragraph of a cell is ended by the cell itself and
                    # an item can have more paragraphs after this one
                    text += (self.nested_block_break() if tag in BLOCK_TAGS else '') + '}'
                elif tag in BLOCK_TAGS:
                    # A child block or another style group may already have
                    # ended this paragraph. Siblings get their own count.
                    ended = self.nested_break_pending or self.paragraph_count != paragraph_count
                    if not ended or self.para_has_content or self.para_has_spacing:
                        text += r'\par'
                        self.paragraph_count += 1
                    text += r'\pard\plain\hyphpar}'
                    self.para_has_content = self.para_has_spacing = False
                else:
                    text += '}'

        if is_list_item:
            text += self.end_marker_paragraph()
        if is_nested_block or is_list:
            text += self.nested_block_break()
        if is_list:
            self.open_lists.pop()
        new_paragraph = self.nested_break_pending or self.paragraph_count != paragraph_count
        if not self.marker_pending and (is_list or (self.open_lists and new_paragraph)):
            # Closing the groups above restored the format of the paragraph before
            # them, but only the first paragraph of an item has a marker. If nothing
            # has been output after a marker, its paragraph must not be changed.
            text += self.paragraph_format(tag_stack)

        self.link = outer_link
        return text + self.dump_tail(elem, tag_stack)

    def dump_tail(self, elem: _Element, tag_stack: list[str]) -> str:
        if not elem.tail:
            return ''
        if 'block' in tag_stack:
            return self.dump_string(elem.tail)
        return rf'{{\par\pard\hyphpar {self.dump_string(elem.tail)}}}'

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
        self.add_table_bookmarks(table, rows)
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
        text += self.paragraph_format(tag_stack)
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
        open_lists, self.open_lists = self.open_lists, []
        self.add_bookmarks(*cell.elem.iterancestors('{*}tr', '{*}thead', '{*}tbody', '{*}tfoot'))
        tags = self.table_decorations(cell.elem.getparent(), table, stylizer)
        text = self.dump_text(cell.elem, stylizer, ['block', *tags])
        if not (self.para_has_content or self.nested_break_pending):
            text += self.take_bookmarks()
        self.in_table_cell = False
        self.open_lists = open_lists

        # The cell must end inside the groups of its last paragraph, as the
        # formatting of that paragraph is lost when they are closed. A paragraph
        # break with nothing after it is replaced, to avoid an empty paragraph.
        def end_cell(m: re.Match) -> str:
            return f'{m[1]}\\cell ' + re.sub(r'\\pard\S* ', '', m[2])

        text = re.sub(r'(?<!\\)((?:\\\\)*)(?:\\par )?((?:\}|\s|\\pard\\intbl\S* )*)$', end_cell, text, count=1)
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
    from unittest.mock import patch

    from calibre.ebooks.conversion.plumber import Plumber
    from calibre.utils.logging import DevNull

    def convert(html: str, ext: str = 'html') -> str:
        with TemporaryDirectory() as tdir:
            src, dest = Path(tdir) / f'input.{ext}', Path(tdir) / 'output.rtf'
            src.write_text(html, encoding='utf-8')
            Plumber(str(src), str(dest), DevNull()).run()
            return dest.read_text(encoding='ascii')

    def body_of(rtf: str) -> str:
        ans = rtf.rpartition('heading 6;}}')[2]
        return ans.partition('\\listoverridetable')[2].partition('\n}\n')[2] or ans

    def paragraphs(rtf: str) -> list[str]:
        body = re.sub(r'\{\\listtext .+?\}', '', body_of(rtf))
        body = re.sub(r'\\[a-z]+-?\d* ?|[{}\t]', lambda m: '\n' if m.group().startswith('\\par') else '', body)
        return [x.strip() for x in body.splitlines() if x.strip()]

    class RTFOutputTest(unittest.TestCase):
        def test_rtf_styled_paragraph_breaks(self) -> None:
            body = (
                '<p style="text-align: center">First</p>'
                '<p style="font-weight: bold; font-style: italic">Second</p>'
                '<div style="text-align: right"><p>Third</p></div><p>Last</p>'
            )
            rtf = body_of(convert(f'<html><body>{body}</body></html>'))
            for start, end in (('First', 'Second'), ('Second', 'Third'), ('Third', 'Last')):
                between = rtf.split(start, 1)[1].split(end, 1)[0]
                self.assertEqual(len(re.findall(r'\\par(?![a-z])', between)), 1, between)

        def test_rtf_heading_spacing(self) -> None:
            # Readers do not apply the spacing of the heading styles, so it has
            # to be present on the heading paragraphs, and only on them
            rtf = body_of(convert('<html><body><p>First</p><h2>Heading</h2><p>Last</p></body></html>'))
            before, after = rtf.split('Heading')
            self.assertIn(r'\sb240\sa120', before.split('First')[1])
            end_of_heading, following = after.split(r'\pard', 1)
            self.assertRegex(end_of_heading, r'\\par(?![a-z])')
            self.assertNotIn(r'\sb240', following)

        def test_rtf_hidden_nested_block(self) -> None:
            body = '<div style="text-align:center">First<div><span style="display:none">Hidden</span></div></div><p>Last</p>'
            rtf = body_of(convert(f'<html><body>{body}</body></html>'))
            self.assertNotIn('Hidden', rtf)
            self.assertEqual(len(re.findall(r'\\par(?![a-z])', rtf.split('First')[1].split('Last')[0])), 1)

        def test_rtf_explicit_spacing(self) -> None:
            for spacer in ('<p></p>', '<p> </p>', '<p>&#160;</p>', '<div style="height:1em;text-align:center"> </div>'):
                with self.subTest(spacer=spacer):
                    rtf = body_of(convert(f'<html><body><p>First<br/>Second</p>{spacer}<p>Last</p></body></html>'))
                    before, after = rtf.split('Second')
                    self.assertIn(r'\line ', before)
                    self.assertNotRegex(before, r'\\par(?![a-z])')
                    self.assertEqual(len(re.findall(r'\\par(?![a-z])', after.split('Last')[0])), 2)

        def test_rtf_nested_blocks(self) -> None:
            html = '<html><body><ul><li>foo<ul><li>bar</li></ul></li><li>baz</li></ul><ul><li><p>a</p><ul><li><p>b</p></li></ul></li></ul></body></html>'
            rtf = convert(html)
            self.assertEqual(paragraphs(rtf), ['foo', 'bar', 'baz', 'a', 'b'])
            # no empty paragraphs
            self.assertIsNone(re.search(r'\\par(?![a-z])\s*\\par(?![a-z])', rtf))

        def test_rtf_lists(self) -> None:
            def items(html: str) -> list[str]:
                # The marker, level and text of all paragraphs
                rtf = convert(f'<html><body>{html}</body></html>')
                self.assertEqual(rtf.count('{') - rtf.count(r'\{'), rtf.count('}') - rtf.count(r'\}'))
                lists = re.findall(r'\\levelnfc(\d+)\\leveljc0\\levelfollow0\\levelstartat(\d+)', rtf)[::MAX_LIST_LEVELS]
                overrides = {
                    int(ls): (int(list_id) - 1, restart)
                    for list_id, restart, ls in re.findall(
                        r'\\listoverride\\listid(\d+)\\listoverridecount\d(?:\{\\lfolevel\})*(?:\{\\lfolevel\\listoverridestartat\\levelstartat(\d+)\})?\\ls(\d+)',
                        rtf,
                    )
                }
                numbers = [int(start) for _, start in lists]
                used: set[int] = set()
                ans, current, fmt = [], '', ''
                for m in re.finditer(r'\\pard(\S*)|\\(par|cell)(?![a-z]) ?|\{\\listtext (.+?)\\tab \}|\\[a-z]+-?\d* ?|[^\\{}]+', body_of(rtf)):
                    if m.group().startswith('\\pard'):
                        fmt = m[1]
                    elif m[3]:
                        in_list = re.search(r'\\ls(\d+)\\ilvl(\d+)', fmt)
                        assert in_list is not None, fmt
                        ls, level = map(int, in_list.groups())
                        list_num, restart = overrides[ls]
                        if restart and ls not in used:
                            numbers[list_num] = int(restart)
                        used.add(ls)
                        marker = '*' if lists[list_num][0] == '23' else m[3]
                        if marker[:-1].isdigit():
                            self.assertEqual(int(marker[:-1]), numbers[list_num])
                        numbers[list_num] += 1
                        current += f'{level}{marker} '
                    elif m[2]:
                        # Only paragraphs with a marker are in a list
                        self.assertEqual(r'\ls' in fmt, bool(re.match(r'\d\S+ ', current.lstrip())), current)
                        ans.append(current.strip())
                        current = ''
                    elif not m.group().startswith('\\'):
                        current += m.group().replace('\n', '')
                return ans + [current.strip()] if current.strip() else ans

            self.assertEqual(items('<p>a</p><ul><li>b</li><li><p>c</p></li></ul><p>d</p>'), ['a', '0* b', '0* c', 'd'])
            self.assertEqual(items('<ol><li>a</li><li>b</li></ol><ol><li>c</li></ol>e'), ['01. a', '02. b', '01. c', 'e'])
            # items with several blocks and nested lists
            self.assertEqual(
                items('<ol><li><p>a</p><p>b</p></li><li><h3>c</h3>d<ul><li>e</li></ul>f</li><li><b>g<ol><li>h</li></ol></b>i</li></ol>j'),
                ['01. a', 'b', '02. c', 'd', '1* e', 'f', '03. g', '11. h', 'i', 'j'],
            )
            # lists with no visible items do not remove the marker of their item
            self.assertEqual(items('<ol><li><ul></ul>a</li><li><ul><li style="display: none">b</li></ul>c</li></ol>'), ['01. a', '02. c'])
            # empty items
            self.assertEqual(items('<ol><li></li><li><ol><li>a</li></ol></li><li>b</li></ol>'), ['01.', '02.', '11. a', '03. b'])
            # numbering
            self.assertEqual(items('<ol start="3"><li>a</li><li value="7">b</li><li>c</li></ol>'), ['03. a', '07. b', '08. c'])
            self.assertEqual(items('<ol reversed><li>a</li><li>b</li></ol>'), ['02. a', '01. b'])
            self.assertEqual(items('<ol type="a" start="26"><li>a</li><li>b</li></ol><ol type="I" start="4"><li>c</li></ol>'), ['0z. a', '0aa. b', '0IV. c'])
            self.assertEqual(
                items('<ol><li>a</li><li style="display: none">b</li><li style="list-style-type: none">c</li><li>d</li></ol>'), ['01. a', 'c', '03. d']
            )
            self.assertEqual(items('<ol start="-2"><li>a</li></ol><ol type="a" start="1000000000000"><li>b</li></ol>'), ['00. a', f'0{"v" * 1154}. b'])
            self.assertEqual(
                items('<ol reversed><li>a</li><li style="display: none">b</li><li style="display: block">c</li><li>d</li></ol>'), ['02. a', 'c', '01. d']
            )
            # restarts do not add new lists
            rtf = convert('<html><body><ol reversed><li>a</li><li>b</li><li value="9">c</li></ol></body></html>')
            self.assertEqual((rtf.count(r'\listtemplateid'), rtf.count(r'\listoverride\listid')), (1, 3))
            # Word cannot open files with too many lists, the markers of the rest are text
            with patch(f'{__name__}.MAX_LISTS', 2):
                rtf = convert(f'<html><body>{"<ol><li>a</li></ol>" * 3}<ul><li>b</li></ul></body></html>')
            self.assertEqual(rtf.count(r'\listoverride\listid'), 2)
            self.assertEqual(paragraphs(rtf), ['a', 'a', '1.a', '?b'])
            # custom markers
            rtf = convert(
                "<html><body><ul style='list-style-type: \"-; \"'><li>a</li></ul><ul style='list-style-type: \"\\2013\"'><li>b</li></ul>"
                "<ul style='list-style-type: \"\"'><li>c</li></ul></body></html>"
            )
            self.assertEqual(re.findall(r'\{\\listtext (.+?)\\tab \}', rtf), ['-;', '\\u8211?'])
            self.assertIn("\\leveltext\\'02\\uc0\\u45 \\u59 ;", rtf)
            # tables
            self.assertEqual(items('<table><tr><td><ul><li>a</li><li>b</li></ul></td><td>c</td></tr></table><p>d</p>'), ['0* a', '0* b', 'c', 'd'])
            self.assertEqual(items('<ol><li>a<table><tr><td>b</td></tr></table>c</li><li>d</li></ol>'), ['01. a', 'b', 'c', '02. d'])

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

        def test_rtf_space_before_tables(self) -> None:
            table = '<table><tr><td>a</td></tr></table>'
            rtf = convert(f'<html><body><h2>b</h2>\n{table}\n<div>\n{table}</div> <p> <b>c</b> <i>d</i></p></body></html>')
            self.assertIsNone(re.search(r'\} \s*\\trowd', rtf))
            self.assertEqual(rtf.count(r'\trowd'), 2)
            # other spaces are kept
            self.assertRegex(rtf, r'c\}\s* \{\\i')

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

        def test_rtf_links(self) -> None:
            def body(html: str) -> str:
                rtf = convert(f'<html><body>{html}</body></html>')
                self.assertEqual(rtf.count('{') - rtf.count(r'\{'), rtf.count('}') - rtf.count(r'\}'))
                self.assertNotIn(GROUP_END, rtf)
                rtf = body_of(rtf).replace('\n', ' ')
                return re.sub(r'\{\\field\{\\\*\\fldinst \{HYPERLINK (.+?)\}\}\{\\fldrslt \{\\ul\\cf1 (.*?)\}\}\}(?!\})', r'<\1|\2>', rtf)

            url = '"http://x.com/"'
            # external links
            self.assertIn(f'a <{url}|b {{\\i c}}> d', body('<p>a <a href="http://x.com/">b <i>c</i></a> d</p>'))
            self.assertIn('<"http://x.com/?a=%22&b=%5C%7B#%C3%A9"|b>', body('<p><a href="http://x.com/?a=%22&amp;b=\\{#é">b</a></p>'))
            self.assertIn('<"mailto:a@b.com"|b>', body('<p><a href="mailto:a@b.com">b</a></p>'))
            for html in ('<a href="javascript:x()">b</a>', '<a href="missing.html">b</a>', '<a>b</a>', '<a href="http://x.com"></a>b'):
                self.assertNotIn('<', body(f'<p>{html}</p>'))
            # links around blocks and images
            text = body('<div><a href="http://x.com/">a<p>b</p><div>c <b>d</b></div>e</a>f</div>')
            for x in ('a', 'b', 'c {\\b d}', 'e'):
                self.assertIn(f'<{url}|{x}>', text)
            self.assertEqual(text.count('<'), 4)
            # a cell is not ended inside a link
            self.assertIn(f'<{url}|a>\\cell', body('<table><tr><td><a href="http://x.com/">a</a></td></tr></table>'))

        def test_rtf_internal_links(self) -> None:
            def body(html: str) -> str:
                rtf = convert(f'<html><body>{html}</body></html>').rpartition('heading 6;}}')[2].replace('\n', '')
                rtf = re.sub(r'\{\\\*\\bkmkstart (\w+)\}\{\\\*\\bkmkend \1\}', r'[\1]', rtf)
                links = re.findall(r'HYPERLINK \\\\l "(\w+)"', rtf)
                self.assertEqual(sorted(set(links)), sorted(re.findall(r'\[(\w+)\]', rtf)))
                for i, x in enumerate(dict.fromkeys(links)):
                    rtf = rtf.replace(f'[{x}]', f'[{i}]')
                return rtf

            # the anchors can be on any element, empty or not output
            text = body(
                '<p><a href="#a">1</a><a href="#b">2</a><a href="#c">3</a><a href="#d">4</a><a href="#e">5</a><a href="#f">6</a></p>'
                '<h2 id="a">A</h2><p>x<a name="b"></a>B</p><p id="c"></p><p>C</p><table><tr id="d"><td>D</td></tr></table>'
                '<p>y <a id="e" href="http://x.com">E</a></p><p id="f" style="display: none">z</p>'
            )
            self.assertIn('[0]A', text)
            self.assertIn('x[1]B', text)
            self.assertIn('[2]C', text)
            self.assertIn('[3]D', text)
            # an empty cell
            self.assertIn(r'[0]\cell', body('<table><tr><td id="a"></td><td><a href="#a">b</a></td></tr></table>'))
            self.assertIn('y [4]{\\field', text)
            self.assertIn('[5]', text)
            # hidden and SVG anchors go to the content that follows them
            for anchor in (
                '<span id="t" style="display: none"></span>',
                '<div style="visibility: hidden"><span id="t">h</span></div>',
                '<svg xmlns="http://www.w3.org/2000/svg" id="t"/>',
            ):
                self.assertIn('[0]B', body(f'<p><a href="#t">a</a></p>{anchor}<p>B</p><p>C</p>'))
            # and those in parts of tables that are not output to the table
            for anchor in ('<col id="t"/>', '<tr id="t"></tr>', '<tr style="display: none"><td id="t">h</td></tr>'):
                self.assertRegex(body(f'<p><a href="#t">a</a></p><table>{anchor}<tr><td>B</td></tr></table><p>C</p>'), r'\[0\]B')
            # an empty link does not add a paragraph to a cell
            text = body('<table><tr><td><p>a</p><a id="t" href="http://x.com/"><span></span></a></td><td><a href="#t">b</a></td></tr></table>')
            self.assertIn(r'a\cell', text)
            self.assertIn(r'\intbl [0]{\field', text)
            # an anchor at the end of a paragraph goes to the content that follows it
            self.assertIn('[0]B', body('<p><a href="#t">a</a><span id="t"></span></p><p>B</p>'))
            # missing anchors
            self.assertRegex(body('<p>a <a href="#missing">b</a></p>'), r'\[0\]a ')

    return unittest.defaultTestLoader.loadTestsFromTestCase(RTFOutputTest)
