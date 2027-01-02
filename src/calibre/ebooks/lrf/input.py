#!/usr/bin/env python
# License: GPLv3 Copyright: 2009, Kovid Goyal <kovid@kovidgoyal.net>

"""
Convert the XML representation of an LRF file, as produced by :class:`calibre.ebooks.lrf.lrfparser.LRFDocument`, to HTML.
"""

import operator
import textwrap
from copy import copy, deepcopy
from typing import TYPE_CHECKING

from lxml import etree

from calibre import guess_type
from calibre.ebooks.oeb.base import CALIBRE_NS, DC11_NS, NCX_NS, OPF2_NS
from calibre.utils.xml_parse import append_text

if TYPE_CHECKING:
    import unittest
    from collections.abc import Iterator

    from calibre.utils.logging import Log


class Canvas:
    def __init__(self, doc: etree._Element, styles: Styles, text_block: TextBlock, log: Log) -> None:
        self.doc = doc
        self.styles = styles
        self.text_block = text_block
        self.log = log
        self.processed: set[str] = set()

    def convert(self, input_node: etree._Element, output_parent: etree._Element) -> None:
        cid = input_node.get('objid', None)
        if cid is None or cid in self.processed:
            return
        self.processed.add(cid)
        input_node = self.doc.xpath(f'//Canvas[@objid="{cid}"]')[0]

        objects = list(self.get_objects(input_node))
        if len(objects) == 1 and objects[0][0].tag == 'ImageBlock':
            self.image_page(input_node, objects[0][0], output_parent)
        else:
            canvases = [input_node]
            for x in input_node.itersiblings():
                if x.tag == 'Canvas':
                    oid = x.get('objid', None)
                    if oid is not None:
                        canvases.append(x)
                        self.processed.add(oid)
                else:
                    break

            table = etree.Element('table')
            table.text = '\n\t'
            for canvas in canvases:
                oid = canvas.get('objid')
                tr = table.makeelement('tr')
                tr.set('id', oid)
                tr.tail = '\n\t'
                table.append(tr)
                for obj, x, y in self.get_objects(canvas):
                    if obj.tag != 'TextBlock':
                        self.log.warn(obj.tag, 'elements in Canvas not supported')
                        continue
                    td = table.makeelement('td')
                    self.text_block.render_block(obj, td)
                    tr.append(td)
            output_parent.append(table)

    def image_page(self, input_node: etree._Element, block: etree._Element, output_parent: etree._Element) -> None:
        div = etree.Element('div')
        div.set('id', input_node.get('objid', 'scuzzy'))
        div.set('class', 'image_page')
        width = self.styles.to_num(block.get('xsize', None))
        height = self.styles.to_num(block.get('ysize', None))
        img = div.makeelement('img')
        if width is not None:
            img.set('width', str(int(width)))
        if height is not None:
            img.set('height', str(int(height)))
        ref = block.get('refstream', None)
        if ref is not None:
            imstr = self.doc.xpath(f'//ImageStream[@objid="{ref}"]')
            if imstr:
                src = imstr[0].get('file', None)
                if src:
                    img.set('src', src)
        div.append(img)
        output_parent.append(div)

    def get_objects(self, node: etree._Element) -> Iterator[tuple[etree._Element, int, int]]:
        for x in node.xpath('descendant::PutObj[@refobj and @x1 and @y1]'):
            objs = node.xpath('//*[@objid="{}"]'.format(x.get('refobj')))
            x, y = map(self.styles.to_num, (x.get('x1'), x.get('y1')))
            if objs and x is not None and y is not None:
                yield objs[0], int(x), int(y)


