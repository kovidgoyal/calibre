#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import os
from base64 import standard_b64encode
from functools import partial
from io import BytesIO
from itertools import count
from typing import TYPE_CHECKING
from zipfile import ZIP_STORED, ZipFile

from calibre import prepare_string_for_xml
from calibre.ebooks.metadata.book.base import Metadata
from calibre.ebooks.metadata.opf3 import CALIBRE_PREFIX
from calibre.ebooks.oeb.base import EPUB, EPUB_NS, OEB_DOCS, OPF, XHTML, barename, urlquote, xml2text
from calibre.ebooks.oeb.polish.container import get_container
from calibre.ebooks.oeb.polish.cover import clean_opf, find_cover_image, find_cover_page, mark_as_cover, mark_as_titlepage
from calibre.ebooks.oeb.polish.create import create_book
from calibre.ebooks.oeb.polish.tests.base import BaseTest
from calibre.ebooks.oeb.polish.toc import TOC, commit_nav_toc, find_existing_nav_toc, get_landmarks, get_toc
from calibre.ebooks.oeb.polish.toc import from_xpaths as toc_from_xpaths
from calibre.ebooks.oeb.polish.upgrade import upgrade_book
from calibre.ebooks.oeb.polish.utils import guess_type
from calibre.utils.logging import default_log
from calibre.utils.resources import get_image_path as P

if TYPE_CHECKING:
    import unittest
    from collections.abc import Sequence

    from lxml.etree import _Element

    from calibre.ebooks.oeb.polish.check.base import BaseError
    from calibre.ebooks.oeb.polish.check.parsing import DanglingIdReference
    from calibre.ebooks.oeb.polish.container import Container

#: A manifest entry for create_epub() of the form: (name, data, properties)
type ManifestItem = tuple[str, bytes | str, str | None]

OPF_TEMPLATE = f'''
<package xmlns="http://www.idpf.org/2007/opf" version="{{ver}}" prefix="calibre: {CALIBRE_PREFIX}" unique-identifier="uid">
    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
        <dc:identifier id="uid">test</dc:identifier>
        {{metadata}}
    </metadata>
    <manifest>{{manifest}}</manifest>
    <spine>{{spine}}</spine>
    <guide>{{guide}}</guide>
</package>'''


def create_manifest_item(name: str, data: bytes | str = b'', properties: str | None = None) -> ManifestItem:
    return name, data, properties


cmi = create_manifest_item


def create_epub(
    manifest: Sequence[ManifestItem],
    spine: Sequence[str] = (),
    guide: Sequence[tuple[str, str, str]] = (),
    meta_cover: str | None = None,
    ver: int = 3,
) -> BytesIO:
    mo = []
    for name, data, properties in manifest:
        mo.append(
            '<item id="{}" href="{}" media-type="{}" {}/>'.format(
                prepare_string_for_xml(name, True), urlquote(name), guess_type(name), (f'properties="{properties}"' if properties else '')
            )
        )
    mo = ''.join(mo)
    metadata = ''
    if meta_cover:
        metadata = f'<meta name="cover" content="{meta_cover}"/>'
    if not spine:
        spine = [x[0] for x in manifest if guess_type(x[0]) in OEB_DOCS]
    spine = ''.join(f'<itemref idref="{name}"/>' for name in spine)
    guide_xml = ''.join(f'<reference href="{name}" type="{typ}" title="{title}"/>' for name, typ, title in guide)
    opf = OPF_TEMPLATE.format(manifest=mo, ver=f'{ver}.0', metadata=metadata, spine=spine, guide=guide_xml)
    buf = BytesIO()
    with ZipFile(buf, 'w', ZIP_STORED) as zf:
        zf.writestr(
            'META-INF/container.xml',
            b'''
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
   <rootfiles>
      <rootfile full-path="content.opf" media-type="application/oebps-package+xml"/>
   </rootfiles>
</container>''',
        )
        zf.writestr('content.opf', opf.encode('utf-8'))
        for name, data, properties in manifest:
            if isinstance(data, str):
                data = data.encode('utf-8')
            zf.writestr(name, data or b'\0')
    buf.seek(0)
    return buf


counter = count()


