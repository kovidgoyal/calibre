#!/usr/bin/env python
#
# Copyright (C) 2006 Søren Roug, European Environment Agency
#
# This is free software.  You may redistribute it under the terms
# of the Apache license and the GNU General Public License Version
# 2 or at your option any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public
# License along with this program; if not, write to the Free Software
# Foundation, Inc., 51 Franklin Street, Fifth Floor, Boston, MA  02110-1301  USA
#
# Contributor(s):
#

import io
import json
import os
import re
from typing import IO, TYPE_CHECKING, cast

from lxml import etree
from lxml.etree import tostring
from odf.draw import Frame as odFrame
from odf.draw import Image as odImage
from odf.namespaces import DCNS, MANIFESTNS, METANS, OFFICENS
from odf.opendocument import load as odLoad

from calibre.ebooks.metadata import MetaInformation, authors_to_string, check_isbn, null_remover, string_to_authors
from calibre.utils.date import isoformat, parse_date
from calibre.utils.imghdr import identify
from calibre.utils.localization import canonicalize_lang, lang_as_iso639_1
from calibre.utils.xml_parse import safe_xml_fromstring
from calibre.utils.zipfile import ZipFile, safe_replace
from polyglot.builtins import as_unicode

if TYPE_CHECKING:
    import unittest
    from collections.abc import Collection, Hashable, Iterable, Iterator
    from datetime import date

    from lxml.etree import _Element

    from calibre.ebooks.metadata.book.base import Metadata

fields = {
    'title': (DCNS, 'title'),
    'description': (DCNS, 'description'),
    'subject': (DCNS, 'subject'),
    'creator': (DCNS, 'creator'),
    'date': (DCNS, 'date'),
    'language': (DCNS, 'language'),
    'generator': (METANS, 'generator'),
    'initial-creator': (METANS, 'initial-creator'),
    'keyword': (METANS, 'keyword'),
    'keywords': (METANS, 'keywords'),
    'editing-duration': (METANS, 'editing-duration'),
    'editing-cycles': (METANS, 'editing-cycles'),
    'printed-by': (METANS, 'printed-by'),
    'print-date': (METANS, 'print-date'),
    'creation-date': (METANS, 'creation-date'),
    'user-defined': (METANS, 'user-defined'),
    # 'template':         (METANS, 'template'),
}


