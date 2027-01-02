#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""Tests for the CSS handling of the conversion pipeline, which uses kgcss"""

import os
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

from kgcss import RuleType, Stylesheet
from lxml import etree

from calibre.ebooks.oeb.base import CSS_MIME, XHTML_MIME, OEBBook, rewrite_links, serialize
from calibre.utils.logging import DevNull

if TYPE_CHECKING:
    from collections.abc import Callable

    from calibre.ebooks.oeb.stylizer import FlatStylesheet, Stylizer

HTML = '<html xmlns="http://www.w3.org/1999/xhtml"><head>{head}</head><body>{body}</body></html>'


def make_book(files: dict[str, str]) -> OEBBook:
    oeb = OEBBook(DevNull())
    for i, (href, data) in enumerate(files.items()):
        oeb.manifest.add(f'id{i}', href, CSS_MIME if href.endswith('.css') else XHTML_MIME, data=data)
    return oeb


class ManifestCSS(unittest.TestCase):
    def test_parsing(self) -> None:
        oeb = make_book({
            'css/main.css': '@import "base.css" print; @import url(missing.css); @page { margin: 1em } a { color: red }',
            'css/base.css': 'p { background: url(../img/a.png) }',
        })
        sheet = oeb.manifest.hrefs['css/main.css'].data
        assert isinstance(sheet, Stylesheet)
        # Imports are inlined, wrapped in @media for their media, with their
        # URLs relative to the importing sheet, @page rules are removed. The
        # import of a missing sheet stays, first, as @import rules must be.
        self.assertEqual([r.type for r in sheet.rules if r.type is not RuleType.COMMENT], [RuleType.IMPORT, RuleType.MEDIA, RuleType.STYLE])
        media = sheet.rules.of_type(RuleType.MEDIA)[0]
        self.assertEqual(media.media.media_text, 'print')
        self.assertEqual(media.rules.of_type(RuleType.STYLE)[0].style['background'], 'url(../img/a.png)')
        # The missing sheet is kept as an @import
        self.assertEqual(sheet.rules.of_type(RuleType.IMPORT)[0].href, 'missing.css')
        # Serialized as UTF-8 bytes
        raw = serialize(sheet, CSS_MIME)
        self.assertIsInstance(raw, bytes)
        self.assertIn(b'a {\n  color: red;\n}', raw)
        self.assertEqual(oeb.manifest.hrefs['css/main.css'].bytes_representation, raw)

    def test_rewrite_links(self) -> None:
        root = etree.fromstring(
            HTML.format(
                head='<style>/* keep */ @import "a.css"; p { background: url(a.png) }  </style>',
                body='<p style="background: url( a.png ); color : red">x</p><p style="color: red">y</p>',
            )
        )

        def repl(url: str) -> str | None:
            return None if url == 'a.css' else 'img/' + url

        rewrite_links(root, repl)
        style, p1, p2 = root.iter('{*}style', '{*}p')
        # Only the URLs change, a None replacement leaves the URL as it is
        self.assertEqual(style.text, '/* keep */ @import "a.css"; p { background: url(img/a.png) }  ')
        self.assertEqual(p1.get('style'), 'background: url(img/a.png); color : red')
        self.assertEqual(p2.get('style'), 'color: red')


