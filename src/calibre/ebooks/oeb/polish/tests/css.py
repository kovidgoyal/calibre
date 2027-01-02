#!/usr/bin/env python
# License: GPLv3 Copyright: 2026, Kovid Goyal <kovid at kovidgoyal.net>

"""Tests for the CSS handling of polish and Edit book, which uses kgcss"""

import os
from itertools import count
from typing import TYPE_CHECKING
from unittest.mock import patch

from kgcss import RuleType, SerializeOptions, StyleRule, Stylesheet
from kgcss import compat as css_compat
from lxml import etree

from calibre.ebooks.oeb.polish.container import get_container
from calibre.ebooks.oeb.polish.tests.base import BaseTest
from calibre.ebooks.oeb.polish.tests.structure import cmi, create_epub

if TYPE_CHECKING:
    from collections.abc import Callable

    from calibre.ebooks.oeb.polish.container import Container

counter = count()


def html(body: str, head: str = '') -> str:
    return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="s.css"/>{head}</head><body>{body}</body></html>'


class PolishCSS(BaseTest):
    def container(self, files: dict[str, str | bytes]) -> Container:
        n = next(counter)
        ep = os.path.join(self.tdir, f'{n}.epub')
        with open(ep, 'wb') as f:
            f.write(create_epub([cmi(k, v) for k, v in files.items()]).getvalue())
        return get_container(ep, tdir=os.path.join(self.tdir, f'container{n}'), tweak_mode=True)

    def style_rules(self, sheet: Stylesheet) -> list[str]:
        return [r.selector_text for r in sheet.iter_rules(RuleType.STYLE)]

    def test_container(self) -> None:
        c = self.container({'a.html': html('<p>x</p>'), 's.css': '#\\31 x { color: red } @supports (x: y) { p { background: url(i.png) } }', 'i.png': b'x'})
        # Plugins get css_parser-style views of the kgcss stylesheets
        view = c.parsed('s.css')
        assert isinstance(view, css_compat.CSSStyleSheet)
        sheet = c.parsed_stylesheet('s.css')
        self.assertIs(css_compat.unwrap(view), sheet)
        view.cssRules[0].style.setProperty('color', 'blue')
        self.assertEqual(sheet.rules[0].style['color'], 'blue')
        c.dirty('s.css')
        # Escapes in selectors are kept, the indent is configurable
        c.css_serialize_options = SerializeOptions(indent='\t')
        c.commit_item('s.css', keep_parsed=True)
        self.assertEqual(c.raw_data('s.css'), '#\\31 x {\n\tcolor: blue;\n}\n@supports (x: y) {\n\tp {\n\t\tbackground: url(i.png);\n\t}\n}\n')
        decl = c.parse_css('color: red', is_declaration=True)
        self.assertEqual(decl.getPropertyValue('color'), 'red')
        new_sheet = c.parse_css('a { color: green }')
        c.replace('s.css', new_sheet)
        self.assertIs(c.parsed_stylesheet('s.css'), css_compat.unwrap(new_sheet))
        # Links in grouping rules
        c.replace('s.css', c.parse_stylesheet('@media screen { @supports (x: y) { p { background: url(i.png) } } }'))
        self.assertEqual(list(c.iterlinks('s.css', get_line_numbers=False)), ['i.png'])
        from calibre.ebooks.oeb.polish.replace import rename_files

        rename_files(c, {'i.png': 'images/i.png'})
        self.assertEqual(list(c.iterlinks('s.css', get_line_numbers=False)), ['images/i.png'])

    def test_remove_unused_css(self) -> None:
        from calibre.ebooks.oeb.polish.css import remove_unused_css

        c = self.container({
            'a.html': html('<p id="1x" class="USED other">x</p>', '<style>.nothing { color: red } p { color: blue }</style>'),
            's.css': '#\\31 x { a: b } .used, .unused { c: d } @media screen { .unused2 { e: f } .used { g: h } } p:hover { x: y } a[x!=y] { z: z }',
        })
        self.assertTrue(remove_unused_css(c, remove_unused_classes=True))
        # Rules at any depth, escapes and case-insensitive classes, invalid
        # selectors are kept
        self.assertEqual(self.style_rules(c.parsed_stylesheet('s.css')), ['#\\31 x', '.used', '.used', 'p:hover', 'a[x!=y]'])
        root = c.parsed('a.html')
        assert isinstance(root, etree._Element)
        self.assertEqual(root.xpath('//*[local-name()="p"]/@class'), ['USED'])
        style = root.xpath('//*[local-name()="style"]')[0]
        self.assertNotIn('nothing', style.text)

        # Classes used in attribute selectors are kept
        for css, expected in (('[class~=lead] { x: y }', ['lead']), ('[class^=lead] { x: y }', ['lead unused'])):
            c = self.container({'a.html': html('<p class="lead unused">x</p>'), 's.css': css})
            remove_unused_css(c, remove_unused_classes=True)
            self.assertEqual(c.parsed('a.html').xpath('//*[local-name()="p"]/@class'), expected)

        # Classes only used by removed rules are removed in the same run
        c = self.container({'a.html': html('<p class="a b c">x</p>', '<style>div.a { x: y }</style>'), 's.css': 'div.b { x: y } .c { x: y }'})
        self.assertTrue(remove_unused_css(c, remove_unused_classes=True))
        self.assertEqual(c.parsed('a.html').xpath('//*[local-name()="p"]/@class'), ['c'])
        self.assertFalse(remove_unused_css(c, remove_unused_classes=True))

        # <style> elements without any rules
        for css in ('\n  ', '}', '&lt;!-- --&gt;'):
            with self.subTest(css=css):
                c = self.container({
                    'a.html': html('<p>x</p>', f'<style>{css}</style>'),
                    'd.svg': f'<svg xmlns="http://www.w3.org/2000/svg"><style>{css}</style></svg>',
                    's.css': 'p { x: y } .unused { x: y }',
                })
                self.assertTrue(remove_unused_css(c))
                self.assertEqual(self.style_rules(c.parsed_stylesheet('s.css')), ['p'])

        c = self.container({'a.html': html('<p>x</p>'), 's.css': 'p { x: 1 } p { y: 2 } @media print { p { x: 1 } p { y: 2 } } a { z: 3 } b { z: 3 }'})
        self.assertTrue(remove_unused_css(c, merge_rules=True, merge_rules_with_identical_properties=True))
        sheet = c.parsed_stylesheet('s.css')
        # Merged in the same list of rules only
        self.assertEqual(sheet.css_text, 'p {\n  x: 1;\n  y: 2;\n}\n@media print {\n  p {\n    x: 1;\n    y: 2;\n  }\n}')

    def test_svg_stylesheets(self) -> None:
        from calibre.ebooks.oeb.polish.check.links import UnreferencedResource, check_links
        from calibre.ebooks.oeb.polish.css import remove_unused_css

        svg = '<svg xmlns="http://www.w3.org/2000/svg"><style>@import url(colors.css);</style><circle class="c" r="5"/></svg>'
        c = self.container({
            'a.html': '<html xmlns="http://www.w3.org/1999/xhtml"><body><object data="d.svg" type="image/svg+xml"/></body></html>',
            'd.svg': svg,
            'colors.css': '.c { fill: white } .unused { fill: red }',
        })
        # Stylesheets imported by a used SVG image are used
        self.assertFalse([e for e in check_links(c) if isinstance(e, UnreferencedResource)])
        self.assertTrue(remove_unused_css(c, remove_unreferenced_sheets=True))
        self.assertEqual(self.style_rules(c.parsed_stylesheet('colors.css')), ['.c'])

    def test_merging_preserves_cascade(self) -> None:
        from calibre.ebooks.oeb.polish.css import merge_identical_properties, merge_identical_selectors

        c = self.container({'a.html': html('<p>x</p>')})

        def selectors(css: str, func: Callable[[Stylesheet], int]) -> list[str]:
            sheet = c.parse_stylesheet(css)
            func(sheet)
            return self.style_rules(sheet)

        ms, mp = merge_identical_selectors, merge_identical_properties
        # Reversing a shorthand and a longhand changes which value wins.
        self.assertEqual(selectors('.a { margin: 1em; margin-top: 2em } .b { margin-top: 2em; margin: 1em }', mp), ['.a', '.b'])
        self.assertEqual(selectors('.a { margin: 1em; margin-top: 2em } .b { margin: 1em; margin-top: 2em }', mp), ['.a, .b'])
        # Overridden declarations are fallbacks, so they must be identical too
        fallback = 'display: -webkit-box; display: flex'
        self.assertEqual(selectors(f'.a {{ display: flex }} .b {{ {fallback} }}', mp), ['.a', '.b'])
        self.assertEqual(selectors(f'.a {{ {fallback} }} .b {{ {fallback} }}', mp), ['.a, .b'])
        # A conflicting rule in between prevents merging
        self.assertEqual(selectors('.a { font-style: italic } .b { font-weight: normal } .a { font-weight: bold }', ms), ['.a', '.b', '.a'])
        self.assertEqual(selectors('.a { font-style: italic } .b { font: 1em serif } .a { font-weight: bold }', merge_identical_selectors), ['.a', '.b', '.a'])
        self.assertEqual(selectors('.a { font-weight: bold } .b { font-weight: normal } .c { font-weight: bold }', mp), ['.a', '.b', '.c'])
        self.assertEqual(selectors('.a { color: red } @media print { .b { color: blue } } .a { x: y }', merge_identical_selectors), ['.a', '.b', '.a'])
        # Rules in between that do not conflict do not prevent merging
        self.assertEqual(selectors('.a { font-style: italic } .b { color: red } .a { font-weight: bold }', merge_identical_selectors), ['.a', '.b'])
        self.assertEqual(selectors('.a { font-weight: bold } .b { color: red } .c { font-weight: bold }', merge_identical_properties), ['.a, .c', '.b'])
        # Shorthands conflict with their longhands even when the names differ
        for first, between in (
            ('line-height: 2', 'font: 1em serif'),
            ('top: 0', 'inset: 1px'),
            ('row-gap: 0', 'gap: 1px'),
            ('row-gap: 0', 'grid-gap: 1px'),
            ('column-width: 1em', 'columns: 2'),
            ('align-self: end', 'place-self: center'),
            ('text-wrap: nowrap', 'white-space: pre'),
            ('break-before: page', 'page-break-before: auto'),
            ('overflow-wrap: normal', 'word-wrap: break-word'),
            ('width: 1em', 'inline-size: 2em'),
            ('max-height: 1em', 'max-block-size: 2em'),
            ('color: red', 'all: unset'),
        ):
            for a, b in ((first, between), (between, first)):
                self.assertEqual(selectors(f'.a {{ {a} }} .b {{ {b} }} .c {{ {a} }}', mp), ['.a', '.b', '.c'], f'{a} across {b}')
        # A merged rule can no longer be merged across the conflicting rule, but
        # the later rules can still be merged with each other
        self.assertEqual(selectors('.a { x: 1 } .b { x: 2 } .a { x: 3 } .a { y: 4 }', merge_identical_selectors), ['.a', '.b', '.a'])
        # Merged properties come after shorthands that would override them
        sheet = c.parse_stylesheet('.a { font-weight: normal; font: italic 1em serif } .a { font-weight: bold }')
        merge_identical_selectors(sheet)
        style = next(iter(sheet.rules)).style
        self.assertEqual([p.name for p in style], ['font', 'font-weight'])
        # Fallbacks are preserved when merging
        sheet = c.parse_stylesheet(f'.a {{ display: block; color: red }} .a {{ {fallback} }}')
        merge_identical_selectors(sheet)
        self.assertEqual(sheet.css_text, '.a {\n  color: red;\n  display: -webkit-box;\n  display: flex;\n}')
        # An earlier !important declaration is not overridden by a later normal one
        for first, second, expected in (
            ('x', 'y', 'y'),
            ('x !important', 'y', 'x !important'),
            ('x', 'y !important', 'y !important'),
            ('x !important', 'y !important', 'y !important'),
        ):
            sheet = c.parse_stylesheet(f'.a {{ display: {first} }} .a {{ display: {second} }}')
            merge_identical_selectors(sheet)
            self.assertEqual(sheet.css_text, f'.a {{\n  display: {expected};\n}}')

    def test_filter_and_rename(self) -> None:
        from calibre.ebooks.oeb.polish.css import filter_css, filter_declaration, rename_class, rename_class_in_sheet, rename_ids_in_css, sort_sheet

        c = self.container({
            'a.html': html(
                '<p class="old old-x" style="margin: 1px; color: red">x</p><p style="margin-top: 1px">y</p>',
                '<style>.old { color: red }</style>',
            ),
            's.css': '@media screen { p.old, .old-x, #old { margin: 1px 2px; color: red } }',
        })
        self.assertTrue(filter_css(c, {'margin-left', 'color'}))
        sheet = c.parsed_stylesheet('s.css')
        style = sheet.iter_rules(RuleType.STYLE).__next__().style
        self.assertEqual(style.to_css(single_line=True), 'margin-top: 1px; margin-right: 2px; margin-bottom: 1px')
        root = c.parsed('a.html')
        assert isinstance(root, etree._Element)
        self.assertEqual(root.xpath('//*[local-name()="p"]/@style'), ['margin-top: 1px; margin-right: 1px; margin-bottom: 1px', 'margin-top: 1px'])
        self.assertEqual(root.xpath('//*[local-name()="style"]')[0].text.strip(), '')

        bg = self.container({
            's.css': '.a { background: black } .b { background: url(x.png) no-repeat white !important; color: red }'
            ' .c { background: url(x.png), url(y.png) 0 0 / cover }'
        })
        self.assertTrue(filter_css(bg, {'color', 'background-color'}))
        rules = [r.css_text for r in bg.parsed_stylesheet('s.css').iter_rules(RuleType.STYLE)]
        self.assertEqual(rules, ['.b {\n  background: url(x.png) no-repeat !important;\n}', '.c {\n  background: url(x.png), url(y.png) 0 0 / cover;\n}'])

        def fd(css: str, *props: str) -> str:
            style = c.parse_style(css)
            filter_declaration(style, set(props))
            return style.to_css(single_line=True)

        # The last or most important declaration of a property wins
        self.assertEqual(fd('margin-right: 1em; margin: 2em', 'margin-top'), 'margin-right: 2em; margin-bottom: 2em; margin-left: 2em')
        self.assertEqual(fd('margin: 2em; margin-right: 1em', 'margin-top'), 'margin-bottom: 2em; margin-left: 2em; margin-right: 1em')
        self.assertEqual(fd('margin-right: 1em !important; margin: 2em', 'margin-top'), 'margin-right: 1em !important; margin-bottom: 2em; margin-left: 2em')
        self.assertEqual(
            fd('margin: 2em !important; margin-right: 1em', 'margin-top'),
            'margin-right: 2em !important; margin-bottom: 2em !important; margin-left: 2em !important',
        )

        self.assertTrue(rename_class(c, 'old', '1new'))
        # Whole class names only, escaped as needed
        self.assertEqual(self.style_rules(sheet), ['p.\\31 new, .old-x, #old'])
        sheet2 = c.parse_stylesheet('p[class~="old"] > a:not([CLASS~=old i]), [class~=old-x], [class*=old], [class=old] {}')
        self.assertTrue(rename_class_in_sheet(sheet2, 'old', 'new'))
        self.assertEqual(self.style_rules(sheet2), ['p[class~="new"] > a:not([class~="new" i]), [class~=old-x], [class*=old], [class=old]'])
        self.assertEqual(root.xpath('//*[local-name()="p"]/@class'), ['1new old-x'])
        self.assertTrue(rename_ids_in_css(c, {'old': 'new'}))
        self.assertEqual(self.style_rules(sheet), ['p.\\31 new, .old-x, #new'])

        sheet = sort_sheet(c, '@import "x.css"; b { x: y } /* c */ #a, .b { x: y } @font-face { font-family: Z } a { x: y } @font-face { font-family: A }')
        self.assertEqual(
            [r.css_text.partition('{')[0].strip() for r in sheet.rules],
            ['/* c */', '@import "x.css";', '@font-face', '@font-face', 'a', 'b', '.b, #a'],
        )
        ff = [r for r in sheet.rules if r.type is RuleType.FONT_FACE]
        self.assertEqual([r.css_text for r in ff], ['@font-face {\n  font-family: A;\n}', '@font-face {\n  font-family: Z;\n}'])

    def test_fonts(self) -> None:
        from calibre.ebooks.oeb.polish.fonts import change_font, font_family_data

        c = self.container({
            'a.html': html(
                '<p style="font-family: Old, serif">x</p><p style="font: 12px Old">y</p>',
                '<style>@media screen { p { font-family: "Old" } }</style>',
            ),
            's.css': '@font-face { font-family: Old; src: local(x), url("f 1.ttf") } h1 { font: bold 2em Old, Other }',
            'f 1.ttf': b'font',
        })
        self.assertEqual(font_family_data(c), {'Old': True, 'serif': False, 'Other': False})
        self.assertTrue(change_font(c, 'Old', 'New One'))
        root = c.parsed('a.html')
        assert isinstance(root, etree._Element)
        # Strings in style attributes use single quotes
        self.assertEqual(root.xpath('//*[local-name()="p"]/@style'), ["font-family: 'New One', serif", "font: 12px 'New One'"])
        # <style> sheets are written back
        self.assertIn('"New One"', root.xpath('//*[local-name()="style"]')[0].text)
        sheet = c.parsed_stylesheet('s.css')
        # The embedded font is removed, found by its URL
        self.assertEqual([r.type for r in sheet.rules], [RuleType.STYLE])
        self.assertFalse(c.has_name('f 1.ttf'))
        rule = sheet.rules[0]
        assert isinstance(rule, StyleRule)
        self.assertEqual(rule.style['font'], 'bold 2em "New One", Other')

        # Fonts with only local() or missing sources are not embedded
        c = self.container({'s.css': '@font-face { font-family: L; src: local(x) } @font-face { font-family: M; src: url(m.ttf) }'})
        self.assertEqual(font_family_data(c), {'L': False, 'M': False})

        # Font files used by other families are not removed
        c = self.container({
            's.css': '@font-face { font-family: A; src: url(f.ttf) } @font-face { font-family: B; src: url(f.ttf) }'
            ' @font-face { font-family: C; src: url(g.ttf) }',
            'f.ttf': b'font',
            'g.ttf': b'font',
        })
        self.assertTrue(change_font(c, 'A'))
        self.assertTrue(c.has_name('f.ttf'))
        self.assertTrue(change_font(c, 'C'))
        self.assertFalse(c.has_name('g.ttf'))
        self.assertEqual(font_family_data(c), {'B': True})

        # Removing the only family in a font shorthand keeps the other properties
        c = self.container({'s.css': 'p { font: italic bold 24px/1.5 A !important; color: blue }'})
        self.assertTrue(change_font(c, 'A'))
        rule = c.parsed_stylesheet('s.css').rules[0]
        assert isinstance(rule, StyleRule)
        self.assertEqual(
            rule.style.to_css(single_line=True),
            'font-style: italic !important; font-variant: normal !important; font-weight: bold !important; font-stretch: normal !important;'
            ' font-size: 24px !important; line-height: 1.5 !important; color: blue',
        )

    def test_jump_to_class(self) -> None:
        from calibre.gui2.tweak_book.jump_to_class import NoMatchingRuleFound, RuleLocation, find_first_matching_rule

        raw = html('\n<p class="x">x</p>\n<p class="z">z</p>', '<style>.z { color: red }</style>')
        c = self.container({
            'a.html': raw,
            's.css': '@charset "utf-8";\n/* c */\n@import "i.css";\na { x: y }\n*html p { x: y }\n@-foo-bar { x }\n@media screen { .y { x: y } .X { x: y } }',
            'i.css': '/* c */ .z { x: y }',
        })

        def find(cls: str, line: int) -> RuleLocation:
            return find_first_matching_rule(c, 'a.html', raw, {'class': cls, 'sourceline_address': (line, ['p'])})

        # Addresses count rules as browsers do: without comments, @charset,
        # unknown at-rules and style rules whose selectors do not parse
        self.assertEqual(find('x', 2), RuleLocation([2, 1], 's.css'))
        # Through @import, the linked sheet comes before the <style> tag
        self.assertEqual(find('z', 3), RuleLocation([0], 'i.css'))
        with self.assertRaises(NoMatchingRuleFound):
            find('q', 2)

    def test_edit_book_helpers(self) -> None:
        from calibre.ebooks.oeb.polish.css import rename_class, sort_sheet
        from calibre.gui2.tweak_book import css_serialize_options, current_container, set_current_container
        from calibre.gui2.tweak_book.diff.view import beautify_text
        from calibre.gui2.tweak_book.editor.smarts.css import find_rule

        # Rule addresses as browsers count rules: no comments or @charset,
        # grouping rules such as @supports included
        raw = '@charset "utf-8";\n/* c */\n@supports (x: y) {\n  a { b: c }\n}\np { x: y }'
        self.assertEqual(find_rule(raw, (0, 0)), (4, 3))
        self.assertEqual(find_rule(raw, (1,)), (6, 1))
        self.assertEqual(find_rule(raw, (2,)), (None, None))
        # Rules that browsers drop are not counted: unknown at-rules and style
        # rules whose selectors do not parse
        raw = '*html p { x: y }\n@-foo-bar { x }\n@keyframes k { to { x: y } }\n.target { x: y }'
        self.assertEqual(find_rule(raw, (1,)), (4, 1))

        # A tab width that is not the default of kgcss
        from calibre.gui2 import tweak_book

        with patch.object(tweak_book, 'tprefs', {'editor_tab_stop_width': 3}):
            indent = '   '
            self.assertEqual(css_serialize_options().indent, indent)
            self.assertEqual(beautify_text('a{b:c}', 'css'), f'a {{\n{indent}b: c;\n}}\n')
            c = self.container({'s.css': 'a{b:c}', 'a.html': html('<p class="x">x</p>', '<style>.x { color: red }</style>')})
            previous = current_container()
            try:
                set_current_container(c)
                self.assertEqual(c.css_serialize_options.indent, indent)
                # <style> tags are written with the indent, as are sorted sheets
                rename_class(c, 'x', 'y')
                root = c.parsed('a.html')
                assert isinstance(root, etree._Element)
                self.assertEqual(root.xpath('//*[local-name()="style"]')[0].text, f'.y {{\n{indent}color: red;\n}}')
                self.assertEqual(c.stylesheet_text(sort_sheet(c, 'b{x:y} a{x:y}')), f'a {{\n{indent}x: y;\n}}\nb {{\n{indent}x: y;\n}}')
            finally:
                set_current_container(previous)

    def test_review_fixes(self) -> None:
        from calibre.ebooks.oeb.polish.css import merge_identical_properties, merge_identical_selectors, remove_unused_css, sort_sheet
        from calibre.ebooks.oeb.polish.kepubify import Options, process_stylesheet
        from calibre.ebooks.oeb.polish.pretty import pretty_css
        from calibre.gui2.tweak_book.jump_to_class import RuleLocation, find_first_matching_rule

        c = self.container({'a.html': html('<p class="x">x</p>', '<style>p { x: 1 } p { y: 2 }</style>'), 's.css': ''})
        # Selectors that do not parse are kept, with the lowest specificity
        self.assertEqual(self.style_rules(sort_sheet(c, 'b, *html p, a { c: d }')), ['*html p, a, b'])
        # Rules with nested rules are not merged, which would lose them
        sheet = c.parse_stylesheet('.a { .b { color: red } } .c { .d { color: blue } } .e { .f { x: y } } .e { .g { x: y } }')
        self.assertEqual(merge_identical_properties(sheet) + merge_identical_selectors(sheet), 0)
        # Merged rules of <style> tags are written back
        self.assertTrue(remove_unused_css(c, merge_rules=True))
        root = c.parsed('a.html')
        assert isinstance(root, etree._Element)
        self.assertEqual(root.xpath('//*[local-name()="style"]')[0].text.split(), 'p { x: 1; y: 2; }'.split())
        # Beautifying a sheet with an @charset gives UTF-8, as the editor expects
        self.assertEqual(
            pretty_css(c, 's.css', '@charset "iso-8859-1"; p::before { content: "é" }').decode('utf-8'),
            '@charset "iso-8859-1";\np::before {\n  content: "é";\n}\n',
        )
        # @page rules with comments survive kepubify and its removal
        css = '@page :first { margin: 0; /* x */ }\np { widows: 2 }'
        k = process_stylesheet(css, Options(remove_widows_and_orphans=True, remove_at_page_rules=True))
        self.assertTrue(k.startswith('/* calibre-removed-css-for-kobo: @page :first {'), k)
        self.assertIn('@page :first {\n  margin: 0;\n  /* x */\n}', process_stylesheet(k, Options(for_removal=True)))
        # Jump to class skips links to sheets that are not in the book
        raw = html('\n<p class="x">x</p>', '<link rel="stylesheet" href="missing.css"/>')
        c = self.container({'a.html': raw, 's.css': '.x { x: y }'})
        self.assertEqual(find_first_matching_rule(c, 'a.html', raw, {'class': 'x', 'sourceline_address': (2, ['p'])}), RuleLocation([0], 's.css'))

    def test_css_parser_style_plugins(self) -> None:
        # The code of the editor demo plugin as it was written for css_parser,
        # which must keep working on the css_parser-style views
        from kgcss.compat import CSSRule

        from calibre.ebooks.oeb.polish.container import OEB_DOCS, OEB_STYLES, serialize

        c = self.container({
            'a.html': html('<p style="font-size: 10pt; color: red">x</p>', '<style>p { font-size: 2em }</style>'),
            's.css': 'h1 { font-size: 12pt } @media screen { h2 { font-size: 1em } }',
        })

        def magnify_declaration(style: css_compat.CSSStyleDeclaration) -> None:
            val = style.getPropertyValue('font-size')
            if val:
                style.setProperty('font-size', val.replace(val.rstrip('emptx'), str(2 * float(val.rstrip('emptx')))))

        for name, media_type in c.mime_map.items():
            if media_type in OEB_STYLES:
                sheet = c.parsed(name)
                assert isinstance(sheet, css_compat.CSSStyleSheet)
                for rule in sheet.cssRules.rulesOfType(CSSRule.STYLE_RULE):
                    magnify_declaration(rule.style)
                c.dirty(name)
            elif media_type in OEB_DOCS:
                root = c.parsed(name)
                assert isinstance(root, etree._Element)
                for style_tag in root.xpath('//*[local-name()="style"]'):
                    sheet = c.parse_css(style_tag.text)
                    for rule in sheet.cssRules.rulesOfType(CSSRule.STYLE_RULE):
                        magnify_declaration(rule.style)
                    style_tag.text = serialize(sheet, 'text/css', pretty_print=True).decode('utf-8')
                for elem in root.xpath('//*[@style]'):
                    block = c.parse_css(elem.get('style'), is_declaration=True)
                    magnify_declaration(block)
                    elem.set('style', block.getCssText(separator=' '))
                c.dirty(name)
        self.assertEqual(c.parsed_stylesheet('s.css').css_text, 'h1 {\n  font-size: 24pt;\n}\n@media screen {\n  h2 {\n    font-size: 1em;\n  }\n}')
        root = c.parsed('a.html')
        assert isinstance(root, etree._Element)
        self.assertEqual(root.xpath('//*[local-name()="style"]')[0].text, 'p {\n  font-size: 4em;\n}\n')
        self.assertEqual(root.xpath('//*[local-name()="p"]/@style'), ['font-size: 20pt; color: red'])
