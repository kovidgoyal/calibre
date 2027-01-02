#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""
Convert a parsed FB2 document to HTML.
"""

from typing import TYPE_CHECKING

from lxml import etree

from calibre.ebooks.oeb.base import XLINK_NS
from calibre.utils.xml_parse import append_text

if TYPE_CHECKING:
    from collections.abc import Callable

    from lxml.etree import _Element

CSS = '''
body { text-align : justify }
h1{ font-size : 160%; font-style : normal; font-weight : bold; text-align : left; border : 1px solid Black;\
  background-color : #E7E7E7; margin-left : 0px;  page-break-before : always; }
h2{ font-size : 130%; font-style : normal; font-weight : bold; text-align : left; background-color : #EEEEEE;\
  border : 1px solid Gray;  page-break-before : always; }
h3{ font-size : 110%; font-style : normal; font-weight : bold; text-align : left;  background-color : #F1F1F1;  border : 1px solid Silver;}
h4{ font-size : 100%; font-style : normal; font-weight : bold; text-align : left; border : 1px solid Gray;  background-color : #F4F4F4;}
h5{ font-size : 100%; font-style : italic; font-weight : bold; text-align : left; border : 1px solid Gray;  background-color : #F4F4F4;}
h6{ font-size : 100%; font-style : italic; font-weight : normal; text-align : left; border : 1px solid Gray;  background-color : #F4F4F4;}
small { font-size : 80% }
blockquote { margin-left :4em; margin-top:1em; margin-right:0.2em;}
hr { color : Black }
ul {margin-left: 0}
.epigraph{width:75%; margin-left : 25%; font-style: italic;}
div.paragraph, p.paragraph { text-indent: 2em; margin-top: 0; margin-bottom: 0; }
.subtitle { text-align: center; }
'''

# Elements that become an HTML element with the same content
SIMPLE_TAGS = {
    'strong': 'strong',
    'emphasis': 'em',
    'sup': 'sup',
    'sub': 'sub',
    'table': 'table',
    'code': 'code',
    'strikethrough': 'del',
    'body': 'div',  # only a <body> that is not a child of the root gets here
}
# Elements that become a <blockquote> with an anchor for their id
BLOCKQUOTE_CLASSES = {'epigraph': 'epigraph', 'cite': None, 'poem': None}
CELL_ATTRIBUTES = ('align', 'style', 'colspan', 'rowspan')
NO_TOC_ID = 'None'


class Converter:
    def __init__(self, doc: _Element, fb_ns: str) -> None:
        self.doc = doc
        self.namespaces = {'f': fb_ns, 'l': XLINK_NS}
        self.prefix = f'{{{fb_ns}}}'
        self.href_attr = f'{{{XLINK_NS}}}href'
        self.generated_ids: dict[_Element, str] = {}
        self.note_sections: dict[str, list[_Element]] | None = None
        self.handlers: dict[str, Callable[[_Element, _Element, str], None]] = {
            'section': self.section,
            'title': self.title,
            'p': self.paragraph,
            'subtitle': self.subtitle,
            'style': self.style,
            'empty-line': self.empty_line,
            'a': self.link,
            'tr': self.table_row,
            'td': self.table_cell,
            'th': self.table_cell,
            'epigraph': self.blockquote,
            'cite': self.blockquote,
            'poem': self.blockquote,
            'text-author': self.text_author,
            'date': self.date,
            'stanza': self.stanza,
            'v': self.verse,
            'image': self.image,
        }

    def tag(self, name: str) -> str:
        return self.prefix + name

    def local_name(self, elem: _Element | None) -> str | None:
        "The name of the element if it is an FB2 element, otherwise None"
        if elem is None:
            return None
        tag = elem.tag
        if isinstance(tag, str) and tag.startswith(self.prefix):
            return tag[len(self.prefix) :]
        return None

    def generate_id(self, elem: _Element) -> str:
        ans = self.generated_ids.get(elem)
        if ans is None:
            ans = self.generated_ids[elem] = f'id{len(self.generated_ids) + 1}'
        return ans

    def string(self, elem: _Element, expr: str = '.') -> str:
        "The XPath string value of expr, which for a set of nodes is the text of the first of them"
        return elem.xpath(f'string({expr})', namespaces=self.namespaces)

    def anchor(self, src: _Element, dest: _Element, attr: str = 'name') -> None:
        "Add an empty <a> to dest if src has an id"
        if (val := src.get('id')) is not None:
            etree.SubElement(dest, 'a').set(attr, val)

    # Dispatch {{{

    def convert(self, build_toc: bool = True) -> _Element:
        doc = self.doc
        html = etree.Element('html')
        head = etree.SubElement(html, 'head')
        if doc.xpath('f:description/f:title-info/f:lang = "ru"', namespaces=self.namespaces):
            etree.SubElement(head, 'meta').attrib.update({'HTTP-EQUIV': 'content-type', 'CONTENT': 'text/html; charset=UTF-8'})
        etree.SubElement(head, 'title').text = self.string(doc, 'f:description/f:title-info/f:book-title') or None
        etree.SubElement(head, 'style', type='text/css').text = CSS
        etree.SubElement(head, 'link', rel='stylesheet', type='text/css', href='inline-styles.css')
        body = etree.SubElement(html, 'body')
        for annotation in doc.iterfind('f:description/f:title-info/f:annotation', namespaces=self.namespaces):
            div = etree.SubElement(body, 'div')
            self.anchor(annotation, div)
            etree.SubElement(div, 'h1').text = 'Annotation'
            self.apply(annotation, div)
            etree.SubElement(body, 'hr')
        bodies = doc.findall('f:body', namespaces=self.namespaces)
        if build_toc:
            ul = etree.SubElement(body, 'ul')
            for i, fb_body in enumerate(bodies):
                self.toc(fb_body, ul, is_first=i == 0)
            etree.SubElement(body, 'hr')
        for i, fb_body in enumerate(bodies):
            if i > 0:
                etree.SubElement(body, 'hr')
            if (toc_id := self.generated_ids.get(fb_body)) is not None:
                # The destination of the link to this body in the Table of Contents
                etree.SubElement(body, 'div', id=f'TOC_{toc_id}')
            if (name := fb_body.get('name')) is not None:
                etree.SubElement(body, 'h4', align='center').text = name or None
            self.apply(fb_body, body)
        return html

    def apply(self, elem: _Element, dest: _Element, section_toc_id: str = '') -> None:
        "Convert the children of elem appending the result to dest"
        if elem.text:
            append_text(dest, elem.text)
        for child in elem:
            if isinstance(child.tag, str):
                self.dispatch(child, dest, section_toc_id)
            if child.tail:
                append_text(dest, child.tail)

    def dispatch(self, elem: _Element, dest: _Element, section_toc_id: str = '') -> None:
        name = self.local_name(elem)
        if name is not None:
            if (handler := self.handlers.get(name)) is not None:
                handler(elem, dest, section_toc_id)
                return
            if (html_tag := SIMPLE_TAGS.get(name)) is not None:
                self.apply(elem, etree.SubElement(dest, html_tag))
                return
        # Unknown elements are replaced by their content
        self.apply(elem, dest)

    def toc(self, elem: _Element, dest: _Element, is_first: bool = False) -> None:
        sections = elem.findall('f:section', namespaces=self.namespaces)
        if is_first and elem.prefix is None and elem.find('f:title', namespaces=self.namespaces) is None:
            # The sections of a main body without a title are at the top level
            for section in sections:
                self.toc(section, dest)
            return
        li = etree.SubElement(dest, 'li')
        a = etree.SubElement(li, 'a', href=f'#TOC_{self.generate_id(elem)}')
        a.text = elem.xpath('normalize-space(f:title/f:p[1] | @name)', namespaces=self.namespaces) or None
        if sections:
            ul = etree.SubElement(li, 'ul')
            for section in sections:
                self.toc(section, ul)

    # }}}

    # Handlers for elements {{{

    def section(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        toc_id = self.generate_id(elem)
        if elem.find('f:title', namespaces=self.namespaces) is None:
            # There is no heading to put the destination of the link from the Table of Contents in
            self.anchor(elem, etree.SubElement(dest, 'div', id=f'TOC_{toc_id}'), 'id')
            toc_id = NO_TOC_ID
        self.apply(elem, dest, toc_id)

    def title(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        match self.local_name(elem.getparent()):
            case 'section' | 'poem':
                pass
            case 'body':
                self.apply(elem, etree.SubElement(dest, 'h1'))
                return
            case _:
                self.apply(elem, dest)
                return
        depth = sum(1 for _ in elem.iterancestors())
        if depth > 7:
            h = etree.SubElement(dest, 'h6')
            self.anchor(elem, h, 'id')
            self.apply(elem, h)
            return
        # The title of a section that is a child of the <body> is at depth 3
        h = etree.SubElement(dest, f'h{depth - 2}')
        parent = elem.getparent()
        assert parent is not None
        if (pid := parent.get('id')) is not None:
            h.set('id', pid)
        if section_toc_id != NO_TOC_ID:
            etree.SubElement(h, 'a', id=f'TOC_{section_toc_id}')
        etree.SubElement(h, 'a', name=f'TOC_{self.generate_id(elem)}')
        self.anchor(elem, h, 'id')
        self.apply(elem, h)

    def paragraph(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        if self.local_name(elem.getparent()) == 'title':
            self.apply(elem, dest)
            append_text(dest, ' ')
            etree.SubElement(dest, 'br')
            return
        div = etree.SubElement(dest, 'div')
        div.set('class', 'paragraph')
        if (style := elem.get('style')) is not None:
            div.set('style', style)
        self.anchor(elem, div)
        self.apply(elem, div)

    def subtitle(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        self.anchor(elem, dest)
        h = etree.SubElement(dest, 'h5')
        h.set('class', 'subtitle')
        self.apply(elem, h)

    def style(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        span = etree.SubElement(dest, 'span')
        span.set('class', elem.get('name', ''))
        self.apply(elem, span)

    def empty_line(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        etree.SubElement(dest, 'br')

    def sections_for_note(self, note_id: str) -> list[_Element]:
        if self.note_sections is None:
            self.note_sections = {}
            for section in self.doc.iter(self.tag('section')):
                if (sid := section.get('id')) is not None:
                    self.note_sections.setdefault(sid, []).append(section)
        return self.note_sections.get(note_id, [])

    def link(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        href = elem.get(self.href_attr, '')
        a = etree.SubElement(dest, 'a', href=href)
        # The text of the note that is linked to is shown as a tooltip
        title = ''
        for section in self.sections_for_note(href.removeprefix('#')):
            if (p := section.find('f:p', namespaces=self.namespaces)) is not None:
                title = self.string(p)
                break
        a.set('title', title)
        link_type = elem.get('type')
        # The link_note and link_cite attributes are used and removed by the caller
        if link_type == 'note':
            a.set('link_note', '')
            self.apply(elem, etree.SubElement(a, 'sup'))
            return
        if link_type == 'cite' and (cite_id := elem.get('id')) is not None:
            a.set('link_cite', cite_id)
        self.apply(elem, a)

    def table_row(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        tr = etree.SubElement(dest, 'tr')
        if (align := elem.get('align')) is not None:
            tr.set('align', align)
        self.apply(elem, tr)

    def table_cell(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        cell = etree.SubElement(dest, etree.QName(elem).localname)
        for attr in CELL_ATTRIBUTES:
            if (val := elem.get(attr)) is not None:
                cell.set(attr, val)
        self.apply(elem, cell)

    def blockquote(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        bq = etree.SubElement(dest, 'blockquote')
        if (css_class := BLOCKQUOTE_CLASSES[etree.QName(elem).localname]) is not None:
            bq.set('class', css_class)
        self.anchor(elem, bq)
        self.apply(elem, etree.SubElement(bq, 'div'))

    def text_author(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        self.apply(elem, etree.SubElement(etree.SubElement(dest, 'blockquote'), 'i'))

    def date(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        append_text(dest, '\n\xa0\xa0\xa0')
        if (val := elem.get('value')) is None:
            self.apply(elem, dest)
        else:
            append_text(dest, val)
        etree.SubElement(dest, 'br')

    def stanza(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        self.apply(elem, dest)
        etree.SubElement(dest, 'br')

    def verse(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        self.anchor(elem, dest)
        self.apply(elem, dest)
        etree.SubElement(dest, 'br')

    def image(self, elem: _Element, dest: _Element, section_toc_id: str) -> None:
        if self.local_name(elem.getparent()) in ('body', 'section'):
            dest = etree.SubElement(dest, 'div', align='center')
        img = etree.SubElement(dest, 'img', src=elem.get(self.href_attr, '').removeprefix('#'))
        if (title := elem.get('title')) is not None:
            img.set('title', title)

    # }}}


def fb2_to_html(doc: _Element, fb_ns: str, build_toc: bool = True) -> _Element:
    """
    Convert the FB2 document doc, whose elements are in the namespace fb_ns, to HTML. The src
    attributes of <img> tags are the ids of the <binary> elements containing the images.
    """
    return Converter(doc, fb_ns).convert(build_toc)