class TextBlock:
    def __init__(self, styles: Styles, char_button_map: dict[str, str], plot_map: dict[str, str], log: Log) -> None:
        self.styles = styles
        self.log = log
        self.char_button_map = char_button_map
        self.plot_map = plot_map

    def convert(self, input_node: etree._Element, output_parent: etree._Element) -> None:
        # Rendering can change the block
        input_node = deepcopy(input_node)
        div = etree.Element('div')
        self.render_block(input_node, div)
        output_parent.append(div)

    def render_block(self, node: etree._Element, root: etree._Element) -> None:
        ts = node.get('textstyle', None)
        classes = []
        bs = node.get('blockstyle')
        if bs in self.styles.block_style_map:
            classes.append(f'bs{self.styles.block_style_map[bs]}')
        if ts in self.styles.text_style_map:
            classes.append(f'ts{self.styles.text_style_map[ts]}')
        if classes:
            root.set('class', ' '.join(classes))
        objid = node.get('objid', None)
        if objid:
            root.set('id', objid)
        root.text = node.text
        self.root = root
        self.parent = root
        self.add_text_to = (self.parent, 'text')
        self.fix_deep_nesting(node)
        for child in node:
            self.process_child(child)

    def fix_deep_nesting(self, node: etree._Element) -> None:
        deepest = 1

        def depth(node: etree._Element) -> int:
            parent = node.getparent()
            ans = 1
            while parent is not None:
                ans += 1
                parent = parent.getparent()
            return ans

        for span in node.xpath('descendant::Span'):
            d = depth(span)
            if d > deepest:
                deepest = d
                if d > 500:
                    break

        if deepest < 500:
            return

        self.log.warn('Found deeply nested spans. Flattening.')
        # with open('/t/before.xml', 'wb') as f:
        #     f.write(etree.tostring(node, method='xml'))

        spans = [(depth(span), span) for span in node.xpath('descendant::Span')]
        spans.sort(key=operator.itemgetter(0), reverse=True)

        for span_depth, span in spans:
            if span_depth < 3:
                continue
            p = span.getparent()
            gp = p.getparent()
            idx = p.index(span)
            pidx = gp.index(p)
            children = list(p)[idx:]
            t = children[-1].tail
            t = t or ''
            children[-1].tail = t + (p.tail or '')
            p.tail = ''
            pattrib = dict(**p.attrib) if p.tag == 'Span' else {}
            for child in children:
                p.remove(child)
                if pattrib and child.tag == 'Span':
                    attrib = copy(pattrib)
                    attrib.update(child.attrib)
                    child.attrib.update(attrib)

            for child in reversed(children):
                gp.insert(pidx + 1, child)

        # with open('/t/after.xml', 'wb') as f:
        #     f.write(etree.tostring(node, method='xml'))

    def add_text(self, text: str | None) -> None:
        if text:
            if getattr(self.add_text_to[0], self.add_text_to[1]) is None:
                setattr(self.add_text_to[0], self.add_text_to[1], '')
            setattr(self.add_text_to[0], self.add_text_to[1], getattr(self.add_text_to[0], self.add_text_to[1]) + text)

    def process_container(self, child: etree._Element, tgt: etree._Element) -> None:
        idx = self.styles.get_text_styles(child)
        if idx is not None:
            tgt.set('class', f'ts{idx}')
        self.parent.append(tgt)
        orig_parent = self.parent
        self.parent = tgt
        self.add_text_to = (self.parent, 'text')
        self.add_text(child.text)
        for gchild in child:
            self.process_child(gchild)
        self.parent = orig_parent
        self.add_text_to = (tgt, 'tail')
        self.add_text(child.tail)

    def process_child(self, child: etree._Element) -> None:
        if child.tag == 'CR':
            if self.parent == self.root or self.parent.tag == 'p':
                self.parent = self.root.makeelement('p')
                self.root.append(self.parent)
                self.add_text_to = (self.parent, 'text')
            else:
                br = self.parent.makeelement('br')
                self.parent.append(br)
                self.add_text_to = (br, 'tail')
            self.add_text(child.tail)
        elif child.tag in ('P', 'Span', 'EmpLine', 'NoBR'):
            span = self.root.makeelement('span')
            if child.tag == 'EmpLine':
                td = 'underline' if child.get('emplineposition', 'before') == 'before' else 'overline'
                span.set('style', 'text-decoration: ' + td)
            self.process_container(child, span)
        elif child.tag == 'Sup':
            sup = self.root.makeelement('sup')
            self.process_container(child, sup)
        elif child.tag == 'Sub':
            sub = self.root.makeelement('sub')
            self.process_container(child, sub)
        elif child.tag == 'Italic':
            sup = self.root.makeelement('i')
            self.process_container(child, sup)
        elif child.tag == 'CharButton':
            a = self.root.makeelement('a')
            oid = child.get('refobj', None)
            if oid in self.char_button_map:
                a.set('href', self.char_button_map[oid])
            self.process_container(child, a)
        elif child.tag == 'Plot':
            xsize = self.styles.to_num(child.get('xsize', None), 166 / 720)
            ysize = self.styles.to_num(child.get('ysize', None), 166 / 720)
            img = self.root.makeelement('img')
            if xsize is not None:
                img.set('width', str(int(xsize)))
            if ysize is not None:
                img.set('height', str(int(ysize)))
            ro = child.get('refobj', None)
            if ro in self.plot_map:
                img.set('src', self.plot_map[ro])
            self.parent.append(img)
            self.add_text_to = (img, 'tail')
            self.add_text(child.tail)
        else:
            self.log.warn('Unhandled Text element:', child.tag)


