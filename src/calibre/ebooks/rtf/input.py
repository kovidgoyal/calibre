#!/usr/bin/env python
# License: GPLv3 Copyright: 2008, Kovid Goyal <kovid at kovidgoyal.net>

"""
Convert the XML produced from an RTF file by rtf2xml to HTML.
"""

from typing import TYPE_CHECKING

from lxml import etree

from calibre.ebooks.oeb.base import XHTML_NS
from calibre.utils.xml_parse import append_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from lxml.etree import _Element

RTF_NS = 'http://rtf2xml.sourceforge.net/'
NAMESPACES = {'rtf': RTF_NS}
PREFIX = f'{{{RTF_NS}}}'
XML_WHITESPACE = ' \t\r\n'

# Elements that are replaced by their content
TRANSPARENT_TAGS = frozenset({'doc', 'preamble', 'style-group', 'field-block'})
IGNORED_TAGS = frozenset({
    'doc-information', 'footnote', 'rtf-definition', 'font-table', 'color-table', 'style-table',
    'page-definition', 'list-table', 'override-table', 'override-list', 'list-text',
    'operator', 'editing-time', 'number-of-pages', 'number-of-words', 'number-of-characters',
})  # fmt: skip
# Elements that become an HTML element with the same content
SIMPLE_TAGS = {'section': 'div', 'row': 'tr'}
LIST_TAGS = {'unordered': ('ul', frozenset({'style'})), 'ordered': ('ol', frozenset({'style', 'start', 'reversed'}))}
HEADINGS = frozenset(f'heading {i}' for i in range(1, 10))

CSS = '''\
span.italic{font-style:italic}
span.no-italic{font-style:normal}
span.bold{font-weight:bold}
span.no-bold{font-weight:normal}
span.underline{text-decoration:underline}
span.no-underline{text-decoration:none}
span.italic-bold{font-style:italic;font-weight:bold}
span.italic-underline{font-style:italic;text-decoration:underline}
span.bold-underline{font-weight:bold;text-decoration:underline}

'''


def XHTML(name: str) -> str:
    return f'{{{XHTML_NS}}}{name}'


def SubElement(parent: _Element, name: str, /, **attrs: str) -> _Element:
    return etree.SubElement(parent, XHTML(name), attrs)


def local_name(elem: _Element | None) -> str | None:
    "The name of the element if it is in the RTF namespace, otherwise None"
    if elem is None:
        return None
    tag = elem.tag
    if isinstance(tag, str) and tag.startswith(PREFIX):
        return tag[len(PREFIX) :]
    return None


def qualified_name(elem: _Element) -> str:
    q = etree.QName(elem)
    return f'{elem.prefix}:{q.localname}' if elem.prefix else q.localname


def is_on(val: str | None) -> bool:
    "Whether the value of an attribute such as underlined, which is either false or a kind of underline, turns it on"
    return val is not None and val != 'false'


def is_shifted(val: str | None) -> bool:
    "Whether the value of a superscript or subscript attribute, which is a boolean or a distance, turns it on"
    return val is not None and val not in ('false', '0.00')


def is_rtl(elem: _Element | None) -> bool:
    return elem is not None and elem.get('direction') == 'rtl'


def first_paragraph_definition(elem: _Element | None) -> _Element | None:
    if elem is None:
        return None
    return next(elem.iterdescendants(PREFIX + 'paragraph-definition'), None)


def heading_level(elem: _Element | None) -> str | None:
    "The level of the heading if elem is the <paragraph-definition> of a heading"
    if elem is not None and local_name(elem) == 'paragraph-definition' and (name := elem.get('name', '')) in HEADINGS:
        return name[len('heading ') :]
    return None


