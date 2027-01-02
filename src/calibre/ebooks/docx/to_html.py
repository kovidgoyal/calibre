#!/usr/bin/env python
# License: GPLv3 Copyright: 2013, Kovid Goyal <kovid at kovidgoyal.net>

import errno
import math
import os
import re
import sys
import uuid
from collections import OrderedDict, defaultdict
from typing import IO, TYPE_CHECKING, cast

from lxml import html
from lxml.etree import iterwalk
from lxml.html.builder import BODY, BR, DD, DIV, DL, DT, H1, HEAD, HTML, LINK, META, RT, RUBY, SPAN, TITLE, A, P

from calibre import guess_type
from calibre.ebooks.docx.cleanup import cleanup_markup
from calibre.ebooks.docx.container import DOCX, fromstring
from calibre.ebooks.docx.fields import Fields
from calibre.ebooks.docx.fonts import Fonts, is_symbol_font, map_symbol_text
from calibre.ebooks.docx.footnotes import Footnotes
from calibre.ebooks.docx.images import Images, move_floats_to_paragraph_start
from calibre.ebooks.docx.names import XML, generate_anchor
from calibre.ebooks.docx.numbering import Numbering
from calibre.ebooks.docx.settings import Settings
from calibre.ebooks.docx.styles import PageProperties, Styles, inherit
from calibre.ebooks.docx.tables import Tables
from calibre.ebooks.docx.theme import Theme
from calibre.ebooks.docx.toc import create_toc
from calibre.ebooks.metadata.opf2 import OPFCreator
from calibre.utils.localization import _, canonicalize_lang, lang_as_iso639_1

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from lxml.builder import ElementMaker
    from lxml.etree import _Element
    from lxml.html import HtmlElement

    from calibre.ebooks.docx.block_styles import Frame, Inherit, ParagraphStyle
    from calibre.ebooks.docx.char_styles import RunStyle
    from calibre.ebooks.docx.container import Relationships
    from calibre.utils.logging import Log

NBSP = '\xa0'


class Text:
    def __init__(self, elem: HtmlElement, attr: str, buf: list[str]) -> None:
        self.elem, self.attr, self.buf = elem, attr, buf
        self.elems = [self.elem]

    def add_elem(self, elem: HtmlElement) -> None:
        self.elems.append(elem)
        setattr(self.elem, self.attr, ''.join(self.buf))
        self.elem, self.attr, self.buf = elem, 'tail', []

    def __iter__(self) -> Iterator[HtmlElement]:
        return iter(self.elems)


def url_with_fragment(url: str, fragment: str | None) -> str:
    # Word stores the fragment of the URL of an external link separately
    base, _, existing = url.partition('#')
    return f'{base}#{fragment}' if fragment and not existing else url


def html_lang(docx_lang: str | None) -> str | None:
    lang = canonicalize_lang(docx_lang)
    if lang and lang != 'und':
        lang = lang_as_iso639_1(lang)
        if lang:
            return lang


