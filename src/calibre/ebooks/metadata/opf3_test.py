#!/usr/bin/env python
# License: GPLv3 Copyright: 2016, Kovid Goyal <kovid at kovidgoyal.net>

import unittest
from collections import defaultdict
from io import BytesIO
from typing import TYPE_CHECKING

from calibre.ebooks.metadata.book import ALL_METADATA_FIELDS
from calibre.ebooks.metadata.opf2 import OPF
from calibre.ebooks.metadata.opf3 import (  # ruff: ignore[unused-import]
    CALIBRE_PREFIX,
    Author,
    XPath,
    apply_metadata,
    ensure_is_only_raster_cover,
    ensure_prefix,
    expand_prefix,
    parse_prefixes,
    properties_for_id,
    read_authors,
    read_book_producers,
    read_comments,
    read_identifiers,
    read_languages,
    read_last_modified,
    read_link_maps,
    read_metadata,
    read_prefixes,
    read_pubdate,
    read_publisher,
    read_raster_cover,
    read_rating,
    read_refines,
    read_series,
    read_tags,
    read_timestamp,
    read_title,
    read_title_sort,
    read_user_categories,
    read_user_metadata,
    reserved_prefixes,
    set_application_id,
    set_authors,
    set_book_producers,
    set_comments,
    set_identifiers,
    set_languages,
    set_last_modified,
    set_link_maps,
    set_pubdate,
    set_publisher,
    set_rating,
    set_series,
    set_tags,
    set_timestamp,
    set_title,
    set_user_categories,
    set_user_metadata,
    set_uuid,
)

# This import is needed to prevent a test from running slowly
from calibre.ebooks.oeb.polish.pretty import pretty_opf, pretty_xml_tree  # ruff: ignore[unused-import]
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence
    from datetime import datetime

    from lxml.etree import _Element

    from calibre.ebooks.metadata.book.base import Metadata

TEMPLATE = f'''<package xmlns="http://www.idpf.org/2007/opf" version="3.0" prefix="calibre: {CALIBRE_PREFIX}" unique-identifier="uid"><metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">{{metadata}}</metadata><manifest>{{manifest}}</manifest></package>'''  # ruff: ignore[line-too-long]
default_refines = defaultdict(list)