def paragraph_style(elem: _Element) -> str:
    "The CSS for the formatting of a <paragraph-definition>"
    ans = []
    get = elem.get
    rtl = get('direction') == 'rtl'
    # In right-to-left text the left indent is that of the start of the line
    if (val := get('left-indent')) is not None:
        ans.append(f'padding-{"right" if rtl else "left"}:{val}pt;')
    if (val := get('right-indent')) is not None:
        ans.append(f'padding-{"left" if rtl else "right"}:{val}pt;')
    if (val := get('first-line-indent')) is not None:
        ans.append(f'text-indent:{val}pt;')
    if get('bold') == 'true':
        ans.append('font-weight:bold;')
    if get('italics') == 'true':
        ans.append('font-style:italic;')
    if get('small-caps') == 'true':
        ans.append('font-variant:small-caps;')
    decorations = []
    if is_on(get('underlined')):
        decorations.append('underline')
    if get('strike-through') == 'true':
        decorations.append('line-through')
    if decorations:
        ans.append(f'text-decoration:{" ".join(decorations)};')
    if (val := get('font-size')) is not None:
        ans.append(f'font-size:{val}pt;')
    # Black is the default, setting it would make text unreadable on dark pages
    if (val := get('font-color', '')).startswith('#') and val != '#000000':
        ans.append(f'color:{val};')
    if (align := {'just': 'justify', 'cent': 'center', 'left': 'left', 'right': 'right'}.get(get('align', ''))) is not None:
        ans.append(f'text-align: {align};')
    return ''.join(ans)