class StylizerTest(unittest.TestCase):
    def stylizer(self, body: str, css: str = '', head: str = '') -> Stylizer:
        from calibre.customize.ui import output_profiles
        from calibre.ebooks.oeb.stylizer import Stylizer

        profile = next(x for x in output_profiles() if x.short_name == 'default')
        oeb = make_book({'index.html': HTML.format(head='<link rel="stylesheet" href="s.css"/>' + head, body=body), 's.css': css, 'img/a.png': ''})
        item = oeb.manifest.hrefs['index.html']
        opts = SimpleNamespace(change_justification='original', output_profile=profile)
        root = item.data
        assert isinstance(root, etree._Element)
        return Stylizer(root, item.href, oeb, cast('OptionValues', opts), profile)

    def elem(self, s: Stylizer, eid: str) -> etree._Element:
        root = s.oeb.manifest.hrefs['index.html'].data
        assert isinstance(root, etree._Element)
        ans = root.xpath(f'//*[@id="{eid}"]')[0]
        assert isinstance(ans, etree._Element)
        return ans

    def test_img_size(self) -> None:
        s = self.stylizer(
            '<img id="a" src="img/a.png" class="a"/><img id="b" src="img/a.png" class="b"/>'
            '<img id="c" src="img/a.png" class="c"/><img id="d" src="img/a.png" class="d"/><img id="e" src="img/a.png" class="e"/>',
            '''
            img { width: 300pt; height: 300pt }
            .a { object-fit: contain }
            .b { object-fit: scale-down }
            .d { height: auto }
            .e { width: 30pt; height: 30pt; object-fit: scale-down }
            ''',
        )

        def size(eid: str, width: float, height: float) -> tuple[int, int]:
            w, h = s.style(self.elem(s, eid)).img_size(width, height)
            return round(w), round(h)

        self.assertEqual(size('a', 100, 200), (150, 300))
        self.assertEqual(size('a', 200, 100), (300, 150))
        # scale-down does not enlarge the image, 100px is 72pt at the 100 dpi of the default profile
        self.assertEqual(size('b', 100, 200), (72, 144))
        self.assertEqual(size('e', 100, 200), (15, 30))
        # Without object-fit the image is stretched to fill the box
        self.assertEqual(size('c', 100, 200), (300, 300))
        self.assertEqual(size('d', 100, 200), (300, 600))

    def test_cascade(self) -> None:
        s = self.stylizer(
            '<p id="a" class="Note">a</p><p id="1x">b</p><p id="c" class="2y">c</p><p id="d" style="color: green; mso-x: y">d</p>'
            '<p id="e" class="imp">e</p><p id="f" class="bad">f</p><p id="g" class="m">g</p>',
            r'''
            .note { color: blue }  /* ids and classes match case-insensitively */
            #\31 x { color: red }
            .\32 y { color: orange }
            .imp { color: navy !important } .imp { color: gray }
            p:hover { color: pink }
            a[x!=y], .bad { color: purple }
            .bad { font: some_font; font-family: X }
            @media screen { .m { color: teal } }
            @media print { .m { color: black } }
            @media (orientation: portrait) { .m { font-weight: bold } }
            @supports (display: grid) { .m { font-style: italic } }
            ''',
        )

        def color(eid: str) -> str | None:
            return s.style(self.elem(s, eid))._style.get('color')

        self.assertEqual(color('a'), 'blue')
        self.assertEqual(color('1x'), 'red')
        self.assertEqual(color('c'), 'orange')
        self.assertEqual(color('d'), 'green')
        self.assertNotIn('mso-x', s.style(self.elem(s, 'd'))._style)
        self.assertEqual(color('e'), 'navy')
        # A rule with an invalid selector is ignored, its valid selectors
        # still apply
        self.assertEqual(color('f'), 'purple')
        # An invalid shorthand does not reset the font
        self.assertEqual(s.style(self.elem(s, 'f'))._style.get('font-family'), 'X')
        g = s.style(self.elem(s, 'g'))._style
        self.assertEqual(g.get('color'), 'teal')
        self.assertEqual(g.get('font-weight'), 'bold')
        # Rules in @supports are not used, as before kgcss
        self.assertNotIn('font-style', g)
        # :hover is recorded as a pseudo-class
        self.assertEqual(s.style(self.elem(s, 'a')).pseudo_classes(frozenset()), {'hover': {'color': 'pink'}})

    def test_nested_media(self) -> None:
        # @media rules at any depth, as made by inlining an @import with media
        s = self.stylizer('<p id="a">a</p>', '@media screen { @media all { p { color: red } } @media print { p { font-weight: bold } } }')
        style = s.style(self.elem(s, 'a'))._style
        self.assertEqual(style.get('color'), 'red')
        self.assertNotIn('font-weight', style)

    def test_reuse_of_flat_rules(self) -> None:
        # Files sharing a stylesheet do not flatten it again, unless its rules
        # are at another place in the cascade
        from calibre.customize.ui import output_profiles
        from calibre.ebooks.oeb.stylizer import Stylizer, StylizerRules

        profile = next(x for x in output_profiles() if x.short_name == 'default')
        opts = cast('OptionValues', SimpleNamespace(change_justification='original', output_profile=profile))
        link = '<link rel="stylesheet" href="s.css"/>'
        heads = {
            'a.html': link + '<style>p { color: red } @page { margin: 1px }</style>',
            'b.html': link + '<style>p { color: blue }</style>',
            'c.html': '<style>p { color: green }</style>' + link,
            # s.css is at the same position in the list as for c.html, but after more rules
            'd.html': '<style>p { color: green } i { color: red }</style>' + link,
        }
        files = {href: HTML.format(head=head, body='<p>x</p>') for href, head in heads.items()}
        oeb = make_book({**files, 's.css': 'p { color: black; margin: 1em } @font-face { font-family: X; src: url(x.ttf) }'})
        shared = oeb.manifest.hrefs['s.css'].data
        flattened: list[Stylesheet] = []
        original = StylizerRules.flatten_stylesheet

        def flatten_stylesheet(self: StylizerRules, stylesheet: Stylesheet, start: int, is_user_agent_sheet: bool = False) -> FlatStylesheet:
            flattened.append(stylesheet)
            return original(self, stylesheet, start, is_user_agent_sheet)

        for href, color, page_margin, count in (
            ('a.html', 'red', '1px', 1),
            ('b.html', 'blue', None, 1),
            ('c.html', 'black', None, 2),
            ('d.html', 'black', None, 3),
        ):
            root = oeb.manifest.hrefs[href].data
            assert isinstance(root, etree._Element)
            with patch.object(StylizerRules, 'flatten_stylesheet', flatten_stylesheet):
                s = Stylizer(root, href, oeb, opts, profile)
            self.assertEqual(sum(x is shared for x in flattened), count)
            self.assertEqual(s.style(next(root.iter('{*}p')))._style.get('color'), color)
            fresh = StylizerRules(opts, profile, oeb.stylizer_rules.stylesheets)
            self.assertEqual([(x[0], x[2], x[3], x[4]) for x in s.rules], [(x[0], x[2], x[3], x[4]) for x in fresh.rules])
            self.assertEqual((s.page_rule, s.font_face_rules), (fresh.page_rule, fresh.font_face_rules))
            self.assertEqual(s.page_rule.get('margin-top'), page_margin)
            self.assertEqual(len(s.font_face_rules), 1)

    def test_no_reuse_of_flat_rules_for_other_settings(self) -> None:
        from calibre.customize.ui import output_profiles
        from calibre.ebooks.oeb.stylizer import StylizerRules, parse_stylesheet

        profiles = {x.short_name: x for x in output_profiles()}
        original = cast('OptionValues', SimpleNamespace(change_justification='original'))
        justify = cast('OptionValues', SimpleNamespace(change_justification='justify'))
        sheets = [parse_stylesheet('p { text-align: left }')]
        previous = StylizerRules(original, profiles['default'], sheets)
        same = StylizerRules(original, profiles['default'], sheets, previous)
        self.assertIs(same.flat_stylesheets[0], previous.flat_stylesheets[0])
        for opts, profile, align in ((justify, profiles['default'], 'justify'), (original, profiles['kindle'], 'left')):
            changed = StylizerRules(opts, profile, sheets, previous)
            self.assertIsNot(changed.flat_stylesheets[0], previous.flat_stylesheets[0])
            self.assertEqual(changed.rules[0][2]['text-align'], align)

    def test_style_tag_and_attribute(self) -> None:
        s = self.stylizer(
            '<p id="a" style="background: #EEE url(img/a.png) repeat-x">a</p><p id="b" class="x">b</p>',
            '',
            '<style>@import "s2.css" print; .X { margin: 1px 2px } P.x:FIRST-LETTER { color: red }</style>',
        )
        a = s.style(self.elem(s, 'a'))
        self.assertEqual(a.backgroundColor, '#EEE')
        self.assertIn('url(img/a.png)', a._style['background'])
        b = s.style(self.elem(s, 'b'))
        self.assertEqual((b._style['margin-top'], b._style['margin-right']), ('1px', '2px'))
        # Values are normalized
        s = self.stylizer('<p id="a">a</p>', "p { color: #FF0000; margin: .50em 0px; font-family: 'A',  serif }")
        a = s.style(self.elem(s, 'a'))._style
        self.assertEqual((a['color'], a['margin-top'], a['margin-left'], a['font-family']), ('#F00', '0.5em', '0', '"A", serif'))
        self.assertEqual(b.pseudo_classes(frozenset()), {'first-letter': {'color': 'red'}})


