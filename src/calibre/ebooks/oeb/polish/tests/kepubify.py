#!/usr/bin/env python
# License: GPLv3 Copyright: 2025, Kovid Goyal <kovid at kovidgoyal.net>

from calibre.ebooks.oeb.base import OEB_DOCS, OEB_STYLES, XPath
from calibre.ebooks.oeb.polish.container import EpubContainer, get_container
from calibre.ebooks.oeb.polish.kepubify import (
    CSS_COMMENT_COOKIE,
    DUMMY_COVER_IMAGE_NAME,
    DUMMY_TITLE_PAGE_NAME,
    KOBO_JS_NAME,
    Options,
    is_probably_a_title_page,
    kepubify_html_data,
    kepubify_parsed_html,
    kepubify_path,
    serialize_html,
    unkepubify_path,
)
from calibre.ebooks.oeb.polish.parsing import parse
from calibre.ebooks.oeb.polish.tests.base import BaseTest, get_book_for_kepubify
from calibre.utils.ipc.simple_worker import fork_job


def kepubify_paths(paths: list[str], opts: Options) -> list[str]:
    return [kepubify_path(path, opts=opts, allow_overwrite=True) for path in paths]


class KepubifyTests(BaseTest):
    def test_kepubify(self) -> None:
        variants = [(has_cover, epub_version) for has_cover in (True, False) for epub_version in '23']
        paths = [get_book_for_kepubify(has_cover=has_cover, epub_version=epub_version) for has_cover, epub_version in variants]
        opts = Options()._replace(remove_widows_and_orphans=True, remove_at_page_rules=True)
        # Run in a worker process as generating the dummy cover for books
        # without one needs a QApplication, which tests must not create. A
        # single worker for all the books, as starting one is slow.
        outpaths = fork_job('calibre.ebooks.oeb.polish.tests.kepubify', 'kepubify_paths', args=(paths, opts), no_output=True)['result']

        def b(path: str, outpath: str, has_cover: bool) -> None:
            c = get_container(outpath, tweak_mode=True, ebook_cls=EpubContainer)
            spine_names = tuple(n for n, is_linear in c.spine_names)
            cname = 'titlepage.xhtml' if has_cover else f'{DUMMY_TITLE_PAGE_NAME}.xhtml'
            self.assertEqual(spine_names, (cname, 'index_split_000.html', 'index_split_001.html'))
            ps = c.open('page_styles.css', 'r').read()
            for q in (
                f'{CSS_COMMENT_COOKIE}: @page',
                f'-{CSS_COMMENT_COOKIE}-widows',
                f'-{CSS_COMMENT_COOKIE}-orphans',
            ):
                self.assertIn(q, ps)
            cimage = ('cover.png',) if has_cover else (f'{DUMMY_COVER_IMAGE_NAME}.jpeg',)
            self.assertEqual(cimage, tuple(c.manifest_items_with_property('cover-image')))
            # unkepubify
            outpath = unkepubify_path(outpath)
            expected = get_container(path, tweak_mode=True)
            actual = get_container(outpath, tweak_mode=True)
            self.assertEqual(
                tuple(expected.manifest_items_with_property('cover-image')),
                tuple(actual.manifest_items_with_property('cover-image')),
            )
            self.assertEqual(expected.mime_map, actual.mime_map)
            for name, mt in expected.mime_map.items():
                if mt in OEB_DOCS or mt in OEB_STYLES or name.endswith('.opf'):
                    self.assertEqual(expected.open(name, 'rb').read(), actual.open(name, 'rb').read())

        for (has_cover, epub_version), path, outpath in zip(variants, paths, outpaths, strict=True):
            with self.subTest(has_cover=has_cover, epub_version=epub_version):
                b(path, outpath, has_cover)

    def test_is_probably_a_title_page(self) -> None:
        import os

        from calibre.ebooks.oeb.polish.cover import find_cover_page, set_cover
        from calibre.ebooks.oeb.polish.tests.structure import cmi, create_epub
        from calibre.utils.resources import get_image_path

        def html(body: str, head: str = '') -> str:
            return (
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:xlink="http://www.w3.org/1999/xlink"><head><title>A Book</title>'
                f'<style>body {{ text-align: center; padding: 0; margin: 0; }} @page {{ margin: 0 }}</style>{head}</head><body>{body}</body></html>'
            )

        svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">{}<image width="10" height="10" xlink:href="c.png"/></svg>'
        long_title = 'A title that is very long, longer than fifty characters in total'
        for body, expected in (
            ('<div><img src="c.png" alt="A Book"/></div>', True),
            (svg.format(''), True),
            (svg.format(f'<title>{long_title}</title><desc>{long_title}</desc>'), True),
            ('<h1>A Book</h1><p>By Someone</p>', True),
            (f'<p>{long_title}</p>', False),
            (svg.format('') + f'<p>{long_title}</p>', False),
            ('<img src="a.png"/><img src="b.png"/>', False),
            ('<p>x</p>' * 5 + svg.format(''), True),
            ('<p>x</p>' * 11 + svg.format(''), False),
        ):
            root = parse(html(body))
            self.assertIs(is_probably_a_title_page(root), expected, body)
            # Detection must not modify the document
            self.assertEqual(root.xpath('//*[local-name()="title"]/text()')[0], 'A Book')
        self.assertTrue(is_probably_a_title_page(parse(html(f'<p>{long_title}</p>').replace('A Book', 'The Cover'))))

        # calibre generated cover pages, which have the book title as the text
        # alternative of the cover image, are title pages
        for no_svg in (False, True):
            ep = os.path.join(self.tdir, f'title-page-{no_svg}.epub')
            with open(ep, 'wb') as f:
                f.write(create_epub([cmi('a.html', html(f'<p>{long_title}</p>'))]).getvalue())
            c = get_container(ep, tdir=os.path.join(self.tdir, f'title-page-{no_svg}'), tweak_mode=True)
            metadata = c.opf_xpath('//opf:metadata')[0]
            dc_title = metadata.makeelement('{http://purl.org/dc/elements/1.1/}title')
            dc_title.text = long_title
            metadata.append(dc_title)
            c.dirty(c.opf_name)
            set_cover(c, get_image_path('lt.png'), options={'no_svg': no_svg})
            titlepage = find_cover_page(c)
            assert titlepage is not None
            root = c.parsed(titlepage)
            self.assertIs(is_probably_a_title_page(root), True, no_svg)
            self.assertFalse(is_probably_a_title_page(c.parsed('a.html')))

    def test_kepubify_html(self) -> None:
        prefix = f'''<?xml version='1.0' encoding='utf-8'?>
<html xmlns="http://www.w3.org/1999/xhtml"><head>\
<style type="text/css" id="kobostylehacks">div#book-inner {{ margin-top: 0; margin-bottom: 0; }}</style>\
<style type="text/css" id="koboSpanStyle">.koboSpan {{ -webkit-text-combine: inherit; }}</style>\
<script type="text/javascript" src="{KOBO_JS_NAME}"/></head>\
<body><div id="book-columns"><div id="book-inner">'''
        suffix = '</div></div></body></html>'

        def perform(src: str, expected: str, prefer_justification: bool) -> None:
            opts = Options(remove_widows_and_orphans=True, remove_at_page_rules=True, prefer_justification=prefer_justification)
            root = kepubify_html_data(src, KOBO_JS_NAME, opts)
            actual = serialize_html(root).decode('utf-8')
            actual = actual[len(prefix) : -len(suffix)]
            self.assertEqual(expected, actual, f'\n\nText:\n{src}\n\nExpected:\n{expected}\n\nActual:\n{actual}')
            expected = serialize_html(parse(src)).decode('utf-8')
            opts = opts._replace(for_removal=True)
            kepubify_parsed_html(root, KOBO_JS_NAME, opts)
            actual = serialize_html(root).decode('utf-8')
            self.assertEqual(expected, actual, f'\n\nText:\n{src}\n\nExpected:\n{expected}\n\nActual:\n{actual}')

        for src, expected in {
            # basics
            '<p>one</p>  <p>\xa0</p><p>\xa0<i>a</i></p>': '<p><span class="koboSpan" id="kobo.1.1">one</span>'
            '</p>  <p><span class="koboSpan" id="kobo.2.1">&#160;</span></p>'
            '<p>&#160;<i><span class="koboSpan" id="kobo.3.1">a</span></i></p>',
            '<p>Simple sentences. In a single paragraph.<p>A sentence <i>with <b>nested</b>, tailed</i> formatting. Another.': (
                (
                    '<p><span class="koboSpan" id="kobo.1.1">Simple sentences. </span><span class="koboSpan" id="kobo.1.2">In a single paragraph.</span></p>'
                    '<p><span class="koboSpan" id="kobo.2.1">A sentence </span><i><span class="koboSpan" id="kobo.2.2">with </span>'
                    '<b><span class="koboSpan" id="kobo.2.3">nested</span></b><span class="koboSpan" id="kobo.2.4">, tailed</span></i>'
                    '<span class="koboSpan" id="kobo.2.5"> formatting. </span>'
                    '<span class="koboSpan" id="kobo.2.6">Another.</span></p>'
                ),
                # with prefer_justification
                (
                    '<p><span class="koboSpan" id="kobo.1.1">Simple sentences.</span> <span class="koboSpan" id="kobo.1.2">In a single paragraph.</span></p>'
                    '<p><span class="koboSpan" id="kobo.2.1">A sentence</span> <i><span class="koboSpan" id="kobo.2.2">with</span>'
                    ' <b><span class="koboSpan" id="kobo.2.3">nested</span></b><span class="koboSpan" id="kobo.2.4">, tailed</span></i> '
                    '<span class="koboSpan" id="kobo.2.5">formatting.</span> '
                    '<span class="koboSpan" id="kobo.2.6">Another.</span></p>'
                ),
            ),
            # img tags
            '<p>An image<img src="x">with tail<img src="b"><i>without': '<p><span class="koboSpan" id="kobo.1.1">'
            'An image</span><span class="koboSpan" id="kobo.2.1"><img src="x"/></span>'
            '<span class="koboSpan" id="kobo.2.2">with tail</span>'
            '<span class="koboSpan" id="kobo.3.1"><img src="b"/></span><i><span class="koboSpan" id="kobo.3.2">without</span></i></p>',
            # comments
            '<p>A comment<!-- xx -->with tail<p>A comment<!-- xx --><i>without tail': '<p><span class="koboSpan" id="kobo.1.1">A comment</span>'
            '<!-- xx --><span class="koboSpan" id="kobo.1.2">with tail</span></p>'
            '<p><span class="koboSpan" id="kobo.2.1">A comment</span><!-- xx --><i><span class="koboSpan" id="kobo.2.2">without tail</span></i></p>',
            # nested block tags
            '<div>A div<div> nested.<ul><li>A list<p> with nested block</p> tail1</li> tail2</ul> tail3': (
                (
                    '<div><span class="koboSpan" id="kobo.1.1">A div</span><div><span class="koboSpan" id="kobo.1.2"> nested.</span>'
                    '<ul><li><span class="koboSpan" id="kobo.2.1">A list</span><p><span class="koboSpan" id="kobo.3.1"> with nested block</span></p>'
                    '<span class="koboSpan" id="kobo.3.2"> tail1</span></li><span class="koboSpan" id="kobo.3.3"> tail2</span></ul>'
                    '<span class="koboSpan" id="kobo.3.4"> tail3</span></div></div>'
                ),
                # with prefer_justification
                (
                    '<div><span class="koboSpan" id="kobo.1.1">A div</span><div> <span class="koboSpan" id="kobo.1.2">nested.</span>'
                    '<ul><li><span class="koboSpan" id="kobo.2.1">A list</span><p> <span class="koboSpan" id="kobo.3.1">with nested block</span></p>'
                    ' <span class="koboSpan" id="kobo.3.2">tail1</span></li> <span class="koboSpan" id="kobo.3.3">tail2</span></ul>'
                    ' <span class="koboSpan" id="kobo.3.4">tail3</span></div></div>'
                ),
            ),
            # skipped tags
            '<div>Script: <script>a = 1</script> with tail': (
                '<div><span class="koboSpan" id="kobo.1.1">Script: </span><script>a = 1</script><span class="koboSpan" id="kobo.1.2"> with tail</span></div>',
                '<div><span class="koboSpan" id="kobo.1.1">Script:</span> <script>a = 1</script> <span class="koboSpan" id="kobo.1.2">with tail</span></div>',
            ),
            '<div>Svg: <svg>mouse</svg><i> no tail': (
                (
                    '<div><span class="koboSpan" id="kobo.1.1">Svg: </span><svg xmlns="http://www.w3.org/2000/svg">mouse</svg>'
                    '<i><span class="koboSpan" id="kobo.1.2"> no tail</span></i></div>'
                ),
                (
                    '<div><span class="koboSpan" id="kobo.1.1">Svg:</span> <svg xmlns="http://www.w3.org/2000/svg">mouse</svg>'
                    '<i> <span class="koboSpan" id="kobo.1.2">no tail</span></i></div>'
                ),
            ),
            # encoding quirks
            '<p>A\xa0nbsp;&nbsp;': (
                '<p><span class="koboSpan" id="kobo.1.1">A&#160;nbsp;&#160;</span></p>',
                '<p><span class="koboSpan" id="kobo.1.1">A&#160;nbsp;</span>&#160;</p>',
            ),
            '<div><script>1 < 2 & 3</script>':  # escaping with cdata note that kepubify doesn't do this
            '<div><script><![CDATA[1 < 2 & 3]]></script></div>',
            # CSS filtering
            '<div><style>@page {\n  margin: 13px;\n}\ndiv {\n  widows: 12;\n  color: red;\n}'
            '</style>Some</div>': f'<div><style>/* {CSS_COMMENT_COOKIE}: @page {{\n  margin: 13px;\n}} */\n'
            f'div {{\n  -{CSS_COMMENT_COOKIE}-widows: 12;\n  color: red;\n}}</style>'
            '<span class="koboSpan" id="kobo.1.1">Some</span></div>',
        }.items():
            if isinstance(expected, str):
                expected = expected, expected
            perform(src, expected[0], False)
            perform(src, expected[1], True)

    def test_kepubify_preserves_body_and_span_text(self) -> None:
        def doc(body: str) -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>{body}</body></html>'

        wrapper = '<div id="book-columns"><div id="book-inner">Inner <p>Inside</p> tail</div></div>'
        span = '<span class="koboSpan" id="kobo.1.1">Before <b>one</b> mid <i>two</i> after</span>'
        remove = Options(for_removal=True)
        for before, after in (
            ('  Text only.  ', '  Text only.  '),
            ('Lead <p>Inside</p> tail', 'Lead <p>Inside</p> tail'),
            ('Before ' + wrapper + ' after <p>End</p>', 'Before Inner <p>Inside</p> tail after <p>End</p>'),
            ('<p>First</p> ' + wrapper + ' <p>End</p>', '<p>First</p> Inner <p>Inside</p> tail <p>End</p>'),
            ('<p>Start <em>here</em> ' + span + ' tail</p>', '<p>Start <em>here</em> Before <b>one</b> mid <i>two</i> after tail</p>'),
            ('<p><img src="i"/> <i>Next</i></p>', '<p><img src="i"/> <i>Next</i></p>'),
        ):
            with self.subTest(before=before):
                expected = parse(doc(after))
                self.assertEqual(serialize_html(kepubify_html_data(doc(before), opts=remove)), serialize_html(expected))
                for justify in (False, True):
                    root = kepubify_html_data(doc(before), opts=Options(prefer_justification=justify))
                    self.assertEqual(XPath('string(./h:body)')(root), XPath('string(./h:body)')(expected))
                    kepubify_parsed_html(root, KOBO_JS_NAME, remove)
                    self.assertEqual(serialize_html(root), serialize_html(expected))

    def test_kepubify_removes_clashing_ids(self) -> None:
        raw = '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><div id="book-columns"/><p id="book-inner">One</p></body></html>'
        root = kepubify_html_data(raw)
        for q in ('book-columns', 'book-inner'):
            self.assertEqual(len(XPath(f'//*[@id="{q}"]')(root)), 1)

    def test_kepubify_indented_body(self) -> None:
        raw = '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>\n  <p>One</p><p>Two</p></body></html>'
        for justify in (False, True):
            root = kepubify_html_data(raw, opts=Options(prefer_justification=justify))
            self.assertEqual(XPath('//h:p/h:span/@id')(root), ['kobo.1.1', 'kobo.2.1'])
            kepubify_parsed_html(root, KOBO_JS_NAME, Options(for_removal=True))
            self.assertEqual(serialize_html(root), serialize_html(parse(raw)))

    def test_kepubify_without_head(self) -> None:
        for text in ('Text only', 'Lead <p>Inside</p> tail'):
            raw = f'<html xmlns="http://www.w3.org/1999/xhtml"><body>{text}</body></html>'
            for justify in (False, True):
                opts = Options(prefer_justification=justify, extra_css='p { color: black }')
                root = kepubify_html_data(raw, opts=opts)
                kepubify_parsed_html(root, KOBO_JS_NAME, Options(for_removal=True))
                self.assertEqual(serialize_html(root), serialize_html(parse(raw)))