class Converter:
    """
    Converts the XML of an RTF document to HTML. After calling :meth:`convert`, font_sizes and colors are the
    font sizes and colors that the fsN and colN classes used in the HTML stand for.
    """

    INLINE_FMTS = ('italics', 'bold', 'strike-through', 'small-caps')
    # these are inherited, so have to be turned off explicitly
    INHERITED_INLINE_FMTS = frozenset({'italics', 'bold', 'small-caps'})

    def __init__(self, doc: _Element) -> None:
        self.doc = doc
        self.font_sizes: list[str] = []
        self.colors: list[str] = []
        self.num_tables = 0
        # Only files with right-to-left text need the direction
        self.has_rtl = bool(doc.xpath('boolean(//rtf:*[@direction="rtl"])', namespaces=NAMESPACES))
        self.handlers: dict[str, Callable[[_Element, _Element], None]] = {
            'body': self.body,
            'paragraph-definition': self.paragraph_definition,
            'para': self.para,
            'inline': self.inline,
            'list': self.list,
            'item': self.item,
            'table': self.table,
            'cell': self.cell,
            'field': self.field,
            'pict': self.pict,
            'page-break': self.page_break,
            'hardline-break': self.line_break,
            'title': self.title,
            'creation-time': self.time,
            'revision-time': self.time,
            'doc-notes': self.text_metadata,
            'author': self.text_metadata,
        }

    def stylesheet(self) -> str:
        "The CSS for the paragraph styles in the document"
        ans = []
        seen = set()
        for pd in self.doc.iter(PREFIX + 'paragraph-definition'):
            style_number = pd.get('style-number')
            if style_number is None or style_number in seen:
                continue
            seen.add(style_number)
            ans.append(f'div.{style_number}{{{paragraph_style(pd)}}}\n')
            # The size is that of the text, it must not be scaled for headings
            if pd.get('font-size') is not None and (name := pd.get('name', '')).startswith('heading '):
                ans.append(f'div.{style_number} > h{name[len("heading ") :]}{{font-size:1em}}\n')
        ans.append(CSS)
        return ''.join(ans)

    def convert(self) -> _Element:
        html = etree.Element(XHTML('html'), nsmap={None: XHTML_NS})
        head = SubElement(html, 'head')
        SubElement(head, 'meta', name='generator', content='http://calibre-ebook.com')
        if infos := self.doc.xpath('/rtf:doc/rtf:preamble/rtf:doc-information', namespaces=NAMESPACES):
            for info in infos:
                self.information(info, head)
        else:
            SubElement(head, 'title').text = 'unnamed'
            SubElement(head, 'link', rel='stylesheet', type='text/css', href='styles.css')
        self.dispatch(self.doc, html)
        return html

    def apply(self, elem: _Element, dest: _Element) -> None:
        "Convert the children of elem appending the result to dest"
        if elem.text:
            append_text(dest, elem.text)
        for child in elem:
            if isinstance(child.tag, str):
                self.dispatch(child, dest)
            if child.tail:
                append_text(dest, child.tail)

    def dispatch(self, elem: _Element, dest: _Element) -> None:
        name = local_name(elem)
        if name is not None:
            if (handler := self.handlers.get(name)) is not None:
                handler(elem, dest)
                return
            if name in IGNORED_TAGS:
                return
            if (html_tag := SIMPLE_TAGS.get(name)) is not None:
                self.apply(elem, SubElement(dest, html_tag))
                return
        # TRANSPARENT_TAGS and unknown elements
        self.apply(elem, dest)

    def direction(self, src: _Element | None, dest: _Element) -> None:
        if self.has_rtl:
            dest.set('dir', 'rtl' if is_rtl(src) else 'ltr')

    # The <head> {{{

    def information(self, info: _Element, head: _Element) -> None:
        SubElement(head, 'link', rel='stylesheet', type='text/css', href='styles.css')
        if info.find('rtf:title', namespaces=NAMESPACES) is None:
            SubElement(head, 'title').text = 'unnamed'
        self.apply(info, head)

    def title(self, elem: _Element, dest: _Element) -> None:
        self.apply(elem, SubElement(dest, 'title'))

    def time(self, elem: _Element, dest: _Element) -> None:
        content = '-'.join(elem.get(x, '') for x in ('year', 'month', 'day'))
        SubElement(dest, 'meta', name=qualified_name(elem), content=content)

    def text_metadata(self, elem: _Element, dest: _Element) -> None:
        # Only text can go in an attribute
        scratch = etree.Element('x')
        self.apply(elem, scratch)
        SubElement(dest, 'meta', name=qualified_name(elem), content=''.join(scratch.itertext()))

    # }}}

    # Handlers for elements {{{

    def body(self, elem: _Element, dest: _Element) -> None:
        body = SubElement(dest, 'body')
        self.apply(elem, body)
        footnotes = tuple(self.doc.iter(PREFIX + 'footnote'))
        if footnotes:
            SubElement(body, 'hr')
        for footnote in footnotes:
            div = SubElement(body, 'div')
            div.set('class', 'footnote')
            self.apply(footnote, div)

    def paragraph_definition(self, elem: _Element, dest: _Element) -> None:
        if heading_level(elem.getparent()) is not None:
            self.apply(elem, dest)
            return
        div = SubElement(dest, 'div')
        div.set('class', elem.get('style-number', ''))
        self.direction(elem, div)
        self.apply(elem, div)

    def is_item_text(self, elem: _Element) -> bool:
        "Whether the <para> elem is the first paragraph of an item in a list"
        pd = elem.getparent()
        if local_name(pd) != 'paragraph-definition':
            return False
        assert pd is not None
        item = pd.getparent()
        return (
            item is not None
            and local_name(item) == 'item'
            and pd.find('rtf:para', namespaces=NAMESPACES) is elem
            and item.find('rtf:paragraph-definition', namespaces=NAMESPACES) is pd
        )

    def para(self, elem: _Element, dest: _Element) -> None:
        if self.is_item_text(elem):
            # The first paragraph of an item is its text, the others stay paragraphs
            self.apply(elem, dest)
        elif (level := heading_level(elem.getparent())) is not None:
            self.apply(elem, SubElement(dest, f'h{level}'))
        else:
            p = SubElement(dest, 'p')
            # Formatted spaces are a blank line too
            if ''.join(elem.itertext()).strip(XML_WHITESPACE) or any(
                local_name(x) != 'inline' or x.get('footnote-marker') is not None for x in elem.iterdescendants('*')
            ):
                self.apply(elem, p)
            else:
                p.text = '\xa0'

    def inline_class(self, elem: _Element) -> str:
        classes = []
        for x in self.INLINE_FMTS:
            val = elem.get(x)
            if val == 'true':
                classes.append(x)
            elif val == 'false' and x in self.INHERITED_INLINE_FMTS:
                classes.append(f'no-{x}')
        # underlined is special
        if elem.get('underlined', 'false') != 'false':
            classes.append('underlined')
        for prefix, attr, known in (('fs', 'font-size', self.font_sizes), ('col', 'font-color', self.colors)):
            if val := elem.get(attr):
                if val not in known:
                    known.append(val)
                classes.append(f'{prefix}{known.index(val)}')
        return ' '.join(classes) or 'none'

    def inline(self, elem: _Element, dest: _Element) -> None:
        if elem.get('footnote-marker') is not None:
            num = int(elem.xpath('count(preceding::rtf:footnote)', namespaces=NAMESPACES)) + 1
            append_text(dest, f'[{num}]')
            return
        span = SubElement(dest, 'span')
        span.set('class', self.inline_class(elem))
        dest = span
        for html_tag, attr in (('sup', 'superscript'), ('sub', 'subscript')):
            val = elem.get(attr)
            if is_shifted(val) or (attr == 'subscript' and elem.get('underscript') is not None):
                dest = SubElement(span, html_tag)
                # Unlike \super and \sub, \up and \dn do not change the size
                if elem.get('font-size') is not None and val not in (None, 'true'):
                    dest.set('style', 'font-size: 1em')
                break
        self.apply(elem, dest)

    def list(self, elem: _Element, dest: _Element) -> None:
        if (spec := LIST_TAGS.get(elem.get('list-type', ''))) is None:
            self.apply(elem, dest)
            return
        html_tag, attrs = spec
        html_list = SubElement(dest, html_tag)
        for k, v in elem.items():
            if k in attrs:
                html_list.set(k, v)
        self.direction(first_paragraph_definition(elem), html_list)
        self.apply(elem, html_list)

    def item(self, elem: _Element, dest: _Element) -> None:
        li = SubElement(dest, 'li')
        if (val := elem.get('value')) is not None:
            li.set('value', val)
        pd = first_paragraph_definition(elem)
        self.direction(pd, li)
        # Browsers align items like their list. Items in the other direction have to inherit
        # the alignment instead, and need room for their number.
        if self.has_rtl and (rtl := is_rtl(pd)) != is_rtl(first_paragraph_definition(elem.getparent())):
            li.set('style', f'text-align: inherit; margin-{"right" if rtl else "left"}: 2.5em')
        self.apply(elem, li)

    def table(self, elem: _Element, dest: _Element) -> None:
        self.num_tables += 1
        table = SubElement(dest, 'table', id=f'calibre-table-{self.num_tables}')
        self.direction(elem.find('rtf:row', namespaces=NAMESPACES), table)
        self.apply(elem, table)

    def cell(self, elem: _Element, dest: _Element) -> None:
        td = SubElement(dest, 'td')
        if (val := elem.get('class')) is not None:
            td.set('class', val)
        for k, v in elem.items():
            if k in ('colspan', 'rowspan'):
                td.set(k, v)
        self.apply(elem, td)

    def field(self, elem: _Element, dest: _Element) -> None:
        match elem.get('type'):
            case 'hyperlink':
                if (href := elem.get('argument')) is None:
                    href = elem.get('link', '')
                    if '/' not in href:
                        href = '#' + href
                dest = SubElement(dest, 'a', href=href)
            case 'bookmark-start':
                dest = SubElement(dest, 'a', id=elem.get('number', ''))
        self.apply(elem, dest)

    def pict(self, elem: _Element, dest: _Element) -> None:
        SubElement(dest, 'img', src=elem.get('num', ''))

    def line_break(self, elem: _Element, dest: _Element) -> None:
        SubElement(dest, 'br')

    def page_break(self, elem: _Element, dest: _Element) -> None:
        SubElement(dest, 'br', style='page-break-after:always')

    # }}}