class Structure(BaseTest):
    def test_render_epub_accessibility_metadata(self) -> None:
        import json
        from pathlib import Path

        from calibre.ebooks.oeb.base import OPF
        from calibre.srv.render_book import RENDER_VERSION, render

        content = [cmi('a.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1>Chapter</h1><p>Text</p></body></html>')]
        declared = {
            'schema:accessibilitySummary': ['Text and images.'],
            'schema:accessModeSufficient': ['textual,visual', 'textual'],
            'schema:accessibilityHazard': ['none'],
        }
        cases = (
            (3, declared, True, 'epub'),
            (3, declared, False, 'epub'),
            (3, declared, True, 'kepub'),
            (3, {}, True, 'epub'),
            (2, declared, True, 'epub'),
            (2, {}, True, 'epub'),
        )
        for version, metadata, virtualize, ext in cases:
            with self.subTest(version=version, metadata=bool(metadata), virtualize=virtualize, ext=ext):
                container = self.create_epub(content, ver=version)
                parent = container.opf_xpath('//opf:metadata')[0]
                for prop, values in metadata.items():
                    for value in values:
                        if version == 2:
                            tag = parent.makeelement(OPF('meta'), name=prop, content=value)
                        else:
                            tag = parent.makeelement(OPF('meta'), property=prop)
                            tag.text = value
                        parent.append(tag)
                if version == 3:
                    # Neither refinements nor EPUB 2 style tags are declarations for an EPUB 3 book
                    refinement = parent.makeelement(OPF('meta'), property='schema:accessibilitySummary', refines='#uid')
                    refinement.text = 'This is not a declaration for the book.'
                    parent.append(refinement)
                    parent.append(parent.makeelement(OPF('meta'), name='schema:accessibilityHazard', content='flashing'))
                container.dirty(container.opf_name)
                path = Path(self.tdir) / f'accessibility-{next(counter)}.{ext}'
                container.commit(str(path))
                output = path.with_suffix('')
                output.mkdir()
                render(str(path), str(output), virtualize_resources=virtualize)
                manifest = json.loads((output / 'calibre-book-manifest.json').read_bytes())
                self.assertEqual(manifest['version'], RENDER_VERSION)
                self.assertEqual(manifest['accessibility_metadata'], metadata)

    def test_non_linear_spine_toc(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber, create_oebbook

        page = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>{0}</title></head><body><h1>{1}</h1></body></html>'
        chapters = ['First', 'Second', 'Last']
        for pos, same_title in ((1, False), (0, True)):
            names = chapters.copy()
            names.insert(pos, 'Notes')
            c = self.create_epub([cmi(name + '.html', page.format('Book' if same_title else name, name)) for name in names], ver=2)
            c.opf_xpath('//opf:spine/opf:itemref')[pos].set('linear', 'no')
            c.dirty(c.opf_name)
            c.commit_item(c.opf_name)

            src = c.name_to_abspath(c.opf_name)
            plumber = Plumber(src, os.path.join(self.tdir, 'out.epub'), c.log)
            plumber.setup_options()
            book = create_oebbook(c.log, src, plumber.opts)
            self.assertEqual([(x.title, x.href) for x in book.toc], [(name, name + '.html') for name in chapters])

    def test_non_html_spine_items(self) -> None:
        # EPUB 3 allows images in the spine, with a fallback chain ending in
        # an HTML document, see https://bugs.launchpad.net/calibre/+bug/2193463
        import json
        from pathlib import Path

        from calibre.ebooks.conversion.plumber import Plumber, create_oebbook
        from calibre.srv.render_book import render

        def page(body: str) -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'

        nav = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>'
            '<li><a href="a.png">A</a></li><li><a href="p.xhtml">P</a></li><li><a href="b.png#x">B</a></li></ol></nav></body></html>'
        )
        c = self.create_epub(
            [
                cmi('nav.xhtml', nav, 'nav'),
                cmi('a.png'),
                cmi('fb.xhtml', page('<img src="a.png"/>')),
                cmi('p.xhtml', page('<p><a href="b.png">b</a> <a href="a.png#x">a</a> <img src="b.png"/></p>')),
                cmi('b.png'),
                cmi('c.png'),
            ],
            spine=('a.png', 'p.xhtml', 'b.png', 'c.png', 'a.png'),
        )
        for item in c.opf_xpath('//opf:manifest/opf:item'):
            if item.get('id') == 'a.png':
                item.set('fallback', 'fb.xhtml')
            elif item.get('id') == 'c.png':  # fallback already in the spine
                item.set('fallback', 'p.xhtml')
        c.dirty(c.opf_name)
        path = Path(self.tdir) / 'spine-images.epub'
        c.commit(str(path))

        # The viewer, the EPUB Input plugin replaces the images in the spine
        output = path.with_suffix('')
        output.mkdir()
        render(str(path), str(output))
        manifest = json.loads((output / 'calibre-book-manifest.json').read_bytes())
        self.assertEqual(['fb.xhtml', 'p.xhtml', 'b.xhtml', 'c.xhtml'], manifest['spine'])
        for name in manifest['spine']:
            self.assertTrue(manifest['files'][name]['is_html'], name)
        self.assertEqual([('fb.xhtml', ''), ('p.xhtml', ''), ('b.xhtml', '')], [(x['dest'], x['frag']) for x in manifest['toc']['children']])
        ltm = manifest['link_to_map']
        self.assertIn('p.xhtml', ltm['b.xhtml'][''])
        self.assertIn('p.xhtml', ltm['fb.xhtml'][''])
        self.assertNotIn('b.png', ltm)
        self.assertNotIn('a.png', ltm)
        wrapper = (output / 'b.xhtml').read_text()
        self.assertIn('["data-calibre-src","b.png"]', wrapper.replace(' ', ''))

        # Conversion of books not processed by the EPUB Input plugin, images
        # are replaced by their fallback only
        plumber = Plumber(c.name_to_abspath(c.opf_name), os.path.join(self.tdir, 'out.epub'), c.log)
        plumber.setup_options()
        oeb = create_oebbook(c.log, c.name_to_abspath(c.opf_name), plumber.opts)
        self.assertEqual(['fb.xhtml', 'p.xhtml'], [x.href for x in oeb.spine])
        self.assertEqual(['fb.xhtml', 'p.xhtml'], [x.href for x in oeb.toc])
        p = oeb.manifest.hrefs['p.xhtml'].data
        self.assertEqual(['b.png', 'fb.xhtml'], p.xpath('//*[local-name()="a"]/@href'))
        self.assertEqual(['b.png'], p.xpath('//*[local-name()="img"]/@src'))

    def test_svg_spine_items(self) -> None:
        import json
        from pathlib import Path

        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ebooks.oeb.spine_fallback import prepare_svg_for_img_tag
        from calibre.srv.render_book import render
        from calibre.utils.xml_parse import safe_xml_fromstring

        def b64(data: bytes) -> str:
            return standard_b64encode(data).decode()

        def svg(body: str, pis: str = '') -> str:
            return f'{pis}<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="40" height="30">{body}</svg>'

        nav = (
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body><nav epub:type="toc"><ol>'
            '<li><a href="a.xhtml">A</a></li><li><a href="page.svg">P</a></li></ol></nav></body></html>'
        )
        page_svg = svg(
            '<style>@import "b.css"; text { font-family: url(f.ttf) }</style>'
            '<image xlink:href="in_page.png" width="40" height="30"/><image href="../outside.png"/><image href="a%00.png"/>'
            '<a xlink:href="a.xhtml"><text class="t">b&eacute;</text></a>',
            '<?xml-stylesheet href="css/page.css"?><?xml-stylesheet href="page2.css" media="print"?><?xml-stylesheet href="in_page.png"?>',
        )
        c = self.create_epub(
            [
                cmi('nav.xhtml', nav, 'nav'),
                cmi('a.xhtml', '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><a href="page.svg">p</a></body></html>'),
                cmi('page.svg', page_svg),
                cmi('css/page.css', '.t { fill: url(../in_page.png) }'),
                cmi('page2.css', '.p {\ffill: red }'.encode('utf-16')),
                cmi('b.css', '@import "b.css"; .b { fill: blue }'),
                cmi('f.ttf', b'font'),
                cmi('in_page.png', b'image'),
                cmi('large.svg', svg('<image xlink:href="large.png"/>')),
                cmi('large.png', bytes(9 * 1024 * 1024)),
                cmi('bad.svg', '<not-svg/>'),
                cmi(
                    'no_ns.svg',
                    svg('<image xlink:type="simple" xlink:href="in_page.png" style="fill: url(in_page.png) /*&#xffff;*/"/>').replace(
                        ' xmlns:xlink="http://www.w3.org/1999/xlink"', ''
                    ),
                ),
                cmi('outside.svg', svg('')),
            ],
            spine=('a.xhtml', 'page.svg', 'large.svg', 'no_ns.svg', 'bad.svg', 'outside.svg'),
        )
        path = Path(self.tdir) / 'spine-svg.epub'
        c.commit(str(path))

        # The viewer supports SVG images in the spine
        output = path.with_suffix('')
        output.mkdir()
        render(str(path), str(output))
        manifest = json.loads((output / 'calibre-book-manifest.json').read_bytes())
        self.assertEqual(['a.xhtml', 'page.svg', 'large.svg', 'no_ns.svg', 'bad.svg', 'outside.svg'], manifest['spine'])

        # Files outside the book are not read
        book_dir = Path(self.tdir) / 'svg-book'
        book_dir.mkdir()
        for x in (book_dir, book_dir.parent):
            (x / 'image.png').write_bytes(b'image')
        for href, is_embedded in (('image.png', True), ('../image.png', False)):
            self.assertIs(is_embedded, prepare_svg_for_img_tag(safe_xml_fromstring(svg(f'<image href="{href}"/>')), str(book_dir / 'a.svg'), str(book_dir)))
        outside = book_dir / 'outside.svg'
        outside.write_text(svg(''))
        c.opf_xpath('//opf:item[@href="outside.svg"]')[0].set('href', outside.as_posix().replace('/', '%252F'))
        c.dirty(c.opf_name)
        c.commit(str(path))

        # Conversion replaces them with pages containing the image
        out = os.path.join(self.tdir, 'out.epub')
        plumber = Plumber(str(path), out, c.log)
        plumber.merge_ui_recommendations([('no_default_epub_cover', True, 3)])  # generating a cover needs a QApplication
        plumber.run()
        self.assertFalse(outside.with_suffix('.xhtml').exists())
        c = get_container(out, tdir=os.path.join(self.tdir, 'out'), tweak_mode=True)
        self.assertEqual(['a.xhtml', 'page.xhtml', 'large.xhtml', 'no_ns.xhtml'], [name for name, _ in c.spine_names if name != 'titlepage.xhtml'])
        self.assertEqual(['a.xhtml', 'page.xhtml'], [x.dest for x in get_toc(c)])
        self.assertEqual(['page.xhtml'], c.parsed('a.xhtml').xpath('//*[local-name()="a"]/@href'))
        self.assertEqual(['page-1.svg'], c.parsed('page.xhtml').xpath('//*[local-name()="img"]/@src'))
        # An <img> tag does not load the files used by an SVG image, so they are embedded
        image, font = f'data:image/png;base64,{b64(b"image")}', f';base64,{b64(b"font")}'
        self.assertFalse(c.exists('page.svg'))  # replaced by a copy and not used elsewhere
        page = c.parsed('page-1.svg')
        self.assertEqual([image, '../outside.png', 'a%00.png'], page.xpath('//@*[local-name()="href"]'))
        page_css, print_css, own_css = page.xpath('//*[local-name()="style"]')
        self.assertIn(image, page_css.text)
        self.assertEqual(('.p {\nfill: red }', 'print'), (print_css.text, print_css.get('media')))
        self.assertIn(font, own_css.text)
        self.assertIn(b64(b'@import "b.css"; .b { fill: blue }'), own_css.text)
        self.assertEqual(['bé'], page.xpath('//*[local-name()="text"]/text()'))
        self.assertEqual([image], c.parsed('no_ns-1.svg').xpath('//@*[local-name()="href"]'))
        self.assertIn(f'xlink:href="{image}"', c.raw_data('no_ns-1.svg'))
        self.assertEqual(['large.png'], c.parsed('large.svg').xpath('//@*[local-name()="href"]'))

    def test_svg_embedding_limits(self) -> None:
        from base64 import standard_b64decode
        from pathlib import Path

        from calibre.ebooks.oeb.spine_fallback import MAX_EMBED_DEPTH, SVGTooLarge, prepare_svg_for_img_tag
        from calibre.utils.xml_parse import safe_xml_fromstring

        book_dir = Path(self.tdir) / 'svg-limits'
        book_dir.mkdir()

        def svg(body: str) -> str:
            return f'<svg xmlns="http://www.w3.org/2000/svg">{body}</svg>'

        def prepare(body: str, **kw: int) -> str:
            root = safe_xml_fromstring(svg(body))
            prepare_svg_for_img_tag(root, str(book_dir / 'page.svg'), str(book_dir), **kw)
            return root[0].get('href') or root[0].text or ''

        # Stylesheets that each import the next one twice expand exponentially
        for i in range(MAX_EMBED_DEPTH):
            (book_dir / f'{i}.css').write_text(f'@import "{i + 1}.css"; @import url({i + 1}.css);')
        with self.assertRaises(SVGTooLarge):
            prepare('<style>@import "0.css";</style>', max_size=1024 * 1024)
        (book_dir / 'image.png').write_bytes(bytes(10000))
        with self.assertRaises(SVGTooLarge):
            prepare('<image href="image.png"/>' * 10, max_size=100000)
        # A long chain does not overflow the stack
        for i in range(500):
            (book_dir / f'chain{i}.css').write_text(f'@import "chain{i + 1}.css";')
        self.assertIn('data:text/css', prepare('<style>@import "chain0.css";</style>'))
        # The files used by nested SVG images are embedded as well
        (book_dir / 'nested.svg').write_text(svg('<image href="image.png"/><image href="page.svg"/>'))
        nested = safe_xml_fromstring(standard_b64decode(prepare('<image href="nested.svg"/>').partition(',')[2]))
        self.assertTrue((nested[0].get('href') or '').startswith('data:image/png'))
        self.assertEqual('page.svg', nested[1].get('href'))

    def test_image_cover_in_spine(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="4" height="3"><a href="a.xhtml"><rect width="4" height="3"/></a></svg>'
        html = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{}</body></html>'
        png = P('blank.png', data=True)

        def convert(ver: int, name: str, data: str | bytes, meta_cover: str | None) -> Container:
            n = next(counter)
            src, dest = (os.path.join(self.tdir, f'{n}-{x}.epub') for x in ('src', 'dest'))
            manifest = [cmi(name, data), cmi('a.xhtml', html.format('<p>text</p>')), cmi('raster.png', png)]
            with open(src, 'wb') as f:
                f.write(create_epub(manifest, (name, 'a.xhtml'), [(name, 'cover', 'Cover')], meta_cover, ver).getvalue())
            plumber = Plumber(src, dest, default_log)
            plumber.run()
            return get_container(dest, tdir=dest + '-files', tweak_mode=True)

        for ver in (2, 3):
            # A raster cover is specified for the SVG image, as rendering it needs a QApplication
            for name, data, meta_cover, expected in (('c.svg', svg, 'raster.png', 'raster.png'), ('c.png', png, None, 'c.png')):
                with self.subTest(ver=ver, name=name):
                    c = convert(ver, name, data, meta_cover)
                    self.assertEqual(['titlepage.xhtml', 'a.xhtml'], [x for x, _ in c.spine_names])
                    self.assertEqual([expected], c.parsed('titlepage.xhtml').xpath('//*[local-name()="image"]/@*[local-name()="href"]'))

    def test_special_characters_in_file_names(self) -> None:
        from calibre.constants import iswindows
        from calibre.ebooks.conversion.plumber import Plumber

        def page(body: str) -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'

        names = ['a#1.xhtml', 'b%23.xhtml', 'c 1é.xhtml', 'd;1.xhtml']
        if not iswindows:
            names += ['e?1.xhtml', 'f:1.xhtml']
        links = ''.join(f'<p><a href="{urlquote(name)}#x">{i}</a></p>' for i, name in enumerate(names))
        c = self.create_epub([cmi('index.xhtml', page(links))], guide=[('a%231.xhtml#x', 'text', 'Text'), ('index.xhtml#a:b', 'toc', 'ToC')], ver=2)
        for i, name in enumerate(names):
            c.add_file(name, page(f'<p id="x">{i}</p>').encode(), spine_index=i + 1)
        manifest = c.opf_xpath('//opf:manifest')[0]
        manifest.append(manifest.makeelement(OPF('item'), {'id': 'remote', 'href': 'http://example.com/p.png', 'media-type': 'image/png'}))
        spine = c.opf_xpath('//opf:spine')[0]
        spine.append(spine.makeelement(OPF('itemref'), idref='remote'))
        # Two manifest items for the same file, with the second one in the spine
        manifest.insert(0, manifest.makeelement(OPF('item'), {'id': 'duplicate', 'href': urlquote('c 1é.xhtml'), 'media-type': 'application/xhtml+xml'}))
        c.dirty(c.opf_name)
        src, dest = os.path.join(self.tdir, 'special.epub'), os.path.join(self.tdir, 'out.epub')
        c.commit(src)
        plumber = Plumber(src, dest, c.log)
        plumber.merge_ui_recommendations([('no_default_epub_cover', True, 3)])  # generating a cover needs a QApplication
        plumber.run()

        c = get_container(dest, tdir=os.path.join(self.tdir, 'out'), tweak_mode=True)
        self.assertEqual(['index.xhtml', *names], [name for name, _ in c.spine_names if name != 'titlepage.xhtml'])
        self.assertEqual(names, [x.dest for x in get_toc(c)])
        self.assertEqual(names, [c.href_to_name(x, 'index.xhtml') for x in c.parsed('index.xhtml').xpath('//*[local-name()="a"]/@href')])
        self.assertEqual(['a%231.xhtml#x'], c.opf_xpath('//opf:guide/opf:reference[@type="text"]/@href'))
        self.assertEqual(['index.xhtml#a:b'], c.opf_xpath('//opf:guide/opf:reference[@type="toc"]/@href'))
        # Characters that have no special meaning in a URL are not quoted
        self.assertIn('c 1é.xhtml', c.opf_xpath('//opf:manifest/opf:item/@href'))

    def test_special_characters_in_cover_and_nav_names(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber

        def page(body: str) -> str:
            return (
                f'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><head><title>t</title></head><body>{body}</body></html>'
            )

        def convert(
            ver: int,
            manifest: Sequence[ManifestItem],
            guide: Sequence[tuple[str, str, str]] = (),
            meta_cover: str | None = None,
            spine: Sequence[str] = (),
        ) -> Container:
            n = next(counter)
            src, dest = (os.path.join(self.tdir, f'{n}-{x}.epub') for x in ('src', 'dest'))
            with open(src, 'wb') as f:
                f.write(create_epub(manifest, spine, guide, meta_cover, ver).getvalue())
            plumber = Plumber(src, dest, default_log)
            # generating a cover needs a QApplication
            plumber.merge_ui_recommendations([('epub_version', str(ver), 3), ('no_default_epub_cover', True, 3)])
            plumber.input_plugin.for_viewer = False  # plugins are shared and other tests use the viewer
            plumber.run()
            return get_container(dest, tdir=dest + '-files', tweak_mode=True)

        def spine_names(c: Container) -> list[str]:
            return [name for name, _ in c.spine_names]

        text, image = cmi('a.xhtml', page('<p>text</p>')), cmi('pic#1.png', P('blank.png', data=True))
        # An image as cover
        c = convert(2, [text, cmi('p&q#1.png', image[1])], [('p%26q%231.png', 'cover', 'Cover')])
        self.assertEqual(['titlepage.xhtml', 'a.xhtml'], spine_names(c))
        self.assertEqual(['p&q%231.png'], c.parsed('titlepage.xhtml').xpath('//*[local-name()="image"]/@*[local-name()="href"]'))
        # An HTML page as cover
        for ver in (2, 3):
            c = convert(ver, [cmi('cover#1.xhtml', page('<p>cover</p>')), text, image], [('cover%231.xhtml', 'cover', 'Cover')], 'pic#1.png')
            self.assertEqual(['cover#1.xhtml', 'a.xhtml'], spine_names(c))
        landmarks = '<nav epub:type="landmarks"><ol><li><a epub:type="bodymatter" href="cover%231.xhtml">Start</a></li></ol></nav>'
        manifest = [cmi('cover#1.xhtml', page('<p>cover</p>')), text, image, cmi('nav.xhtml', page(landmarks), 'nav')]
        c = convert(3, manifest, [('cover%231.xhtml', 'cover', 'Cover')], 'pic#1.png', ('cover#1.xhtml', 'a.xhtml'))
        self.assertNotIn('bodymatter', [x['type'] for x in get_landmarks(c)])
        manifest[0] = cmi('cover(1).xhtml', page('<p>cover</p>'))
        manifest[-1] = cmi('nav.xhtml', page(landmarks.replace('%231', '(1)')), 'nav')
        c = convert(3, manifest, [('cover(1).xhtml', 'cover', 'Cover')], 'pic#1.png', ('cover(1).xhtml', 'a.xhtml'))
        self.assertNotIn('bodymatter', [x['type'] for x in get_landmarks(c)])
        manifest = [cmi('O#P/a b.xhtml', page('<p>text</p>')), cmi('O#P/nav.xhtml', page(landmarks.replace('cover%231', 'a%20b')), 'nav')]
        self.assertEqual(['O#P/a b.xhtml'], [x['dest'] for x in get_landmarks(convert(3, manifest, spine=('O#P/a b.xhtml',))) if x['type'] == 'bodymatter'])
        # Links to a file that is split, and the styles of the nav document
        nav = '<nav epub:type="toc" style="color: red"><ol><li><a href="b%231.xhtml#two">Two</a></li><li><a href="#x">Nav</a></li></ol></nav>'
        split = page('<h1>One</h1><p>1</p><h1 id="two" style="page-break-before: always">Two</h1><p>2</p>')
        link = page('<p><a href="b%231.xhtml#two">two</a></p>')
        c = convert(3, [cmi('a.xhtml', link), cmi('b#1.xhtml', split), cmi('nav#1.xhtml', page(nav), 'nav')], spine=('a.xhtml', 'b#1.xhtml'))
        href = c.parsed('a.xhtml').xpath('//*[local-name()="a"]/@href')[0]
        self.assertEqual('b#1_split_001.xhtml', c.href_to_name(href, 'a.xhtml'))
        self.assertTrue(c.parsed('nav#1.xhtml').xpath('//*[local-name()="link"]/@href'))
        self.assertIn('nav#1.xhtml', [x.dest for x in get_toc(c)])

    def create_epub(
        self,
        manifest: Sequence[ManifestItem],
        spine: Sequence[str] = (),
        guide: Sequence[tuple[str, str, str]] = (),
        meta_cover: str | None = None,
        ver: int = 3,
    ) -> Container:
        n = next(counter)
        ep = os.path.join(self.tdir, str(n) + 'book.epub')
        with open(ep, 'wb') as f:
            f.write(create_epub(manifest, spine, guide, meta_cover, ver).getvalue())
        c = get_container(ep, tdir=os.path.join(self.tdir, f'container{n}'), tweak_mode=True)
        return c

    def test_toc_detection(self) -> None:
        ep = os.path.join(self.tdir, 'book.epub')
        create_book(Metadata('Test ToC'), ep)
        c = get_container(ep, tdir=os.path.join(self.tdir, 'container'), tweak_mode=True)
        self.assertEqual(2, c.opf_version_parsed.major)
        self.assertTrue(len(get_toc(c)))
        c.opf.set('version', '3.0')
        self.assertEqual(3, c.opf_version_parsed.major)
        self.assertTrue(len(get_toc(c)))  # detect NCX toc even in epub 3 files
        c.add_file(
            'nav.html',
            b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            b'<body><nav epub:type="toc"><ol><li><a href="start.xhtml">EPUB 3 nav</a></li></ol></nav></body></html>',
            process_manifest_item=lambda item: item.set('properties', 'nav'),
        )
        toc = get_toc(c)
        self.assertTrue(len(toc))
        self.assertEqual(toc.as_dict['children'][0]['title'], 'EPUB 3 nav')

        def tfx(linear: str, expected: str) -> None:
            items = [f'<t{x}>{x}</t{x}>' for x in linear]
            html = '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            html += '<body>{}</body></html>'.format('\n'.join(items))
            with c.open('nav.html', 'wb') as f:
                f.write(html.encode('utf-8'))
            toc = toc_from_xpaths(c, ['//h:t' + x for x in sorted(set(linear))])

            def p(node: TOC) -> str:
                ans = ''
                if node.children:
                    ans += '['
                    for c in node.children:
                        ans += c.title + p(c)
                    ans += ']'
                return ans

            self.assertEqual(f'[{expected}]', p(toc))

        tfx('121333', '1[2]1[333]')
        tfx('1223424', '1[22[3[4]]2[4]]')
        tfx('32123', '321[2[3]]')
        tfx('123123', '1[2[3]]1[2[3]]')

    def test_nav_type_tokens(self) -> None:
        from lxml import etree

        c = self.create_epub([
            cmi('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="top">Text</p></body></html>'),
            cmi(
                'nav.html',
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" epub:prefix="ex: https://example.com/"><body>'
                '<nav epub:type="ex:toc"><ol><li><a href="a.html">Other</a></li></ol></nav>'
                '<nav epub:type="ex:main toc"><h2 id="head">Contents</h2><ol><li><a id="ch" href="a.html">Chapter</a></li></ol></nav>'
                '<nav epub:type="page-list ex:print"><h2 id="pages">Pages</h2><ol><li><a href="a.html#top">1</a></li></ol></nav>'
                '<nav epub:type=" landmarks "><h2 id="places">Places</h2><ol><li><a epub:type="bodymatter" href="a.html">Start</a></li></ol></nav>'
                '</body></html>',
                'nav',
            ),
        ])
        toc = get_toc(c)
        self.assertEqual([x.title for x in toc], ['Chapter'])
        self.assertEqual([p['pagenum'] for p in toc.page_list], ['1'])
        landmarks = get_landmarks(c)
        self.assertEqual([x['title'] for x in landmarks], ['Start'])
        toc.children[0].title = 'Renamed'
        commit_nav_toc(c, toc, landmarks=landmarks)
        root = c.parsed('nav.html')
        assert isinstance(root, etree._Element)
        self.assertEqual([n.get(EPUB('type')) for n in root.iterdescendants(XHTML('nav'))], ['ex:toc', 'ex:main toc', 'page-list ex:print', ' landmarks '])
        self.assertEqual(root.xpath('//*[@id="ch"]/text()'), ['Renamed'])
        self.assertEqual(root.xpath('//*[@id="head"]/text()'), ['Contents'])
        self.assertEqual(root.xpath('//*[@id="pages"]/text()'), ['Pages'])
        self.assertEqual(root.xpath('//*[@id="places"]/text()'), ['Places'])

    def test_navs_sharing_a_type_token(self) -> None:
        from lxml import etree

        nav = '<nav epub:type="{0}"><ol><li><a href="a.html">{0}</a></li></ol></nav>'
        for types, used in ((('toc', 'toc ex:brief'), 'toc'), (('ex:brief toc', 'toc'), 'toc'), (('ex:a toc', 'ex:b toc'), 'ex:a toc')):
            c = self.create_epub([
                cmi('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>Text</p></body></html>'),
                cmi(
                    'nav.html',
                    '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                    + ''.join(map(nav.format, types))
                    + '</body></html>',
                    'nav',
                ),
            ])
            toc = get_toc(c)
            self.assertEqual([x.title for x in toc], [used], types)
            commit_nav_toc(c, toc)
            root = c.parsed('nav.html')
            assert isinstance(root, etree._Element)
            self.assertEqual([x.text for x in root.iterdescendants(XHTML('a'))], list(types))

    def test_nav_ids_preserved(self) -> None:
        # Other files can link to ids in the nav, they must survive
        # re-generation of the nav, see https://bugs.launchpad.net/bugs/2169441
        body = b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="top">x</p></body></html>'
        c = self.create_epub([
            cmi('a.html', body),
            cmi('b.html', body),
            cmi('c.html', body),
            cmi(
                'nav.html',
                b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                b'<nav epub:type="toc"><h2 id="toch">Contents</h2><ol id="tocol">'
                b'<li id="lia"><a id="ida" href="a.html">A</a></li>'
                b'<li><a id="idb" href="b.html#top">B</a></li>'
                b'<li><a id="idc" href="c.html">C</a></li>'
                b'</ol></nav>'
                b'<nav epub:type="landmarks"><ol><li><a id="lma" epub:type="bodymatter" href="a.html">Start</a></li></ol></nav>'
                b'</body></html>',
                'nav',
            ),
        ])
        toc = get_toc(c)
        toc.children[2].remove_from_parent()  # removed entry
        toc.children[1].frag = None  # fragment removed during conversion
        toc.children[1].title = 'Changed'
        commit_nav_toc(c, toc, landmarks=get_landmarks(c))
        root = c.parsed('nav.html')

        def elem(eid: str) -> _Element:
            ans = root.xpath(f'//*[@id="{eid}"]')
            self.assertEqual(1, len(ans), eid)
            return ans[0]

        self.assertEqual(barename(elem('toch').tag), 'h1')
        self.assertEqual(barename(elem('tocol').tag), 'ol')
        self.assertEqual(barename(elem('lia').tag), 'li')
        self.assertEqual(elem('ida').get('href'), 'a.html')
        self.assertEqual(elem('idb').get('href'), 'b.html')
        self.assertEqual(elem('lma').get('href'), 'a.html')
        # No corresponding entry, so preserved as an empty anchor just before
        # the nav as a nav may contain only a heading and an <ol>, see
        # https://bugs.launchpad.net/bugs/2170400
        e = elem('idc')
        self.assertEqual(barename(e.tag), 'span')
        self.assertEqual(barename(e.getparent().tag), 'body')
        self.assertIs(e.getnext(), elem('toch').getparent())
        self.assertFalse(e.text)
        for nav in root.iterdescendants(XHTML('nav')):
            self.assertEqual([barename(x.tag) for x in nav], ['h1', 'ol'] if nav.get(f'{{{EPUB_NS}}}type') == 'toc' else ['ol'])

        # Conversion produces a ToC with no title, the heading from the
        # existing nav must be preserved, along with its id
        c = self.create_epub([
            cmi('a.html', body),
            cmi(
                'nav.html',
                b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
                b'<nav epub:type="toc"><h1 class="toc-title" id="hd-toc"><span class="special">CONTENTS</span></h1><ol>'
                b'<li><a href="a.html">A</a></li></ol></nav></body></html>',
                'nav',
            ),
        ])
        toc = get_toc(c)
        toc.toc_title = None
        commit_nav_toc(c, toc, previous_nav=('nav.html', c.parsed('nav.html')))
        root = c.parsed('nav.html')
        self.assertEqual(barename(elem('hd-toc').tag), 'h1')
        self.assertEqual(elem('hd-toc').get('class'), 'toc-title')
        self.assertEqual(xml2text(elem('hd-toc')).strip(), 'CONTENTS')
        self.assertEqual(barename(elem('hd-toc').getparent().tag), 'nav')
        self.assertEqual(1, len(root.xpath('//*[@class="special"]')))

    def test_landmarks_preserved_by_conversion(self) -> None:
        # EPUB input must replace guide entries with the landmarks from the
        # nav so that conversion to any output format uses them, see
        # https://bugs.launchpad.net/bugs/2172176
        from types import SimpleNamespace

        from calibre import CurrentDir
        from calibre.customize.ui import plugin_for_input_format
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.ebooks.metadata.opf2 import OPF
        from calibre.ebooks.oeb.transforms.guide import CUSTOM_GUIDE_TYPE_PREFIX
        from calibre.utils.logging import DevNull

        body = '<html xmlns="http://www.w3.org/1999/xhtml"><body><h1 id="h">{}</h1><p>x</p></body></html>'
        nav = (
            b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" epub:prefix="ex: https://example.com/"><body>'
            b'<nav epub:type="ex:main toc" id="toc"><ol><li><a href="a.html">A</a></li><li><a href="b.html">B</a></li></ol></nav>'
            b'<nav epub:type=" landmarks "><ol>'
            b'<li><a epub:type="toc" href="#toc">Contents</a></li>'
            b'<li><a epub:type="seriespage" href="b.html">Series</a></li>'
            b'<li><a epub:type="bodymatter" href="c.html#h">Start</a></li>'
            b'<li><a epub:type="index" href="missing.html">Index</a></li>'
            b'<li><a epub:type="bodymatter" href="d.html">Duplicate</a></li>'
            b'</ol></nav></body></html>'
        )
        epub = create_epub(
            [*(cmi(f'{x}.html', body.format(x)) for x in 'abcd'), cmi('nav.html', nav, 'nav')],
            spine=('a.html', 'b.html', 'c.html', 'd.html'),
            guide=[('b.html', 'text', 'Old start'), ('d.html', 'index', 'Index'), ('a.html', 'other.chapter', 'Chapter')],
        )
        src = os.path.join(self.tdir, 'landmarks.epub')
        with open(src, 'wb') as f:
            f.write(epub.getvalue())

        tdir = os.path.join(self.tdir, 'epub-input')
        os.mkdir(tdir)
        with CurrentDir(tdir), open(src, 'rb') as f:
            opf = plugin_for_input_format('epub').convert(f, SimpleNamespace(), 'epub', DevNull(), {})
            guide = {r.get('type'): (r.get('href'), r.get('title')) for r in OPF(opf, tdir).iterguide()}
        self.assertEqual(
            {
                'toc': ('nav.html#toc', 'Contents'),
                # Landmark types with no equivalent guide type use custom types
                CUSTOM_GUIDE_TYPE_PREFIX + 'seriespage': ('b.html', 'Series'),
                'text': ('c.html#h', 'Start'),
                # Guide entries for types not in the landmarks are kept
                'index': ('d.html', 'Index'),
                'other.chapter': ('a.html', 'Chapter'),
            },
            guide,
        )

        # The landmarks survive conversion to EPUB 3
        out = os.path.join(self.tdir, 'landmarks-out.epub')
        plumber = Plumber(src, out, DevNull())
        plumber.merge_ui_recommendations([('epub_version', '3', 3), ('no_default_epub_cover', True, 3)])
        plumber.run()
        c = get_container(out, tdir=os.path.join(self.tdir, 'landmarks-out'))
        self.assertEqual([(x.title, x.dest) for x in get_toc(c)], [('A', 'a.html'), ('B', 'b.html')])
        landmarks = [(e['type'], e['dest'], e['frag'], e['title']) for e in get_landmarks(c)]
        self.assertEqual(
            [
                ('toc', 'nav.html', 'toc', 'Contents'),
                ('seriespage', 'b.html', '', 'Series'),
                ('bodymatter', 'c.html', 'h', 'Start'),
                # Guide types not kept by conversion are dropped
                ('index', 'd.html', '', 'Index'),
            ],
            landmarks,
        )

    def test_split_on_page_breaks_in_conversion(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.utils.logging import DevNull

        css = '<style>h2 { page-break-before: always } .end { page-break-after: always }</style>'
        flat = '<p>intro</p><h2>A</h2><p class="end">a</p><p>mid</p><h2 id="b">B</h2><p pb_order="1" pb_before="1">b</p>'
        expected = ['intro', 'Aa', 'mid', 'Bb']
        counter = count()

        def convert(body: str) -> list[str]:
            n = next(counter)
            src = os.path.join(self.tdir, f'split-{n}.html')
            with open(src, 'w') as f:
                f.write(f'<html><head><title>t</title>{css}</head><body>{body}</body></html>')
            out = os.path.join(self.tdir, f'split-{n}.epub')
            plumber = Plumber(src, out, DevNull())
            plumber.merge_ui_recommendations([('no_default_epub_cover', True, 3)])
            plumber.run()
            c = get_container(out, tdir=os.path.join(self.tdir, f'split-out-{n}'))
            texts = []
            for name, is_linear in c.spine_names:
                root = c.parsed(name)
                self.assertFalse(root.xpath('//*[@pb_order or @pb_before]'), 'Temporary attributes not removed')
                texts.append(''.join(xml2text(x) for x in root.xpath('//*[local-name()="body"]')).replace('\n', '').replace(' ', ''))
            return texts

        # All split points are children of <body>
        self.assertEqual(expected, convert(flat))
        # Split points inside a wrapper, cannot be split at body children
        self.assertEqual(expected, convert(f'<div class="wrapper">{flat}</div>'))

    def test_split_fixes_links_in_existing_nav(self) -> None:
        # Links in the nav of the input book that point into a split file must
        # be rewritten relative to the nav, not to some other content file
        from calibre.ebooks.conversion.plumber import Plumber
        from calibre.utils.logging import DevNull

        body = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title><style>h2 {{ page-break-before: always }}</style></head><body>{}</body></html>'
        nav = (
            b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>'
            b'<nav epub:type="toc"><ol><li><a href="../text/a.html">A</a></li><li><a href="../text/c.html">C</a></li></ol></nav>'
            b'<nav epub:type="lot"><ol><li><a href="../text/a.html#b">Table B</a></li><li><a href="../text/c.html">Table C</a></li></ol></nav>'
            b'</body></html>'
        )
        epub = create_epub(
            [
                cmi('text/a.html', body.format('<h1>A</h1><p>a</p><h2 id="b">B</h2><p>b</p>')),
                cmi('text/c.html', body.format('<h1>C</h1><p>c</p>')),
                cmi('nav/nav.html', nav, 'nav'),
            ],
            spine=('text/a.html', 'text/c.html'),
        )
        src = os.path.join(self.tdir, 'split-nav.epub')
        with open(src, 'wb') as f:
            f.write(epub.getvalue())
        out = os.path.join(self.tdir, 'split-nav-out.epub')
        plumber = Plumber(src, out, DevNull())
        plumber.merge_ui_recommendations([('epub_version', '3', 3), ('no_default_epub_cover', True, 3)])
        plumber.run()
        c = get_container(out, tdir=os.path.join(self.tdir, 'split-nav-out'))
        self.assertEqual(['text/a_split_000.html', 'text/a_split_001.html', 'text/c.html'], [name for name, is_linear in c.spine_names])
        lot = c.parsed('nav/nav.html').xpath('//*[@epub:type="lot"]//*[local-name()="a"]/@href', namespaces={'epub': EPUB_NS})
        self.assertEqual(['../text/a_split_001.html#b', '../text/c.html'], lot)

    def test_guide_reference_without_type(self) -> None:
        # Guide references with no type must not cause a crash, see
        # https://bugs.launchpad.net/bugs/2170400
        from calibre.ebooks.conversion.plumber import Plumber, create_oebbook

        c = self.create_epub([cmi('a.html'), cmi('b.html')], guide=[('b.html', 'toc', 'Contents')], ver=2)
        for ref in c.opf_xpath('//opf:guide/opf:reference'):
            ref.attrib.pop('type')
        c.dirty(c.opf_name)
        c.commit()
        plumber = Plumber(c.name_to_abspath(c.opf_name), os.path.join(self.tdir, 'out.epub'), c.log)
        plumber.setup_options()
        oeb = create_oebbook(c.log, c.name_to_abspath(c.opf_name), plumber.opts)
        self.assertNotIn(None, oeb.guide)

    def test_missing_attributes(self) -> None:
        from calibre.ebooks.conversion.plumber import Plumber, create_oebbook

        # Guide references without href are ignored
        c = self.create_epub([cmi('a.html'), cmi('b.html')], guide=[('b.html', 'toc', 'Contents')], ver=2)
        for ref in c.opf_xpath('//opf:guide/opf:reference'):
            ref.attrib.pop('href')
        self.assertEqual([], get_landmarks(c))
        # Manifest items without id get a generated id
        for item in c.opf_xpath('//opf:manifest/opf:item[@href="b.html"]'):
            item.attrib.pop('id')
        c.dirty(c.opf_name)
        c.commit()
        plumber = Plumber(c.name_to_abspath(c.opf_name), os.path.join(self.tdir, 'out.epub'), c.log)
        plumber.setup_options()
        oeb = create_oebbook(c.log, c.name_to_abspath(c.opf_name), plumber.opts)
        self.assertNotIn(None, oeb.manifest.ids)
        self.assertIn('b.html', oeb.manifest.hrefs)
        # Empty page-list entries without title are ignored
        nav = '''<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops"><body>
        <nav epub:type="toc"><ol><li><a href="a.html">A</a></li></ol></nav>
        <nav epub:type="page-list"><ol><li><a href="a.html#p1"></a></li><li><a href="a.html#p2">2</a></li></ol></nav></body></html>'''
        c = self.create_epub([cmi('a.html'), cmi('nav.html', nav, 'nav')])
        self.assertEqual(['2'], [x['pagenum'] for x in get_toc(c).page_list])
        # Marking a file that is not in the spine as the titlepage does not move other files
        mark_as_titlepage(c, 'nav.html')
        mark_as_titlepage(c, 'missing.html')
        self.assertEqual(['nav.html', 'a.html'], [name for name, is_linear in c.spine_names])

    def test_ncx_page_list_labels(self) -> None:
        # calibre writes the value attribute as a counter for each page type, so only the label has the page name
        def target(value: str, label: str, frag: str, typ: str = 'normal') -> str:
            text = f'<navLabel><text>{label}</text></navLabel><navLabel xml:lang="fr"><text>x</text></navLabel>' if label else ''
            return f'<pageTarget value="{value}" type="{typ}">{text}<content src="a.html#{frag}"/></pageTarget>'

        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>x</text></docTitle>'
            '<navMap><navPoint id="1" playOrder="1"><navLabel><text>A</text></navLabel><content src="a.html"/></navPoint></navMap>'
            f'<pageList>{target("1", "iii", "p1", "front")}{target("1", "5", "p2")}{target("2", "", "p3")}</pageList></ncx>'
        )
        body = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="p1">1</p><p id="p2">2</p><p id="p3">3</p></body></html>'
        c = self.create_epub([cmi('a.html', body), cmi('toc.ncx', ncx)], ver=2)
        # An entry without a label keeps its value
        self.assertEqual(['iii', '5', '2'], [x['pagenum'] for x in get_toc(c).page_list])
        upgrade_book(c, lambda *a: None)
        self.assertEqual(['iii', '5', '2'], [x['pagenum'] for x in get_toc(c).page_list])

    def test_ncx_nav_lists_are_kept_on_upgrade(self) -> None:
        def target(label: str, src: str) -> str:
            return f'<navTarget><navLabel><text>{label}</text></navLabel><content src="{src}"/></navTarget>'

        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>x</text></docTitle>'
            '<navMap><navPoint id="1" playOrder="1"><navLabel><text>A</text></navLabel><content src="a.html"/></navPoint></navMap>'
            f'<navList class="loi"><navLabel><text>List of illustrations</text></navLabel>{target("Figure 1", "a.html#f1")}'
            f'{target("Figure 2", "a.html#f2")}{target("Missing", "missing.html")}</navList>'
            f'<navList><navLabel><text>Empty</text></navLabel>{target("Missing", "missing.html")}</navList></ncx>'
        )
        body = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="f1">1</p><p id="f2">2</p></body></html>'
        c = self.create_epub([cmi('a.html', body), cmi('toc.ncx', ncx)], ver=2)
        upgrade_book(c, lambda *a: None)
        root = c.parsed(find_existing_nav_toc(c))
        navs = root.xpath('//*[local-name()="nav" and not(@epub:type="toc") and not(@epub:type="landmarks")]', namespaces={'epub': EPUB_NS})
        # The list with no valid destinations is dropped
        self.assertEqual(1, len(navs))
        nav = navs[0]
        self.assertEqual('loi', nav.get(f'{{{EPUB_NS}}}type'))
        self.assertEqual(['List of illustrations'], nav.xpath('./*[local-name()="h1"]/text()'))
        self.assertEqual([('Figure 1', 'a.html#f1'), ('Figure 2', 'a.html#f2')], [(a.text, a.get('href')) for a in nav.xpath('.//*[local-name()="a"]')])

    def test_upgrade_without_guide_has_no_empty_landmarks(self) -> None:
        body = '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="start">1</p></body></html>'
        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>x</text></docTitle>'
            '<navMap><navPoint id="1" playOrder="1"><navLabel><text>A</text></navLabel><content src="a.html"/></navPoint></navMap></ncx>'
        )
        c = self.create_epub([cmi('a.html', body), cmi('toc.ncx', ncx)], ver=2)
        upgrade_book(c, lambda *a: None)
        root = c.parsed(find_existing_nav_toc(c))
        types = [n.get(f'{{{EPUB_NS}}}type') for n in root.xpath('//*[local-name()="nav"]')]
        self.assertEqual(['toc'], types)
        self.assertFalse(root.xpath('//*[local-name()="ol" and not(*)]'))

    def test_set_spine(self) -> None:
        c = self.create_epub([cmi('a.html'), cmi('b.html')])
        orig = list(c.spine_names)
        self.assertEqual(['a.html', 'b.html'], [name for name, linear in orig])
        # Passing in the spine_names iterator must not clear the spine
        c.set_spine(c.spine_names)
        self.assertEqual(orig, list(c.spine_names))
        c.set_spine([('b.html', True), ('a.html', True)])
        self.assertEqual([('b.html', True), ('a.html', True)], list(c.spine_names))
        # An invalid name leaves the spine unchanged
        with self.assertRaises(KeyError):
            c.set_spine([('a.html', True), ('missing.html', True)])
        self.assertEqual([('b.html', True), ('a.html', True)], list(c.spine_names))

    def test_landmarks_detection(self) -> None:
        c = self.create_epub([cmi('xxx.html'), cmi('a.html')], guide=[('xxx.html#moo', 'x', 'XXX'), ('a.html', '', 'YYY')], ver=2)
        self.assertEqual(2, c.opf_version_parsed.major)
        self.assertEqual(
            [
                {'dest': 'xxx.html', 'frag': 'moo', 'type': 'x', 'title': 'XXX'},
                {'dest': 'a.html', 'frag': '', 'type': '', 'title': 'YYY'},
            ],
            get_landmarks(c),
        )
        c = self.create_epub([cmi('xxx.html'), cmi('a.html')], ver=3)
        self.assertEqual(3, c.opf_version_parsed.major)
        c.add_file(
            'xxx/nav.html',
            b'<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">'
            b'<body><nav epub:type="toc" id="toc"><ol><li><a href="../a.html">A</a></li></ol></nav>'
            b'<nav epub:type="landmarks"><ol><li><a epub:type="x" href="../xxx.html#moo">XXX </a></li>'
            b'<li><a epub:type="toc" href="#toc">Contents</a></li>'
            b'<li><a href="../a.html"> YYY </a></li>'
            b'</ol></nav></body></html>',
            process_manifest_item=lambda item: item.set('properties', 'nav'),
        )
        self.assertEqual(
            [
                {'dest': 'xxx.html', 'frag': 'moo', 'type': 'x', 'title': 'XXX'},
                {'dest': 'xxx/nav.html', 'frag': 'toc', 'type': 'toc', 'title': 'Contents'},
                {'dest': 'a.html', 'frag': '', 'type': '', 'title': 'YYY'},
            ],
            get_landmarks(c),
        )

    def test_landmarks_are_kept_on_upgrade(self) -> None:
        # Upgrading to EPUB 3 removes the guide, so its entries have to end
        # up in the landmarks nav of the upgraded book, see commit_nav_toc()
        body = b'<html xmlns="http://www.w3.org/1999/xhtml"><body><p>x</p></body></html>'
        c = self.create_epub([cmi('xxx.html', body), cmi('a.html', body)], guide=[('xxx.html', 'cover', 'Cover'), ('a.html', 'text', 'Start')], ver=2)
        self.assertEqual(2, c.opf_version_parsed.major)
        dc = c.opf_xpath('//opf:metadata')[0].makeelement('{http://purl.org/dc/elements/1.1/}language')
        dc.text = 'eng'
        c.opf_xpath('//opf:metadata')[0].append(dc)
        upgrade_book(c, lambda *a: None)
        self.assertEqual(3, c.opf_version_parsed.major)
        # The default language of the OPF, which is only valid in EPUB 3
        self.assertEqual(c.opf.get('{http://www.w3.org/XML/1998/namespace}lang'), 'en')
        self.assertFalse(c.opf_xpath('./opf:guide'))
        self.assertEqual(
            [
                {'dest': 'xxx.html', 'frag': '', 'type': 'cover', 'title': 'Cover'},
                # The guide types are translated to the EPUB 3 vocabulary
                {'dest': 'a.html', 'frag': '', 'type': 'bodymatter', 'title': 'Start'},
            ],
            get_landmarks(c),
        )

    def test_epub3_covers(self) -> None:
        # cover image
        ce = partial(self.create_epub, ver=3)
        c = ce([cmi('c.jpg')])
        self.assertIsNone(find_cover_image(c))
        c = ce([cmi('c.jpg')], meta_cover='c.jpg')
        self.assertEqual('c.jpg', find_cover_image(c))
        c = ce([cmi('c.jpg', b'z', 'cover-image'), cmi('d.jpg')], meta_cover='d.jpg')
        self.assertEqual('c.jpg', find_cover_image(c))
        mark_as_cover(c, 'd.jpg')
        self.assertEqual('d.jpg', find_cover_image(c))
        self.assertFalse(c.opf_xpath('//*/@name'))

        # title page
        c = ce([cmi('c.html'), cmi('a.html')])
        self.assertIsNone(find_cover_page(c))
        mark_as_titlepage(c, 'a.html', move_to_start=False)
        self.assertEqual('a.html', find_cover_page(c))
        self.assertEqual('c.html', next(c.spine_names)[0])
        mark_as_titlepage(c, 'a.html', move_to_start=True)
        self.assertEqual('a.html', find_cover_page(c))
        self.assertEqual('a.html', next(c.spine_names)[0])

        # clean opf of all cover information
        c = ce(
            [cmi('c.jpg', b'z', 'cover-image'), cmi('c.html', b'', 'calibre:title-page'), cmi('d.html')],
            meta_cover='c.jpg',
            guide=[('c.jpg', 'cover', ''), ('d.html', 'cover', '')],
        )
        self.assertEqual(set(clean_opf(c)), {'c.jpg', 'c.html', 'd.html'})
        self.assertFalse(c.opf_xpath('//*/@name'))
        self.assertFalse(c.opf_xpath('//*/@type'))
        for prop in 'cover-image calibre:title-page'.split():
            self.assertEqual([], list(c.manifest_items_with_property(prop)))

    def test_epub2_covers(self) -> None:
        # cover image
        ce = partial(self.create_epub, ver=2)
        c = ce([cmi('c.jpg')])
        self.assertIsNone(find_cover_image(c))
        c = ce([cmi('c.jpg')], meta_cover='c.jpg')
        self.assertEqual('c.jpg', find_cover_image(c))
        c = ce([cmi('c.jpg'), cmi('d.jpg')], guide=[('c.jpg', 'cover', '')])
        self.assertEqual('c.jpg', find_cover_image(c))
        mark_as_cover(c, 'd.jpg')
        self.assertEqual('d.jpg', find_cover_image(c))
        self.assertEqual({'cover': 'd.jpg'}, c.guide_type_map)

        # title page
        c = ce([cmi('c.html'), cmi('a.html')])
        self.assertIsNone(find_cover_page(c))
        mark_as_titlepage(c, 'a.html', move_to_start=False)
        self.assertEqual('a.html', find_cover_page(c))
        self.assertEqual('c.html', next(c.spine_names)[0])
        mark_as_titlepage(c, 'a.html', move_to_start=True)
        self.assertEqual('a.html', find_cover_page(c))
        self.assertEqual('a.html', next(c.spine_names)[0])

    def test_download_external_stylesheet_resources(self) -> None:
        from pathlib import Path

        from calibre.ebooks.oeb.polish.main import download_resources
        from calibre.utils.img import create_canvas, image_to_data

        ext = Path(self.tdir) / 'external'
        ext.mkdir()
        (ext / 'tile.png').write_bytes(image_to_data(create_canvas(4, 4, '#ff0000'), fmt='PNG'))
        (ext / 'sub').mkdir()
        (ext / 'sub' / 'tile2.png').write_bytes(image_to_data(create_canvas(4, 4, '#00ff00'), fmt='PNG'))
        (ext / 'sub' / 'more.css').write_text('div { background-image: url(tile2.png) }')
        (ext / 'theme.css').write_text('@import url("sub/more.css");\np { background-image: url("tile.png") }')
        css_url = (ext / 'theme.css').as_uri()
        html = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title>'
            f'<link rel="stylesheet" type="text/css" href="{css_url}"/></head><body><p>x</p></body></html>'
        )
        c = self.create_epub([cmi('a.html', html)])
        reports: list[str] = []
        self.assertTrue(download_resources(c, reports.append))
        self.assertIn('Successfully downloaded all resources', reports)
        self.assertEqual(sum(1 for mt in c.mime_map.values() if mt == 'text/css'), 2)
        self.assertEqual(sum(1 for mt in c.mime_map.values() if mt == 'image/png'), 2)
        # Every link in the book now points to a file inside the book
        for name in c.mime_map:
            for link in c.iterlinks(name, get_line_numbers=False):
                if link and name != c.opf_name:
                    target = c.href_to_name(link, name)
                    self.assertTrue(target and c.exists(target), f'{link} in {name}')

    def test_ebook_meta_get_cover_is_read_only(self) -> None:
        from unittest.mock import patch

        from calibre.ebooks.metadata.cli import main as ebook_meta
        from calibre.utils.img import create_canvas, image_to_data

        html = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><p>x</p></body></html>'
        cover_data = image_to_data(create_canvas(20, 30, '#ff0000'), fmt='JPEG')
        raw = create_epub([cmi('c.jpg', cover_data), cmi('a.html', html)], meta_cover='c.jpg', ver=2).getvalue()
        ep = os.path.join(self.tdir, 'get-cover.epub')
        with open(ep, 'wb') as f:
            f.write(raw)
        cover = os.path.join(self.tdir, 'get-cover.jpg')
        with patch('calibre.ebooks.metadata.cli.prints'):
            ebook_meta(['ebook-meta', ep, '--get-cover', cover, '--disallow-rendered-cover'])
        with open(cover, 'rb') as f:
            self.assertEqual(f.read(), cover_data)
        with open(ep, 'rb') as f:
            self.assertEqual(f.read(), raw)

    def test_ebook_meta_disallow_rendered_cover_when_setting(self) -> None:
        from unittest.mock import patch

        from calibre.ebooks.metadata.cli import main as ebook_meta
        from calibre.ebooks.metadata.meta import get_metadata
        from calibre.utils.img import create_canvas, image_to_data

        html = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><img src="c.jpg" alt="x"/></body></html>'
        img = image_to_data(create_canvas(20, 30, '#0000ff'), fmt='JPEG')
        ep = os.path.join(self.tdir, 'no-cover.epub')
        with open(ep, 'wb') as f:
            f.write(create_epub([cmi('c.jpg', img), cmi('a.html', html)], ver=2).getvalue())
        cover = os.path.join(self.tdir, 'no-cover.jpg')
        with patch('calibre.ebooks.metadata.cli.prints'):
            ebook_meta(['ebook-meta', ep, '--disallow-rendered-cover', '--get-cover', cover, '--title', 'New title'])
        self.assertFalse(os.path.exists(cover))
        with open(ep, 'rb') as f:
            self.assertEqual(get_metadata(f, 'epub').title, 'New title')

    def test_cover_page_metadata(self) -> None:
        from calibre.ebooks.oeb.polish.check.accessibility import MissingAltText, MissingLanguage, check_accessibility
        from calibre.ebooks.oeb.polish.cover import set_cover
        from calibre.ebooks.oeb.transforms.cover import CoverManager
        from calibre.utils.resources import get_image_path

        # The title of the book is the text alternative of the cover image and
        # the language of the book is the language of the cover page
        title = 'Tom & Jerry "<100%>"'
        fill = CoverManager.fill_metadata
        self.assertEqual(
            fill('<html__lang__><img alt="__title__" src="%s"/></html>', title, 'de-AT') % 'x',
            '<html xml:lang="de-AT"><img alt="Tom &amp; Jerry &quot;&lt;100%&gt;&quot;" src="x"/></html>',
        )
        self.assertEqual(fill('<html__lang__><title>__title__</title></html>', ' ', None), '<html><title>Cover</title></html>')
        self.assertEqual(fill('<title>__title__</title>', '&amp; &copy;', None), '<title>&amp;amp; &amp;copy;</title>')

        def cover_page(ver: int, no_svg: bool, lang: str | None) -> tuple[_Element, set[type[BaseError]]]:
            c = self.create_epub([cmi('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>a</p></body></html>')], ver=ver)
            metadata = c.opf_xpath('//opf:metadata')[0]
            for tag, val in (('title', title), ('language', lang)):
                if val:
                    e = metadata.makeelement('{http://purl.org/dc/elements/1.1/}' + tag)
                    e.text = val
                    metadata.append(e)
            c.dirty(c.opf_name)
            set_cover(c, get_image_path('lt.png'), options={'no_svg': no_svg})
            titlepage = find_cover_page(c)
            problems = {type(e) for e in check_accessibility(c) if titlepage in {loc[0] for loc in e.all_locations or ((e.name,),)}}
            return c.parsed(titlepage), problems

        for ver, no_svg in ((2, False), (3, False), (2, True), (3, True)):
            root, problems = cover_page(ver, no_svg, 'eng')
            self.assertFalse(problems, (ver, no_svg))
            self.assertEqual(root.xpath('//*[local-name()="title"]/text()'), [title] if no_svg else [title, title])
            if no_svg:
                self.assertEqual(root.xpath('//*[local-name()="img"]/@alt'), [title])
            # The lang attribute is not valid in EPUB 2
            self.assertEqual((root.get('{http://www.w3.org/XML/1998/namespace}lang'), root.get('lang')), ('en', 'en' if ver == 3 else None))
        # Without a book language the cover page does not claim to be in English
        root, problems = cover_page(3, False, None)
        self.assertFalse(root.get('{http://www.w3.org/XML/1998/namespace}lang') or root.get('lang'))
        self.assertEqual(problems, {MissingLanguage})
        self.assertNotIn(MissingAltText, problems)

        # Setting the cover again replaces the generated cover page, whose SVG
        # title is not content, instead of adding another cover page
        for ver, no_svg in ((2, False), (3, False), (2, True), (3, True)):
            c = self.create_epub([cmi('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><body><p>a</p></body></html>')], ver=ver)
            for i in range(3):
                set_cover(c, get_image_path('lt.png'), options={'no_svg': no_svg})
                titlepage = find_cover_page(c)
                self.assertEqual([name for name, linear in c.spine_names], [titlepage, 'a.html'], (ver, no_svg, i))
                self.assertEqual(len([n for n in c.name_path_map if n.endswith('.png')]), 1, (ver, no_svg, i))

    def test_mark_sentences(self) -> None:
        from html5_parser import parse
        from lxml import html

        from calibre.ebooks.oeb.polish.tts import id_prefix, mark_sentences_in_html, unmark_sentences_in_html

        def normalize_markup(root: _Element) -> str:
            actual = html.tostring(root, encoding='unicode')
            actual = actual[actual.find('<body') :]
            actual = actual[: actual.rfind('</body>')]
            return actual.replace(id_prefix, '')

        for text, expected in reversed(
            {
                '<p id=1>hello cruel world': '<body><p id="1"><span id="1">hello cruel world</span></p>',
                '<p>hello <b>cruel</b> world': '<body><p><span id="1">hello <b>cruel</b> world</span></p>',
                '<p>Yes, please. Hello <b>cruel</b> world.': '<body><p><span id="1">Yes, please. </span><span id="2">Hello <b>cruel</b> world.</span></p>',
                '<p>Hello <b>cruel</b> <i>world.  </i>': '<body><p><span id="1">Hello <b>cruel</b> <i>world.  </i></span></p>',
                '<p>Yes, <b>please.</b> Well done! Bravissima! ': '<body><p><span id="1">Yes, <b>please.</b> </span>'
                '<span id="2">Well done! </span><span id="3">Bravissima! </span></p>',
                '<p>Yes, <b>please.</b> Well <i>done! </i>Bravissima! ': '<body><p><span id="1">Yes, <b>please.</b> </span>'
                '<span id="2">Well <i>done! </i></span><span id="3">Bravissima! </span></p>',
                '<p><i>Hello</i>, world! Good day to you': '<body><p><span id="1"><i>Hello</i>, world! </span><span id="2">Good day to you</span></p>',
                '<p><i>Hello, world! </i>Good day to you': '<body><p><i id="1">Hello, world! </i><span id="2">Good day to you</span></p>',
                '<p><i>Hello, </i><b>world!</b>Good day to you': '<body><p><span id="1"><i>Hello, </i><b>world!</b></span>'
                '<span id="2">Good day to you</span></p>',
                '<p><i>Hello, </i><b>world</b>! Good day to you': '<body><p><span id="1"><i>Hello, </i><b>world</b>! </span>'
                '<span id="2">Good day to you</span></p>',
                '<p>Hello, <span lang="fr">world!': '<body><p><span id="1">Hello, </span><span lang="fr"><span id="2">world!</span></span></p>',
                '<p>Hello, <span data-calibre-tts="moose">world!': '<body><p><span id="1">Hello, </span>'
                '<span data-calibre-tts="moose"><span id="2">world!</span></span></p>',
                '<p>One<p>Two': '<body><p><span id="1">One</span></p><p><span id="2">Two</span></p>',
                '<div><p>something': '<body><div><p><span id="1">something</span></p></div>',
                '<p>One</p> Two. Three <p>Four': '<body><p><span id="1">One</span></p><span id="2"> Two. </span>'
                '<span id="3">Three </span><p><span id="4">Four</span></p>',
                '<p>Here is some <b>bold, </b><i>italic, </i><u>underline, </u> text.': '<body>'
                '<p><span id="1">Here is some <b>bold, </b><i>italic, </i><u>underline, </u> text.</span></p>',
                '<p>A sentence wrapped\nonto multiple lines.': '<body><p><span id="1">A sentence wrapped\nonto multiple lines.</span></p>',
                '<p data-calibre-tts="__skip__">Not <em>voiced</em> at all.<p>Read this.': '<body><p data-calibre-tts="__skip__">'
                'Not <em>voiced</em> at all.</p><p><span id="1">Read this.</span></p>',
            }.items()
        ):
            root = parse(text, namespace_elements=True)
            orig = normalize_markup(root)
            sentences = mark_sentences_in_html(root)
            ids = tuple(int(s.elem_id[len(id_prefix) :]) for s in sentences)
            self.assertEqual(len(ids), ids[-1])
            marked = normalize_markup(root)
            self.assertEqual(expected, marked)
            unmark_sentences_in_html(root)
            self.assertEqual(orig, normalize_markup(root), f'Unmarking failed for {marked}')
        sentences = mark_sentences_in_html(parse('<p lang="en">Hello, <span lang="fr">world!'))
        self.assertEqual(tuple(s.lang for s in sentences), ('eng', 'fra'))

    def test_check_skipped_rules(self) -> None:
        from kgcss import LintRule

        from calibre.ebooks.oeb.polish.check.css import CSSError, CSSParseError, disabled_rules_from_skipped_rules
        from calibre.ebooks.oeb.polish.check.main import remove_skipped
        from calibre.ebooks.oeb.polish.check.parsing import DuplicateId, InvalidId, XMLParseError, check_ids

        c = self.create_epub([
            cmi('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><body><p id="1x">a</p><p id="d"/><p id="d"/></body></html>'),
        ])
        errors = check_ids(c)
        self.assertEqual({type(e) for e in errors}, {InvalidId, DuplicateId})
        self.assertEqual({e.rule_id for e in errors}, {'InvalidId', 'DuplicateId'})
        self.assertEqual(next(e for e in errors if isinstance(e, InvalidId)).rule_name, InvalidId.RULE_NAME)
        remaining = remove_skipped(errors, frozenset({'InvalidId'}))
        self.assertEqual([type(e) for e in remaining], [DuplicateId])

        css_err = CSSError('x', 'a.css')
        css_err.css_rule_id = 'block-no-empty'
        self.assertEqual(css_err.rule_id, 'css:block-no-empty')
        self.assertEqual(
            disabled_rules_from_skipped_rules({'css:block-no-empty', 'InvalidId', 'css:a', 'css:CssSyntaxError', 'css:no-extra-semicolons'}),
            {LintRule.BLOCK_NO_EMPTY, LintRule.NO_EXTRA_SEMICOLONS},
        )

        # parse errors can never be skipped
        parse_errors = [XMLParseError('x', 'a.html'), CSSParseError('x', 'a.css')]
        self.assertFalse(any(e.can_be_skipped for e in parse_errors))
        self.assertEqual(remove_skipped(parse_errors, frozenset(e.rule_id for e in parse_errors)), parse_errors)

    def test_check_css_translation(self) -> None:
        from unittest.mock import patch

        from calibre.ebooks.oeb.polish.check import css as check_css_module
        from calibre.ebooks.oeb.polish.check.css import Job, check_css

        translations = {
            'Unknown property "{0}"': 'Propriété inconnue « {0} »',
            'Unclosed block': 'Bloc non fermé',
            # A broken translation, falls back to the untranslated message
            'Duplicate property "{0}"': 'Propriété dupliquée {1}',
            # Placeholders can be reordered
            'Overridden property "{1}" by shorthand "{0}"': 'Raccourci « {0} » remplace « {1} »',
            'Disallow unknown properties': 'Interdire les propriétés inconnues',
        }

        def translate(msg: str) -> str:
            return translations.get(msg, msg)

        css = 'a { colr: red; color: red; color: red; margin-top: 1px; margin: 0; } b {'
        with patch.object(check_css_module, '_', translate), patch.object(check_css_module, 'prints'):
            errors = check_css([Job('a.css', css)])
        msgs = {e.msg for e in errors}
        self.assertIn('Propriété inconnue « colr »', msgs)
        self.assertIn('Bloc non fermé', msgs)
        self.assertIn('Duplicate property "color"', msgs)
        self.assertIn('Raccourci « margin » remplace « margin-top »', msgs)
        for e in errors:
            self.assertTrue(e.HELP.startswith(e.msg + '. '), e.HELP)
        with patch.object(check_css_module, '_', translate):
            rule_names = {e.rule_name for e in errors}
        self.assertIn('CSS: Interdire les propriétés inconnues (property-no-unknown)', rule_names)
        self.assertIn('CSS: Disallow empty blocks (block-no-empty)', rule_names)
        self.assertIn('CSS: CssSyntaxError', rule_names)

    def test_check_css(self) -> None:
        from calibre.ebooks.oeb.polish.check.css import CSSError, CSSParseError
        from calibre.ebooks.oeb.polish.check.main import fix_errors, run_checks

        stylesheet = (
            'a {}\n'
            'b { colr: red; color: red;; }\n'
            # custom elements, panose-1 and consecutive duplicates with different values are allowed
            'my-element { panose-1: 1; color: red; color: blue }\n'
            # columns are in UTF-16 code units, as the editor uses them
            '/* \U0001f600 */ q { colr: red }\n'
        )
        page = (
            '<html xmlns="http://www.w3.org/1999/xhtml">\n'
            '<head><title>t</title>\n'
            '<style type="text/css">\n'
            'p { color: red;; }\n'
            '</style></head>\n'
            '<body>\n'
            '<p style="color: red; colr: blue;;">a</p>\n'
            '</body></html>'
        )
        c = self.create_epub([cmi('s.css', stylesheet), cmi('broken.css', 'a { color: red;;'), cmi('a.xhtml', page)], spine=['a.xhtml'])

        def css_errors(skipped_rules: frozenset[str] = frozenset()) -> list[tuple[str, str, int | None, int | None, bool]]:
            errors = run_checks(c, skipped_rules)
            for e in errors:
                if isinstance(e, CSSError):
                    self.assertIn(e.msg, e.HELP)
                    self.assertIn('<a href="https://', e.HELP)
                    self.assertEqual(e.FIXABLE_CSS_ERROR, 'automatically fixed' in e.HELP)
            return sorted((e.name, e.rule_id, e.line, e.col, e.FIXABLE_CSS_ERROR) for e in errors if isinstance(e, (CSSError, CSSParseError)))

        errors = run_checks(c)
        parse_errors = [e for e in errors if isinstance(e, CSSParseError)]
        self.assertEqual([(e.name, e.msg, e.line, e.col) for e in parse_errors], [('broken.css', 'Unclosed block', 1, 0)])
        unknown = next(e for e in errors if e.rule_id == 'css:property-no-unknown' and e.name == 's.css')
        self.assertEqual(unknown.msg, 'Unknown property "colr"')
        self.assertTrue(all(isinstance(e, CSSError) for e in errors if e.rule_id.startswith('css:') and e not in parse_errors))
        self.assertEqual(
            css_errors(),
            [
                ('a.xhtml', 'css:no-extra-semicolons', 4, 15, True),
                ('a.xhtml', 'css:no-extra-semicolons', 7, 23, True),
                ('a.xhtml', 'css:property-no-unknown', 7, 12, False),
                ('broken.css', 'css:CssSyntaxError', 1, 0, False),
                ('broken.css', 'css:no-extra-semicolons', 1, 15, True),
                ('s.css', 'css:block-no-empty', 1, 2, False),
                ('s.css', 'css:no-extra-semicolons', 2, 26, True),
                ('s.css', 'css:property-no-unknown', 2, 4, False),
                ('s.css', 'css:property-no-unknown', 4, 13, False),
            ],
        )
        # Skipped rules are not checked
        skipped = frozenset({'css:no-extra-semicolons', 'css:property-no-unknown'})
        self.assertEqual(
            css_errors(skipped),
            [('broken.css', 'css:CssSyntaxError', 1, 0, False), ('s.css', 'css:block-no-empty', 1, 2, False)],
        )
        # Fixing honours skipped rules
        self.assertTrue(fix_errors(c, run_checks(c, frozenset({'css:no-extra-semicolons'})), frozenset({'css:no-extra-semicolons'})))
        self.assertIn('color: red;;', c.raw_data('s.css'))
        # Fixable errors are fixed in stylesheets, style elements and style attributes
        self.assertTrue(fix_errors(c, run_checks(c)))
        self.assertEqual([e for e in css_errors() if e[-1]], [])
        self.assertEqual(c.raw_data('s.css'), stylesheet.replace(';;', ';'))
        # The parse error is fixed by serializing the parsed stylesheet
        self.assertEqual(c.raw_data('broken.css').split(), ['a', '{', 'color:', 'red;', '}'])
        root = c.parsed('a.xhtml')
        self.assertEqual(root.xpath('//*[local-name()="style"]')[0].text, '\np { color: red; }\n')
        self.assertEqual(root.xpath('//*[@style]')[0].get('style'), 'color: red; colr: blue;')
        # The simplest case
        c = self.create_epub([cmi('a.css', 'a{color:red;;}')])
        self.assertTrue(fix_errors(c, run_checks(c)))
        self.assertEqual(c.raw_data('a.css'), 'a{color:red;}')
        self.assertEqual(css_errors(), [])

    def test_toc_from_links(self) -> None:
        from calibre.ebooks.oeb.polish.toc import from_links

        links = ''.join(f'<a href="#missing{i}">m{i}</a>' for i in range(4))
        body = f'<p>{links}<a href="#real">r</a></p><h2 id="real">x</h2>'
        page = f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'
        c = self.create_epub([cmi('a.xhtml', page)], spine=['a.xhtml'])
        self.assertEqual([(x.title, x.frag) for x in from_links(c)], [('r', 'real')])

        def toc_for(body: str) -> list[tuple[str | None, str | None]]:
            page = f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'
            c = self.create_epub([cmi('a.xhtml', page)], spine=['a.xhtml'])
            return [(x.title, x.frag) for x in from_links(c)]

        # Rejected links must not prevent later valid links from being used
        self.assertEqual(
            toc_for('<p><a href="#missing">Intro</a> <a href="#intro">Intro</a> <a href="#end">End</a></p><h1 id="intro">x</h1><h1 id="end">y</h1>'),
            [('Intro', 'intro'), ('End', 'end')],
        )
        self.assertEqual(
            toc_for('<p><a href="#one">Read</a> <a href="#two">Read</a> <a href="#two">Two</a></p><h1 id="one">x</h1><h1 id="two">y</h1>'),
            [('Read', 'one'), ('Two', 'two')],
        )

    def test_toc_from_files(self) -> None:
        from calibre.ebooks.oeb.polish.toc import from_files

        bodies = (
            '<!-- note --><h1>Opening chapter</h1><p>First line</p>',
            '<style>p{color:red}</style><h1>Second</h1>',
            '<div><h1>Third</h1><p>one</p><p>two</p></div>',
            '<div>Fourth <b>one</b></div>',
            '<div><!-- note --><script>x()</script></div>',
        )
        names = [f'{i}.xhtml' for i in range(len(bodies))]
        c = self.create_epub(
            [cmi(n, f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{b}</body></html>') for n, b in zip(names, bodies)],
            spine=names,
        )
        self.assertEqual([x.title for x in from_files(c)], ['Opening chapter', 'Second', 'Third', 'Fourth one', '4.xhtml'])

    def test_check_link_fragments(self) -> None:
        from calibre.ebooks.oeb.polish.check.links import BadDestinationFragment, check_link_destinations

        page = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title><meta name="description" content="d"/></head><body>'
            '<h1 id="chapter-one">x</h1><a name="old">y</a>'
            '<a href="#chapter%2Done">1</a><a href="#chapter-one">2</a><a href="#old">3</a><a href="#description">4</a><a href="#missing">5</a>'
            '</body></html>'
        )
        c = self.create_epub([cmi('a.xhtml', page)], spine=['a.xhtml'])
        errors = check_link_destinations(c)
        self.assertTrue(all(isinstance(e, BadDestinationFragment) for e in errors))
        self.assertEqual(sorted(e.bad_href for e in errors), ['#description', '#missing'])

        from kgcss import rename_ids

        from calibre.ebooks.oeb.polish.check.main import fix_errors
        from calibre.ebooks.oeb.polish.check.parsing import InvalidId, check_ids, make_valid_id

        self.assertEqual(make_valid_id('_x', set()), 'id_x')
        self.assertEqual(make_valid_id('1 a', {'id1_a'}), 'id1_a-2')
        self.assertEqual(make_valid_id('a\u00e9', set()), 'a_')
        id_map = {'_x': 'id_x'}
        for selector, expected in {
            '#_x': '#id_x',
            'p#_x:hover > #_y': 'p#id_x:hover > #_y',
            '#\\5f x, #_xy': '#id_x, #_xy',
            ':not(#_x)': ':not(#id_x)',
            '[id="_x"], [ id = _x ], [id~="_x"], [data-a="_x"]': '[id="id_x"], [ id = "id_x" ], [id~="_x"], [data-a="_x"]',
            '#_x.c /* c */ i': '#id_x.c /* c */ i',
        }.items():
            self.assertEqual(rename_ids(selector, id_map), expected)

        def html(body: str, head: str = '') -> str:
            return f'''<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="style.css"/>{head}</head><body>{body}</body></html>'''

        c = self.create_epub([
            cmi(
                'a.html',
                html(
                    '<p id="_x">a</p><a href="#_x">l</a><a href="b.html#_x">l</a>'
                    '<div aria-labelledby="_x  _y" aria-describedby="_x"><label for="_x">l</label></div>',
                    '<style>#_x { margin: 0 }</style>',
                ),
            ),
            cmi('b.html', html('<p id="_x">b</p><a href="a.html#_x">l</a>')),
            cmi('c.html', html('<p id="id_x">c</p><p style="color: red">x</p>')),
            cmi('style.css', '#_x { color: red }\n@media screen { p#_x, [id="_x"] { font-weight: bold } }\n#id_x { color: blue }'),
        ])
        errors = [e for e in check_ids(c) if isinstance(e, InvalidId)]
        self.assertEqual(len(errors), 2)
        self.assertTrue(fix_errors(c, errors))
        self.assertFalse([e for e in check_ids(c) if isinstance(e, InvalidId)])
        nid = 'id_x-2'
        for name in 'ab':
            root = c.parsed(f'{name}.html')
            self.assertEqual(root.xpath('//*[local-name()="p"]/@id'), [nid])
        self.assertEqual(c.parsed('c.html').xpath('//*[local-name()="p"]/@id'), ['id_x'])
        self.assertEqual(c.parsed('a.html').xpath('//*[local-name()="a"]/@href'), [f'#{nid}', f'b.html#{nid}'])
        self.assertEqual(c.parsed('b.html').xpath('//*[local-name()="a"]/@href'), [f'a.html#{nid}'])
        self.assertIn(f'#{nid}', c.parsed('a.html').xpath('//*[local-name()="style"]')[0].text)
        sheet = c.parsed('style.css')
        self.assertEqual(sheet.cssRules[0].selectorText, f'#{nid}')
        self.assertEqual(sheet.cssRules[1].cssRules[0].selectorText, f'p#{nid}, [id="{nid}"]')
        self.assertEqual(sheet.cssRules[2].selectorText, '#id_x')
        root = c.parsed('a.html')
        self.assertEqual(root.xpath('//*/@aria-labelledby'), [f'{nid} _y'])
        self.assertEqual(root.xpath('//*/@aria-describedby'), [nid])
        self.assertEqual(root.xpath('//*/@for'), [nid])

    def test_css_transform_rules_on_container(self) -> None:
        from calibre.ebooks.css_transform_rules import transform_container

        html = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="s.css"/><style>p { color: red }</style></head>'
            '<body><p style="color: red; margin: 0">a</p></body></html>'
        )
        c = self.create_epub([cmi('a.html', html), cmi('s.css', '#\\31 x { color: red } @media screen { p { color: red } }')])
        rules = [{'property': 'color', 'match_type': 'is', 'query': 'red', 'action': 'change', 'action_data': 'blue'}]
        self.assertTrue(transform_container(c, rules))
        sheet = c.parsed('s.css')
        self.assertEqual(sheet.cssRules[1].cssRules[0].style.getPropertyValue('color'), 'blue')
        self.assertEqual(sheet.cssRules[0].style.getPropertyValue('color'), 'blue')
        root = c.parsed('a.html')
        self.assertIn('blue', root.xpath('//*[local-name()="style"]')[0].text)
        self.assertEqual(root.xpath('//*[local-name()="p"]/@style'), ['color: blue; margin: 0'])
        self.assertFalse(transform_container(c, rules))

    def test_report_css_data(self) -> None:
        from calibre.ebooks.oeb.polish.report import ClassEntry, css_data
        from calibre.spell import parse_lang_code

        html = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="s.css"/><style>.Inline { color: red }</style></head>'
            '<body><p id="1x" class="A b">a</p><p class="b">b</p><a href="#">l</a></body></html>'
        )
        css = (
            '#\\31 x { color: red }\n.a { color: blue }\np.B, a:hover { margin: 0 }\na[x!=y] { color: green }\n'
            '@media screen { body > p { font-weight: bold } }\n.missing { color: red }'
        )
        c = self.create_epub([cmi('a.html', html), cmi('s.css', css)])
        result_data: dict[str, object] = {}
        counts = {e.rule.selector: e.count for e in css_data(c, parse_lang_code('en'), result_data)}
        self.assertEqual(
            counts,
            {
                # Escapes in selectors work
                '#\\31 x': 1,
                # Ids and classes match case-insensitively, as with css_selectors
                '.a': 1,
                # Pseudo-classes that need user interaction are ignored
                'p.B, a:hover': 3,
                # Invalid selectors match nothing
                'a[x!=y]': 0,
                'body > p': 2,
                '.missing': 0,
                '.Inline': 0,
            },
        )
        classes = result_data['classes']
        assert isinstance(classes, list)
        self.assertEqual({e.cls: e.num_of_matches for e in classes if isinstance(e, ClassEntry)}, {'A': 1, 'b': 2})

        # Classes on preceding siblings used by sibling combinators are counted
        html = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head><style>.lead + p { x: y }</style></head>'
            '<body><p class="other">a</p><p class="lead">b</p><p>c</p></body></html>'
        )
        c = self.create_epub([cmi('a.html', html)])
        css_data(c, parse_lang_code('en'), result_data)
        classes = result_data['classes']
        assert isinstance(classes, list)
        self.assertEqual({e.cls: e.num_of_matches for e in classes if isinstance(e, ClassEntry)}, {'lead': 1, 'other': 0})

    def test_batch_fixes(self) -> None:
        "Test that fixing errors in batches gives the same result as fixing them one by one"
        from calibre.ebooks.oeb.polish.check.links import CaseMismatch, DanglingLink, check_link_destinations, check_links
        from calibre.ebooks.oeb.polish.check.main import fix_errors
        from calibre.ebooks.oeb.polish.check.parsing import InvalidId, check_ids

        def html(body: str, head: str = '') -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><link rel="stylesheet" href="s.css"/>{head}</head><body>{body}</body></html>'

        ncx = (
            '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1"><head/><docTitle><text>x</text></docTitle><navMap>'
            '<navPoint id="1np" playOrder="1"><navLabel><text>a</text></navLabel><content src="a.html#1"/></navPoint>'
            '<navPoint id="2np" playOrder="2"><navLabel><text>b</text></navLabel><content src="b.html#2"/></navPoint>'
            '</navMap></ncx>'
        )
        manifest = [
            cmi(
                'a.html',
                html(
                    '<p id="1">a</p><p id="1 a">b</p><p id="1_a">c</p><p id="id1_a">d</p><a href="#1">x</a><a href="b.html#2">y</a>'
                    '<a href="gone.html">g</a><a href="gone.html#q">g</a><a href="B.html">c</a><a href="B.html">c</a><img src="IMG.png" alt="i"/>'
                    '<div aria-labelledby="1 2"><label for="1">l</label></div>',
                    '<style>#\\31 { color: red } p { background: url(gone.png) }</style>',
                ),
            ),
            cmi(
                'b.html',
                html('<p id="2">b</p><p id="1">c</p><a href="a.html#1">l</a><a href="C.html#3x">c</a><span style="background: url(missing.png)">s</span>'),
            ),
            cmi('c.html', html('<p id="3x">c</p><a href="gone.html">g</a>')),
            cmi('img.png', b'\x89PNG\r\n\x1a\n'),
            cmi('s.css', '#\\31 { color: red }\n#\\32 , #\\33 x { color: blue }\np { background: url(gone2.png) }'),
            cmi('toc.ncx', ncx),
        ]
        batch_types = (InvalidId, CaseMismatch, DanglingLink)

        def errors(c: Container) -> list[BaseError]:
            return [e for e in check_links(c) + check_ids(c) if isinstance(e, batch_types)]

        def contents(c: Container) -> dict[str, bytes]:
            for name in c.mime_map:
                c.commit_item(name, keep_parsed=False)
            return {name: c.raw_data(name, decode=False) for name in c.mime_map}

        initial = errors(self.create_epub(manifest, ver=2))
        self.assertEqual({type(e) for e in initial}, set(batch_types))
        self.assertGreater(len(initial), 10)

        def gui_order(errs: Sequence[BaseError]) -> list[BaseError]:
            # The order in which the Check book tool passes errors to fix_errors()
            return sorted(errs, key=lambda e: (100 - e.level, e.name))

        for order in (list, lambda errs: list(reversed(errs)), gui_order):
            # CaseMismatch errors are always fixed first, the rest in order
            one_by_one = self.create_epub(manifest, ver=2)
            errs = order(errors(one_by_one))
            changed = False
            for err in [e for e in errs if isinstance(e, CaseMismatch)] + [e for e in errs if not isinstance(e, CaseMismatch)]:
                if err(one_by_one) is not False:
                    changed = True
            self.assertTrue(changed)
            batched = self.create_epub(manifest, ver=2)
            self.assertTrue(fix_errors(batched, order(errors(batched))))
            self.assertEqual(contents(one_by_one), contents(batched))
            self.assertEqual([str(e) for e in errors(batched)], [])
            # The link with the wrong case must point to the renamed id
            self.assertEqual([str(e) for e in check_link_destinations(batched)], [])
            self.assertIn('c.html#id3x', batched.parsed('b.html').xpath('//*[local-name()="a"]/@href'))
            self.assertFalse(fix_errors(batched, order(initial)))

    def test_fix_errors_with_renamed_files(self) -> None:
        "Fixes that rename files must not break other fixes for the same files"
        from calibre.ebooks.oeb.polish.check.main import fix_errors, run_checks
        from calibre.ebooks.oeb.polish.replace import rename_files

        def html(body: str) -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body>{body}</body></html>'

        # .html files get the text/html MIME type, which is a MimetypeMismatch
        # in EPUB, whose fix renames the file
        c = self.create_epub([cmi('a.html', html('<p id="1x">a</p><a href="#1x">l</a><a href="B.html">c</a>')), cmi('b.html', html('<p>b</p>'))], ver=2)
        errors = run_checks(c)
        self.assertTrue(any(type(e).renames_file for e in errors))
        self.assertTrue(fix_errors(c, errors))
        fixed_types = {type(e) for e in errors if e.INDIVIDUAL_FIX}
        self.assertEqual([str(e) for e in run_checks(c) if type(e) in fixed_types], [])
        self.assertEqual(sorted(n for n in c.mime_map if n.endswith('html')), ['a.xhtml', 'b.xhtml'])
        a = c.parsed('a.xhtml')
        self.assertEqual(a.xpath('//*[local-name()="a"]/@href'), ['#id1x', 'b.xhtml'])

        # A file that needs two renames, once to fix its MIME type and once to
        # fix its name. The second rename must be skipped, not crash.
        c = self.create_epub([cmi('c.html', html('<p id="1x">a</p>'))], ver=2)
        rename_files(c, {'c.html': 'c+.html'})  # not in create_epub() as it uses names as ids
        errors = run_checks(c)
        self.assertEqual({type(e).__name__ for e in errors if type(e).renames_file}, {'MimetypeMismatch', 'EscapedName'})
        self.assertTrue(fix_errors(c, errors))
        self.assertEqual(sorted(n for n in c.mime_map if n.endswith('html')), ['c+.xhtml'])
        self.assertTrue(fix_errors(c, run_checks(c)))
        self.assertEqual(sorted(n for n in c.mime_map if n.endswith('html')), ['c_.xhtml'])

    def test_fix_errors_with_invalid_manifest_id(self) -> None:
        "Fixes for spine items must not depend on manifest ids changed by earlier fixes"
        from calibre.ebooks.oeb.polish.check.main import fix_errors, run_checks
        from calibre.ebooks.oeb.polish.check.opf import BadSpineMime
        from calibre.ebooks.oeb.polish.check.parsing import InvalidId

        # create_epub() uses names as manifest ids, and c+.html is not a valid id
        c = self.create_epub([cmi('c+.html', '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><p>c</p></body></html>')], ver=2)
        errors = run_checks(c)
        self.assertTrue(any(isinstance(e, InvalidId) and e.name == c.opf_name for e in errors))
        self.assertTrue(any(isinstance(e, BadSpineMime) for e in errors))
        self.assertTrue(fix_errors(c, errors))
        self.assertEqual([str(e) for e in run_checks(c) if isinstance(e, (BadSpineMime, InvalidId))], [])
        items = c.opf_xpath('//opf:manifest/opf:item')
        self.assertEqual(len(items), 1)
        self.assertNotEqual(items[0].get('id'), 'c+.html')
        self.assertEqual(items[0].get('media-type'), 'application/xhtml+xml')

    def test_manifest_fallbacks(self) -> None:
        "Manifest fallbacks of used resources are used and removing them keeps the fallback chain"
        from calibre.ebooks.oeb.polish.check.links import DanglingFallback, UnreferencedResource, check_links

        html = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><img src="p.webp" alt="i"/></body></html>'
        c = self.create_epub([cmi('a.xhtml', html), cmi('p.webp'), cmi('f.gif'), cmi('f.png'), cmi('unused.png')])

        def item(name: str) -> _Element:
            return c.opf_xpath(f'//opf:manifest/opf:item[@id="{name}"]')[0]

        item('p.webp').set('fallback', 'f.gif')
        item('f.gif').set('fallback', 'f.png')
        item('f.png').set('fallback', 'p.webp')  # a cycle
        c.dirty(c.opf_name)

        def errors(cls: type) -> list[str]:
            return sorted(e.name for e in check_links(c) if isinstance(e, cls))

        self.assertEqual(errors(UnreferencedResource), ['unused.png'])
        self.assertEqual(errors(DanglingFallback), [])
        c.remove_item('f.gif')
        self.assertEqual(item('p.webp').get('fallback'), 'f.png')
        self.assertEqual(errors(UnreferencedResource), ['unused.png'])
        item('p.webp').set('fallback', 'missing')
        self.assertEqual(errors(UnreferencedResource), ['f.png', 'unused.png'])
        self.assertEqual(errors(DanglingFallback), [c.opf_name])
        e = next(e for e in check_links(c) if isinstance(e, DanglingFallback))
        self.assertTrue(e(c))
        self.assertIsNone(item('p.webp').get('fallback'))
        c.remove_item('p.webp')
        self.assertIsNone(item('f.png').get('fallback'))

    def test_links_in_svg(self) -> None:
        "Links in SVG images are found, checked and replaced"
        from calibre.ebooks.oeb.polish.check.links import DanglingLink, UnreferencedResource, check_links
        from calibre.ebooks.oeb.polish.replace import rename_files
        from calibre.ebooks.oeb.polish.report import images_data

        html = '<html xmlns="http://www.w3.org/1999/xhtml"><head><title>t</title></head><body><img src="i.svg" alt="i"/></body></html>'
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">'
            '<style>rect { fill: url(styled.png) }</style>'
            '<image xlink:href="in_svg.png"/><image href="nested.svg"/><image href="missing.png"/><rect/></svg>'
        )
        nested = '<svg xmlns="http://www.w3.org/2000/svg"><image href="in_nested.png"/></svg>'
        c = self.create_epub([
            cmi('a.xhtml', html),
            cmi('i.svg', svg),
            cmi('nested.svg', nested),
            cmi('in_svg.png'),
            cmi('styled.png'),
            cmi('in_nested.png'),
            cmi('unused.svg', '<svg xmlns="http://www.w3.org/2000/svg"><image href="only_unused.png"/></svg>'),
            cmi('only_unused.png'),
        ])
        self.assertEqual({x[0] for x in c.iterlinks('i.svg')}, {'styled.png', 'in_svg.png', 'nested.svg', 'missing.png'})
        errors = check_links(c)
        unreferenced = sorted(e.name for e in errors if isinstance(e, UnreferencedResource))
        self.assertEqual(unreferenced, ['only_unused.png', 'unused.svg'])
        self.assertEqual([(e.name, e.target_name) for e in errors if isinstance(e, DanglingLink)], [('i.svg', 'missing.png')])
        dangling = [e for e in errors if isinstance(e, DanglingLink)]
        self.assertTrue(DanglingLink.fix_batch(c, dangling))
        self.assertNotIn('missing.png', {x[0] for x in c.iterlinks('i.svg')})
        self.assertFalse([e for e in check_links(c) if isinstance(e, DanglingLink)])
        usage = {img.name: {loc.name for loc in img.usage} for img in images_data(c)}
        self.assertEqual(usage['in_svg.png'], {'i.svg'})
        self.assertEqual(usage['in_nested.png'], {'nested.svg'})

        # Renaming files referenced from SVG images updates the links in them
        rename_files(c, {'in_svg.png': 'images/in_svg.png', 'nested.svg': 'images/nested.svg', 'in_nested.png': 'in_nested2.png'})
        self.assertEqual({x[0] for x in c.iterlinks('i.svg')}, {'styled.png', 'images/in_svg.png', 'images/nested.svg'})
        self.assertEqual({x[0] for x in c.iterlinks('images/nested.svg')}, {'../in_nested2.png'})
        c.commit_item('i.svg', keep_parsed=False)
        self.assertIn('xlink:href="images/in_svg.png"', c.raw_data('i.svg'))
        self.assertEqual(sorted(e.name for e in check_links(c) if isinstance(e, UnreferencedResource)), ['only_unused.png', 'unused.svg'])

        # A broken SVG image does not prevent processing other files
        c = self.create_epub([cmi('a.xhtml', html), cmi('i.svg', b'\0'), cmi('p.png')])
        self.assertEqual(list(c.iterlinks('i.svg')), [])
        rename_files(c, {'p.png': 'q.png'})
        self.assertIn('q.png', c.mime_map)

    def test_dangling_id_reference(self) -> None:
        from calibre.ebooks.oeb.polish.check.main import fix_errors
        from calibre.ebooks.oeb.polish.check.parsing import DanglingIdReference, check_ids

        def html(body: str) -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"><head></head><body>{body}</body></html>'

        c = self.create_epub([
            cmi(
                'a.html',
                html(
                    '<h1 id="h">h</h1><section aria-labelledby="h x">s</section>\n<p aria-describedby="x">p</p>'
                    '<table><tr><th id="c">c</th><td headers="c">1</td><td headers="y">2</td></tr></table>'
                    '<label for="z">l</label><a href="#q" data-x="w">a</a>'
                ),
            ),
            cmi('b.html', html('<p id="x">b</p>')),
        ])

        def dangling() -> dict[str, DanglingIdReference]:
            return {e.missing_id: e for e in check_ids(c) if isinstance(e, DanglingIdReference)}

        errors = dangling()
        self.assertEqual(set(errors), {'x', 'y', 'z'})
        self.assertEqual(errors['x'].name, 'a.html')
        self.assertEqual(len(errors['x'].all_locations), 2)
        self.assertTrue(fix_errors(c, list(errors.values())))
        self.assertFalse(dangling())
        root = c.parsed('a.html')
        self.assertEqual(root.xpath('//*/@aria-labelledby'), ['h'])
        self.assertFalse(root.xpath('//*/@aria-describedby'))
        self.assertEqual(root.xpath('//*/@headers'), ['c'])
        self.assertFalse(root.xpath('//*/@for'))

    def test_epub_output_language(self) -> None:
        from contextlib import redirect_stdout
        from io import StringIO
        from unittest.mock import patch

        from calibre.ebooks.conversion.plugins.epub_output import EPUBOutput
        from calibre.ebooks.metadata.opf2 import metadata_to_opf
        from calibre.ebooks.oeb.base import XML, OEBBook
        from calibre.ebooks.oeb.polish.tests.base import build_book
        from calibre.utils.logging import DevNull
        from calibre.utils.resources import get_image_path

        def html_language(*langs: str, fallback: bool = False) -> str | None:
            plugin = EPUBOutput(None)
            plugin.oeb = OEBBook(DevNull())
            for lang in langs:
                plugin.oeb.metadata.add('language', lang).is_fallback = fallback
            return plugin.html_language()

        for langs, expected in (
            (('fra',), 'fr'),
            (('eng',), 'en'),
            (('pt-BR',), 'pt-BR'),
            (('pt_BR',), 'pt-BR'),
            (('eng-US',), 'en-US'),
            (('und', 'de'), 'de'),
            (('mul',), None),
            (('French',), None),
            ((), None),
        ):
            self.assertEqual(html_language(*langs), expected, langs)
        self.assertIsNone(html_language('fra', fallback=True))

        def write(name: str, raw: str) -> str:
            path = os.path.join(self.tdir, name)
            with open(path, 'w') as f:
                f.write(raw)
            return path

        html = write('index.html', '<html><body><p>one</p></body></html>')
        de_html = write('de.html', '<html xmlns="http://www.w3.org/1999/xhtml" xml:lang="de"><body><p>eins</p></body></html>')
        rtf = write('index.rtf', r'{\rtf1 one}')
        # The metadata from the library, as written by the GUI for conversion
        with patch.dict(os.environ, {'CALIBRE_OVERRIDE_LANG': 'de'}):
            library_opf = write('library.opf', metadata_to_opf(Metadata('T'), mark_fallback_language=True).decode('utf-8'))
            # Metadata backups and other OPF files must not have the marker
            self.assertNotIn(b'calibre:fallback_language', metadata_to_opf(Metadata('T')))
        for src, ver, args, expected in (
            (html, '2', ['--language=fra'], (None, 'fr')),
            (html, '3', ['--language=fra'], ('fr', 'fr')),
            (html, '3', ['--language=pt-BR'], ('pt-BR', 'pt-BR')),
            (de_html, '3', ['--language=fra'], ('de', 'de')),
            # The language guessed from the interface language must not be used
            (html, '3', [], (None, None)),
            (rtf, '3', [], (None, None)),
            (html, '3', ['--read-metadata-from-opf', library_opf], (None, None)),
        ):
            with self.subTest(src=os.path.basename(src), ver=ver, args=args):
                n = next(counter)
                dest = os.path.join(self.tdir, f'{n}.epub')
                # Specify a cover, as generating the default cover needs a QApplication
                with patch.dict(os.environ, {'CALIBRE_OVERRIDE_LANG': 'de'}), redirect_stdout(StringIO()):
                    build_book(src, dest, args=['--epub-version', ver, '--cover', get_image_path('lt.png'), *args])
                c = get_container(dest, tdir=os.path.join(self.tdir, f'container{n}'), tweak_mode=True)
                if '--language=' not in ''.join(args):
                    self.assertEqual(c.opf_xpath('//dc:language/text()'), ['de'])
                self.assertFalse(c.opf_xpath('//opf:meta[@name="calibre:fallback_language"]'))
                langs = {}
                for name, linear in c.spine_names:
                    root = c.parsed(name)
                    langs[name] = root.get('lang'), root.get(XML('lang'))
                # The default language of the OPF is only valid in EPUB 3
                self.assertEqual(c.opf.get(XML('lang')), ('fr' if src == de_html else expected[0]) if ver == '3' else None)
                # The generated title page is in the language of the book
                self.assertEqual(langs.pop('titlepage.xhtml'), ('fr', 'fr') if src == de_html else expected)
                self.assertTrue(langs)
                for name, val in langs.items():
                    self.assertEqual(val, expected, name)

        # The marker for the guessed language is only for conversion
        from calibre.ebooks.metadata.cli import main as ebook_meta

        opf = os.path.join(self.tdir, 'meta.opf')
        with patch.dict(os.environ, {'CALIBRE_OVERRIDE_LANG': 'de'}), patch('calibre.ebooks.metadata.cli.prints'):
            ebook_meta(['ebook-meta', rtf, '--to-opf', opf])
        with open(opf, 'rb') as f:
            raw = f.read()
        self.assertIn(b'<dc:language>de</dc:language>', raw)
        self.assertNotIn(b'calibre:fallback_language', raw)

    def test_accessibility_checks(self) -> None:
        from calibre.ebooks.oeb.polish.check.accessibility import (
            ACCESSIBILITY_PROPERTIES,
            MissingAccessibilityMetadata,
            MissingAccessibilitySummary,
            MissingAltText,
            MissingLanguage,
            MissingPackageLanguage,
            SkippedHeadingLevel,
            check_accessibility,
        )
        from calibre.ebooks.oeb.polish.check.main import fix_errors, run_checks

        def html(body: str, lang: str = ' lang="en"') -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"{lang}><head><title>t</title></head><body>{body}</body></html>'

        def errors(c: Container) -> dict[type[BaseError], list[BaseError]]:
            ans: dict[type[BaseError], list[BaseError]] = {}
            for e in check_accessibility(c):
                ans.setdefault(type(e), []).append(e)
            return ans

        c = self.create_epub([
            cmi(
                'a.html',
                html(
                    '<h1>a</h1>\n<h3>skipped</h3>\n<h4>ok</h4>\n<h2>ok</h2>\n<h5>skipped</h5>'
                    '<img src="i.png"/>\n<img src="i.png" alt=""/><img src="i.png" role="presentation"/>\n<img src="i.png"/>',
                    lang='',
                ),
            ),
            cmi('b.html', html('<h2>b</h2><img src="i.png" alt="An image"/>')),
            cmi('c.html', html('<p>c</p>', lang=' xml:lang="en"')),
            cmi('d.html', html('<p>d</p>', lang='')),
            cmi('i.png', b'\x89PNG\r\n\x1a\n'),
        ])
        found = errors(c)
        self.assertEqual(
            set(found),
            {MissingAltText, SkippedHeadingLevel, MissingLanguage, MissingPackageLanguage, MissingAccessibilityMetadata, MissingAccessibilitySummary},
        )
        self.assertEqual(found[MissingPackageLanguage][0].name, c.opf_name)
        self.assertFalse(found[MissingPackageLanguage][0].INDIVIDUAL_FIX)
        alt = found[MissingAltText]
        self.assertEqual([(e.name, [loc[1] for loc in e.all_locations]) for e in alt], [('a.html', [5, 7])])
        self.assertEqual([[loc[1] for loc in e.all_locations] for e in found[SkippedHeadingLevel]], [[2, 5]])
        lang = found[MissingLanguage][0]
        self.assertEqual([loc[0] for loc in lang.all_locations], ['a.html', 'd.html'])
        self.assertEqual((lang.name, lang.line), ('a.html', 1))
        # Without a book language the missing language cannot be fixed
        self.assertFalse(lang.INDIVIDUAL_FIX)
        self.assertEqual(found[MissingAccessibilityMetadata][0].missing, list(ACCESSIBILITY_PROPERTIES))

        # Only values that are actual languages are used, as BCP 47 tags
        def set_book_language(*langs: str) -> str | None:
            metadata = c.opf_xpath('//opf:metadata')[0]
            for e in c.opf_xpath('//dc:language'):
                e.getparent().remove(e)
            for x in langs:
                e = metadata.makeelement('{http://purl.org/dc/elements/1.1/}language')
                e.text = x
                metadata.append(e)
            return errors(c)[MissingLanguage][0].lang

        self.assertIsNone(set_book_language('English', 'und', 'zxx'))
        self.assertEqual(set_book_language('eng'), 'en')
        self.assertEqual(set_book_language('und', 'de-AT'), 'de-AT')

        # Fix the language, accessibility metadata cannot be fixed automatically
        found = errors(c)
        self.assertTrue(found[MissingLanguage][0].INDIVIDUAL_FIX)
        self.assertTrue(found[MissingPackageLanguage][0].INDIVIDUAL_FIX)
        self.assertFalse(found[MissingAccessibilityMetadata][0].INDIVIDUAL_FIX)
        self.assertTrue(fix_errors(c, [e for v in found.values() for e in v]))
        for name in ('a.html', 'd.html'):
            root = c.parsed(name)
            self.assertEqual((root.get('lang'), root.get('{http://www.w3.org/XML/1998/namespace}lang')), ('de-AT', 'de-AT'))
        self.assertEqual(c.parsed('b.html').get('{http://www.w3.org/XML/1998/namespace}lang'), None)
        self.assertEqual(c.opf.get('{http://www.w3.org/XML/1998/namespace}lang'), 'de-AT')
        self.assertFalse(c.opf_xpath('//opf:meta[@property]'))
        self.assertEqual(set(errors(c)), {MissingAltText, SkippedHeadingLevel, MissingAccessibilityMetadata, MissingAccessibilitySummary})

        # Heading levels are checked across files in spine order, files not in
        # the spine are checked on their own
        c = self.create_epub(
            [
                cmi('part.html', html('<h2>part</h2>')),
                cmi('cover.html', html('<p>no headings</p>')),
                cmi('chapter.html', html('<h4>chapter</h4>\n<h2>next part</h2>')),
                cmi('other.html', html('<h3>other</h3>')),
                cmi('extra.html', html('<h4>not in spine</h4>')),
            ],
            spine=('part.html', 'cover.html', 'chapter.html', 'other.html'),
        )
        found = errors(c)
        self.assertEqual([(e.name, [loc[1] for loc in e.all_locations]) for e in found[SkippedHeadingLevel]], [('chapter.html', [1])])

        # Only missing properties are reported
        c = self.create_epub([cmi('a.html', html('<p>a</p><img src="i.png" alt="x"/>')), cmi('i.png', b'\x89PNG\r\n\x1a\n')])
        metadata = c.opf_xpath('//opf:metadata')[0]
        for prop, val in (('schema:accessibilityHazard', 'none'), ('schema:accessibilitySummary', 'Accessible')):
            meta = metadata.makeelement('{http://www.idpf.org/2007/opf}meta', property=prop)
            meta.text = val
            metadata.append(meta)
        c.opf.set('{http://www.w3.org/XML/1998/namespace}lang', 'en')
        found = errors(c)
        self.assertEqual(set(found), {MissingAccessibilityMetadata})
        self.assertEqual(found[MissingAccessibilityMetadata][0].missing, ['schema:accessMode', 'schema:accessModeSufficient', 'schema:accessibilityFeature'])

        # SVG images need a title or label, nested <svg> elements are part of the outer image
        svgs = (
            '<svg xmlns="http://www.w3.org/2000/svg"><image href="i.png"/></svg>\n'
            '<svg xmlns="http://www.w3.org/2000/svg"><title>A circle</title><circle r="1"/></svg>\n'
            '<svg xmlns="http://www.w3.org/2000/svg" aria-label="A circle"><circle r="1"/></svg>\n'
            '<svg xmlns="http://www.w3.org/2000/svg" aria-hidden="true"><circle r="1"/></svg>\n'
            '<svg xmlns="http://www.w3.org/2000/svg"><title> </title><svg><title>Inner</title></svg></svg>\n'
            '<svg xmlns="http://www.w3.org/2000/svg"><title>Outer</title><svg><circle r="1"/></svg></svg>\n'
            '<img src="i.png"/>'
        )
        c = self.create_epub([cmi('a.html', html(svgs))])
        alt = errors(c)[MissingAltText]
        self.assertEqual([[loc[1] for loc in e.all_locations] for e in alt], [[1, 5, 7]])

        # The accessibility checks are opt-in
        c = self.create_epub([cmi('a.html', html('<p>a</p>', lang=''))])
        self.assertFalse({type(e) for e in run_checks(c)} & set(found))
        self.assertIn(MissingLanguage, {type(e) for e in run_checks(c, accessibility=True)})
        # The GUI uses is_accessibility_problem to show or hide accessibility problems
        a11y = {type(e) for e in check_accessibility(c)}
        self.assertTrue(a11y)
        for e in run_checks(c, accessibility=True):
            self.assertEqual(e.is_accessibility_problem, type(e) in a11y, str(e))

        # EPUB 2 books do not use the EPUB 3 accessibility metadata
        c = self.create_epub([cmi('a.html', html('<p>a</p>'))], ver=2)
        self.assertFalse(errors(c))
        # and the lang attribute is not valid in their XHTML 1.1
        c = self.create_epub([cmi('a.html', html('<p>a</p>', lang=''))], ver=2)
        set_book_language('en')
        self.assertTrue(fix_errors(c, errors(c)[MissingLanguage]))
        root = c.parsed('a.html')
        self.assertEqual((root.get('lang'), root.get('{http://www.w3.org/XML/1998/namespace}lang')), (None, 'en'))
        self.assertIsNone(c.opf.get('{http://www.w3.org/XML/1998/namespace}lang'))

    def test_aria_roles(self) -> None:
        from calibre.ebooks.oeb.polish.check.accessibility import MissingRole, check_accessibility
        from calibre.ebooks.oeb.polish.check.main import fix_errors

        def html(body: str, body_type: str = '') -> str:
            return (
                '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" lang="en"><head><title>t</title></head>'
                f'<body{body_type}>{body}</body></html>'
            )

        def missing(c: Container) -> dict[str, list[int | None]]:
            return {e.name: [loc[1] for loc in e.all_locations] for e in check_accessibility(c) if isinstance(e, MissingRole)}

        # Each line has an element whose role is checked, with the expected role
        lines = (
            ('<section epub:type="chapter"><h1>c</h1></section>', 'doc-chapter'),
            ('<section epub:type="bodymatter chapter"><h1>c</h1></section>', 'doc-chapter'),
            ('<div epub:type="z3998:poem epigraph">e</div>', 'doc-epigraph'),
            ('<a href="#n" epub:type="noteref">1</a>', 'doc-noteref'),
            ('<aside epub:type="footnote" id="n">n</aside>', 'doc-footnote'),
            ('<footer epub:type="footnote">n</footer>', 'doc-footnote'),
            ('<aside epub:type="dedication">d</aside>', 'doc-dedication'),
            ('<section epub:type="epigraph">e</section>', 'doc-epigraph'),
            ('<nav epub:type="page-list"><ol><li><a href="a.html">1</a></li></ol></nav>', 'doc-pagelist'),
            ('<span epub:type="pagebreak" id="p1" title="1"/>', 'doc-pagebreak'),
            ('<hr epub:type="pagebreak" title="2"/>', 'doc-pagebreak'),
            ('<a id="p3" epub:type="pagebreak" title="3"/>', 'doc-pagebreak'),
            ('<h2 epub:type="subtitle">s</h2>', 'doc-subtitle'),
            ('<figure epub:type="pullquote">q</figure>', 'doc-pullquote'),
            ('<nav epub:type="toc"><ol><li><a href="a.html">a</a></li></ol></nav>', 'doc-toc'),
            # Existing roles are left alone
            ('<p epub:type="footnote" role="note">n</p>', 'note'),
            # Types with no role and roles not allowed on the element
            ('<section epub:type="titlepage">t</section>', None),
            ('<section epub:type="cover">t</section>', None),
            ('<ol epub:type="endnotes"><li epub:type="endnote">e</li></ol>', None),
            ('<a href="#p" epub:type="pagebreak">4</a>', None),
            ('<figure epub:type="pullquote"><figcaption>c</figcaption></figure>', None),
            ('<li epub:type="footnote">n</li>', None),
            ('<header epub:type="footnote">n</header>', None),
            ('<article epub:type="chapter">c</article>', None),
        )
        c = self.create_epub([cmi('a.html', html('\n'.join(x[0] for x in lines), ' epub:type="chapter"')), cmi('b.html', html('<p>b</p>'))])
        self.assertEqual(missing(c), {'a.html': [i + 1 for i, x in enumerate(lines) if x[1] not in (None, 'note')]})
        errors = [e for e in check_accessibility(c) if isinstance(e, MissingRole)]
        self.assertTrue(errors[0].INDIVIDUAL_FIX)
        self.assertTrue(fix_errors(c, errors))
        root = c.parsed('a.html')
        self.assertIsNone(root[1].get('role'))
        self.assertEqual([elem.get('role') for elem in root[1]], [x[1] for x in lines])
        self.assertFalse(missing(c))
        self.assertFalse(errors[0](c))

        # The role attribute is not valid in the XHTML 1.1 used by EPUB 2
        c = self.create_epub([cmi('a.html', html('<section epub:type="chapter">c</section>'))], ver=2)
        self.assertFalse(missing(c))

        # The navs calibre creates have the roles, except for landmarks, which
        # has none, and roles set by the author are kept, unless they remove
        # the semantics of the nav

        def navs(c: Container) -> tuple[str, dict[str | None, _Element]]:
            name = next(iter(c.manifest_items_with_property('nav')))
            all_navs = tuple(c.parsed(name).iterdescendants(XHTML('nav')))
            ans = {nav.get(EPUB('type')): nav for nav in all_navs}
            self.assertEqual(len(ans), len(all_navs), 'There are multiple navs of the same type')
            return name, ans

        toc = TOC()
        toc.add('A', 'a.html')
        toc.page_list = [{'dest': 'a.html', 'frag': None, 'pagenum': 1}]
        c = self.create_epub([cmi('a.html', html('<p>a</p>'))])
        commit_nav_toc(c, toc, landmarks=[{'dest': 'a.html', 'frag': None, 'type': 'bodymatter', 'title': 'Start'}])
        name, nav_map = navs(c)
        self.assertEqual({k: v.get('role') for k, v in nav_map.items()}, {'toc': 'doc-toc', 'page-list': 'doc-pagelist', 'landmarks': None})
        self.assertFalse(missing(c))
        nav_map['toc'].set('role', 'navigation')
        c.dirty(name)
        commit_nav_toc(c, toc)
        name, nav_map = navs(c)
        self.assertEqual(nav_map['toc'].get('role'), 'navigation')
        nav_map['toc'].set('role', 'none')
        c.dirty(name)
        commit_nav_toc(c, toc)
        self.assertEqual(navs(c)[1]['toc'].get('role'), 'doc-toc')

    def test_accessibility_tool_language(self) -> None:
        from calibre.ebooks.oeb.polish.accessibility import (
            HTML_LANGUAGE_ALL,
            HTML_LANGUAGE_MISSING,
            AccessibilityChanges,
            apply_accessibility_changes,
            book_languages,
            html_files_without_language,
            set_book_languages,
        )

        def html(lang: str = '') -> str:
            return f'<html xmlns="http://www.w3.org/1999/xhtml"{lang}><head/><body><p>x</p></body></html>'

        c = self.create_epub([('a.html', html(), None), ('b.html', html(' lang="fr" xml:lang="fr"'), None)])
        self.assertEqual(book_languages(c), [])
        self.assertEqual(html_files_without_language(c), ['a.html'])
        self.assertTrue(AccessibilityChanges().is_empty)
        self.assertFalse(set_book_languages(c, []))
        self.assertTrue(set_book_languages(c, ['eng', 'fra']))
        self.assertEqual(c.opf_xpath('//dc:language/text()'), ['en', 'fr'])
        self.assertEqual(book_languages(c), ['eng', 'fra'])
        # Country codes are kept
        c.opf_xpath('//dc:language')[0].text = 'en-GB'
        self.assertTrue(set_book_languages(c, ['fra', 'eng']))
        self.assertEqual(c.opf_xpath('//dc:language/text()'), ['fr', 'en-GB'])
        # dc:language is required
        self.assertTrue(set_book_languages(c, []))
        self.assertEqual(c.opf_xpath('//dc:language/text()'), ['und'])
        self.assertEqual(book_languages(c), [])

        def langs(c: Container) -> list[tuple[str | None, str | None]]:
            return [(c.parsed(n).get('lang'), c.parsed(n).get('{http://www.w3.org/XML/1998/namespace}lang')) for n in ('a.html', 'b.html')]

        # Without a book language the HTML files cannot be set
        self.assertFalse(apply_accessibility_changes(c, AccessibilityChanges(html_language=HTML_LANGUAGE_MISSING)))
        self.assertTrue(apply_accessibility_changes(c, AccessibilityChanges(languages=['deu'], html_language=HTML_LANGUAGE_MISSING)))
        self.assertEqual(langs(c), [('de', 'de'), ('fr', 'fr')])
        self.assertTrue(apply_accessibility_changes(c, AccessibilityChanges(html_language=HTML_LANGUAGE_ALL)))
        self.assertEqual(langs(c), [('de', 'de'), ('de', 'de')])
        self.assertFalse(apply_accessibility_changes(c, AccessibilityChanges(languages=['deu'], html_language=HTML_LANGUAGE_ALL)))
        # The default language of the OPF follows the language of the book
        package_lang = '{http://www.w3.org/XML/1998/namespace}lang'
        self.assertEqual(c.opf.get(package_lang), 'de')
        c.opf.set(package_lang, 'fr')
        self.assertFalse(apply_accessibility_changes(c, AccessibilityChanges(html_language=HTML_LANGUAGE_MISSING)))
        self.assertEqual(c.opf.get(package_lang), 'fr')
        self.assertTrue(apply_accessibility_changes(c, AccessibilityChanges(languages=['eng'])))
        self.assertEqual(c.opf.get(package_lang), 'en')

        # The lang attribute is not valid in the XHTML 1.1 used by EPUB 2
        c = self.create_epub([('a.html', html(), None), ('b.html', html(' xml:lang="fr"'), None)], ver=2)
        self.assertTrue(apply_accessibility_changes(c, AccessibilityChanges(languages=['eng'], html_language=HTML_LANGUAGE_MISSING)))
        self.assertEqual(langs(c), [(None, 'en'), (None, 'fr')])
        self.assertIsNone(c.opf.get('{http://www.w3.org/XML/1998/namespace}lang'))

    def test_accessibility_tool_alt_text(self) -> None:
        from calibre.ebooks.oeb.polish.accessibility import image_uses, set_alt_text

        a = (
            '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>'
            '<figure><img src="i.png"/><figcaption>A  caption</figcaption></figure>'
            '<p>Some text <img src="i.png" alt=""/> more text</p>'
            '<img src="missing.png" alt="old"/></body></html>'
        )
        b = '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><div><img src="i.png" alt=" keep  this "/></div></body></html>'
        c = self.create_epub([('b.html', b, None), ('a.html', a, None), ('i.png', b'', None)], spine=('b.html', 'a.html'))
        uses = image_uses(c)
        self.assertEqual(
            [(u.html_name, u.index, u.image_name, u.alt) for u in uses],
            [
                ('b.html', 0, 'i.png', ' keep  this '),
                ('a.html', 0, 'i.png', None),
                ('a.html', 1, 'i.png', ''),
                ('a.html', 2, None, 'old'),
            ],
        )
        self.assertEqual(uses[1].context, 'A caption')
        self.assertEqual(uses[2].context, 'Some text more text')
        self.assertEqual(uses[0].context, '')
        changed = set_alt_text(c, {('a.html', 0): 'A picture', ('a.html', 1): '', ('a.html', 2): None})
        self.assertEqual(changed, {'a.html'})
        self.assertEqual([u.alt for u in image_uses(c)], [' keep  this ', 'A picture', '', None])
        self.assertIn('a.html', c.dirtied)
        self.assertNotIn('b.html', c.dirtied)

        h = '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><img src="i.png" alt="" aria-hidden="true" role="presentation"/></body></html>'
        c = self.create_epub([('h.html', h, None), ('i.png', b'', None)], spine=('h.html',))
        set_alt_text(c, {('h.html', 0): 'A map'})
        img = c.parsed('h.html').xpath('//*[local-name()="img"]')[0]
        self.assertEqual(dict(img.attrib), {'src': 'i.png', 'alt': 'A map'})

    def test_accessibility_tool_svg_alt_text(self) -> None:
        from calibre.ebooks.oeb.polish.accessibility import image_uses, set_alt_text
        from calibre.ebooks.oeb.polish.check.accessibility import images_without_alt

        svg = '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"'
        body = (
            f'<p id="cap">Figure  1\n caption</p>'
            f'{svg} id="s0" aria-hidden="true" aria-labelledby="cap"><title>Figure\n 1</title><circle r="1"/></svg>'
            '<img src="i.png" alt="An img"/>'
            f'{svg} id="s2" aria-label="Old"><title>Old</title><svg><title>Nested</title></svg></svg>'
            f'{svg} id="s3">\n  <image xlink:href="i.png"/></svg>'
            f'{svg} id="s4" aria-labelledby="missing"><circle r="1"/></svg>'
            f'{svg} id="s5" role="presentation"><circle r="1"/></svg>'
            f'{svg} id="s6"><title id="t6">Referenced</title><title>Other</title></svg>'
            '\n<p aria-describedby="t6">x</p>'
        )
        a = f'<html xmlns="http://www.w3.org/1999/xhtml"><head/><body>{body}</body></html>'
        c = self.create_epub([('a.html', a, None), ('i.png', b'', None)])

        def svg_elem(sid: str) -> _Element:
            return c.parsed('a.html').xpath(f'//*[@id="{sid}"]')[0]

        def ids_without_alt() -> list[str | None]:
            return [e.get('id') or e.get('src') for e in images_without_alt(c.parsed('a.html'))]

        uses = image_uses(c)
        # Nested <svg> elements are part of the outer image and <img> tags and
        # <svg> images are numbered together, in document order
        self.assertEqual(
            [(u.index, u.is_svg, u.image_name, u.alt, u.label) for u in uses],
            [
                (0, True, None, '', 'Figure 1 caption'),
                (1, False, 'i.png', 'An img', 'An img'),
                (2, True, None, 'Old', 'Old'),
                (3, True, 'i.png', None, None),
                (4, True, None, None, None),
                (5, True, None, '', None),
                (6, True, None, 'Referenced', 'Referenced'),
            ],
        )
        # Check book reports the same images as having no description, in
        # particular aria-labelledby that refers to nothing is not a description
        self.assertEqual(ids_without_alt(), ['s3', 's4'])
        # The text of SVG images, such as their titles, is not text near the image
        self.assertEqual(uses[0].context, 'Figure 1 caption x')

        # Unchanged descriptions do not modify the file, even when they differ in whitespace
        self.assertFalse(set_alt_text(c, {('a.html', 0): '', ('a.html', 2): ' Old ', ('a.html', 5): ''}))
        self.assertNotIn('a.html', c.dirtied)

        # Marking as not decorative with the existing description only removes
        # aria-hidden, the referenced text and the title are not changed
        self.assertEqual(set_alt_text(c, {('a.html', 0): 'Figure 1 caption'}), {'a.html'})
        s0 = svg_elem('s0')
        self.assertEqual((s0.get('aria-hidden'), s0.get('aria-labelledby')), (None, 'cap'))
        self.assertEqual(s0[0].text, 'Figure\n 1')
        # Changing it replaces the reference, leaving the referenced text alone
        set_alt_text(c, {('a.html', 0): 'A  circle'})
        s0 = svg_elem('s0')
        self.assertEqual((s0.get('aria-labelledby'), s0.get('aria-label'), s0[0].text), (None, None, 'A circle'))
        self.assertEqual(svg_elem('cap').text, 'Figure  1\n caption')
        # Marking as decorative keeps the description
        set_alt_text(c, {('a.html', 0): ''})
        self.assertEqual((svg_elem('s0').get('aria-hidden'), svg_elem('s0')[0].text), ('true', 'A circle'))

        # Both aria-label and the title, used as a tooltip, are changed, the nested <svg> is not
        set_alt_text(c, {('a.html', 2): 'New'})
        s2 = svg_elem('s2')
        self.assertEqual((s2.get('aria-label'), s2[0].text, s2[1][0].text), ('New', 'New', 'Nested'))
        # A title is added to SVG images without a description
        set_alt_text(c, {('a.html', 3): 'Cover', ('a.html', 4): 'Shape', ('a.html', 5): 'Dot', ('a.html', 1): ''})
        s3 = svg_elem('s3')
        self.assertEqual((s3[0].tag.rpartition('}')[2], s3[0].text, s3.text, s3[0].tail), ('title', 'Cover', '\n  ', '\n  '))
        self.assertEqual((svg_elem('s4').get('aria-labelledby'), svg_elem('s4')[0].text), (None, 'Shape'))
        self.assertIsNone(svg_elem('s5').get('role'))
        self.assertEqual(ids_without_alt(), [])
        self.assertEqual([u.alt for u in image_uses(c)], ['', '', 'New', 'Cover', 'Shape', 'Dot', 'Referenced'])

        # A title other elements refer to is not changed, a new title is added instead
        set_alt_text(c, {('a.html', 6): 'Changed'})
        self.assertEqual([(t.get('id'), t.text) for t in svg_elem('s6')], [(None, 'Changed'), ('t6', 'Referenced'), (None, 'Other')])
        self.assertEqual(image_uses(c)[-1].alt, 'Changed')
        # Removing a description keeps titles other elements may refer to
        set_alt_text(c, {('a.html', 6): None, ('a.html', 2): None})
        s6 = svg_elem('s6')
        self.assertEqual([(t.get('id'), t.text) for t in s6], [('t6', None)])
        self.assertEqual((svg_elem('s2').get('aria-label'), len(svg_elem('s2'))), (None, 1))
        self.assertEqual(ids_without_alt(), ['s2', 's6'])

    def test_accessibility_tool_metadata(self) -> None:
        from calibre.ebooks.oeb.polish.accessibility import (
            ABSENT,
            ACCESS_MODE,
            FEATURE,
            HAZARD,
            PRESENT,
            SUMMARY,
            UNKNOWN,
            hazard_states,
            hazard_values,
            read_accessibility_metadata,
            set_accessibility_metadata,
        )

        def states(flashing: str, motion: str, sound: str) -> dict[str, str]:
            return {'flashing': flashing, 'motionSimulation': motion, 'sound': sound}

        for values, expected in (
            ([], states(UNKNOWN, UNKNOWN, UNKNOWN)),
            (['unknown'], states(UNKNOWN, UNKNOWN, UNKNOWN)),
            (['none'], states(ABSENT, ABSENT, ABSENT)),
            (['noFlashingHazard', 'sound'], states(ABSENT, UNKNOWN, PRESENT)),
        ):
            self.assertEqual(hazard_states(values), expected)
            self.assertEqual(hazard_states(hazard_values(expected)), expected)
        self.assertEqual(hazard_values(states(ABSENT, ABSENT, ABSENT)), ['none'])
        self.assertEqual(hazard_values(states(UNKNOWN, UNKNOWN, UNKNOWN)), ['unknown'])
        self.assertEqual(hazard_values(states(PRESENT, ABSENT, UNKNOWN)), ['flashing', 'noMotionSimulationHazard'])

        c = self.create_epub([('a.html', '<html xmlns="http://www.w3.org/1999/xhtml"><head/><body><p>x</p></body></html>', None)])
        opf = c.open(c.opf_name, 'rb').read().decode()
        md = read_accessibility_metadata(c)
        self.assertFalse(any(md.values()))
        self.assertTrue(set_accessibility_metadata(c, {ACCESS_MODE: ['textual'], FEATURE: ['tableOfContents', ' readingOrder '], SUMMARY: ['A  summary']}))
        md = read_accessibility_metadata(c)
        self.assertEqual(md[ACCESS_MODE], ['textual'])
        self.assertEqual(md[FEATURE], ['tableOfContents', 'readingOrder'])
        self.assertEqual(md[SUMMARY], ['A summary'])
        self.assertIn(c.opf_name, c.dirtied)
        c.commit_item(c.opf_name)
        self.assertNotEqual(c.open(c.opf_name, 'rb').read().decode(), opf)
        # Unchanged values do not modify the OPF and other properties are kept
        self.assertFalse(set_accessibility_metadata(c, {ACCESS_MODE: ['textual']}))
        self.assertTrue(set_accessibility_metadata(c, {ACCESS_MODE: ['textual', 'visual'], HAZARD: ['none'], FEATURE: []}))
        md = read_accessibility_metadata(c)
        self.assertEqual(md[ACCESS_MODE], ['textual', 'visual'])
        self.assertEqual(md[HAZARD], ['none'])
        self.assertEqual(md[FEATURE], [])
        self.assertEqual(md[SUMMARY], ['A summary'])


def find_tests() -> unittest.TestSuite:
    import unittest

    return unittest.defaultTestLoader.loadTestsFromTestCase(Structure)


def run_tests() -> None:
    from calibre.utils.run_tests import run_tests

    run_tests(find_tests)