def uniq[T: Hashable](vals: Iterable[T] | None) -> list[T]:
    """Remove all duplicates from vals, while preserving order."""
    vals = vals or ()
    seen = set()
    seen_add = seen.add
    return [x for x in vals if x not in seen and not seen_add(x)]  # ty: ignore[redundant-condition]


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    whitespace = re.compile(r'\s+')

    def normalize(s: str) -> str:
        return whitespace.sub(' ', s).strip()

    with ZipFile(stream) as zf:
        try:
            meta = zf.read('meta.xml')
        except KeyError:
            # meta.xml is optional in ODF, read the cover from files that have none
            meta = empty_meta()
        root = safe_xml_fromstring(meta)

        def find(field: str) -> str | None:
            ns, tag = fields[field]
            ans = root.xpath(f'//ns0:{tag}', namespaces={'ns0': ns})
            if ans:
                return normalize(tostring(ans[0], method='text', encoding='unicode', with_tail=False)).strip()

        def find_all(field: str) -> Iterator[str]:
            ns, tag = fields[field]
            for x in root.xpath(f'//ns0:{tag}', namespaces={'ns0': ns}):
                yield normalize(tostring(x, method='text', encoding='unicode', with_tail=False)).strip()

        mi = MetaInformation(None, [])
        title = find('title')
        if title:
            mi.title = title
        creator = find('initial-creator') or find('creator')
        if creator:
            mi.authors = string_to_authors(creator)
        desc = find('description')
        if desc:
            mi.comments = desc
        lang = find('language')
        if lang and (clang := canonicalize_lang(lang)):
            mi.languages = [clang]
        keywords = []
        for q in ('keyword', 'keywords'):
            for kw in find_all(q):
                keywords += [x.strip() for x in kw.split(',') if x.strip()]
        mi.tags = uniq(keywords)
        data = {}
        for tag in root.xpath('//ns0:user-defined', namespaces={'ns0': fields['user-defined'][0]}):
            name = (tag.get(f'{{{METANS}}}name') or '').lower()
            vtype = tag.get(f'{{{METANS}}}value-type') or 'string'
            val = tag.text
            if name and val:
                # The other fields are used as text, whatever their declared type
                if vtype == 'boolean' and name in ('opf.metadata', 'opf.nocover'):
                    val = val == 'true'
                data[name] = val
        opfmeta = False  # we need this later for the cover
        opfnocover = False
        if data.get('opf.metadata'):
            # custom metadata contains OPF information
            opfmeta = True
            if data.get('opf.titlesort'):
                mi.title_sort = data['opf.titlesort']
            if data.get('opf.authors'):
                mi.authors = string_to_authors(data['opf.authors'])
            if data.get('opf.authorsort'):
                mi.author_sort = data['opf.authorsort']
            if data.get('opf.isbn'):
                isbn = check_isbn(data['opf.isbn'])
                if isbn is not None:
                    mi.isbn = isbn
            if data.get('opf.publisher'):
                mi.publisher = data['opf.publisher']
            if data.get('opf.pubdate'):
                try:
                    mi.pubdate = parse_date(data['opf.pubdate'], assume_utc=True)
                except ValueError, OverflowError:
                    pass
            if data.get('opf.identifiers'):
                try:
                    mi.identifiers = json.loads(data['opf.identifiers'])
                except Exception:
                    pass
            if data.get('opf.rating'):
                try:
                    mi.rating = max(0, min(float(data['opf.rating']), 10))
                except Exception:
                    pass
            if data.get('opf.series'):
                mi.series = data['opf.series']
                if data.get('opf.seriesindex'):
                    try:
                        mi.series_index = float(data['opf.seriesindex'])
                    except Exception:
                        mi.series_index = 1.0
            if data.get('opf.language'):
                cl = canonicalize_lang(data['opf.language'])
                if cl:
                    mi.languages = [cl]
            opfnocover = data.get('opf.nocover', False)
        if not opfnocover:
            try:
                read_cover(stream, zf, mi, opfmeta, extract_cover)
            except Exception:
                pass  # Do not let an error reading the cover prevent reading other data

    return mi


def empty_meta(version: str | None = None) -> bytes:
    nsmap = {'office': OFFICENS, 'meta': METANS, 'dc': DCNS}
    root = etree.Element(f'{{{OFFICENS}}}document-meta', nsmap=nsmap)
    if version:
        root.set(f'{{{OFFICENS}}}version', version)
    root.append(root.makeelement(f'{{{OFFICENS}}}meta'))
    return tostring(root, encoding='utf-8', xml_declaration=True)


def add_meta_to_manifest(raw: bytes) -> tuple[bytes | None, str | None]:
    """
    Return the manifest with an entry for meta.xml, or None if it already has
    one, and the ODF version of the document.
    """
    root = safe_xml_fromstring(raw)
    version = root.get(f'{{{MANIFESTNS}}}version')
    entries = root.findall(f'{{{MANIFESTNS}}}file-entry')
    if any(x.get(f'{{{MANIFESTNS}}}full-path') == 'meta.xml' for x in entries):
        return None, version
    entry = root.makeelement(f'{{{MANIFESTNS}}}file-entry')
    entry.set(f'{{{MANIFESTNS}}}full-path', 'meta.xml')
    entry.set(f'{{{MANIFESTNS}}}media-type', 'text/xml')
    root.append(entry)
    # Keep the DOCTYPE written by ODF 1.0/1.1 producers, lxml would drop it.
    # A DOCTYPE with an internal subset is dropped rather than truncated.
    m = re.search(rb'<!DOCTYPE[^>\[]*>', raw)
    doctype = m.group().decode('utf-8') if m else None
    return tostring(root, encoding='utf-8', xml_declaration=True, doctype=doctype), version