class FontsTest(unittest.TestCase):
    def test_font_properties(self) -> None:
        from kgcss import FontFaceRule, StyleRule, parse_stylesheet

        from calibre.ebooks.oeb.transforms.subset import class_font_styles, find_font_face_rules, get_font_properties

        css = (
            '@font-face { font-family: "A B"; src: url(../f.ttf) format("truetype"), local(x); font-weight: bold }'
            r'.\31 x:before { font-family: inherit; font-weight: 750 } .c, p.d { font-weight: 700; font-style: ITALIC; text-transform: uppercase }'
            r'.\32 y { font-style: oblique }'
        )
        sheet = parse_stylesheet(css)
        ff, r1, r2 = sheet.rules[:3]
        assert isinstance(ff, FontFaceRule) and isinstance(r1, StyleRule) and isinstance(r2, StyleRule)
        self.assertEqual(
            get_font_properties(ff, default='normal'),
            {
                'font-family': ['A B'],
                'src': '../f.ttf',
                'font-weight': '700',
                'font-stretch': 'normal',
                'font-style': 'normal',
                'text-transform': 'normal',
            },
        )
        # inherit is no family, 750 is not a CSS 2 weight
        self.assertEqual(get_font_properties(r1), dict.fromkeys(('font-family', 'src', 'font-weight', 'font-stretch', 'font-style', 'text-transform')))
        oeb = make_book({'css/s.css': css, 'f.ttf': ''})
        oeb.manifest.hrefs['f.ttf'].media_type = 'font/ttf'
        (info,) = find_font_face_rules(oeb.manifest.hrefs['css/s.css'], oeb)
        self.assertEqual((info['item'].href, info['weight']), ('f.ttf', 700))
        # By the class of the first simple selector, escapes decoded, rules
        # without font properties are left out
        self.assertEqual(
            class_font_styles(oeb),
            {'c': {'font-weight': '700', 'font-style': 'italic', 'text-transform': 'uppercase'}, '2y': {'font-style': 'oblique'}},
        )

    def test_odt_class_merging(self) -> None:
        from calibre.ebooks.odt.input import Extract

        css, sel_map = Extract().do_filter_css(r'.P1, .P2 { margin: 0 } .a p, .b { color: red } .\31 x, .y { x: y } .P1 { color: blue }')
        self.assertEqual(sel_map, {'P1': ['c_odt0'], 'P2': ['c_odt0'], '1x': ['c_odt1'], 'y': ['c_odt1']})
        self.assertEqual(
            css,
            '.c_odt0 {\n  margin: 0;\n}\n.a p, .b {\n  color: red;\n}\n.c_odt1 {\n  x: y;\n}\n.P1 {\n  color: blue;\n}',
        )

    def test_odt_text_before_drawing(self) -> None:
        from odf.draw import Frame, Image, TextBox
        from odf.odf2xhtml import ODF2XHTML
        from odf.opendocument import OpenDocumentText
        from odf.svg import Title
        from odf.text import P

        def convert(anchor_type: str) -> str:
            para = P(text='a')
            text_box = TextBox()
            text_box.addElement(P(text='x'))
            for content, text_after in ((text_box, 'b'), (Image(href='i.png'), 'c')):
                frame = Frame(anchortype=anchor_type)
                frame.addElement(content)
                frame.addElement(Title(text='title'))
                para.addElement(frame)
                para.addText(text_after)
            doc = OpenDocumentText()
            doc.text.addElement(para)
            html = ODF2XHTML(generate_css=False).odf2xhtml(doc).replace('\n', '')
            return html[html.index('<body>') + len('<body>') : html.index('</body>')]

        box, image = '<div><div><p>x</p></div></div>', '<div><img alt="title" src="i.png"/></div>'
        # Images are always placed before the text that has not been written yet
        self.assertEqual(convert('as-char'), f'<p>a{box}{image}bc</p>')
        # No space is added after a text box at the end of a paragraph, as it would be an empty line
        para, frame, text_box = P(text='a'), Frame(anchortype='as-char'), TextBox()
        text_box.addElement(P(text='x'))
        frame.addElement(text_box)
        para.addElement(frame)
        doc = OpenDocumentText()
        doc.text.addElement(para)
        self.assertIn(f'<p>a{box}</p>', ODF2XHTML(generate_css=False).odf2xhtml(doc).replace('\n', ''))
        # The text around floating drawings is not split
        for anchor_type in ('char', 'paragraph', 'page'):
            self.assertEqual(convert(anchor_type), f'<p>{box}{image}abc</p>')

    def test_odt_bookmark_named_like_heading(self) -> None:
        from odf.draw import Frame, Image, TextBox
        from odf.odf2xhtml import ODF2XHTML
        from odf.opendocument import OpenDocumentText
        from odf.svg import Title
        from odf.text import A, Bookmark, H, P

        text_box = TextBox()
        text_box.addElement(P(text='x'))
        for content in (text_box, Image(href='i.png')):
            link, heading, target = P(), H(outlinelevel=1, text='Index'), P()
            link.addElement(A(href='#Index', text='y'))
            frame = Frame(anchortype='char')
            frame.addElement(content)
            frame.addElement(Title(text='title'))
            heading.addElement(frame)
            target.addElement(Bookmark(name='Index'))
            doc = OpenDocumentText()
            for elem in (link, heading, target):
                doc.text.addElement(elem)
            html = ODF2XHTML(generate_css=False).odf2xhtml(doc)
            self.assertIn('<a href="#anchor1">y</a>', html)
            self.assertIn('Index<a id="anchor2"></a><a id="anchor3"></a></h1>', html)
            self.assertIn('<span id="anchor1"></span>', html)

    def test_odt_decorative_image(self) -> None:
        from odf.draw import Frame, Image
        from odf.namespaces import DRAWNS, LOEXTNS
        from odf.odf2xhtml import ODF2XHTML
        from odf.opendocument import OpenDocumentText
        from odf.style import GraphicProperties, Style
        from odf.svg import Title
        from odf.text import P

        for namespace in (DRAWNS, LOEXTNS):  # as written by Word and LibreOffice
            for decorative, alt in (('true', ''), ('false', 'title')):
                style = Style(name='fr.1', family='graphic')
                style.addElement(GraphicProperties(qattributes={(namespace, 'decorative'): decorative}))
                frame = Frame(stylename=style)
                frame.addElement(Image(href='i.png'))
                frame.addElement(Title(text='title'))
                para = P()
                para.addElement(frame)
                doc = OpenDocumentText()
                doc.automaticstyles.addElement(style)
                doc.text.addElement(para)
                self.assertIn(f'<img alt="{alt}" src="i.png"/>', ODF2XHTML(generate_css=False).odf2xhtml(doc))

    def test_odt_right_to_left(self) -> None:
        from odf.draw import Frame, G
        from odf.meta import Generator
        from odf.opendocument import OpenDocumentText
        from odf.style import (
            DefaultStyle,
            MasterPage,
            PageLayout,
            PageLayoutProperties,
            ParagraphProperties,
            Style,
            TableCellProperties,
            TableColumnProperties,
            TableProperties,
        )
        from odf.table import Table, TableCell, TableRow
        from odf.text import H, List, ListItem, P

        from calibre.ebooks.odt.input import Extract

        def convert(page: str, para: str, table_direction: str = '', generator: str = '', first_page: str = '') -> tuple[list[tuple[str, str | None]], str]:
            doc = OpenDocumentText()
            if generator:
                doc.meta.addElement(Generator(text=generator))
            for name, writing_mode in (('Standard', page), ('First', first_page or page)):
                layout = PageLayout(name=f'{name}_layout')
                layout.addElement(PageLayoutProperties(writingmode=writing_mode))
                doc.automaticstyles.addElement(layout)
                doc.masterstyles.addElement(MasterPage(name=name, pagelayoutname=layout))
            for name, family, properties in (
                ('para', 'paragraph', ParagraphProperties(writingmode=para, textalign='start', marginleft='1cm')),
                ('inherit', 'paragraph', ParagraphProperties(writingmode='page', textalign='end', marginleft='1cm')),
                ('table', 'table', TableProperties(writingmode=table_direction or para, align='left', width='5cm')),
                ('cell', 'table-cell', TableCellProperties(borderleft='none')),
                ('relative', 'table', TableProperties(align='center', relwidth='45%')),
                ('column', 'table-column', TableColumnProperties(relcolumnwidth='16384*')),
                ('badcolumn', 'table-column', TableColumnProperties(relcolumnwidth='x*')),
            ):
                style = Style(name=name, family=family)
                if first_page and name == 'para':
                    style.setAttribute('masterpagename', 'First')
                style.addElement(properties)
                doc.automaticstyles.addElement(style)
            style = DefaultStyle(family='paragraph')
            style.addElement(ParagraphProperties(writingmode='page'))
            doc.styles.addElement(style)
            doc.styles.addElement(Style(name='child', family='paragraph', parentstylename='parent'))
            for name, properties in (('Heading 1', ParagraphProperties(textalign='start')), ('parent', ParagraphProperties(writingmode=para))):
                style = Style(name=name, family='paragraph')
                style.addElement(properties)
                doc.styles.addElement(style)
            table, row, cell, lst, item = Table(stylename='table'), TableRow(), TableCell(stylename='cell'), List(), ListItem()
            cell.addElement(P(stylename='inherit'))
            row.addElement(cell)
            cell = TableCell()  # without a style
            cell.addElement(P(stylename='inherit'))
            row.addElement(cell)
            table.addElement(row)
            p, group = P(stylename='para'), G(anchortype='paragraph')
            p.addElement(Frame(anchortype='paragraph', x='3cm'))
            group.addElement(Frame(x='4cm'))
            p.addElement(group)
            item.addElement(p)
            item.addElement(P(stylename='inherit'))
            lst.addElement(item)
            for elem in (H(outlinelevel=1, stylename='para'), P(stylename='inherit'), table, lst, P(stylename='child')):
                doc.text.addElement(elem)
            extract = Extract()
            root = etree.fromstring(extract.odf2xhtml(doc).encode())
            extract.apply_list_directions(root)
            tags = {'body', 'h1', 'p', 'table', 'ul', 'li'}
            directions = [(etree.QName(x).localname, x.get('dir')) for x in root.iter('*') if etree.QName(x).localname in tags]
            css = ''.join(root.itertext('{*}style')) + ' '.join(root.xpath('//@style'))
            return directions, ' '.join(css.partition('page-break-after')[2].split())

        directions, css = convert('lr-tb', 'rl-tb')
        self.assertEqual(
            directions,
            [
                ('body', 'ltr'),
                ('h1', 'rtl'),
                ('p', 'ltr'),
                ('table', 'rtl'),
                ('p', 'rtl'),
                ('p', 'rtl'),
                ('ul', 'rtl'),
                ('li', 'rtl'),
                ('p', 'rtl'),
                ('p', 'ltr'),
                ('p', 'rtl'),
            ],
        )
        # The left margin in ODF is at the side where the text starts
        self.assertIn('.P-para { text-align: right; margin-right: 1cm; }', css)
        self.assertIn('.P-inherit { text-align: right; margin-left: 1cm; }', css)
        self.assertIn('.P-inherit[dir="rtl"] { text-align: left; margin-right: 1cm; margin-left: 0; }', css)
        self.assertIn('.TD-cell[dir="rtl"] { border-right: none; border-left: 0; }', css)
        # The table stays on the left, and long words do not make it wider than the page
        self.assertIn('.T-table { width: 5cm; overflow-wrap: anywhere; margin-right: auto; }', css)
        self.assertIn('.T-relative { width: 45%; overflow-wrap: anywhere; margin-right: auto; margin-left: auto; }', css)
        self.assertIn('.TC-column { width: 25%; }', css)
        self.assertNotRegex(css, r'\.TC-badcolumn \{[^}]*width')
        # The rule for headings must not override the style of a single heading
        self.assertIn('h1[dir="rtl"]:not([class]) { text-align: right; }', css)
        # The position of text boxes is counted from the side where the text starts, except in groups
        self.assertIn('right:3cm;', css)
        self.assertIn('left:4cm;', css)

        self.assertEqual({x[1] for x in convert('rl-tb', 'page')[0]}, {'rtl'})
        # A left-to-right table on a right-to-left page
        directions = convert('rl-tb', 'page', 'lr-tb')[0]
        self.assertEqual([x for x in directions if x[1] != 'rtl'], [('table', 'ltr'), ('p', 'ltr'), ('p', 'ltr')])

        # The document starts with another page style
        self.assertEqual(convert('rl-tb', 'page', first_page='lr-tb')[0][0], ('body', 'ltr'))

        # Older versions of LibreOffice save left and right as start and end
        for generator, start, end in (
            ('LibreOffice/26.2.1.1$Linux_X86_64 LibreOffice_project/620$Build-1', 'right', 'left'),
            ('LibreOffice/25.8.4.2$Linux_X86_64 LibreOffice_project/580$Build-2', 'left', 'right'),
            ('OpenOffice/4.1.13$Win32 OpenOffice.org_project/4113m1$Build-9810', 'left', 'right'),
        ):
            css = convert('rl-tb', 'rl-tb', generator=generator)[1]
            self.assertIn(f'.P-para {{ text-align: {start}; margin-right: 1cm; }}', css)
            self.assertIn(f'.P-inherit[dir="rtl"] {{ text-align: {end}; margin-right: 1cm; margin-left: 0; }}', css)

        directions, css = convert('lr-tb', 'lr-tb')
        self.assertEqual({x[1] for x in directions}, {None})
        self.assertIn('.P-para { text-align: left; margin-left: 1cm; }', css)
        self.assertIn('left:3cm;', css)
        self.assertNotIn('[dir', css)
        self.assertNotIn('%', css)

    def test_odt_deleted_text(self) -> None:
        from odf.dc import Creator
        from odf.draw import Frame, Image, TextBox
        from odf.odf2xhtml import ODF2XHTML
        from odf.opendocument import OpenDocumentText
        from odf.table import Table, TableCell, TableRow
        from odf.text import A, Bookmark, Change, ChangedRegion, Deletion, H, List, ListItem, Note, NoteBody, NoteCitation, P, TrackedChanges

        def note(text: str) -> Note:
            ans, body = Note(noteclass='footnote'), NoteBody()
            body.addElement(P(text=text))
            ans.addElement(NoteCitation(text='*'))
            ans.addElement(body)
            return ans

        deleted_list, item, table, row, cell = List(), ListItem(), Table(), TableRow(), TableCell()
        item.addElement(P(text='deleted'))
        deleted_list.addElement(item)
        cell.addElement(P(text='deleted'))
        row.addElement(cell)
        table.addElement(row)
        para, frame, text_box = P(text='deleted'), Frame(anchortype='as-char'), TextBox()
        text_box.addElement(P(text='deleted'))
        frame.addElement(text_box)
        para.addElement(frame)
        frame = Frame(anchortype='as-char')
        frame.addElement(Image(href='i.png'))
        para.addElement(frame)
        para.addElement(Bookmark(name='mark'))
        para.addElement(note('deleted'))
        deletion = Deletion()
        misplaced = Creator()  # in a damaged document
        misplaced.addElement(P(text='deleted'), check_grammar=False)
        for elem in (misplaced, H(outlinelevel=1, text='deleted'), deleted_list, table, para):
            deletion.addElement(elem, check_grammar=False)
        region, changes = ChangedRegion(id='c1'), TrackedChanges()
        region.addElement(deletion)
        changes.addElement(region)

        body = P(text='a')
        body.addElement(Change(changeid='c1'))
        body.addText('b')
        body.addElement(note('kept'))
        for href in ('#mark', '#2.kept|outline'):  # the number counts the deleted heading
            body.addElement(A(href=href, text='y'))
        doc = OpenDocumentText()
        for child in (changes, body, H(outlinelevel=1, text='kept')):
            doc.text.addElement(child)
        html = ODF2XHTML(generate_css=False).odf2xhtml(doc).replace('\n', '')
        self.assertNotIn('deleted', html)
        self.assertIn(
            '<body><p>a<span id="anchor3"></span>b<sup><a href="#footnote-1" class="citation" id="citation-1">1</a></sup>'
            '<a href="#anchor3">y</a><a href="#anchor4">y</a>&#160;</p><h1>kept<a id="anchor4"></a><a id="anchor5"></a></h1>',
            html,
        )
        self.assertEqual(html.count('<dd>'), 1)

    def test_odt_fill_image(self) -> None:
        from odf.draw import FillImage, Frame
        from odf.odf2xhtml import ODF2XHTML
        from odf.opendocument import OpenDocumentText
        from odf.style import GraphicProperties, Style
        from odf.text import P

        def convert(fill: str | None, name: str) -> str:
            doc = OpenDocumentText()
            doc.styles.addElement(FillImage(name='image', href='Pictures/i.png'))
            style = Style(name='frame', family='graphic')
            props = GraphicProperties(fillimagename=name)
            if fill is not None:
                props.setAttribute('fill', fill)
            style.addElement(props)
            doc.automaticstyles.addElement(style)
            para = P()
            para.addElement(Frame(stylename=style))
            doc.text.addElement(para)
            return ODF2XHTML().odf2xhtml(doc)

        for fill in ('none', 'bitmap'):
            self.assertNotIn('url(', convert(fill, 'missing'))
        self.assertNotIn('url(', convert('none', 'image'))
        for fill in ('bitmap', None):
            self.assertIn("url('Pictures/i.png')", convert(fill, 'image'))