class TestOPF3(unittest.TestCase):
    ae = unittest.TestCase.assertEqual

    def get_opf(self, metadata: str = '', manifest: str = '') -> _Element:
        return safe_xml_fromstring(TEMPLATE.format(metadata=metadata, manifest=manifest))

    def test_prefix_parsing(self) -> None:  # {{{
        self.ae(
            parse_prefixes('foaf: http://xmlns.com/foaf/spec/\n dbp: http://dbpedia.org/ontology/'),
            {'foaf': 'http://xmlns.com/foaf/spec/', 'dbp': 'http://dbpedia.org/ontology/'},
        )
        for raw, expanded in (
            ('onix:xxx', reserved_prefixes['onix'] + ':xxx'),
            ('xxx:onix', 'xxx:onix'),
            ('xxx', 'xxx'),
        ):
            self.ae(expand_prefix(raw, reserved_prefixes.copy()), expanded)
        root = self.get_opf()
        ensure_prefix(root, read_prefixes(root), 'calibre', 'https://calibre-ebook.com')
        ensure_prefix(root, read_prefixes(root), 'marc', reserved_prefixes['marc'])
        self.ae(parse_prefixes(root.get('prefix')), {'calibre': 'https://calibre-ebook.com'})

    # }}}

    def test_identifiers(self) -> None:  # {{{
        def idt(val: str, scheme: str | None = None, iid: str = '') -> str:
            return '<dc:identifier id="{id}" {scheme}>{val}</dc:identifier>'.format(scheme=(f'opf:scheme="{scheme}"' if scheme else ''), val=val, id=iid)

        def ri(root: _Element) -> dict[str, list[str]]:
            return dict(read_identifiers(root, read_prefixes(root), default_refines))

        for m, result in (
            (idt('abc', 'ISBN'), {}),
            (idt('isbn:9780230739581'), {'isbn': ['9780230739581']}),
            (idt('urn:isbn:9780230739581'), {'isbn': ['9780230739581']}),
            (idt('9780230739581', 'ISBN'), {'isbn': ['9780230739581']}),
            (idt('isbn:9780230739581', 'ISBN'), {'isbn': ['9780230739581']}),
            (idt('key:val'), {'key': ['val']}),
            (idt('url:http://x'), {'url': ['http://x']}),
            (idt('a:1') + idt('a:2'), {'a': ['1', '2']}),
        ):
            self.ae(result, ri(self.get_opf(m)))
        root = self.get_opf(metadata=idt('a:1') + idt('a:2') + idt('calibre:x') + idt('uuid:y'))
        mi = read_metadata(root)
        self.ae(mi.application_id, 'x')
        set_application_id(root, {}, default_refines, 'y')
        mi = read_metadata(root)
        self.ae(mi.application_id, 'y')

        root = self.get_opf(metadata=idt('i:1', iid='uid') + idt('r:1') + idt('o:1'))
        set_identifiers(root, read_prefixes(root), default_refines, {'i': '2', 'o': '2'})
        self.ae({'i': ['2', '1'], 'r': ['1'], 'o': ['2']}, ri(root))
        self.ae(1, len(XPath('//dc:identifier[@id="uid"]')(root)))
        root = self.get_opf(metadata=idt('i:1', iid='uid') + idt('r:1') + idt('o:1'))
        set_identifiers(root, read_prefixes(root), default_refines, {'i': '2', 'o': '2'}, force_identifiers=True)
        self.ae({'i': ['2', '1'], 'o': ['2']}, ri(root))
        # removing the last non-package identifier
        root = self.get_opf(metadata=idt('i:1', iid='uid') + idt('isbn:9780306406157'))
        mi = read_metadata(root)
        mi.set_identifiers({})
        apply_metadata(root, mi, force_identifiers=True)
        self.ae({'i': ['1']}, ri(root))
        root = self.get_opf(metadata=idt('i:1', iid='uid') + idt('isbn:9780306406157'))
        mi = read_metadata(root)
        mi.set_identifiers({})
        apply_metadata(root, mi)
        self.ae({'i': ['1'], 'isbn': ['9780306406157']}, ri(root))
        root = self.get_opf(metadata=idt('i:1', iid='uid') + idt('r:1') + idt('o:1'))
        set_application_id(root, {}, default_refines, 'y')
        mi = read_metadata(root)
        self.ae(mi.application_id, 'y')
        # no duplicate when the package identifier already has the value
        root = self.get_opf(metadata=idt('uuid:x', iid='uid') + idt('uuid:x'))
        set_uuid(root, {}, default_refines, 'x')
        self.ae({'uuid': ['x']}, ri(root))
        root = self.get_opf(metadata=idt('urn:uuid:x', iid='uid'))
        set_uuid(root, {}, default_refines, 'x')
        self.ae({'uuid': ['x']}, ri(root))
        set_uuid(root, {}, default_refines, 'y')
        self.ae({'uuid': ['y', 'x']}, ri(root))
        self.ae(read_metadata(root).uuid, 'y')

    # }}}

    def test_title(self) -> None:  # {{{
        def rt(root: _Element) -> str | None:
            return read_title(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, title: str, title_sort: str | None = None) -> str | None:
            set_title(root, read_prefixes(root), read_refines(root), title, title_sort)
            return rt(root)

        root = self.get_opf('''<dc:title/><dc:title id='t'>xxx</dc:title>''')
        self.ae(rt(root), 'xxx')
        self.ae(st(root, 'abc', 'cba'), 'abc')
        self.ae(read_title_sort(root, read_prefixes(root), read_refines(root)), 'cba')
        root = self.get_opf('''<dc:title>yyy</dc:title><dc:title id='t'>x  xx
            </dc:title><meta refines='#t' property='title-type'>main</meta><meta name="calibre:title_sort" content="sorted"/>''')
        self.ae(rt(root), 'x xx')
        self.ae(read_title_sort(root, read_prefixes(root), read_refines(root)), 'sorted')
        self.ae(st(root, 'abc'), 'abc')

        def titles(root: _Element) -> list[tuple[str | None, str | None]]:
            refines = read_refines(root)
            return [(t.text, properties_for_id(t.get('id'), refines).get('title-type')) for t in XPath('//dc:title')(root)]

        # Without a title marked as main, titles marked as subtitles are not used as the main title
        sub = "<dc:title id='{0}'>{1}</dc:title><meta refines='#{0}' property='title-type'>subtitle</meta>"
        root = self.get_opf(sub.format('t', 'xxx') + "<dc:title id='u'>yyy</dc:title>")
        self.ae(rt(root), 'yyy: xxx')
        self.ae(st(root, 'abc'), 'abc')
        self.ae(titles(root), [('abc', 'main')])
        # All subtitles are removed when setting the title
        root = self.get_opf(sub.format('t', 'xxx') + "<dc:title id='u'>yyy</dc:title>" + sub.format('v', 'zzz'))
        self.ae(rt(root), 'yyy: xxx')
        self.ae(st(root, 'abc'), 'abc')
        self.ae(titles(root), [('abc', 'main')])
        root = self.get_opf(
            "<dc:title id='u'>yyy</dc:title><meta refines='#u' property='title-type'>main</meta>" + sub.format('t', 'xxx') + sub.format('v', 'zzz')
        )
        self.ae(rt(root), 'yyy: xxx')
        self.ae(st(root, 'abc'), 'abc')
        self.ae(titles(root), [('abc', 'main')])
        # When all titles are subtitles the first is used as the main title
        root = self.get_opf(sub.format('t', 'xxx') + sub.format('v', 'zzz'))
        self.ae(rt(root), 'xxx: zzz')
        self.ae(st(root, 'abc'), 'abc')
        self.ae(titles(root), [('abc', 'main')])
        # Without a title marked as main, untyped titles are preferred, then expanded, then other types
        typed = "<dc:title id='{0}'>{1}</dc:title><meta refines='#{0}' property='title-type'>{2}</meta>"
        root = self.get_opf(sub.format('t', 'xxx') + typed.format('c', 'Series', 'collection'))
        self.ae(rt(root), 'Series: xxx')
        root = self.get_opf(sub.format('t', 'xxx') + typed.format('s', 'Short', 'short') + typed.format('e', 'Full', 'expanded'))
        self.ae(rt(root), 'Full: xxx')
        self.ae(st(root, 'abc'), 'abc')
        self.ae(titles(root), [('Short', 'short'), ('abc', 'main')])
        root = self.get_opf(typed.format('c', 'Series', 'collection') + typed.format('e', 'Full', 'expanded') + "<dc:title id='u'>yyy</dc:title>")
        self.ae(rt(root), 'yyy')
        # An explicit main title always wins
        root = self.get_opf(typed.format('c', 'Series', 'collection') + typed.format('m', 'Main', 'main'))
        self.ae(rt(root), 'Main')
        # Untyped titles other than the main title are kept
        root = self.get_opf("<dc:title id='u'>yyy</dc:title><dc:title id='w'>www</dc:title>" + sub.format('t', 'xxx'))
        self.ae(rt(root), 'yyy: xxx')
        self.ae(st(root, 'abc'), 'abc')
        self.ae(titles(root), [('abc', 'main'), ('www', None)])

    # }}}

    def test_title_and_author_text_nodes(self) -> None:
        root = self.get_opf(
            '<dc:title>Other title</dc:title>'
            '<dc:title id="t" xml:lang="en"><!-- start -->North<!-- middle --> &amp; <?edit note?>South</dc:title>'
            '<meta refines="#t" property="title-type">ma<!-- type -->in</meta>'
            '<meta refines="#t" property="file-as">North<!-- note --> and South</meta>'
            '<dc:title id="s">Part <?edit note?>One</dc:title>'
            '<meta refines="#s" property="title-type">subtitle</meta>'
            '<dc:creator id="a">Alex<!-- note --> Example</dc:creator>'
            '<meta refines="#a" property="role" scheme="marc:relators">a<!-- role -->ut</meta>'
            '<meta refines="#a" property="file-as">Example, <!-- name -->Alex</meta>'
            '<dc:creator>Uncredited</dc:creator>'
        )
        prefixes, refines = read_prefixes(root), read_refines(root)
        self.ae(read_title(root, prefixes, refines), 'North & South: Part One')
        self.ae(read_title_sort(root, prefixes, refines), 'North and South')
        self.ae(read_authors(root, prefixes, refines), [Author('Alex Example', 'Example, Alex')])
        set_title(root, prefixes, refines, 'Replacement')
        self.ae(read_title(root, prefixes, read_refines(root)), 'Replacement')
        titles = XPath('./opf:metadata/dc:title')(root)
        self.ae([''.join(t.itertext()) for t in titles], ['Other title', 'Replacement'])
        self.ae(titles[1].get('id'), 't')
        self.ae(titles[1].get('{http://www.w3.org/XML/1998/namespace}lang'), 'en')
        self.ae(len(titles[1].xpath('comment()')), 2)
        self.ae(len(titles[1].xpath('processing-instruction()')), 1)

        # Some books include inline markup even though the field is plain text.
        root = self.get_opf('<dc:title>Old <span>value</span> here</dc:title>')
        set_title(root, read_prefixes(root), read_refines(root), 'New')
        self.ae(read_title(root, read_prefixes(root), read_refines(root)), 'New')

    def test_other_text_nodes(self) -> None:
        def split(val: str) -> str:
            return val[:2] + '<!-- c -->' + val[2:]

        root = self.get_opf(
            f'<dc:identifier>{split("isbn:9781250248626")}</dc:identifier>'
            f'<dc:language>{split("fra")}</dc:language>'
            f'<dc:publisher>{split("Publisher")}</dc:publisher>'
            f'<dc:subject>{split("One, Two")}</dc:subject>'
            f'<dc:description>{split("Comments")}</dc:description>'
            f'<dc:date>{split("2001-02-03")}</dc:date>'
            f'<dc:contributor opf:role="bkp">{split("Producer")}</dc:contributor>'
            f'<meta property="calibre:rating">{split("3.5")}</meta>'
            f'<meta id="c" property="belongs-to-collection">{split("Series")}</meta>'
            '<meta refines="#c" property="collection-type">series</meta>'
            '<meta property="dcterms:modified">Old<span>value</span> here</meta>'
        )

        def read[T](reader: Callable[..., T]) -> T:
            return reader(root, read_prefixes(root), read_refines(root))

        self.ae(dict(read(read_identifiers)), {'isbn': ['9781250248626']})
        self.ae(read(read_languages), ['fra'])
        self.ae(read(read_publisher), 'Publisher')
        self.ae(read(read_tags), ['One', 'Two'])
        self.ae(read(read_comments), 'Comments')
        self.ae(read(read_pubdate).year, 2001)
        self.ae(read(read_book_producers), ['Producer'])
        self.ae(read(read_rating), 3.5)
        self.ae(read(read_series), ('Series', 1.0))
        set_last_modified(root, read_prefixes(root), read_refines(root))
        meta = XPath('./opf:metadata/opf:meta[@property="dcterms:modified"]')(root)[0]
        self.ae(len(meta), 0)
        self.assertIsNotNone(read(read_last_modified))

    def test_languages(self) -> None:  # {{{
        def rl(root: _Element) -> list[str]:
            return read_languages(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, languages: list[str]) -> list[str]:
            set_languages(root, read_prefixes(root), read_refines(root), languages)
            return rl(root)

        root = self.get_opf('''<dc:language>en-US</dc:language><dc:language>fr</dc:language>''')
        self.ae(['eng', 'fra'], rl(root))
        self.ae(st(root, ['de', 'de', 'es']), ['deu', 'spa'])
        self.ae(st(root, []), [])

    # }}}

    def test_authors(self) -> None:  # {{{
        def rl(root: _Element) -> list[Author]:
            return read_authors(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, authors: list[Author]) -> list[Author]:
            set_authors(root, read_prefixes(root), read_refines(root), authors)
            return rl(root)

        root = self.get_opf('''<dc:creator>a  b</dc:creator>''')
        self.ae([Author('a b', None)], rl(root))
        for scheme in ('scheme="marc:relators"', ''):
            root = self.get_opf(
                '''<dc:creator>a  b</dc:creator><dc:creator id="1">c d</dc:creator>'''
                f'''<meta refines="#1" property="role" {scheme}>aut</meta>'''
            )
            self.ae([Author('c d', None)], rl(root))
        root = self.get_opf('''<dc:creator>a  b</dc:creator><dc:creator opf:role="aut">c d</dc:creator>''')
        self.ae([Author('c d', None)], rl(root))
        root = self.get_opf('''<dc:creator opf:file-as="b, a">a  b</dc:creator><dc:creator id="1">c d</dc:creator>
                                <meta refines="#1" property="file-as">d, c</meta>''')
        self.ae([Author('a b', 'b, a'), Author('c d', 'd, c')], rl(root))
        authors = [Author('x y', 'y, x'), Author('u i', None)]
        self.ae(authors, st(root, authors))
        self.ae(root.get('prefix'), f'calibre: {CALIBRE_PREFIX}')
        root = self.get_opf('''<dc:creator>a  b</dc:creator><dc:creator opf:role="aut">c d</dc:creator>''')
        self.ae([Author('c d', None)], rl(root))
        self.ae(authors, st(root, authors))
        root = self.get_opf(
            '''<dc:creator id="1">a  b</dc:creator>'''
            '''<meta refines="#1" property="role">aut</meta>'''
            '''<meta refines="#1" property="role">cow</meta>'''
        )
        self.ae([Author('a b', None)], rl(root))

        # Other roles of a creator are preserved, without listing an author twice
        def roles(root: _Element) -> list[tuple[str | None, list[str]]]:
            refines = read_refines(root)
            return [(c.text, [m.text or '' for m in refines[c.get('id') or ''] if m.get('property') == 'role']) for c in XPath('//dc:creator')(root)]

        role = '<meta refines="#x" property="role" scheme="marc:relators">{}</meta>'
        for attr, refined_roles, other in (
            ('', ('aut', 'ill'), 'ill'),
            ('opf:role="aut"', ('ill', 'aut'), 'ill'),
            ('', ('edt', 'ill'), 'ill'),
            ('opf:role="ill"', ('aut',), None),
        ):
            for name in ('A', 'B'):
                with self.subTest(attr=attr, refined_roles=refined_roles, name=name):
                    root = self.get_opf(f'<dc:creator id="x" {attr}>A</dc:creator>' + ''.join(map(role.format, refined_roles)))
                    self.ae([Author(name, None)], st(root, [Author(name, None)]))
                    old = [other] if other else []
                    self.ae([('A', [*old, 'aut'])] if name == 'A' else [('A', old), ('B', ['aut'])], roles(root))

    # }}}

    def test_book_producer(self) -> None:  # {{{
        def rl(root: _Element) -> list[str]:
            return read_book_producers(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, producers: list[str]) -> list[str]:
            set_book_producers(root, read_prefixes(root), read_refines(root), producers)
            return rl(root)

        for scheme in ('scheme="marc:relators"', ''):
            root = self.get_opf(
                '''<dc:contributor>a  b</dc:contributor><dc:contributor id="1">c d</dc:contributor>'''
                f'''<meta refines="#1" property="role" {scheme}>bkp</meta>'''
            )
            self.ae(['c d'], rl(root))
        root = self.get_opf('''<dc:contributor>a  b</dc:contributor><dc:contributor opf:role="bkp">c d</dc:contributor>''')
        self.ae(['c d'], rl(root))
        self.ae(['12'], st(root, ['12']))

        # Changing the book producer must not remove a contributor without a role.
        root = self.get_opf(
            '<dc:contributor id="artist">A. Designer</dc:contributor>'
            '<meta refines="#artist" property="file-as">Designer, A.</meta>'
            '<dc:contributor id="producer">Old tool</dc:contributor>'
            '<meta refines="#producer" property="role" scheme="marc:relators">bkp</meta>'
        )
        self.ae(['New tool'], st(root, ['New tool']))
        self.ae([], st(root, []))
        self.ae(['A. Designer'], XPath('//dc:contributor/text()')(root))
        self.ae(['Designer, A.'], XPath('//opf:meta[@refines="#artist"]/text()')(root))

        # A producer with other roles as well keeps those and is no longer a producer
        role = '<meta refines="#x" property="role" scheme="marc:relators">{}</meta>'
        for attr, refined_roles in (('', ('ill', 'bkp')), ('opf:role="bkp"', ('bkp', 'ill')), ('opf:role="ill"', ('bkp',))):
            with self.subTest(attr=attr, refined_roles=refined_roles):
                root = self.get_opf(f'<dc:contributor id="x" {attr}>A</dc:contributor>' + ''.join(map(role.format, refined_roles)))
                self.ae(['New tool'], st(root, ['New tool']))
                self.ae(['A', 'New tool'], XPath('//dc:contributor/text()')(root))
                self.ae([r for r in refined_roles if r != 'bkp'], XPath('//opf:meta[@refines="#x"]/text()')(root))

    # }}}

    def test_dates(self) -> None:  # {{{
        from calibre.utils.date import utcnow

        def rl(root: _Element) -> tuple[datetime | None, datetime | None]:
            p, r = read_prefixes(root), read_refines(root)
            return read_pubdate(root, p, r), read_timestamp(root, p, r)

        def st(root: _Element, pd: datetime, ts: datetime) -> tuple[datetime | None, datetime | None]:
            p, r = read_prefixes(root), read_refines(root)
            set_pubdate(root, p, r, pd)
            set_timestamp(root, p, r, ts)
            return rl(root)

        def ae(root: _Element, y1: int | None = None, y2: int | None = None) -> None:
            x1, x2 = rl(root)
            for x, y in ((x1, y1), (x2, y2)):
                if y is None:
                    self.assertIsNone(x)
                else:
                    self.ae(y, getattr(x, 'year', None))

        root = self.get_opf('''<dc:date>1999-3-2</dc:date><meta property="calibre:timestamp" scheme="dcterms:W3CDTF">2001</meta>''')
        ae(root, 1999, 2001)
        n = utcnow()
        q = n.replace(microsecond=0)
        self.ae(st(root, n, n), (n, q))
        root = self.get_opf('''<dc:date>1999-3-2</dc:date><meta name="calibre:timestamp" content="2001-1-1"/>''')
        ae(root, 1999, 2001)
        root = self.get_opf('''<meta property="dcterms:modified">2003</meta>''')
        self.ae(read_last_modified(root, read_prefixes(root), read_refines(root)).year, 2003)

    # }}}

    def test_comments(self) -> None:  # {{{
        def rt(root: _Element) -> str:
            return read_comments(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, val: str) -> str:
            set_comments(root, read_prefixes(root), read_refines(root), val)
            return rt(root)

        root = self.get_opf('''<dc:description>&lt;span&gt;one&lt;/span&gt;</dc:description><dc:description> xxx</dc:description>''')
        self.ae('<span>one</span>\nxxx', rt(root))
        self.ae('<a>p</a>', st(root, '<a>p</a> '))

    # }}}

    def test_publisher(self) -> None:  # {{{
        def rt(root: _Element) -> str | None:
            return read_publisher(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, val: str) -> str | None:
            set_publisher(root, read_prefixes(root), read_refines(root), val)
            return rt(root)

        root = self.get_opf('''<dc:publisher> one </dc:publisher><dc:publisher> xxx</dc:publisher>''')
        self.ae('one', rt(root))
        self.ae('<a>p</a>', st(root, '<a>p</a> '))

    # }}}

    def test_raster_cover(self) -> None:  # {{{
        def rt(root: _Element) -> str | None:
            return read_raster_cover(root, read_prefixes(root), read_refines(root))

        root = self.get_opf('<meta name="cover" content="cover"/>', '<item id="cover" media-type="image/jpeg" href="x.jpg"/>')
        self.ae('x.jpg', rt(root))
        root = self.get_opf(
            '<meta name="cover" content="cover"/>',
            '<item id="cover" media-type="image/jpeg" href="x.jpg"/><item media-type="image/jpeg" href="y.jpg" properties="cover-image"/>',
        )
        self.ae('y.jpg', rt(root))
        ensure_is_only_raster_cover(root, read_prefixes(root), read_refines(root), 'x.jpg')
        self.ae('x.jpg', rt(root))
        self.ae(['x.jpg'], root.xpath('//*[@properties="cover-image"]/@href'))
        self.assertFalse(root.xpath('//*[@name]'))

    # }}}

    def test_tags(self) -> None:  # {{{
        def rt(root: _Element) -> list[str]:
            return read_tags(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, val: Sequence[str]) -> list[str]:
            set_tags(root, read_prefixes(root), read_refines(root), val)
            return rt(root)

        root = self.get_opf('''<dc:subject> one, two </dc:subject><dc:subject> xxx</dc:subject>''')
        self.ae('one,two,xxx'.split(','), rt(root))
        self.ae('1,2,3'.split(','), st(root, '1,2,3'.split(',')))

    # }}}

    def test_rating(self) -> None:  # {{{
        def rt(root: _Element) -> float | None:
            return read_rating(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, val: float) -> float | None:
            set_rating(root, read_prefixes(root), read_refines(root), val)
            return rt(root)

        root = self.get_opf('''<meta name="calibre:rating" content="3"/>''')
        self.ae(3, rt(root))
        root = self.get_opf('''<meta name="calibre:rating" content="3"/><meta property="calibre:rating">5</meta>''')
        self.ae(5, rt(root))
        self.ae(1, st(root, 1))

        for rating in (None, 0):
            root = self.get_opf('<meta name="calibre:rating" content="3"/><meta property="calibre:rating">5</meta>')
            mi = read_metadata(root)
            mi.rating = rating
            apply_metadata(root, mi, null_fields=('tags',))
            self.ae(5, rt(root))
            apply_metadata(root, mi, null_fields=('rating',))
            self.assertIsNone(rt(root))
            self.ae(7, st(root, 7))
            apply_metadata(root, mi, apply_null=True)
            self.assertIsNone(rt(root))

    # }}}

    def test_series(self) -> None:  # {{{
        def rt(root: _Element) -> tuple[str | None, float]:
            return read_series(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, val: str, i: float) -> tuple[str | None, float]:
            set_series(root, read_prefixes(root), read_refines(root), val, i)
            return rt(root)

        root = self.get_opf('''<meta name="calibre:series" content="xxx"/><meta name="calibre:series_index" content="5"/>''')
        self.ae(('xxx', 5), rt(root))
        root = self.get_opf(
            '''<meta name="calibre:series" content="xxx"/><meta name="calibre:series_index" content="5"/>'''
            '<meta property="belongs-to-collection" id="c02">yyy</meta><meta refines="#c02" property="collection-type">series</meta>'
            '<meta refines="#c02" property="group-position">2.1</meta>'
        )
        self.ae(('yyy', 2.1), rt(root))
        self.ae(('zzz', 3.3), st(root, 'zzz', 3.3))

    def test_series_collections(self) -> None:
        other = (
            '<meta property="belongs-to-collection">Book club</meta>'
            '<meta id="box" property="belongs-to-collection">Box set</meta>'
            '<meta refines="#box" property="collection-type">set</meta>'
            '<meta refines="#box" property="group-position">7</meta>'
            '<meta id="parent" refines="#box" property="belongs-to-collection">Parent series</meta>'
            '<meta refines="#parent" property="collection-type">series</meta>'
        )
        series = (
            '<meta id="s" property="belongs-to-collection">A series</meta>'
            '<meta refines="#s" property="collection-type">series</meta>'
            '<meta refines="#s" property="dcterms:identifier">urn:example:one</meta>'
            '<meta id="set" refines="#s" property="belongs-to-collection">A collection of series</meta>'
            '<meta refines="#set" property="collection-type">set</meta>'
        )
        root = self.get_opf(other + series)

        def collections() -> list[str]:
            return root.xpath('//*[@property="belongs-to-collection"]/text()')

        others = ['Book club', 'Box set', 'Parent series']
        mi = read_metadata(root)
        self.ae((mi.series, mi.series_index), ('A series', 1))
        mi.title = 'New title'
        apply_metadata(root, mi)
        self.ae(collections(), others + ['A series', 'A collection of series'])
        self.assertFalse(root.xpath('//*[@refines="#s" and @property="group-position"]'))
        for index in (2.5, 3):
            mi.series_index = index
            apply_metadata(root, mi)
            self.ae(read_metadata(root).series_index, index)
            self.ae(root.xpath('//*[@refines="#s" and @property="dcterms:identifier"]/text()'), ['urn:example:one'])
            self.ae(root.xpath('//*[@refines="#box" and @property="group-position"]/text()'), ['7'])

        mi.series = 'A Series'
        apply_metadata(root, mi)
        self.ae(collections(), others + ['A Series', 'A collection of series'])
        self.ae(root.xpath('//*[@refines="#s" and @property="dcterms:identifier"]/text()'), ['urn:example:one'])

        mi.series = 'Another series'
        apply_metadata(root, mi)
        self.ae(collections(), others + ['Another series'])
        self.assertFalse(root.xpath('//*[@refines="#s" or @refines="#set"]'))
        mi.series = None
        apply_metadata(root, mi, null_fields=('series',))
        self.ae(collections(), others)
        self.assertIsNone(read_metadata(root).series)

    def test_multiple_series(self) -> None:
        raw = (
            '<meta property="belongs-to-collection" id="id">First</meta>'
            '<meta refines="#id" property="collection-type">series</meta>'
            '<link rel="authority" id="ref" refines="#id" href="https://example.org/first"/>'
            '<meta property="display-seq" refines="#ref">1</meta>'
            '<meta property="belongs-to-collection" id="b">Second</meta>'
            '<meta refines="#b" property="collection-type">series</meta>'
            '<meta refines="#b" property="dcterms:identifier">urn:example:two</meta>'
            '<link rel="authority" refines="#b" href="https://example.org/second"/>'
        )
        for series, names in (('New', ['New', 'Second']), ('Second', ['Second']), (None, [])):
            with self.subTest(series=series):
                root = self.get_opf(raw)
                set_series(root, read_prefixes(root), read_refines(root), series, 4)
                self.ae(root.xpath('//*[@property="belongs-to-collection"]/text()'), names)
                self.ae(read_metadata(root).series, series)
                self.assertFalse(root.xpath('//*[@id="ref" or @refines="#ref"]'))
                if series:
                    self.ae(read_metadata(root).series_index, 4)
                    self.ae(root.xpath('//*[@refines="#b" and @property="dcterms:identifier"]/text()'), ['urn:example:two'])
                    self.ae(root.xpath('//*[@refines="#b"]/@href'), ['https://example.org/second'])
                else:
                    self.assertFalse(root.xpath('//*[@refines]'))

        # Updating the displayed series leaves a second one alone
        root = self.get_opf(raw)
        for index in (1, 3):
            set_series(root, read_prefixes(root), read_refines(root), 'First', index)
            self.ae(read_series(root, read_prefixes(root), read_refines(root)), ('First', index))
            self.ae(root.xpath('//*[@property="belongs-to-collection"]/text()'), ['First', 'Second'])
            self.assertTrue(root.xpath('//*[@id="ref"]'))
            self.assertFalse(root.xpath('//*[@refines="#b" and @property="group-position"]'))

    def test_series_refining_other_element(self) -> None:
        root = self.get_opf(
            '<dc:identifier id="i">calibre:1</dc:identifier>'
            '<meta id="s" refines="#i" property="belongs-to-collection">A series</meta>'
            '<meta refines="#s" property="collection-type">series</meta>'
        )
        mi = read_metadata(root)
        self.ae(mi.series, 'A series')
        # Replacing both the series and the element it refines must not fail
        mi.series, mi.application_id = 'Another series', 2
        apply_metadata(root, mi)
        mi = read_metadata(root)
        self.ae((mi.series, mi.application_id), ('Another series', '2'))
        self.ae(root.xpath('//*[@property="belongs-to-collection"]/text()'), ['Another series'])

    # }}}

    def test_user_metadata(self) -> None:  # {{{
        def rt(root: _Element, name: str) -> object:
            f = globals()['read_' + name]
            return f(root, read_prefixes(root), read_refines(root))

        def st(root: _Element, name: str, val: object) -> object:
            f = globals()['set_' + name]
            f(root, read_prefixes(root), read_refines(root), val)
            return rt(root, name)

        for name in 'link_maps user_categories'.split():
            root = self.get_opf(f'''<meta name="calibre:{name}" content='{{"1":1}}'/>''')
            self.ae({'1': 1}, rt(root, name))
            root = self.get_opf(f'''<meta name="calibre:{name}" content='{{"1":1}}'/><meta property="calibre:{name}">{{"2":2}}</meta>''')
            self.ae({'2': 2}, rt(root, name))
            self.ae({'3': 3}, st(root, name, {3: 3}))

        def ru(root: _Element) -> dict[str, dict[str, object]]:
            return read_user_metadata(root, read_prefixes(root), read_refines(root))

        def su(root: _Element, val: dict[str, dict[str, object]]) -> dict[str, dict[str, object]]:
            set_user_metadata(root, read_prefixes(root), read_refines(root), val)
            return ru(root)

        root = self.get_opf('''<meta name="calibre:user_metadata:#a" content='{"1":1}'/>''')
        self.ae({'#a': {'1': 1, 'is_multiple': {}}}, ru(root))
        root = self.get_opf(
            '''<meta name="calibre:user_metadata:#a" content='{"1":1}'/>'''
            '''<meta property="calibre:user_metadata">{"#b":{"2":2}}</meta>'''
        )
        self.ae({'#b': {'2': 2, 'is_multiple': {}}}, ru(root))
        self.ae({'#c': {'3': 3, 'is_multiple': {}, 'is_multiple2': {}}}, su(root, {'#c': {'3': 3}}))

    # }}}

    def test_against_opf2(self) -> None:  # {{{
        # opf2 {{{
        raw = '''<package xmlns="http://www.idpf.org/2007/opf" unique-identifier="uuid_id" version="2.0">
    <metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
        <dc:identifier opf:scheme="calibre" id="calibre_id">1698</dc:identifier>
        <dc:identifier opf:scheme="uuid" id="uuid_id">27106d11-0721-44bc-bcdd-2840f31aaec0</dc:identifier>
        <dc:title>DOCX Demo</dc:title>
        <dc:creator opf:file-as="Goyal, Kovid" opf:role="aut">Kovid Goyal</dc:creator>
        <dc:contributor opf:file-as="calibre" opf:role="bkp">calibre (2.57.1) [http://calibre-ebook.com]</dc:contributor>
        <dc:date>2016-02-17T10:53:08+00:00</dc:date>
        <dc:description>Demonstration of DOCX support in calibre</dc:description>
        <dc:publisher>Kovid Goyal</dc:publisher>
        <dc:identifier opf:scheme="K">xxx</dc:identifier>
        <dc:language>eng</dc:language>
        <dc:subject>calibre</dc:subject>
        <dc:subject>conversion</dc:subject>
        <dc:subject>docs</dc:subject>
        <dc:subject>ebook</dc:subject>
        <meta content="{&quot;Kovid Goyal&quot;: &quot;https://kovidgoyal.net&quot;}" name="calibre:author_link_map"/>
        <meta content="Demos" name="calibre:series"/>
        <meta content="1" name="calibre:series_index"/>
        <meta content="10" name="calibre:rating"/>
        <meta content="2015-12-11T16:28:36+00:00" name="calibre:timestamp"/>
        <meta content="DOCX Demo" name="calibre:title_sort"/>
        <meta content="{&quot;crew.crow&quot;: [], &quot;crew.moose&quot;: [], &quot;crew&quot;: []}" name="calibre:user_categories"/>
        <meta name="calibre:user_metadata:#number" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;Number&quot;,
        &quot;rec_index&quot;: 29, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 12, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;number_format&quot;: null}, &quot;search_terms&quot;:
        [&quot;#number&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;int&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;: 31, &quot;is_custom&quot;:
        true, &quot;label&quot;: &quot;number&quot;, &quot;table&quot;:
        &quot;custom_column_12&quot;, &quot;is_multiple&quot;: null,
        &quot;is_category&quot;: false}"/>
        <meta name="calibre:user_metadata:#genre" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;Genre&quot;,
        &quot;rec_index&quot;: 26, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 9, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;use_decorations&quot;: 0}, &quot;search_terms&quot;:
        [&quot;#genre&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;text&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;: &quot;Demos&quot;,
        &quot;is_custom&quot;: true, &quot;label&quot;: &quot;genre&quot;,
        &quot;table&quot;: &quot;custom_column_9&quot;,
        &quot;is_multiple&quot;: null, &quot;is_category&quot;: true}"/>
        <meta name="calibre:user_metadata:#commetns"
        content="{&quot;kind&quot;: &quot;field&quot;, &quot;column&quot;:
        &quot;value&quot;, &quot;is_csp&quot;: false, &quot;name&quot;:
        &quot;My Comments&quot;, &quot;rec_index&quot;: 23,
        &quot;#extra#&quot;: null, &quot;colnum&quot;: 13,
        &quot;is_multiple2&quot;: {}, &quot;category_sort&quot;:
        &quot;value&quot;, &quot;display&quot;: {}, &quot;search_terms&quot;:
        [&quot;#commetns&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;comments&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;:
        &quot;&lt;div&gt;&lt;b&gt;&lt;i&gt;Testing&lt;/i&gt;&lt;/b&gt; extra
        &lt;font
        color=\\&quot;#aa0000\\&quot;&gt;comments&lt;/font&gt;&lt;/div&gt;&quot;,
        &quot;is_custom&quot;: true, &quot;label&quot;: &quot;commetns&quot;,
        &quot;table&quot;: &quot;custom_column_13&quot;,
        &quot;is_multiple&quot;: null, &quot;is_category&quot;: false}"/>
        <meta name="calibre:user_metadata:#formats" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;Formats&quot;,
        &quot;rec_index&quot;: 25, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 4, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;composite_template&quot;: &quot;{formats}&quot;,
        &quot;contains_html&quot;: false, &quot;use_decorations&quot;: 0,
        &quot;composite_sort&quot;: &quot;text&quot;,
        &quot;make_category&quot;: false}, &quot;search_terms&quot;:
        [&quot;#formats&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;composite&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;: &quot;AZW3, DOCX, EPUB&quot;,
        &quot;is_custom&quot;: true, &quot;label&quot;: &quot;formats&quot;,
        &quot;table&quot;: &quot;custom_column_4&quot;,
        &quot;is_multiple&quot;: null, &quot;is_category&quot;: false}"/>
        <meta name="calibre:user_metadata:#rating" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;My Rating&quot;,
        &quot;rec_index&quot;: 30, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 1, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;: {},
        &quot;search_terms&quot;: [&quot;#rating&quot;],
        &quot;is_editable&quot;: true, &quot;datatype&quot;:
        &quot;rating&quot;, &quot;link_column&quot;: &quot;value&quot;,
        &quot;#value#&quot;: 10, &quot;is_custom&quot;: true,
        &quot;label&quot;: &quot;rating&quot;, &quot;table&quot;:
        &quot;custom_column_1&quot;, &quot;is_multiple&quot;: null,
        &quot;is_category&quot;: true}"/>
        <meta name="calibre:user_metadata:#series" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;My Series2&quot;,
        &quot;rec_index&quot;: 31, &quot;#extra#&quot;: 1.0,
        &quot;colnum&quot;: 5, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;: {},
        &quot;search_terms&quot;: [&quot;#series&quot;],
        &quot;is_editable&quot;: true, &quot;datatype&quot;:
        &quot;series&quot;, &quot;link_column&quot;: &quot;value&quot;,
        &quot;#value#&quot;: &quot;s&quot;, &quot;is_custom&quot;: true,
        &quot;label&quot;: &quot;series&quot;, &quot;table&quot;:
        &quot;custom_column_5&quot;, &quot;is_multiple&quot;: null,
        &quot;is_category&quot;: true}"/>
        <meta name="calibre:user_metadata:#tags" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;My Tags&quot;,
        &quot;rec_index&quot;: 33, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 11, &quot;is_multiple2&quot;:
        {&quot;ui_to_list&quot;: &quot;,&quot;, &quot;cache_to_list&quot;:
        &quot;|&quot;, &quot;list_to_ui&quot;: &quot;, &quot;},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;is_names&quot;: false, &quot;description&quot;: &quot;A tag like
        column for me&quot;}, &quot;search_terms&quot;: [&quot;#tags&quot;],
        &quot;is_editable&quot;: true, &quot;datatype&quot;: &quot;text&quot;,
        &quot;link_column&quot;: &quot;value&quot;, &quot;#value#&quot;:
        [&quot;t1&quot;, &quot;t2&quot;], &quot;is_custom&quot;: true,
        &quot;label&quot;: &quot;tags&quot;, &quot;table&quot;:
        &quot;custom_column_11&quot;, &quot;is_multiple&quot;: &quot;|&quot;,
        &quot;is_category&quot;: true}"/>
        <meta name="calibre:user_metadata:#yesno" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;Yes/No&quot;,
        &quot;rec_index&quot;: 34, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 7, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;: {},
        &quot;search_terms&quot;: [&quot;#yesno&quot;],
        &quot;is_editable&quot;: true, &quot;datatype&quot;: &quot;bool&quot;,
        &quot;link_column&quot;: &quot;value&quot;, &quot;#value#&quot;: false,
        &quot;is_custom&quot;: true, &quot;label&quot;: &quot;yesno&quot;,
        &quot;table&quot;: &quot;custom_column_7&quot;,
        &quot;is_multiple&quot;: null, &quot;is_category&quot;: false}"/>
        <meta name="calibre:user_metadata:#myenum" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;My Enum&quot;,
        &quot;rec_index&quot;: 28, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 6, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;enum_colors&quot;: [], &quot;enum_values&quot;:
        [&quot;One&quot;, &quot;Two&quot;, &quot;Three&quot;],
        &quot;use_decorations&quot;: 0}, &quot;search_terms&quot;:
        [&quot;#myenum&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;enumeration&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;: &quot;Two&quot;,
        &quot;is_custom&quot;: true, &quot;label&quot;: &quot;myenum&quot;,
        &quot;table&quot;: &quot;custom_column_6&quot;,
        &quot;is_multiple&quot;: null, &quot;is_category&quot;: true}"/>
        <meta name="calibre:user_metadata:#isbn" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;ISBN&quot;,
        &quot;rec_index&quot;: 27, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 3, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;composite_template&quot;:
        &quot;{identifiers:select(isbn)}&quot;, &quot;contains_html&quot;:
        false, &quot;use_decorations&quot;: 0, &quot;composite_sort&quot;:
        &quot;text&quot;, &quot;make_category&quot;: false},
        &quot;search_terms&quot;: [&quot;#isbn&quot;], &quot;is_editable&quot;:
        true, &quot;datatype&quot;: &quot;composite&quot;,
        &quot;link_column&quot;: &quot;value&quot;, &quot;#value#&quot;:
        &quot;&quot;, &quot;is_custom&quot;: true, &quot;label&quot;:
        &quot;isbn&quot;, &quot;table&quot;: &quot;custom_column_3&quot;,
        &quot;is_multiple&quot;: null, &quot;is_category&quot;: false}"/>
        <meta name="calibre:user_metadata:#authors" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;My Authors&quot;,
        &quot;rec_index&quot;: 22, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 10, &quot;is_multiple2&quot;:
        {&quot;ui_to_list&quot;: &quot;&amp;&quot;, &quot;cache_to_list&quot;:
        &quot;|&quot;, &quot;list_to_ui&quot;: &quot; &amp; &quot;},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;is_names&quot;: true}, &quot;search_terms&quot;:
        [&quot;#authors&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;text&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;: [&quot;calibre, Kovid
        Goyal&quot;], &quot;is_custom&quot;: true, &quot;label&quot;:
        &quot;authors&quot;, &quot;table&quot;: &quot;custom_column_10&quot;,
        &quot;is_multiple&quot;: &quot;|&quot;, &quot;is_category&quot;:
        true}"/>
        <meta name="calibre:user_metadata:#date" content="{&quot;kind&quot;:
        &quot;field&quot;, &quot;column&quot;: &quot;value&quot;,
        &quot;is_csp&quot;: false, &quot;name&quot;: &quot;My Date&quot;,
        &quot;rec_index&quot;: 24, &quot;#extra#&quot;: null,
        &quot;colnum&quot;: 2, &quot;is_multiple2&quot;: {},
        &quot;category_sort&quot;: &quot;value&quot;, &quot;display&quot;:
        {&quot;date_format&quot;: &quot;dd-MM-yyyy&quot;,
        &quot;description&quot;: &quot;&quot;}, &quot;search_terms&quot;:
        [&quot;#date&quot;], &quot;is_editable&quot;: true,
        &quot;datatype&quot;: &quot;datetime&quot;, &quot;link_column&quot;:
        &quot;value&quot;, &quot;#value#&quot;: {&quot;__value__&quot;:
        &quot;2016-02-17T10:54:15+00:00&quot;, &quot;__class__&quot;:
        &quot;datetime.datetime&quot;}, &quot;is_custom&quot;: true,
        &quot;label&quot;: &quot;date&quot;, &quot;table&quot;:
        &quot;custom_column_2&quot;, &quot;is_multiple&quot;: null,
        &quot;is_category&quot;: false}"/>
    </metadata><manifest><item href="start.html" media-type="text/html" id="m1"/></manifest><spine><itemref idref="m1"/></spine>
</package>'''  # }}}

        def compare_metadata(mi2: Metadata, mi3: Metadata) -> None:
            self.ae(mi2.get_all_user_metadata(False), mi3.get_all_user_metadata(False))
            for field in ALL_METADATA_FIELDS:
                if field not in 'manifest spine':
                    v2, v3 = getattr(mi2, field, None), getattr(mi3, field, None)
                    self.ae(v2, v3, f'{field}: {v2!r} != {v3!r}')

        mi2 = OPF(BytesIO(raw.encode('utf-8'))).to_book_metadata()
        root = safe_xml_fromstring(raw)
        root.set('version', '3.0')
        mi3, _, raster_cover, first_spine_item = read_metadata(root, return_extra_data=True)
        self.assertIsNone(raster_cover)
        self.ae('start.html', first_spine_item)
        compare_metadata(mi2, mi3)
        apply_metadata(root, mi3, force_identifiers=True)
        nmi = read_metadata(root)
        compare_metadata(mi3, nmi)
        mi3.tags = []
        mi3.set('#tags', [])
        mi3.set('#number', 0)
        mi3.set('#commetns', '')
        apply_metadata(root, mi3, update_timestamp=True)
        self.assertFalse(root.xpath('//*/@name'))
        nmi = read_metadata(root)
        self.assertEqual(mi2.tags, nmi.tags)
        self.assertEqual(mi2.get('#tags'), nmi.get('#tags'))
        self.assertEqual(mi2.get('#commetns'), nmi.get('#commetns'))
        self.assertEqual(0, nmi.get('#number'))
        # Only the null fields in null_fields are removed
        self.assertTrue(mi2.get('#tags'))
        apply_metadata(root, mi3, null_fields=('tags',))
        nmi = read_metadata(root)
        self.assertFalse(nmi.tags)
        self.assertEqual(mi2.get('#tags'), nmi.get('#tags'))
        apply_metadata(root, mi3, apply_null=True)
        nmi = read_metadata(root)
        self.assertFalse(nmi.tags)
        self.assertFalse(nmi.get('#tags'))
        self.assertFalse(nmi.get('#commetns'))
        self.assertIsNone(apply_metadata(root, mi3, cover_data=b'x', cover_prefix='xxx', add_missing_cover=False))
        self.ae('xxx/cover.jpg', apply_metadata(root, mi3, cover_data=b'x', cover_prefix='xxx'))

    # }}}

    def test_upgrade_metadata(self) -> None:  # {{{
        from calibre.ebooks.metadata.opf_2_to_3 import upgrade_metadata

        root = self.get_opf(
            '<dc:title xml:lang="ja" dir="ltr">T</dc:title><dc:creator xml:lang="en" opf:role="aut">A</dc:creator>'
            '<dc:source xml:lang="fr">S</dc:source><dc:publisher xml:lang="en_US" dir="up">P</dc:publisher>'
            '<dc:rights xml:lang="" dir="auto">R</dc:rights><dc:date xml:lang="en" opf:event="publication">2020-01-01</dc:date>'
            '<dc:identifier xml:lang="en" opf:scheme="isbn">1234</dc:identifier><dc:language xml:lang="en">en</dc:language>'
        )
        upgrade_metadata(root)
        attrs = {x.tag.rpartition('}')[2]: dict(x.attrib) for x in XPath('//opf:metadata/dc:*')(root)}
        lang = '{http://www.w3.org/XML/1998/namespace}lang'
        self.ae({lang: 'ja', 'dir': 'ltr', 'id': attrs['title']['id']}, attrs['title'])
        self.ae({lang: 'en', 'id': attrs['creator']['id']}, attrs['creator'])
        self.ae({lang: 'fr'}, attrs['source'])
        self.ae({}, attrs['publisher'])
        self.ae({lang: '', 'dir': 'auto'}, attrs['rights'])
        self.ae({}, attrs['date'])
        self.ae({}, attrs['identifier'])
        self.ae({}, attrs['language'])

    # }}}


# Run tests {{{


def suite() -> unittest.TestSuite:
    return unittest.TestLoader().loadTestsFromTestCase(TestOPF3)


class TestRunner(unittest.main):
    def createTests(self) -> None:
        self.test = suite()


def run(verbosity: int = 4) -> None:
    TestRunner(verbosity=verbosity, exit=False)


if __name__ == '__main__':
    run(verbosity=4)
# }}}