def set_metadata(stream: IO[bytes], mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> None:
    replacements: dict[str, io.BytesIO] = {}
    with ZipFile(stream) as zf:
        names = frozenset(zf.namelist())
        if 'meta.xml' in names:
            raw = zf.read('meta.xml')
        else:
            # meta.xml is optional in ODF and some producers omit it
            version = None
            if 'META-INF/manifest.xml' in names:
                manifest, version = add_meta_to_manifest(zf.read('META-INF/manifest.xml'))
                if manifest is not None:
                    replacements['META-INF/manifest.xml'] = io.BytesIO(manifest)
            raw = empty_meta(version)
        raw = _set_metadata(raw, mi, apply_null, null_fields)

    stream.seek(os.SEEK_SET)
    safe_replace(stream, 'meta.xml', io.BytesIO(raw), extra_replacements=replacements, add_missing=True)


def _set_metadata(raw: bytes, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> bytes:
    remove_null = null_remover(apply_null, null_fields)
    root = safe_xml_fromstring(raw)
    namespaces = {'office': OFFICENS, 'meta': METANS, 'dc': DCNS}
    nsrmap = {v: k for k, v in namespaces.items()}

    def xpath(expr: str, parent: _Element = root) -> list[_Element]:
        return parent.xpath(expr, namespaces=namespaces)

    def remove(*tag_names: str) -> None:
        for tag_name in tag_names:
            ns = fields[tag_name][0]
            tag_name = f'{nsrmap[ns]}:{tag_name}'
            for x in xpath('descendant::' + tag_name, meta):
                p = x.getparent()
                assert p is not None  # x is a descendant of meta
                p.remove(x)

    def add(tag: str, val: str | None = None) -> _Element:
        ans = meta.makeelement('{{{}}}{}'.format(*fields[tag]))
        ans.text = val
        meta.append(ans)
        return ans

    def remove_user_metadata(*names: str) -> None:
        for x in xpath('//meta:user-defined'):
            q = (x.get(f'{{{METANS}}}name') or '').lower()
            if q in names:
                p = x.getparent()
                assert p is not None  # user-defined is never the root element
                p.remove(x)

    def add_um(name: str, val: str, vtype: str = 'string') -> None:
        ans = add('user-defined', val)
        ans.set(f'{{{METANS}}}value-type', vtype)
        ans.set(f'{{{METANS}}}name', name)

    def add_user_metadata(name: str, val: str | date) -> None:
        if not hasattr(add_user_metadata, 'sentinel_added'):
            setattr(add_user_metadata, 'sentinel_added', True)
            remove_user_metadata('opf.metadata')
            add_um('opf.metadata', 'true', 'boolean')
        val_type = 'string'
        if hasattr(val, 'strftime'):
            val = isoformat(cast('date', val), as_utc=True).split('T')[0]  # hasattr(strftime) means val is a date
            val_type = 'date'
        add_um(name, val, val_type)

    metas = xpath('//office:meta')
    if metas:
        meta = metas[0]
    else:
        meta = root.makeelement(f'{{{OFFICENS}}}meta')
        root.append(meta)

    if not mi.is_null('title'):
        remove('title')
        add('title', mi.title)
        if not mi.is_null('title_sort'):
            remove_user_metadata('opf.titlesort')
            assert mi.title_sort is not None  # not null, checked above
            add_user_metadata('opf.titlesort', mi.title_sort)
    if not mi.is_null('authors'):
        remove('initial-creator', 'creator')
        val = authors_to_string(mi.authors)
        add('initial-creator', val), add('creator', val)
        remove_user_metadata('opf.authors')
        add_user_metadata('opf.authors', val)
        if not mi.is_null('author_sort'):
            remove_user_metadata('opf.authorsort')
            add_user_metadata('opf.authorsort', mi.author_sort)
    # Fields that are null in mi are removed with apply_null or if they are
    # in null_fields, instead of keeping the values in the file
    if not mi.is_null('comments'):
        remove('description')
        add('description', mi.comments)
    elif remove_null('comments'):
        remove('description')
    if not mi.is_null('tags'):
        # Tags are also read from the non-standard keywords element
        remove('keyword', 'keywords')
        add('keyword', ', '.join(mi.tags))
    elif remove_null('tags'):
        remove('keyword', 'keywords')
    # A language of und is null, as in OPF.smart_update()
    lang = None if mi.is_null('language') else canonicalize_lang(mi.language)
    if lang or remove_null('languages'):
        # The language is read from opf.language in preference to dc:language
        remove('language')
        remove_user_metadata('opf.language')
        if lang:
            add('language', lang_as_iso639_1(lang) or lang)
    if not mi.is_null('pubdate'):
        remove_user_metadata('opf.pubdate')
        assert mi.pubdate is not None  # not null, checked above
        add_user_metadata('opf.pubdate', mi.pubdate)
    elif remove_null('pubdate'):
        remove_user_metadata('opf.pubdate')
    if not mi.is_null('publisher'):
        remove_user_metadata('opf.publisher')
        assert mi.publisher is not None  # not null, checked above
        add_user_metadata('opf.publisher', mi.publisher)
    elif remove_null('publisher'):
        remove_user_metadata('opf.publisher')
    if not mi.is_null('series'):
        remove_user_metadata('opf.series', 'opf.seriesindex')
        assert mi.series is not None  # not null, checked above
        add_user_metadata('opf.series', mi.series)
        add_user_metadata('opf.seriesindex', f'{mi.series_index}')
    elif remove_null('series'):
        remove_user_metadata('opf.series', 'opf.seriesindex')
    if not mi.is_null('identifiers'):
        remove_user_metadata('opf.identifiers')
        add_user_metadata('opf.identifiers', as_unicode(json.dumps(mi.identifiers)))
    elif remove_null('identifiers'):
        # The ISBN is also read from opf.isbn
        remove_user_metadata('opf.identifiers', 'opf.isbn')
    if not mi.is_null('rating'):
        remove_user_metadata('opf.rating')
        add_user_metadata('opf.rating', f'{mi.rating:.2g}')
    elif remove_null('rating'):
        remove_user_metadata('opf.rating')

    return tostring(root, encoding='utf-8', pretty_print=True)


def read_cover(stream: IO[bytes], zin: ZipFile, mi: Metadata, opfmeta: bool, extract_cover: bool) -> None:
    # search for an draw:image in a draw:frame with the name 'opf.cover'
    # if opf.metadata prop is false, just use the first image that
    # has a proper size (borrowed from docx)
    otext = odLoad(stream)
    cover_href = None
    cover_data = None
    cover_frame = None
    imgnum = 0
    for frm in otext.topnode.getElementsByType(odFrame):
        img = frm.getElementsByType(odImage)
        if len(img) == 0:
            continue
        i_href = img[0].getAttribute('href')
        try:
            raw = zin.read(i_href)
        except KeyError:
            continue
        try:
            fmt, width, height = identify(raw)
        except Exception:
            continue
        imgnum += 1
        if opfmeta and frm.getAttribute('name').lower() == 'opf.cover':
            cover_href = i_href
            cover_data = (fmt, raw)
            cover_frame = frm.getAttribute('name')  # could have upper case
            break
        if cover_href is None and imgnum == 1 and 0.8 <= height / width <= 1.8 and height * width >= 12000:
            # Pick the first image as the cover if it is of a suitable size
            cover_href = i_href
            cover_data = (fmt, raw)
            if not opfmeta:
                break

    if cover_href is not None:
        mi.cover = cover_href
        mi.odf_cover_frame = cover_frame
        if extract_cover:
            if not cover_data:
                raw = zin.read(cover_href)
                try:
                    fmt = identify(raw)[0]
                except Exception:
                    pass
                else:
                    cover_data = (fmt, raw)
            mi.set('cover_data', cover_data)  # None is converted to the null value


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata
    from calibre.utils.localization import _
    from calibre.utils.zipfile import ZIP_STORED

    manifest = (
        '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.3">'
        '<manifest:file-entry manifest:full-path="/" manifest:version="1.3" manifest:media-type="application/vnd.oasis.opendocument.text"/>'
        '<manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
        '{}</manifest:manifest>'
    )
    meta_entry = '<manifest:file-entry manifest:full-path="meta.xml" manifest:media-type="text/xml"/>'
    content = (
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
        ' xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.3">'
        '<office:body><office:text><text:p>x</text:p></office:text></office:body></office:document-content>'
    )
    meta_tmpl = (
        '<office:document-meta xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"'
        ' xmlns:meta="urn:oasis:names:tc:opendocument:xmlns:meta:1.0" xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' office:version="1.3">{}</office:document-meta>'
    )

    doctype = '<!DOCTYPE manifest:manifest PUBLIC "-//OpenOffice.org//DTD Manifest 1.0//EN" "Manifest.dtd">'

    def make_odt(meta: str | None = None, manifest_entries: str = '', manifest_prolog: str = '') -> io.BytesIO:
        stream = io.BytesIO()
        with ZipFile(stream, 'w') as zf:
            zf.writestr('mimetype', 'application/vnd.oasis.opendocument.text', compression=ZIP_STORED)
            zf.writestr('META-INF/manifest.xml', manifest_prolog + manifest.format(manifest_entries))
            zf.writestr('content.xml', content)
            if meta is not None:
                zf.writestr('meta.xml', meta)
        stream.seek(0)
        return stream

    class TestODTMetadata(unittest.TestCase):
        def check(self, stream: io.BytesIO) -> None:
            mi = Metadata('New title', ['Some Author'])
            mi.comments = 'Some description'
            mi.tags = ['One', 'Two words']
            mi.publisher = 'Some publisher'
            set_metadata(stream, mi)
            stream.seek(0)
            rmi = get_metadata(stream, extract_cover=False)
            self.assertEqual(rmi.title, 'New title')
            self.assertEqual(rmi.authors, ['Some Author'])
            self.assertEqual(rmi.comments, 'Some description')
            self.assertEqual(rmi.tags, ['One', 'Two words'])
            self.assertEqual(rmi.publisher, 'Some publisher')
            stream.seek(0)
            with ZipFile(stream) as zf:
                self.assertIsNone(zf.testzip())
                mf = zf.read('META-INF/manifest.xml').decode()
                meta = safe_xml_fromstring(zf.read('meta.xml'))
            self.assertEqual(mf.count('full-path="meta.xml"'), 1)
            self.assertEqual(meta.get(f'{{{OFFICENS}}}version'), '1.3')
            self.assertEqual(len(meta.findall(f'{{{OFFICENS}}}meta')), 1)

        def test_meta_present(self) -> None:
            self.check(make_odt(meta_tmpl.format('<office:meta><dc:title>Old</dc:title></office:meta>'), meta_entry))

        def test_meta_missing(self) -> None:
            stream = make_odt()
            mi = get_metadata(stream, extract_cover=False)
            self.assertEqual(mi.title, _('Unknown'))
            stream.seek(0)
            self.check(stream)
            # Writing again must not add a duplicate manifest entry
            stream.seek(0)
            self.check(stream)

        def test_meta_missing_manifest_doctype(self) -> None:
            stream = make_odt(manifest_prolog=doctype)
            self.check(stream)
            stream.seek(0)
            with ZipFile(stream) as zf:
                self.assertIn(doctype, zf.read('META-INF/manifest.xml').decode())

        def roundtrip(self, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> Metadata:
            user_metadata = {
                'metadata': ('true', 'boolean'),
                'language': ('fr', 'string'),
                'publisher': ('Old publisher', 'string'),
                'pubdate': ('2001-06-02', 'date'),
                'series': ('Old series', 'string'),
                'seriesindex': ('2', 'string'),
                'isbn': ('9780261102217', 'string'),
                'rating': ('8', 'string'),
            }
            meta = meta_tmpl.format(
                '<office:meta><dc:title>Old</dc:title><dc:description>Old comments</dc:description>'
                '<meta:keyword>Alpha, Beta</meta:keyword><meta:keywords>Gamma</meta:keywords><dc:language>fr</dc:language>'
                + ''.join(f'<meta:user-defined meta:name="opf.{k}" meta:value-type="{t}">{v}</meta:user-defined>' for k, (v, t) in user_metadata.items())
                + '</office:meta>'
            )
            stream = make_odt(meta, meta_entry)
            set_metadata(stream, mi, apply_null=apply_null, null_fields=null_fields)
            stream.seek(0)
            return get_metadata(stream, extract_cover=False)

        def test_odt_title_escaping(self) -> None:
            from tempfile import TemporaryDirectory
            from xml.sax.saxutils import escape

            from calibre.ebooks.odt.input import Extract
            from calibre.utils.logging import DevNull

            for title in ('War & Peace', 'C++ <Templates>', 'Literal &amp; text'):
                with self.subTest(title=title), TemporaryDirectory() as tdir:
                    meta = meta_tmpl.format(f'<office:meta><dc:title>{escape(title)}</dc:title></office:meta>')
                    Extract()(make_odt(meta, meta_entry), tdir, DevNull())
                    with open(os.path.join(tdir, 'index.xhtml'), 'rb') as f:
                        root = safe_xml_fromstring(f.read(), recover=False)
                    self.assertEqual(root.findtext('.//{*}title'), title)

        def test_odt_invalid_publication_date(self) -> None:
            for kind, value in (('string', 'Not set'), ('date', '0000-00-00'), ('string', '9999999999999999999'), ('boolean', 'true')):
                with self.subTest(value=value):
                    meta = meta_tmpl.format(
                        '<office:meta><dc:title>A river at dusk</dc:title><meta:initial-creator>Mina Lake</meta:initial-creator>'
                        '<meta:user-defined meta:name="opf.metadata" meta:value-type="boolean">true</meta:user-defined>'
                        f'<meta:user-defined meta:name="opf.pubdate" meta:value-type="{kind}">{value}</meta:user-defined>'
                        '<meta:user-defined meta:name="opf.series" meta:value-type="string">Rivers</meta:user-defined></office:meta>'
                    )
                    mi = get_metadata(make_odt(meta, meta_entry), extract_cover=False)
                    self.assertIsNone(mi.pubdate)
                    self.assertEqual((mi.title, mi.authors, mi.series), ('A river at dusk', ['Mina Lake'], 'Rivers'))

        def test_odt_boolean_custom_properties(self) -> None:
            names = ('authors', 'isbn', 'language', 'rating', 'identifiers')
            props = ''.join(f'<meta:user-defined meta:name="opf.{x}" meta:value-type="boolean">true</meta:user-defined>' for x in ('metadata', *names))
            meta = meta_tmpl.format(f'<office:meta><dc:title>A river at dusk</dc:title>{props}</office:meta>')
            mi = get_metadata(make_odt(meta, meta_entry), extract_cover=False)
            self.assertEqual(mi.title, 'A river at dusk')

        def test_odt_metadata_clear(self) -> None:
            mi = Metadata('New title', ['Some Author'])
            # Null fields keep the values in the file without apply_null
            o = self.roundtrip(mi)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, ['Alpha', 'Beta', 'Gamma'])
            self.assertEqual(o.comments, 'Old comments')
            self.assertEqual(o.languages, ['fra'])
            self.assertEqual(o.publisher, 'Old publisher')
            self.assertEqual(o.pubdate.year if o.pubdate else None, 2001)
            self.assertEqual((o.series, o.series_index), ('Old series', 2))
            self.assertEqual(o.isbn, '9780261102217')
            self.assertEqual(o.rating, 8)
            # and are removed with apply_null
            o = self.roundtrip(mi, apply_null=True)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, [])
            self.assertIsNone(o.comments)
            self.assertEqual(o.languages, [])
            self.assertIsNone(o.publisher)
            self.assertIsNone(o.pubdate)
            self.assertIsNone(o.series)
            self.assertIsNone(o.isbn)
            self.assertIsNone(o.rating)

        def test_odt_metadata_clear_fields(self) -> None:
            # Only the null fields in null_fields are removed
            o = self.roundtrip(Metadata('New title', ['Some Author']), null_fields=('tags', 'publisher', 'identifiers'))
            self.assertEqual((o.tags, o.publisher, o.isbn), ([], None, None))
            self.assertEqual((o.comments, o.series, o.rating, o.languages), ('Old comments', 'Old series', 8, ['fra']))

        def test_odt_metadata_replaces_alternate_fields(self) -> None:
            # Tags are also read from keywords and the language from
            # opf.language, the old values must not come back from them
            mi = Metadata('New title', ['Some Author'])
            mi.tags, mi.languages = ['Delta'], ['deu']
            o = self.roundtrip(mi)
            self.assertEqual(o.tags, ['Delta'])
            self.assertEqual(o.languages, ['deu'])
            # Languages without a two letter code are written as well
            mi.languages = ['haw']
            self.assertEqual(self.roundtrip(mi).languages, ['haw'])
            # und is null
            mi.languages = ['und']
            self.assertEqual(self.roundtrip(mi).languages, ['fra'])
            self.assertEqual(self.roundtrip(mi, apply_null=True).languages, [])

        def test_meta_without_office_meta(self) -> None:
            self.check(make_odt(meta_tmpl.format(''), meta_entry))

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestODTMetadata)