class Convert:
    def __init__(
        self,
        path_or_stream: str | IO[bytes],
        dest_dir: str | None = None,
        log: Log | None = None,
        detect_cover: bool = True,
        notes_text: str | None = None,
        notes_nopb: bool = False,
        nosupsub: bool = False,
    ) -> None:
        self.docx = DOCX(path_or_stream, log=log)
        self.namespace = self.docx.namespace
        self.ms_pat = re.compile(r'\s{2,}')
        self.ws_pat = re.compile(r'[\n\r\t]')
        self.log = self.docx.log
        self.detect_cover = detect_cover
        self.notes_text = notes_text or _('Notes')
        self.notes_nopb = notes_nopb
        self.nosupsub = nosupsub
        self.dest_dir = dest_dir or os.getcwd()
        self.mi = self.docx.metadata
        self.body = BODY()
        self.uuid = uuid.uuid4().hex
        self.theme = Theme(self.namespace)
        self.settings = Settings(self.namespace)
        self.tables = Tables(self.namespace)
        self.fields = Fields(self.namespace)
        self.styles = Styles(self.namespace, self.tables)
        self.images = Images(self.namespace, self.log)
        self.object_map: OrderedDict[HtmlElement, _Element] = OrderedDict()
        self.custom_note_marks: set[_Element] = set()
        self.html = HTML(
            HEAD(
                META(charset='utf-8'),
                TITLE(self.mi.title or _('Unknown')),
                LINK(rel='stylesheet', type='text/css', href='docx.css'),
            ),
            self.body,
        )
        self.html.text = '\n\t'
        self.html[0].text = '\n\t\t'
        self.html[0].tail = '\n'
        for child in self.html[0]:
            child.tail = '\n\t\t'
        self.html[0][-1].tail = '\n\t'
        self.html[1].text = self.html[1].tail = '\n'
        lang = html_lang(self.mi.language)
        if lang:
            self.html.set('lang', lang)
            self.doc_lang = lang
        else:
            self.doc_lang = None

    def __call__(self) -> str:
        doc = self.remove_moved_text(self.docx.document)
        relationships_by_id, relationships_by_type = self.docx.document_relationships
        self.resolve_alternate_content(doc)
        move_floats_to_paragraph_start(doc, self.namespace)
        self.fields(doc, self.log)
        self.read_styles(relationships_by_type)
        self.images(relationships_by_id)
        self.layers: OrderedDict[_Element, list[_Element]] = OrderedDict()
        self.framed: list[list[tuple[HtmlElement, Frame | Inherit]]] = [[]]
        self.frame_map: dict[_Element, Frame | Inherit] = {}
        self.framed_map: dict[HtmlElement, dict[str, str]] = {}
        self.anchor_map: dict[str, str] = {}
        self.link_map: defaultdict[_Element, list[HtmlElement]] = defaultdict(list)
        self.link_source_map: dict[_Element, dict[str, str]] = {}
        self.toc_anchor: str | None = None
        self.rubies: list[_Element] = []
        self.block_runs: list[tuple[ParagraphStyle, list[_Element]]] = []
        paras: list[_Element] = []

        self.log.debug('Converting Word markup to HTML')

        self.read_page_properties(doc)
        self.current_rels = relationships_by_id
        section: PageProperties | None = None
        for wp, page_properties in self.page_map.items():
            if page_properties is not section:
                # Every section has its own PageProperties object
                self.footnotes.start_section(
                    page_properties.footnote_numbering.layered_over(self.settings.footnote_numbering),
                    page_properties.endnote_numbering.layered_over(self.settings.endnote_numbering),
                    section is None,
                )
                section = page_properties
            self.current_page = page_properties
            wp_tag = wp.tag
            assert isinstance(wp_tag, str)  # page_map keys are w:p and w:tbl elements
            if wp_tag.endswith('}p'):
                p = self.convert_p(wp)
                self.body.append(p)
                paras.append(wp)

        self.read_block_anchors(doc)
        self.styles.apply_contextual_spacing(paras)
        self.mark_block_runs(paras)
        # Apply page breaks at the start of every section, except the first
        # section (since that will be the start of the file)
        self.styles.apply_section_page_breaks(self.section_starts[1:])

        notes_header = None
        orig_rid_map = self.images.rid_map
        if self.footnotes.has_notes:
            self.body.append(H1(self.notes_text))
            notes_header = self.body[-1]
            notes_header.set('class', 'notes-header')
            for anchor, text, note in self.footnotes:
                dl = DL(id=anchor)
                dl.set('class', 'footnote')
                self.body.append(dl)
                dl.append(DT('[', A('←' + text, href=f'#back_{anchor}', title=text)))
                dl[-1][0].tail = ']'
                dl.append(DD())
                paras = []
                self.images.rid_map = self.current_rels = note.rels[0]
                for wp in note:
                    wp_tag = wp.tag
                    assert isinstance(wp_tag, str)  # notes yield w:p and w:tbl elements
                    if wp_tag.endswith('}tbl'):
                        self.tables.register(wp, self.styles)
                        self.page_map[wp] = self.current_page
                    else:
                        p = self.convert_p(wp)
                        dl[-1].append(p)
                        paras.append(wp)
                self.styles.apply_contextual_spacing(paras)
                self.mark_block_runs(paras)

        for p, wp in self.object_map.items():
            # In numbered paragraphs the tab comes after the label and text-indent positions the label
            if wp.get('calibre_num_id', None) is not None:
                continue
            if len(p) > 0 and not p.text and len(p[0]) > 0 and not p[0].text and p[0][0].get('class', None) == 'tab':
                # Paragraph uses tabs for indentation, convert to text-indent
                parent = p[0]
                tabs = []
                for child in parent:
                    if child.get('class', None) == 'tab':
                        tabs.append(child)
                        if child.tail:
                            break
                    else:
                        break
                indent = len(tabs) * self.settings.default_tab_stop
                # only paragraphs can have a tab span as a grandchild
                style = cast('ParagraphStyle', self.styles.resolve(wp))
                if style.text_indent is inherit or (hasattr(style.text_indent, 'endswith') and cast('str', style.text_indent).endswith('pt')):
                    if style.text_indent is not inherit:
                        indent = float(cast('str', style.text_indent)[:-2]) + indent
                    style.text_indent = f'{indent:.3g}pt'
                    parent.text = tabs[-1].tail or ''
                    for i in tabs:
                        parent.remove(i)

        self.images.rid_map = orig_rid_map

        self.resolve_links()
        self.convert_rubies()

        self.styles.cascade(self.layers)

        self.tables.apply_markup(self.object_map, self.page_map)

        numbered: list[tuple[HtmlElement, str, int]] = []
        for html_obj, obj in self.object_map.items():
            raw = obj.get('calibre_num_id', None)
            if raw is not None and html_obj not in self.tables.placeholders:
                lvl, num_id = raw.partition(':')[0::2]
                try:
                    lvl = int(lvl)
                except TypeError, ValueError:
                    lvl = 0
                numbered.append((html_obj, num_id, lvl))
        self.numbering.apply_markup(numbered, self.body, self.styles, self.object_map, self.images)
        self.apply_frames()

        if len(self.body) > 0:
            self.body.text = '\n\t'
            for child in self.body:
                child.tail = '\n\t'
            self.body[-1].tail = '\n'

        self.log.debug('Converting styles to CSS')
        self.styles.generate_classes()
        for html_obj, obj in self.object_map.items():
            style = self.styles.resolve(obj)
            if style is not None:
                css = style.css
                if css:
                    cls = self.styles.class_name(css)
                    if cls:
                        html_obj.set('class', cls)
        for html_obj, css in self.framed_map.items():
            cls = self.styles.class_name(css)
            if cls:
                html_obj.set('class', cls)

        if notes_header is not None:
            for h in self.namespace.children(self.body, 'h1', 'h2', 'h3'):
                notes_header.tag = h.tag
                cls = h.get('class', None)
                if cls and cls != 'notes-header':
                    notes_header.set('class', f'{cls} notes-header')
                break

        self.fields.polish_markup(self.object_map)
        self.tables.remove_merge_placeholders()

        self.log.debug('Cleaning up redundant markup generated by Word')
        self.cover_image = cleanup_markup(self.log, self.html, self.styles, self.dest_dir, self.detect_cover, self.namespace.XPath, self.uuid)

        return self.write(doc)

    def read_page_properties(self, doc: _Element) -> None:
        current: list[_Element] = []
        self.page_map: OrderedDict[_Element, PageProperties] = OrderedDict()
        self.section_starts: list[_Element] = []

        for p in self.namespace.descendants(doc, 'w:p', 'w:tbl'):
            p_tag = p.tag
            assert isinstance(p_tag, str)  # descendants() selects only elements
            if p_tag.endswith('}tbl'):
                self.tables.register(p, self.styles)
                current.append(p)
                continue
            # Only the paragraph's own sectPr, not the previous properties
            # recorded in tracked changes (w:sectPrChange or w:pPrChange)
            sect = tuple(self.namespace.XPath('./w:pPr/w:sectPr')(p))
            if sect:
                pr = PageProperties(self.namespace, sect)
                paras = current + [p]
                for x in paras:
                    self.page_map[x] = pr
                self.section_starts.append(paras[0])
                current = []
            else:
                current.append(p)

        if current:
            self.section_starts.append(current[0])
            last = self.namespace.XPath('./w:body/w:sectPr')(doc)
            pr = PageProperties(self.namespace, last)
            for x in current:
                self.page_map[x] = pr

    def remove_moved_text(self, root: _Element) -> _Element:
        # Text moved with Track Changes is present at both its old and new
        # locations. Remove it from the old one, along with the paragraphs and
        # table rows that were moved whole, except those needed for a section
        # or a bookmark.
        XPath, expand, get = self.namespace.XPath, self.namespace.expand, self.namespace.get
        moved_runs = XPath('//w:moveFrom')(root)
        if not moved_runs:
            return root
        p_tag, tr_tag, tc_tag, tbl_tag = map(expand, ('w:p', 'w:tr', 'w:tc', 'w:tbl'))
        start_tag, end_tag = expand('w:moveFromRangeStart'), expand('w:moveFromRangeEnd')
        is_marked = XPath('./w:pPr/w:rPr/w:moveFrom')
        is_needed = XPath(
            './w:pPr/w:sectPr | .//w:r[not(ancestor::w:moveFrom or ancestor::w:del)] | .//w:bookmarkStart[not(ancestor::w:moveFrom) and not(@w:name="_GoBack")]'
        )
        # Word does not always mark the paragraphs that were moved, but a
        # paragraph or row was moved whole if its end is inside a moved range
        range_ends = {get(x, 'w:id') for x in XPath('//w:moveFromRangeEnd')(root)}
        open_ranges: set[str | None] = set()
        moved_paras: list[_Element] = []
        moved_rows: list[_Element] = []
        for _event, x in iterwalk(root, events=('end',), tag=(p_tag, tr_tag, start_tag, end_tag)):
            if x.tag == start_tag:
                if (range_id := get(x, 'w:id')) in range_ends:
                    open_ranges.add(range_id)
            elif x.tag == end_tag:
                open_ranges.discard(get(x, 'w:id'))
            elif x.tag == p_tag:
                if (open_ranges or is_marked(x)) and not is_needed(x):
                    moved_paras.append(x)
            elif open_ranges or XPath('./w:trPr/w:del')(x):
                moved_rows.append(x)

        def remove(x: _Element) -> None:
            parent = x.getparent()
            assert parent is not None  # x is a descendant of root
            parent.remove(x)

        paras = frozenset(moved_paras)
        for row in moved_rows:
            if paras.issuperset(XPath('.//w:p')(row)):
                table = next(row.iterancestors(tbl_tag), None)
                remove(row)
                if table is not None and next(table.iter(tr_tag), None) is None:
                    remove(table)
        for p in moved_paras:
            parent = p.getparent()
            # A table cell must have at least one paragraph
            if parent is not None and (parent.tag != tc_tag or len(parent.findall(p_tag)) > 1):
                parent.remove(p)
        for x in moved_runs:
            remove(x)
        return root

    def resolve_alternate_content(self, doc: _Element) -> None:
        # For proprietary extensions in Word documents use the fallback, spec
        # compliant form
        # See https://wiki.openoffice.org/wiki/OOXML/Markup_Compatibility_and_Extensibility
        for ac in self.namespace.descendants(doc, 'mc:AlternateContent'):
            choices = self.namespace.XPath('./mc:Choice')(ac)
            fallbacks = self.namespace.XPath('./mc:Fallback')(ac)
            if fallbacks:
                for choice in choices:
                    ac.remove(choice)
                p = ac.getparent()
                assert p is not None  # ac is a descendant of doc
                p_tag = p.tag
                assert isinstance(p_tag, str)  # getparent() always returns an element
                if len(fallbacks) == 1 and p_tag.endswith('}r') and len(fallbacks[0]) == 1:
                    q = fallbacks[0][0]
                    if q.tag and (q.tag.endswith('}drawing') or q.tag.endswith('}pict')):
                        idx = p.index(ac)
                        p.insert(idx, q)
                        p.remove(ac)

    def read_styles(self, relationships_by_type: dict[str, str]) -> None:

        def get_name(rtype: str, defname: str) -> str | None:
            name = relationships_by_type.get(rtype)
            if name is None:
                cname = self.docx.document_name.split('/')
                cname[-1] = defname
                if self.docx.exists('/'.join(cname)):
                    name = '/'.join(cname)
            if name and name.startswith('word/word') and not self.docx.exists(name):
                name = name.partition('/')[2]
            return name

        nname = get_name(self.namespace.names['NUMBERING'], 'numbering.xml')
        sname = get_name(self.namespace.names['STYLES'], 'styles.xml')
        sename = get_name(self.namespace.names['SETTINGS'], 'settings.xml')
        fname = get_name(self.namespace.names['FONTS'], 'fontTable.xml')
        tname = get_name(self.namespace.names['THEMES'], 'theme1.xml')
        foname = get_name(self.namespace.names['FOOTNOTES'], 'footnotes.xml')
        enname = get_name(self.namespace.names['ENDNOTES'], 'endnotes.xml')
        numbering = self.numbering = Numbering(self.namespace, self.log)
        footnotes = self.footnotes = Footnotes(self.namespace)
        fonts = self.fonts = Fonts(self.namespace)

        foraw: bytes | None = None
        enraw: bytes | None = None
        forel: Relationships = ({}, {})
        enrel: Relationships = ({}, {})
        if sename is not None:
            try:
                seraw = self.docx.read(sename)
            except KeyError:
                self.log.warn(f'Settings {sename} do not exist')
            except OSError as e:
                if e.errno != errno.ENOENT:
                    raise
                self.log.warn(f'Settings {sename} file missing')
            else:
                self.settings(fromstring(seraw))

        if foname is not None:
            try:
                foraw = self.docx.read(foname)
            except KeyError:
                self.log.warn(f'Footnotes {foname} do not exist')
            else:
                forel = self.docx.get_relationships(foname)
        if enname is not None:
            try:
                enraw = self.docx.read(enname)
            except KeyError:
                self.log.warn(f'Endnotes {enname} do not exist')
            else:
                enrel = self.docx.get_relationships(enname)
        footnotes(
            self.remove_moved_text(fromstring(foraw)) if foraw else None,
            forel,
            self.remove_moved_text(fromstring(enraw)) if enraw else None,
            enrel,
        )

        if fname is not None:
            embed_relationships = self.docx.get_relationships(fname)[0]
            try:
                raw = self.docx.read(fname)
            except KeyError:
                self.log.warn(f'Fonts table {fname} does not exist')
            else:
                fonts(fromstring(raw), embed_relationships, self.docx, self.dest_dir)

        if tname is not None:
            try:
                raw = self.docx.read(tname)
            except KeyError:
                self.log.warn(f'Styles {sname} do not exist')
            else:
                self.theme(fromstring(raw), self.settings.bidi_lang)

        styles_loaded = False
        if sname is not None:
            try:
                raw = self.docx.read(sname)
            except KeyError:
                self.log.warn(f'Styles {sname} do not exist')
            else:
                self.styles(fromstring(raw), fonts, self.theme)
                styles_loaded = True
        if not styles_loaded:
            self.styles(None, fonts, self.theme)

        if nname is not None:
            try:
                raw = self.docx.read(nname)
            except KeyError:
                self.log.warn(f'Numbering styles {nname} do not exist')
            else:
                numbering(fromstring(raw), self.styles, self.docx.get_relationships(nname)[0])

        self.styles.resolve_numbering(numbering)

    def write(self, doc: _Element) -> str:
        toc = create_toc(doc, self.body, self.resolved_link_map, self.styles, self.object_map, self.log, self.namespace)
        raw = html.tostring(self.html, encoding='utf-8', doctype='<!DOCTYPE html>')
        with open(os.path.join(self.dest_dir, 'index.html'), 'wb') as f:
            f.write(raw)
        css = self.styles.generate_css(self.dest_dir, self.docx, self.notes_nopb, self.nosupsub)
        if css:
            with open(os.path.join(self.dest_dir, 'docx.css'), 'wb') as f:
                f.write(css.encode('utf-8'))

        opf = OPFCreator(self.dest_dir, self.mi)
        opf.toc = toc
        opf.create_manifest_from_files_in([self.dest_dir])
        assert opf.manifest is not None
        for item in opf.manifest:
            if item.media_type == 'text/html':
                item.media_type = cast('str', guess_type('a.xhtml')[0])
        opf.create_spine(['index.html'])
        if self.cover_image is not None:
            assert opf.guide is not None  # created by OPFCreator.__init__()
            opf.guide.set_cover(self.cover_image)

        def process_guide(E: ElementMaker, guide: _Element) -> None:
            if self.toc_anchor is not None:
                guide.append(E.reference(href='index.html#' + self.toc_anchor, title=_('Table of Contents'), type='toc'))

        toc_file = os.path.join(self.dest_dir, 'toc.ncx')
        with open(os.path.join(self.dest_dir, 'metadata.opf'), 'wb') as of, open(toc_file, 'wb') as ncx:
            opf.render(of, ncx, 'toc.ncx', process_guide=process_guide)
        if os.path.getsize(toc_file) == 0:
            os.remove(toc_file)
        return os.path.join(self.dest_dir, 'metadata.opf')

    def read_block_anchors(self, doc: _Element) -> None:
        doc_anchors = frozenset(self.namespace.XPath('./w:body/w:bookmarkStart[@w:name]')(doc))
        if doc_anchors:
            current_bm: set[str] = set()
            rmap = {v: k for k, v in self.object_map.items()}
            for p in self.namespace.descendants(doc, 'w:p', 'w:bookmarkStart[@w:name]'):
                p_tag = p.tag
                assert isinstance(p_tag, str)  # descendants() selects only elements
                if p_tag.endswith('}p'):
                    if current_bm and p in rmap:
                        para = rmap[p]
                        if 'id' not in para.attrib:
                            para.set('id', generate_anchor(next(iter(current_bm)), frozenset(self.anchor_map.values())))
                        for name in current_bm:
                            self.anchor_map[name] = cast('str', para.get('id'))  # id was set above
                        current_bm = set()
                elif p in doc_anchors:
                    anchor = self.namespace.get(p, 'w:name')
                    if anchor:
                        current_bm.add(anchor)

    def convert_p(self, p: _Element) -> HtmlElement:
        dest = P()
        self.object_map[dest] = p
        style = self.styles.resolve_paragraph(p)
        self.layers[p] = []
        self.frame_map[p] = style.frame
        self.add_frame(dest, style.frame)

        current_anchor = None
        current_hyperlink = None
        hl_xpath = self.namespace.XPath('ancestor::w:hyperlink[1]')

        def replace_anchor(old: str, new: str) -> None:
            # Several Word bookmarks can point to the same HTML element.
            for name, target in self.anchor_map.items():
                if target == old:
                    self.anchor_map[name] = new
            if self.toc_anchor == old:
                self.toc_anchor = new

        def p_parent(x: _Element | None) -> _Element | None:
            # Ensure that nested <w:p> tags are handled. These can occur if a
            # textbox is present inside a paragraph.
            while True:
                x = cast('_Element', x).getparent()
                if x is None:
                    break
                x_tag = x.tag
                assert isinstance(x_tag, str)  # getparent() always returns an element
                if x_tag.endswith('}p'):
                    return x

        for x in self.namespace.descendants(p, 'w:r', 'w:bookmarkStart', 'w:hyperlink', 'w:instrText', 'w:ruby'):
            if p_parent(x) is not p:
                continue
            tag = x.tag
            assert isinstance(tag, str)  # descendants() selects only elements
            if tag.endswith('}r'):
                span = self.convert_run(x)
                if current_anchor is not None:
                    (dest if len(dest) == 0 else span).set('id', current_anchor)
                    current_anchor = None
                if current_hyperlink is not None:
                    try:
                        hl = hl_xpath(x)[0]
                        self.link_map[hl].append(span)
                        self.link_source_map[hl] = self.current_rels
                        x.set('is-link', '1')
                    except IndexError:
                        current_hyperlink = None
                dest.append(span)
                self.layers[p].append(x)
            elif tag.endswith('}bookmarkStart'):
                anchor = self.namespace.get(x, 'w:name')
                if anchor and anchor not in self.anchor_map and anchor != '_GoBack':
                    # _GoBack is a special bookmark inserted by Word 2010 for
                    # the return to previous edit feature, we ignore it
                    old_anchor = current_anchor
                    self.anchor_map[anchor] = current_anchor = generate_anchor(anchor, frozenset(self.anchor_map.values()))
                    if old_anchor is not None:
                        replace_anchor(old_anchor, current_anchor)
            elif tag.endswith('}hyperlink'):
                current_hyperlink = x
            elif tag.endswith('}ruby'):
                self.rubies.append(x)
            elif tag.endswith('}instrText') and x.text and x.text.strip().startswith('TOC '):
                old_anchor = current_anchor
                anchor = str(uuid.uuid4())
                self.anchor_map[anchor] = current_anchor = generate_anchor('toc', frozenset(self.anchor_map.values()))
                self.toc_anchor = current_anchor
                if old_anchor is not None:
                    replace_anchor(old_anchor, current_anchor)
        if current_anchor is not None:
            # A trailing bookmark has no following run to carry its id, so use
            # the last run of the paragraph, or the paragraph if it has no runs.
            target = dest[-1] if len(dest) else dest
            if existing := target.get('id'):
                replace_anchor(current_anchor, existing)
            else:
                target.set('id', current_anchor)

        m = re.match(r'heading\s+(\d+)$', style.style_name or '', re.IGNORECASE)
        if m is not None:
            n = min(6, max(1, int(m.group(1))))
            dest.tag = f'h{n}'
            dest.set('data-heading-level', str(n))

        if style.bidi is True:
            dest.set('dir', 'rtl')

        border_runs: list[tuple[HtmlElement, RunStyle]] = []
        common_borders: list[list[tuple[HtmlElement, RunStyle]]] = []
        for span in dest:
            run = self.object_map[span]
            run_style = self.styles.resolve_run(run)
            if not border_runs or border_runs[-1][1].same_border(run_style):
                border_runs.append((span, run_style))
            else:
                if len(border_runs) > 1:
                    common_borders.append(border_runs)
                border_runs = [(span, run_style)]
        if len(border_runs) > 1:
            common_borders.append(border_runs)

        for border_run in common_borders:
            if border_run[0][1].border_style in (inherit, 'none'):
                continue  # all runs in border_run have the same border, there is nothing to draw
            spans: list[HtmlElement] = []
            bs: dict[str, str] = {}
            for span, run_style in border_run:
                run_style.get_border_css(bs)
                run_style.clear_border_css()
                spans.append(span)
            if bs:
                cls = self.styles.register(bs, 'text_border')
                wrapper = self.wrap_elems(spans, SPAN())
                wrapper.set('class', cls)

        if not dest.text and len(dest) == 0 and not style.has_visible_border():
            # Empty paragraph add a non-breaking space so that it is rendered
            # by WebKit
            dest.text = NBSP

        # If the last element in a block is a <br> the <br> is not rendered in
        # HTML, unless it is followed by a trailing space. Word, on the other
        # hand inserts a blank line for trailing <br>s.
        if len(dest) > 0 and not dest[-1].tail:
            if dest[-1].tag == 'br':
                dest[-1].tail = NBSP
            elif len(dest[-1]) > 0 and dest[-1][-1].tag == 'br' and not dest[-1][-1].tail:
                dest[-1][-1].tail = NBSP

        return dest

    def wrap_elems(self, elems: Sequence[HtmlElement], wrapper: HtmlElement) -> HtmlElement:
        p = elems[0].getparent()
        assert p is not None  # elems are always inside the body
        idx = p.index(elems[0])
        p.insert(idx, wrapper)
        wrapper.tail = elems[-1].tail
        elems[-1].tail = None
        for elem in elems:
            try:
                p.remove(elem)
            except ValueError:
                # Probably a hyperlink that spans multiple
                # paragraphs,theoretically we should break this up into
                # multiple hyperlinks, but I can't be bothered.
                cast('HtmlElement', elem.getparent()).remove(elem)  # elem is inside some other paragraph
            wrapper.append(elem)
        return wrapper

    def resolve_links(self) -> None:
        self.resolved_link_map: dict[_Element, HtmlElement] = {}
        for hyperlink, spans in self.link_map.items():
            relationships_by_id = self.link_source_map[hyperlink]
            span = spans[0]
            if len(spans) > 1:
                span = self.wrap_elems(spans, SPAN())
            span.tag = 'a'
            self.resolved_link_map[hyperlink] = span
            tgt = self.namespace.get(hyperlink, 'w:tgtFrame')
            if tgt:
                span.set('target', tgt)
            tt = self.namespace.get(hyperlink, 'w:tooltip')
            if tt:
                span.set('title', tt)
            rid = self.namespace.get(hyperlink, 'r:id')
            anchor = self.namespace.get(hyperlink, 'w:anchor')
            if rid and rid in relationships_by_id:
                span.set('href', url_with_fragment(relationships_by_id[rid], anchor))
                continue
            if anchor and anchor in self.anchor_map:
                span.set('href', '#' + self.anchor_map[anchor])
                continue
            self.log.warn(f'Hyperlink with unknown target (rid={rid}, anchor={anchor}), ignoring')
            # hrefs that point nowhere give epubcheck a hernia. The element
            # should be styled explicitly by Word anyway.
            # span.set('href', '#')
        rmap = {v: k for k, v in self.object_map.items()}
        for hyperlink, runs in self.fields.hyperlink_fields:
            spans = [rmap[r] for r in runs if r in rmap]
            if not spans:
                continue
            span = spans[0]
            if len(spans) > 1:
                span = self.wrap_elems(spans, SPAN())
            span.tag = 'a'
            tgt = hyperlink.get('target', None)
            if tgt:
                span.set('target', tgt)
            tt = hyperlink.get('title', None)
            if tt:
                span.set('title', tt)
            url = hyperlink.get('url', None)
            anchor = hyperlink.get('anchor', None)
            if not url:
                if anchor in self.anchor_map:
                    span.set('href', '#' + self.anchor_map[anchor])
                    continue
                self.log.warn(f'Hyperlink field with unknown anchor: {anchor}')
            else:
                if url in self.anchor_map:
                    span.set('href', '#' + self.anchor_map[url])
                    continue
                span.set('href', url_with_fragment(url, anchor))

        for img, link, relationships_by_id in self.images.links:
            parent = img.getparent()
            assert parent is not None  # images are always inside a span
            idx = parent.index(img)
            a = A(img)
            a.tail, img.tail = img.tail, None
            parent.insert(idx, a)
            tgt = link.get('target', None)
            if tgt:
                a.set('target', tgt)
            tt = link.get('title', None)
            if tt:
                a.set('title', tt)
            rid = link['id']
            if rid in relationships_by_id:
                dest = relationships_by_id[rid]
                if dest.startswith('#'):
                    if dest[1:] in self.anchor_map:
                        a.set('href', '#' + self.anchor_map[dest[1:]])
                else:
                    a.set('href', dest)

    def convert_rubies(self) -> None:
        # Phonetic guides (furigana) have the ruby text before the base text,
        # convert them to <ruby>base text<rt>ruby text</rt></ruby>
        if not self.rubies:
            return
        rmap = {v: k for k, v in self.object_map.items()}
        for ruby in self.rubies:
            base = [rmap[r] for r in self.namespace.XPath('./w:rubyBase//w:r')(ruby) if r in rmap]
            text = [rmap[r] for r in self.namespace.XPath('./w:rt//w:r')(ruby) if r in rmap]
            if not base or not any(span.text or len(span) for span in text):
                continue
            wrapper = self.wrap_elems(self.outermost_wrappers(base), RUBY())
            rt = RT()
            for span in self.outermost_wrappers(text):
                cast('HtmlElement', span.getparent()).remove(span)  # spans are always inside the body
                rt.append(span)
            wrapper.append(rt)

    def outermost_wrappers(self, spans: list[HtmlElement]) -> list[HtmlElement]:
        # Replace spans that are the only contents of a wrapper element, such as
        # a link, by the wrapper, so that moving them does not empty it
        members = set(spans)
        ans: list[HtmlElement] = []
        for elem in spans:
            parent = elem.getparent()
            # Paragraphs are in object_map, wrapper elements are not
            while parent is not None and parent not in self.object_map and all(c in members for c in parent):
                members.add(parent)
                elem, parent = parent, parent.getparent()
            if elem not in ans:
                ans.append(elem)
        return ans

    def read_custom_note_mark(self, ref: _Element) -> str | None:
        # The custom mark for a note reference is the text that follows the
        # reference, usually in the same run, but possibly in the next one.
        # It is used as the text of the reference instead of the note number.
        run = ref.getparent()
        if run is None:
            return None
        nxt = run.getnext()
        candidates = list(self.namespace.XPath('./following-sibling::w:t')(ref))
        if nxt is not None and self.namespace.is_tag(nxt, 'w:r'):
            candidates += self.namespace.XPath('./w:t')(nxt)
        for t in candidates:
            if t.text and t.text.strip():
                self.custom_note_marks.add(t)
                return t.text.strip()
        return None

    def convert_run(self, run: _Element) -> HtmlElement:
        ans = SPAN()
        self.object_map[ans] = run
        text = Text(ans, 'text', [])

        for child in run:
            if self.namespace.is_tag(child, 'w:t'):
                if not child.text or child in self.custom_note_marks:
                    continue
                space = child.get(XML('space'), None)
                preserve = False
                ctext = child.text
                if space != 'preserve':
                    # Remove leading and trailing whitespace. Word ignores
                    # leading and trailing whitespace without preserve unless
                    # the element is only whitespace.
                    stripped = ctext.strip(' \n\r\t')
                    if stripped:
                        ctext = stripped
                # Only use a <span> with white-space:pre-wrap if this element
                # actually needs it, i.e. if it has more than one
                # consecutive space or it has newlines or tabs.
                multi_spaces = self.ms_pat.search(ctext) is not None
                preserve = multi_spaces or self.ws_pat.search(ctext) is not None
                if preserve:
                    text.add_elem(SPAN(ctext, style='white-space:pre-wrap'))
                    ans.append(text.elem)
                else:
                    text.buf.append(ctext)
            elif self.namespace.is_tag(child, 'w:cr'):
                text.add_elem(BR())
                ans.append(text.elem)
            elif self.namespace.is_tag(child, 'w:br'):
                typ = self.namespace.get(child, 'w:type')
                if typ in {'column', 'page'}:
                    br = BR(style='page-break-after:always')
                else:
                    clear = self.namespace.get(child, 'w:clear')
                    if clear in {'all', 'left', 'right'}:
                        br = BR(style='clear:{}'.format('both' if clear == 'all' else clear))
                    else:
                        br = BR()
                text.add_elem(br)
                ans.append(text.elem)
            elif self.namespace.is_tag(child, 'w:drawing') or self.namespace.is_tag(child, 'w:pict'):
                for img in self.images.to_html(child, self.current_page, self.docx, self.dest_dir):
                    text.add_elem(img)
                    ans.append(text.elem)
            elif self.namespace.is_tag(child, 'w:footnoteReference') or self.namespace.is_tag(child, 'w:endnoteReference'):
                custom_mark = None
                if self.namespace.get(child, 'w:customMarkFollows') in {'1', 'true', 'on'}:
                    custom_mark = self.read_custom_note_mark(child)
                anchor, name = self.footnotes.get_ref(child, custom_mark)
                if anchor and name:
                    l = A(name, id=f'back_{anchor}', href='#' + anchor, title=name)
                    l.set('class', 'noteref')
                    l.set('role', 'doc-noteref')
                    text.add_elem(l)
                    ans.append(text.elem)
                    ans.set('data-noteref-container', self.uuid)
            elif self.namespace.is_tag(child, 'w:tab'):
                spaces = math.ceil((self.settings.default_tab_stop / 36) * 6)
                text.add_elem(SPAN(NBSP * spaces))
                ans.append(text.elem)
                ans[-1].set('class', 'tab')
            elif self.namespace.is_tag(child, 'w:noBreakHyphen'):
                text.buf.append('\u2011')
            elif self.namespace.is_tag(child, 'w:softHyphen'):
                text.buf.append('\u00ad')
        if text.buf:
            setattr(text.elem, text.attr, ''.join(text.buf))

        style = self.styles.resolve_run(run)
        if style.vert_align in {'superscript', 'subscript'}:
            if ans.text or len(ans):
                ans.set('data-docx-vert', 'sup' if style.vert_align == 'superscript' else 'sub')
        if style.lang is not inherit:
            lang = html_lang(cast('str', style.lang))  # not inherit
            if lang is not None and lang != self.doc_lang:
                ans.set('lang', lang)
        if style.rtl is True:
            ans.set('dir', 'rtl')
        if is_symbol_font(style.font_family):
            for elem in text:
                if elem.text:
                    # is_symbol_font() is True only for str font families
                    elem.text = map_symbol_text(elem.text, cast('str', style.font_family))
                if elem.tail:
                    elem.tail = map_symbol_text(elem.tail, cast('str', style.font_family))
            style.font_family = 'sans-serif'
        return ans

    def add_frame(self, html_obj: HtmlElement, style: Frame | Inherit) -> None:
        last_run = self.framed[-1]
        if style is inherit:
            if last_run:
                self.framed.append([])
            return

        if last_run:
            if last_run[-1][1] == style:
                last_run.append((html_obj, style))
            else:
                self.framed[-1].append((html_obj, style))
        else:
            last_run.append((html_obj, style))

    def apply_frames(self) -> None:
        for run in filter(None, self.framed):
            style = cast('Frame', run[0][1])  # add_frame() does not add inherit
            paras = tuple(x[0] for x in run)
            parent = paras[0].getparent()
            assert parent is not None  # paras are always inside the body
            idx = parent.index(paras[0])
            frame = DIV(*paras)
            parent.insert(idx, frame)
            self.framed_map[frame] = css = style.css(self.page_map[self.object_map[paras[0]]])
            self.styles.register(css, 'frame')

        if not self.block_runs:
            return
        rmap = {v: k for k, v in self.object_map.items()}
        for border_style, blocks in self.block_runs:
            paras = tuple(rmap[p] for p in blocks)
            for p in paras:
                if p.tag == 'li':
                    has_li = True
                    break
            else:
                has_li = False
            parent = paras[0].getparent()
            assert parent is not None  # paras are always inside the body
            if parent.tag in ('ul', 'ol'):
                ul = parent
                parent = ul.getparent()
                assert parent is not None
                idx = parent.index(ul)
                frame = DIV(ul)
            elif has_li:

                def top_level_tag(x: HtmlElement) -> HtmlElement:
                    while True:
                        q = x.getparent()
                        if q is parent or q is None:  # ruff: ignore[function-uses-loop-variable]
                            break
                        x = q
                    return x

                paras = tuple(map(top_level_tag, paras))
                idx = parent.index(paras[0])
                frame = DIV(*paras)
            else:
                idx = parent.index(paras[0])
                frame = DIV(*paras)
            parent.insert(idx, frame)
            self.framed_map[frame] = css = border_style.css
            self.styles.register(css, 'frame')

    def mark_block_runs(self, paras: list[_Element]) -> None:

        def update_max_margin(maxima: dict[str, float], val: object) -> None:
            # Margins are CSS lengths such as 12pt or 1.5em, see read_indent()
            if isinstance(val, str):
                m = re.match(r'(-?[0-9.]+)(pt|em)$', val)
                if m is not None:
                    try:
                        num = float(m.group(1))
                    except ValueError:
                        return
                    maxima[m.group(2)] = max(num, maxima.get(m.group(2), num))

        def max_margin(maxima: dict[str, float]) -> str | float:
            # Lengths in different units cannot be compared, prefer pt
            for unit in ('pt', 'em'):
                if unit in maxima and maxima[unit] > 0:
                    return f'{maxima[unit]:.3g}{unit}'
            return 0

        def process_run(run: list[_Element]) -> None:
            max_left: dict[str, float] = {}
            max_right: dict[str, float] = {}
            has_visible_border = None
            for p in run:
                style = self.styles.resolve_paragraph(p)
                if has_visible_border is None:
                    has_visible_border = style.has_visible_border()
                update_max_margin(max_left, style.margin_left)
                update_max_margin(max_right, style.margin_right)
                if has_visible_border:
                    style.margin_left = style.margin_right = inherit
                if p is not run[0]:
                    style.padding_top = 0
                else:
                    border_style = style.clone_border_styles()
                    if has_visible_border:
                        border_style.margin_top, style.margin_top = style.margin_top, inherit
                if p is not run[-1]:
                    style.padding_bottom = 0
                elif has_visible_border:
                    border_style.margin_bottom, style.margin_bottom = style.margin_bottom, inherit
                style.clear_borders()
                if p is not run[-1]:
                    style.apply_between_border()
            if has_visible_border:
                border_style.margin_left, border_style.margin_right = max_margin(max_left), max_margin(max_right)
                self.block_runs.append((border_style, run))

        run: list[_Element] = []
        for p in paras:
            if run and self.frame_map.get(p) == self.frame_map.get(run[-1]):
                style = self.styles.resolve_paragraph(p)
                last_style = self.styles.resolve_paragraph(run[-1])
                if style.has_identical_borders(last_style):
                    run.append(p)
                    continue
            if len(run) > 1:
                process_run(run)
            run = [p]
        if len(run) > 1:
            process_run(run)


if __name__ == '__main__':
    import shutil

    from calibre.utils.logging import default_log

    default_log.filter_level = default_log.DEBUG
    dest_dir = os.path.join(os.getcwd(), 'docx_input')
    if os.path.exists(dest_dir):
        shutil.rmtree(dest_dir)
    os.mkdir(dest_dir)
    Convert(sys.argv[-1], dest_dir=dest_dir, log=default_log)()