class Styles:
    def __init__(self) -> None:
        self.text_styles: list[dict[str, str]] = []
        self.block_styles: list[dict[str, str]] = []
        self.text_style_map: dict[str | None, int] = {}
        self.block_style_map: dict[str | None, int] = {}
        self.CSS = textwrap.dedent('''
        .image_page { text-align:center }
        ''')

    def stylesheet(self) -> str:
        def join(style: dict[str, str]) -> str:
            ans = [f'{k} : {v};' for k, v in style.items()]
            if ans:
                ans[-1] = ans[-1][:-1]
            return '\n\t'.join(ans)

        ans = [self.CSS]
        for w, sel in [(self.text_styles, 'ts'), (self.block_styles, 'bs')]:
            for i, s in enumerate(w):
                if s:
                    ans.append(f'.{sel}{i} {{\n\t{join(s)}\n}}\n\n')
        return ''.join(ans)

    def add_style(self, input_node: etree._Element) -> None:
        "Add the style defined by a <TextStyle> or <BlockStyle> element"
        if input_node.tag == 'TextStyle':
            idx = self.get_text_styles(input_node)
            if idx is not None:
                self.text_style_map[input_node.get('objid')] = idx
        else:
            idx = self.get_block_styles(input_node)
            self.block_style_map[input_node.get('objid')] = idx

    def px_to_pt(self, px: str | None) -> float | None:
        if px is None:
            return None
        try:
            return float(px) * 72 / 166
        except ValueError:
            return None

    def color(self, val: str | None) -> str | None:
        try:
            ival = int(val, 16)  # ty: ignore[invalid-argument-type] None raises TypeError, handled below
            r, g, b, a = ival & 0xFF, (ival >> 8) & 0xFF, (ival >> 16) & 0xFF, (ival >> 24) & 0xFF
            if a == 255:
                return None
            if a == 0:
                return f'rgb({r},{g},{b})'
            return f'rgba({r},{g},{b},{1.0 - a / 255.0:f})'
        except Exception:
            return None

    def get_block_styles(self, node: etree._Element) -> int:
        ans: dict[str, str] = {}
        sm = self.px_to_pt(node.get('sidemargin', None))
        if sm is not None:
            ans['margin-left'] = ans['margin-right'] = f'{sm:f}pt'
        ts = self.px_to_pt(node.get('topskip', None))
        if ts is not None:
            ans['margin-top'] = f'{ts:f}pt'
        fs = self.px_to_pt(node.get('footskip', None))
        if fs is not None:
            ans['margin-bottom'] = f'{fs:f}pt'
        fw = self.px_to_pt(node.get('framewidth', None))
        if fw is not None:
            ans['border-width'] = f'{fw:f}pt'
            ans['border-style'] = 'solid'
        fc = self.color(node.get('framecolor', None))
        if fc is not None:
            ans['border-color'] = fc
        bc = self.color(node.get('bgcolor', None))
        if bc is not None:
            ans['background-color'] = bc
        if ans not in self.block_styles:
            self.block_styles.append(ans)
        return self.block_styles.index(ans)

    def to_num(self, val: str | None, factor: float = 1.0) -> float | None:
        try:
            return float(val) * factor  # ty: ignore[invalid-argument-type] None raises TypeError, handled below
        except Exception:
            return None

    def get_text_styles(self, node: etree._Element) -> int | None:
        ans: dict[str, str] = {}
        fs = self.to_num(node.get('fontsize', None), 0.1)
        if fs is not None:
            ans['font-size'] = f'{fs:f}pt'
        fw = self.to_num(node.get('fontweight', None))
        if fw is not None:
            ans['font-weight'] = 'bold' if fw >= 700 else 'normal'
        # fn = getattr(obj, 'fontfacename', None)
        # if fn is not None:
        #     fn = cls.FONT_MAP[fn]
        #     item('font-family: %s;'%fn)
        fg = self.color(node.get('textcolor', None))
        if fg is not None:
            ans['color'] = fg
        bg = self.color(node.get('textbgcolor', None))
        if bg is not None:
            ans['background-color'] = bg
        al = node.get('align', None)
        if al is not None:
            all = dict(head='left', center='center', foot='right')
            ans['text-align'] = all.get(al, 'left')
        # lh = self.to_num(node.get('linespace', None), 0.1)
        # if lh is not None:
        #     ans['line-height'] = '%fpt'%lh
        pi = self.to_num(node.get('parindent', None), 0.1)
        if pi is not None:
            ans['text-indent'] = f'{pi:f}pt'
        if not ans:
            return None
        if ans not in self.text_styles:
            self.text_styles.append(ans)
        return self.text_styles.index(ans)