class HelpersTest(unittest.TestCase):
    def test_html_attribute_color(self) -> None:
        from calibre.ebooks.oeb.transforms.flatcss import html_attribute_color

        for raw, expected in {
            'red': 'red',
            ' #FF0000 ': '#FF0000',
            'ff0000': '#ff0000',
            'abc': '#abc',
            '': None,
            '#12': None,
            'rgb(1,2)': None,
            'xyz': None,
        }.items():
            self.assertEqual(html_attribute_color(raw), expected, raw)

    def test_remove_color_from_background(self) -> None:
        from calibre.ebooks.oeb.transforms.flatcss import remove_color_from_background as r

        self.assertEqual(r('url(a.jpg) no-repeat center'), 'url(a.jpg) no-repeat center')
        self.assertEqual(r('red url(a.jpg) no-repeat center / cover'), 'url(a.jpg) no-repeat center / cover')
        self.assertEqual(r('url(red.png), url(b.png) rgb( 1, 2, 3 )'), 'url(red.png), url(b.png)')
        self.assertEqual(r('#fff'), '')
        self.assertEqual(r('inherit'), 'inherit')

    def test_single_class_name(self) -> None:
        from kgcss import parse_selectors

        from calibre.ebooks.oeb.base import single_class_name

        for text, expected, with_pseudo in (
            ('.x', 'x', 'x'),
            ('.\\32 y', '2y', '2y'),
            ('.x:hover', None, 'x'),
            ('.x::before', None, 'x'),
            ('.x.y', None, None),
            ('.x span', None, None),
            ('p.x', None, None),
            ('.x:not(.y)', None, None),
        ):
            selector = parse_selectors(text)[0]
            self.assertEqual(single_class_name(selector), expected, text)
            self.assertEqual(single_class_name(selector, allow_pseudo=True), with_pseudo, text)

    def test_css_transform_rule_with_invalid_value(self) -> None:
        from kgcss import parse_style

        from calibre.ebooks.css_transform_rules import StyleDeclaration, compile_rules, transform_declaration

        block = parse_style('color: red')
        rules = compile_rules([{'property': 'color', 'match_type': '*', 'query': '', 'action': 'change', 'action_data': 'blue; x: y'}])
        with self.assertLogs('calibre.css', 'WARNING') as logs:
            self.assertFalse(transform_declaration(rules, block))
        self.assertIn('Not changing the CSS property color', logs.output[0])
        self.assertEqual(str(StyleDeclaration(block)), 'color: red;')


class ConversionTest(unittest.TestCase):
    def test_flatten_and_split(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ebooks.oeb.polish.container import get_container

        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'index.html')
            with open(src, 'w') as f:
                f.write(
                    HTML.format(
                        head=r'<style>.\32 y { font-style: italic } h1 { page-break-before: always } h2 { page-break-after: always }</style>',
                        body='<h1>One</h1><p class="2y">a</p><h2>Two</h2><p>b<font color="" face="x">f</font></p><h1>Three</h1><p>c</p>',
                    )
                )
            dest = os.path.join(tdir, 'out.epub')
            p = Plumber(src, dest, DevNull())
            p.merge_ui_recommendations([('no_default_epub_cover', True, 1)])
            p.run()
            c = get_container(dest, tweak_mode=True)
            html_names = sorted(n for n, mt in c.mime_map.items() if mt in ('application/xhtml+xml', 'text/html'))

            def text(name: str) -> list[str]:
                root = c.parsed(name)
                assert isinstance(root, etree._Element)
                return [x.strip() for x in root.xpath('//*[local-name()="body"]//text()') if x.strip()]

            # Split before the second h1 and after the h2
            self.assertEqual([text(name) for name in html_names], [['One', 'a', 'Two'], ['b', 'f'], ['Three', 'c']])
            css = c.raw_data('stylesheet.css', decode=True)
            assert isinstance(css, str)
            # Class names from the source are escaped
            self.assertIn('.\\32 y {', css)
            # Invalid colors of <font> are dropped
            self.assertNotIn('color:;', css.replace(' ', ''))

    def flattened_css(
        self, css: str, body: str, recommendations: list[tuple[str, object, int]], renderer_base_font_size: float | None = None
    ) -> Callable[[str, str], str | None]:
        """Convert the HTML to EPUB and return a function to get the value of a
        CSS property for the element whose text, or with a trailing /, whose
        child's text is the specified text"""
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ebooks.oeb.polish.container import get_container

        with TemporaryDirectory() as tdir:
            src = os.path.join(tdir, 'index.html')
            with open(src, 'w') as f:
                f.write(HTML.format(head=f'<style>{css}</style>', body=body))
            dest = os.path.join(tdir, 'out.epub')
            p = Plumber(src, dest, DevNull())
            p.merge_ui_recommendations([('no_default_epub_cover', True, 1), *recommendations])
            if renderer_base_font_size is None:
                p.run()
            else:
                # Simulate an output format whose renderer has a different
                # default font size, such as PDF. The plugin object is shared,
                # so the patch must be undone.
                with patch.object(p.output_plugin, 'renderer_base_font_size', return_value=renderer_base_font_size):
                    p.run()
            c = get_container(dest, tweak_mode=True)
            stylesheet = c.raw_data('stylesheet.css', decode=True)
            assert isinstance(stylesheet, str)
            (name,) = (n for n, mt in c.mime_map.items() if mt in ('application/xhtml+xml', 'text/html') and 'titlepage' not in n)
            root = c.parsed(name)
            assert isinstance(root, etree._Element)

        def prop(text: str, name: str) -> str | None:
            if text in ('html', 'body', 'h1'):
                (e,) = root.xpath(f'//*[local-name()="{text}"]')
            else:
                (e,) = root.xpath(f'//*[local-name()="p" and text()="{text.rstrip("/")}"]')
                if text.endswith('/'):
                    e = e.getparent()
            ans = None
            for cls in e.get('class', '').split():
                rule = stylesheet.partition(f'.{cls} {{')[2].partition('}')[0]
                for line in rule.splitlines():
                    k, _, v = line.partition(':')
                    if k.strip() == name:
                        ans = v.strip().rstrip(';')
            return ans

        return prop

    def test_font_mapper_base_font_size(self) -> None:
        from calibre.ebooks.oeb.transforms.flatcss import FontMapper

        key = (5, 7, 9, 12, 13.5, 17, 20, 22, 24)
        # text at the base font size is mapped to the base font size, even
        # when it is not in the key
        for base in (11.5, 12, 15):
            self.assertEqual(FontMapper(10, base, key)[10], base)
        # other sizes are mapped to sizes in the key
        self.assertIn(FontMapper(10, 11.5, key)[20], key)

    def test_minimum_line_height_with_rescaling(self) -> None:
        css = 'body { font-size: 12pt } .abs { line-height: 14.4pt } .rel { line-height: 1.3 }'
        body = '<p class="abs">a</p><div class="abs"><p>b</p></div><p class="rel">c</p>'
        prop = self.flattened_css(css, body, [('base_font_size', 15, 1)])
        # Absolute line heights do not scale with the font size, so must be
        # increased to the minimum line height, even when the font size is
        # inherited
        self.assertEqual(prop('a', 'line-height'), '1.2')
        self.assertEqual(prop('b/', 'line-height'), '1.2')
        # Relative line heights scale with the font size and must not be reduced
        self.assertEqual(prop('c', 'line-height'), '1.3')

    def test_renderer_base_font_size(self) -> None:
        # The renderer, for example for PDF output, renders the base font size
        # of the output profile (12pt) at 15pt
        css = 'body { font-size: 12pt } .abs { line-height: 15pt } .rel { line-height: 1.3 }'
        body = '<p class="abs">a</p><p class="rel">b</p><p>c</p>'
        prop = self.flattened_css(css, body, [], renderer_base_font_size=15)
        self.assertEqual(prop('body', 'font-size'), '1em')
        # 15pt is less than the minimum line height of the rendered 15pt font
        self.assertEqual(prop('a', 'line-height'), '1.2')
        self.assertEqual(prop('b', 'line-height'), '1.3')
        # Absolute line heights specified by the user are relative to the rendered font size
        prop = self.flattened_css(css, body, [('line_height', 18, 1)], renderer_base_font_size=15)
        self.assertEqual(prop('c', 'line-height'), '1.2em')
        # A user specified base font size is the size of the rendered text
        prop = self.flattened_css(css, body, [('base_font_size', 12, 1)], renderer_base_font_size=15)
        self.assertEqual(prop('body', 'font-size'), '0.8em')
        self.assertEqual(prop('a', 'line-height'), '15pt')
        # With font rescaling disabled, font sizes are not changed, so line heights should not be either
        css = 'body { font-size: 12pt } p { font-size: 11pt; line-height: 14pt }'
        prop = self.flattened_css(css, '<p>a</p>', [('disable_font_rescaling', True, 1)], renderer_base_font_size=15)
        self.assertEqual(prop('a', 'line-height'), '14pt')

    def test_line_height_without_rescaling(self) -> None:
        # The em line height must be relative to the font size of the element,
        # which is not changed when font rescaling is disabled
        css = 'body { font-size: 10pt } .a { font-size: 20pt } .c { font-size: 5pt }'
        body = '<p class="a">a</p><p>b</p><p class="c">c</p>'
        prop = self.flattened_css(css, body, [('disable_font_rescaling', True, 1), ('minimum_line_height', 0, 1), ('line_height', 18, 1)])
        self.assertEqual(prop('a', 'line-height'), '0.9em')
        self.assertEqual(prop('b', 'line-height'), '1.8em')
        self.assertEqual(prop('c', 'line-height'), '3.6em')

    def test_inherited_line_height(self) -> None:
        # Unitless line heights are inherited as is, so are relative to the
        # font size of the element and must not be reduced to the minimum
        css = 'body { font-size: 12pt; line-height: 1.5 } h1 { font-size: 24pt }'
        prop = self.flattened_css(css, '<h1>h</h1><p>a</p>', [])
        self.assertIsNone(prop('h1', 'line-height'))
        # em line heights are inherited as an absolute length
        css = 'body { font-size: 12pt; line-height: 1.5em } h1 { font-size: 24pt }'
        prop = self.flattened_css(css, '<h1>h</h1><p>a</p>', [])
        self.assertEqual(prop('h1', 'line-height'), '1.2')

    def test_html_font_size(self) -> None:
        # The font size of body is relative to the font size of html
        css = 'html { font-size: 24pt } body { font-size: 12pt }'
        prop = self.flattened_css(css, '<p>a</p>', [])
        html_size, body_size = prop('html', 'font-size'), prop('body', 'font-size')
        assert html_size is not None and body_size is not None
        self.assertAlmostEqual(float(html_size[:-2]) * float(body_size[:-2]), 1)


def find_tests() -> unittest.TestSuite:
    loader = unittest.defaultTestLoader
    return unittest.TestSuite(loader.loadTestsFromTestCase(x) for x in (ManifestCSS, StylizerTest, FontsTest, HelpersTest, ConversionTest))


if TYPE_CHECKING:
    from calibre.ebooks.conversion.plumber import OptionValues