NCX_META = (('dtb:uid', 'uid'), ('dtb:depth', '1'), ('dtb:generator', 'calibre'), ('dtb:totalPageCount', '0'), ('dtb:maxPageNumber', '0'))


def OPF(name: str) -> str:
    return f'{{{OPF2_NS}}}{name}'


def DC(name: str) -> str:
    return f'{{{DC11_NS}}}{name}'


def NCX(name: str) -> str:
    return f'{{{NCX_NS}}}{name}'


def string(elem: etree._Element) -> str:
    return etree.tostring(elem, method='text', encoding='unicode', with_tail=False)


class Converter:
    """
    Convert the XML representation of an LRF file to a book with an HTML file for every page, an OPF file,
    an NCX Table of Contents and a stylesheet.
    """

    def __init__(self, doc: etree._Element, char_button_map: dict[str, str], plot_map: dict[str, str], log: Log) -> None:
        self.doc = doc
        self.log = log
        self.styles = Styles()
        self.text_block = TextBlock(self.styles, char_button_map, plot_map, log)
        self.canvas = Canvas(doc, self.styles, self.text_block, log)

    def convert(self) -> dict[str, bytes]:
        "Returns a map of file names to the contents of the files. The OPF file is named content.opf."
        pages = self.doc.xpath('//Page')
        ans = {
            'content.opf': etree.tostring(self.opf(pages)),
            'toc.ncx': etree.tostring(self.ncx(), encoding='utf-8', xml_declaration=True, pretty_print=True),
        }
        for name, html in self.convert_pages(pages).items():
            ans[name] = etree.tostring(html, encoding='utf-8', xml_declaration=True)
        ans['styles.css'] = self.styles.stylesheet().encode('utf-8')
        return ans

    def convert_pages(self, pages: list[etree._Element]) -> dict[str, etree._Element]:
        "Returns a map of file names to HTML for the pages"
        doc = self.doc
        # The styles are needed to convert the pages
        for style in doc.xpath('//TextStyle|//BlockStyle'):
            self.styles.add_style(style)
        title_elem = next(doc.iter('Title'), None)
        title = '' if title_elem is None else string(title_elem)
        return {page.get('objid', '') + '.xhtml': self.page(page, title) for page in pages}

    # OPF {{{

    def opf(self, pages: list[etree._Element]) -> etree._Element:
        doc = self.doc
        package = etree.Element(OPF('package'), nsmap={None: OPF2_NS, 'dc': DC11_NS, 'opf': OPF2_NS, 'calibre': CALIBRE_NS}, version='2.0')
        metadata = etree.SubElement(package, OPF('metadata'))
        for info in doc.xpath('//BookInformation/Info/BookInfo'):
            self.metadata(info, metadata, 'Title', 'title')
            self.metadata(info, metadata, 'Author', 'creator', 'aut')
            self.metadata(info, metadata, 'Publisher', 'publisher')
            for x in info.xpath('Category|Classification'):
                if text := string(x):
                    etree.SubElement(metadata, DC('subject')).text = text
        for info in doc.xpath('//BookInformation/Info/DocInfo'):
            for x in info.iterchildren('Language'):
                etree.SubElement(metadata, DC('language')).text = string(x) or None
            self.metadata(info, metadata, 'Producer', 'creator', 'bkp')

        manifest = etree.SubElement(package, OPF('manifest'))

        def item(item_id: str, media_type: str, href: str) -> None:
            etree.SubElement(manifest, OPF('item'), {'id': item_id, 'media-type': media_type, 'href': href})

        for page in pages:
            page_id = page.get('objid', '')
            item(page_id, 'application/xhtml+xml', page_id + '.xhtml')
        for resource in doc.xpath('//ImageStream') + doc.xpath('//RegistFont'):
            name = resource.get('file')
            item(resource.get('objid', ''), (name and guess_type(name)[0]) or 'application/octet-stream', name or '')
        item('ncx', 'application/x-dtbncx+xml', 'toc.ncx')
        item('styles', 'text/css', 'styles.css')

        spine = etree.SubElement(package, OPF('spine'), toc='ncx')
        for page in pages:
            etree.SubElement(spine, OPF('itemref'), idref=page.get('objid', ''))
        return package

    def metadata(self, info: etree._Element, dest: etree._Element, tag: str, dc_tag: str, role: str | None = None) -> None:
        for src in info.iterchildren(tag):
            elem = etree.SubElement(dest, DC(dc_tag))
            if role is not None:
                elem.set(OPF('role'), role)
            if reading := src.get('reading'):
                elem.set(OPF('file-as'), reading)
            elem.text = string(src) or None

    # }}}

    def ncx(self) -> etree._Element:
        ncx = etree.Element(NCX('ncx'), nsmap={None: NCX_NS, 'calibre': CALIBRE_NS}, version='2005-1')
        head = etree.SubElement(ncx, NCX('head'))
        for name, content in NCX_META:
            etree.SubElement(head, NCX('meta'), name=name, content=content)
        etree.SubElement(etree.SubElement(ncx, NCX('docTitle')), NCX('text')).text = 'Table of Contents'
        nav_map = etree.SubElement(ncx, NCX('navMap'))
        for label in self.doc.xpath('//TOC/TocLabel'):
            # Comments are not counted
            index = sum(1 for _ in label.itersiblings('*', preceding=True))
            nav_point = etree.SubElement(nav_map, NCX('navPoint'), id=str(index), playOrder=str(index + 1))
            etree.SubElement(etree.SubElement(nav_point, NCX('navLabel')), NCX('text')).text = string(label) or None
            etree.SubElement(nav_point, NCX('content'), src='{}.xhtml#{}'.format(label.get('refpage', ''), label.get('refobj', '')))
        return ncx

    # Pages {{{

    def page(self, page: etree._Element, title: str) -> etree._Element:
        html = etree.Element('html')
        head = etree.SubElement(html, 'head')
        etree.SubElement(head, 'title').text = title or None
        etree.SubElement(head, 'link', rel='stylesheet', type='text/css', href='styles.css')
        body = etree.SubElement(html, 'body')
        body.set('class', 'body')
        self.apply(page, body)
        return html

    def apply(self, elem: etree._Element, dest: etree._Element) -> None:
        "Convert the children of elem appending the result to dest"
        if elem.text:
            append_text(dest, elem.text)
        for child in elem:
            match child.tag:
                case 'TextBlock':
                    self.text_block.convert(child, dest)
                case 'ImageBlock':
                    self.canvas.image_page(child, child, dest)
                case 'Canvas':
                    self.canvas.convert(child, dest)
                case 'RuledLine':
                    etree.SubElement(dest, 'hr')
                case str():
                    # Unknown elements are replaced by their content
                    self.apply(child, dest)
            if child.tail:
                append_text(dest, child.tail)

    # }}}


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre.utils.logging import DevNull
    from calibre.utils.xml_parse import safe_xml_fromstring

    class LRFInputTest(unittest.TestCase):
        def converter(self, main: str, rest: str = '', char_button_map: dict[str, str] | None = None, plot_map: dict[str, str] | None = None) -> Converter:
            doc = safe_xml_fromstring(f'<BBeBXylog><Main>{main}</Main>{rest}</BBeBXylog>', recover=False)
            return Converter(doc, char_button_map or {}, plot_map or {}, DevNull())

        def body(self, page: str, rest: str = '', char_button_map: dict[str, str] | None = None, plot_map: dict[str, str] | None = None) -> str:
            c = self.converter(f'<Page objid="p">{page}</Page>', rest, char_button_map, plot_map)
            body = c.convert_pages(c.doc.xpath('//Page'))['p.xhtml'][1]
            self.assertEqual(body.get('class'), 'body')
            return (body.text or '') + ''.join(etree.tostring(x, encoding='unicode') for x in body)

        def test_lrf_book_files(self) -> None:
            files = self.converter(
                '<Page objid="1"/><Page objid="2"/>',
                '<BookInformation><Info><BookInfo><Title reading="r">T<x>1</x></Title><Author reading="">A</Author><Publisher>P</Publisher>'
                '<Classification>c1</Classification><Category/><Category>c2</Category></BookInfo>'
                '<DocInfo><Language>en</Language><Producer>B</Producer></DocInfo></Info>'
                '<TOC><TocLabel refpage="1" refobj="5">One</TocLabel><TocLabel refpage="2" refobj="6">Two</TocLabel></TOC></BookInformation>'
                '<Objects><ImageStream objid="3" file="i.png"/><RegistFont objid="4" file="f.unknown-type"/></Objects>',
            ).convert()
            self.assertEqual(set(files), {'content.opf', 'toc.ncx', 'styles.css', '1.xhtml', '2.xhtml'})
            opf = safe_xml_fromstring(files['content.opf'], recover=False)

            namespaces = {'opf': OPF2_NS, 'dc': DC11_NS}

            def x(expr: str) -> list[str]:
                return opf.xpath(expr, namespaces=namespaces)

            self.assertEqual(x('/opf:package/opf:metadata/*/text()'), ['T1', 'A', 'P', 'c1', 'c2', 'en', 'B'])
            self.assertEqual(x('//dc:title/@opf:file-as'), ['r'])
            self.assertEqual([(c.get(OPF('role')), c.get(OPF('file-as'))) for c in opf.iter(DC('creator'))], [('aut', None), ('bkp', None)])
            self.assertEqual(x('//dc:subject/text()'), ['c1', 'c2'])
            self.assertEqual(
                [(i.get('id'), i.get('href'), i.get('media-type')) for i in opf.iterfind('opf:manifest/opf:item', namespaces=namespaces)],
                [
                    ('1', '1.xhtml', 'application/xhtml+xml'),
                    ('2', '2.xhtml', 'application/xhtml+xml'),
                    ('3', 'i.png', 'image/png'),
                    ('4', 'f.unknown-type', 'application/octet-stream'),
                    ('ncx', 'toc.ncx', 'application/x-dtbncx+xml'),
                    ('styles', 'styles.css', 'text/css'),
                ],
            )
            self.assertEqual(x('/opf:package/opf:spine[@toc="ncx"]/opf:itemref/@idref'), ['1', '2'])
            ncx = safe_xml_fromstring(files['toc.ncx'], recover=False)
            self.assertEqual(
                [
                    (p.get('id'), p.get('playOrder'), p.xpath('string(n:navLabel/n:text)', namespaces={'n': NCX_NS}), p[1].get('src'))
                    for p in ncx.iter(NCX('navPoint'))
                ],
                [('0', '1', 'One', '1.xhtml#5'), ('1', '2', 'Two', '2.xhtml#6')],
            )
            page = safe_xml_fromstring(files['1.xhtml'], recover=False)
            self.assertEqual(page.xpath('string(/html/head/title)'), 'T1')
            self.assertEqual(page.xpath('/html/head/link/@href'), ['styles.css'])

        def test_lrf_page_content(self) -> None:
            styles = (
                '<Style><BlockStyle objid="b" sidemargin="166" bgcolor="00030201"/><TextStyle objid="t" fontsize="100" fontweight="700" align="foot"/>'
                '<TextStyle objid="empty"/></Style><Objects><ImageStream objid="s" file="i.png"/></Objects>'
            )
            c = self.converter('<Page objid="p"><TextBlock blockstyle="b" textstyle="t"><P><Span fontsize="120">a</Span></P></TextBlock></Page>', styles)
            # No white space is added between inline elements
            self.assertIn(b'<div class="bs0 ts0"><span><span class="ts1">a</span></span></div>', c.convert()['p.xhtml'])
            css = c.styles.stylesheet()
            self.assertEqual(
                self.body('<TextBlock blockstyle="b" textstyle="t"><P><Span fontsize="120">a</Span></P></TextBlock>', styles),
                '<div class="bs0 ts0"><span><span class="ts1">a</span></span></div>',
            )
            self.assertIn('.ts0 {\n\tfont-size : 10.000000pt;\n\tfont-weight : bold;\n\ttext-align : right\n}', css)
            self.assertIn('.ts1 {\n\tfont-size : 12.000000pt\n}', css)
            self.assertIn('.bs0 {\n\tmargin-left : 72.000000pt;\n\tmargin-right : 72.000000pt;\n\tbackground-color : rgb(1,2,3)\n}', css)

            for lrf, html in (
                # Text and unknown elements
                (
                    'a<X>b<RuledLine/>c</X><!-- d -->e',
                    'ab<hr/>ce',
                ),
                (
                    '<TextBlock objid="o" textstyle="empty">a<P>b</P><CR/>c<Italic>d<CR/>e</Italic><CR/>f</TextBlock>',
                    '<div id="o">a<span>b</span><p>c<i>d<br/>e</i></p><p>f</p></div>',
                ),
                (
                    '<TextBlock><Sup>a</Sup><Sub>b</Sub><NoBR>c</NoBR><EmpLine>d</EmpLine><EmpLine emplineposition="after">e</EmpLine>f</TextBlock>',
                    (
                        '<div><sup>a</sup><sub>b</sub><span>c</span><span style="text-decoration: underline">d</span>'
                        '<span style="text-decoration: overline">e</span>f</div>'
                    ),
                ),
                (
                    (
                        '<TextBlock><CharButton refobj="1">a</CharButton><CharButton refobj="2">b</CharButton>'
                        '<Plot refobj="3" xsize="720" ysize="1440"/>c<Plot/></TextBlock>'
                    ),
                    '<div><a href="x.xhtml#y">a</a><a>b</a><img width="166" height="332" src="i.png"/>c<img/></div>',
                ),
                (
                    '<ImageBlock objid="o" refstream="s" xsize="10" ysize="20.5"/><ImageBlock refstream="missing"/>',
                    '<div id="o" class="image_page"><img width="10" height="20" src="i.png"/></div><div id="scuzzy" class="image_page"><img/></div>',
                ),
                # A canvas containing only an image
                (
                    '<Canvas objid="c"><PutObj refobj="i" x1="0" y1="0"/></Canvas><ImageBlock objid="i" refstream="s"/>',
                    '<div id="c" class="image_page"><img src="i.png"/></div><div id="i" class="image_page"><img src="i.png"/></div>',
                ),
                # Adjacent canvases become the rows of a table and are output only once
                (
                    (
                        '<Canvas objid="1"><PutObj refobj="a" x1="0" y1="0"/><PutObj refobj="b" x1="0" y1="0"/><PutObj refobj="missing" x1="0" y1="0"/>'
                        '</Canvas><Canvas objid="2"><PutObj refobj="b" x1="x" y1="0"/></Canvas><TextBlock objid="a">a</TextBlock>'
                        '<TextBlock objid="b">b</TextBlock><Canvas objid="2"/><Canvas/>'
                    ),
                    '<table>\n\t<tr id="1"><td id="a">a</td><td id="b">b</td></tr>\n\t<tr id="2"/>\n\t</table><div id="a">a</div><div id="b">b</div>',
                ),
            ):
                self.assertEqual(self.body(lrf, styles, char_button_map={'1': 'x.xhtml#y'}, plot_map={'3': 'i.png'}), html, lrf)

    return unittest.defaultTestLoader.loadTestsFromTestCase(LRFInputTest)
