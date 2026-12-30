# License: GPLv3 Copyright: 2011, John Schember <john@nachtimwald.com>

"""
Read meta information from extZ (TXTZ, HTMLZ...) files.
"""

import io
import os
from typing import IO, TYPE_CHECKING

from calibre.ebooks.metadata import MetaInformation
from calibre.ebooks.metadata.opf2 import OPF
from calibre.ptempfile import PersistentTemporaryFile
from calibre.utils.localization import _
from calibre.utils.zipfile import ZipFile, safe_replace

if TYPE_CHECKING:
    import unittest
    from collections.abc import Collection

    from calibre.ebooks.metadata.book.base import Metadata


def get_metadata(stream: IO[bytes], extract_cover: bool = True) -> Metadata:
    """
    Return metadata as a L{MetaInfo} object
    """
    mi = MetaInformation(_('Unknown'), [_('Unknown')])
    stream.seek(0)
    try:
        with ZipFile(stream) as zf:
            opf_name = get_first_opf_name(zf)
            with zf.open(opf_name) as opf_stream:
                opf = OPF(opf_stream)
            mi = opf.to_book_metadata()
            if extract_cover:
                cover_href = opf.raster_cover
                if not cover_href:
                    gc = opf.guide_raster_cover
                    if gc is not None:
                        cover_href = gc.get('href')
                if not cover_href:
                    for meta in opf.metadata.xpath('//*[local-name()="meta" and @name="cover"]'):
                        val = meta.get('content')
                        if val.rpartition('.')[2].lower() in {'jpeg', 'jpg', 'png'}:
                            cover_href = val
                            break
                    else:
                        for val in opf.guide_cover_path(opf.root):  # this is needed because the cover is not in the manifest
                            if val.rpartition('.')[2].lower() in {'jpeg', 'jpg', 'png'}:
                                cover_href = val
                                break
                        else:
                            # txtz files use a special element for cover
                            for cpath in opf.root.xpath('//cover-relpath-from-base'):
                                if cpath.text:
                                    cover_href = cpath.text
                                    break
                if cover_href:
                    try:
                        mi.cover_data = (os.path.splitext(cover_href)[1], zf.read(cover_href))
                    except Exception:
                        pass
    except Exception:
        return mi
    return mi


def set_metadata(stream: IO[bytes], mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = (), force_identifiers: bool = False) -> None:
    replacements = {}

    # Get the OPF in the archive.
    with ZipFile(stream) as zf:
        opf_path = get_first_opf_name(zf)
        opf_stream = io.BytesIO(zf.read(opf_path))
    opf = OPF(opf_stream)

    # Cover.
    new_cdata = None
    try:
        new_cdata = mi.cover_data[1]
        if not new_cdata:
            raise Exception('no cover')
    except Exception:
        try:
            assert mi.cover is not None  # failures are ignored below
            with open(mi.cover, 'rb') as f:
                new_cdata = f.read()
        except Exception:
            pass
    if new_cdata:
        cpath = opf.raster_cover
        if not cpath:
            cpath = 'cover.jpg'
        new_cover = _write_new_cover(new_cdata, cpath)
        replacements[cpath] = open(new_cover.name, 'rb')  # ruff: ignore[open-file-without-context-manager]
        mi.cover = cpath

    # Update the metadata.
    opf.smart_update(mi, replace_metadata=True, apply_null=apply_null, null_fields=null_fields)
    # smart_update() only updates the ISBN
    if apply_null or force_identifiers:
        opf.set_identifiers(mi.get_identifiers())
    else:
        opf.set_identifiers(opf.get_identifiers() | mi.get_identifiers())
    newopf = io.BytesIO(opf.render())
    safe_replace(stream, opf_path, newopf, extra_replacements=replacements, add_missing=True)

    # Cleanup temporary files.
    try:
        if cpath is not None:
            replacements[cpath].close()
            os.remove(replacements[cpath].name)
    except Exception:
        pass


def get_first_opf_name(zf: ZipFile) -> str:
    names = zf.namelist()
    opfs = []
    for n in names:
        if n.lower().endswith('.opf') and '/' not in n:
            opfs.append(n)
    if not opfs:
        raise Exception('No OPF found')
    # Prefer the files we already recognized when there is more than one.
    opfs.sort(key=lambda name: (not name.endswith('.opf'), name))
    return opfs[0]


def _write_new_cover(new_cdata: bytes, cpath: str) -> PersistentTemporaryFile:
    from calibre.utils.img import save_cover_data_to

    new_cover = PersistentTemporaryFile(suffix=os.path.splitext(cpath)[1])
    new_cover.close()
    save_cover_data_to(new_cdata, new_cover.name)
    return new_cover


def find_tests() -> unittest.TestSuite:
    import unittest

    from calibre.ebooks.metadata.book.base import Metadata

    opf = '''<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="2.0" unique-identifier="uid">
<metadata xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">
<dc:title>Old title</dc:title><dc:creator opf:role="aut">A B</dc:creator>
<dc:subject>Alpha</dc:subject><dc:subject>Beta</dc:subject><dc:publisher>Old publisher</dc:publisher>
<dc:description>Old comments</dc:description><dc:language>fr</dc:language>
<dc:identifier opf:scheme="ISBN">9780261102217</dc:identifier><dc:identifier opf:scheme="GOODREADS">1</dc:identifier>
<meta name="calibre:series" content="Old series"/>
</metadata><manifest/><spine/></package>'''

    class Test(unittest.TestCase):
        def roundtrip(self, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = (), force_identifiers: bool = False) -> Metadata:
            stream = io.BytesIO()
            with ZipFile(stream, 'w') as zf:
                zf.writestr('index.txt', 'text')
                zf.writestr('metadata.opf', opf)
            set_metadata(stream, mi, apply_null=apply_null, null_fields=null_fields, force_identifiers=force_identifiers)
            return get_metadata(stream, extract_cover=False)

        def test_extz_identifiers(self) -> None:
            mi = Metadata('New title', ['A B'])
            mi.set_identifiers({'goodreads': '5907', 'amazon': 'B0ABC'})
            # Identifiers that are only in the book are kept
            self.assertEqual(self.roundtrip(mi).get_identifiers(), {'isbn': '9780261102217', 'goodreads': '5907', 'amazon': 'B0ABC'})
            # and are removed with apply_null or force_identifiers
            self.assertEqual(self.roundtrip(mi, apply_null=True).get_identifiers(), mi.get_identifiers())
            self.assertEqual(self.roundtrip(mi, force_identifiers=True).get_identifiers(), mi.get_identifiers())

        def test_extz_schemeless_isbn(self) -> None:
            stream = io.BytesIO()
            with ZipFile(stream, 'w') as zf:
                ids = '<dc:identifier>urn:isbn:9780261102217</dc:identifier><dc:identifier>9780306406157</dc:identifier><dc:identifier>other</dc:identifier>'
                zf.writestr('metadata.opf', opf.replace('<meta ', ids + '<meta '))
            set_metadata(stream, Metadata('New title', ['A B']), force_identifiers=True, null_fields={'isbn'})
            self.assertEqual(get_metadata(stream, extract_cover=False).get_identifiers(), {})
            with ZipFile(stream) as zf:
                # identifiers that are not ISBNs are left alone
                self.assertIn(b'>other<', zf.read('metadata.opf'))

        def test_extz_identifiers_in_opf1(self) -> None:
            # TXTZ Output writes OPF 1, where element names are capitalized
            stream = io.BytesIO()
            with ZipFile(stream, 'w') as zf:
                zf.writestr('metadata.opf', opf.replace('dc:identifier', 'dc:Identifier').replace('opf:scheme', 'scheme'))
            mi = get_metadata(stream, extract_cover=False)
            self.assertEqual(mi.get_identifiers(), {'isbn': '9780261102217', 'goodreads': '1'})
            mi.set_identifier('goodreads', '5907')
            set_metadata(stream, mi)
            self.assertEqual(get_metadata(stream, extract_cover=False).get_identifiers(), mi.get_identifiers())
            with ZipFile(stream) as zf:
                self.assertEqual(zf.read('metadata.opf').lower().count(b'<dc:identifier'), 2)

        def test_extz_opf1_fields(self) -> None:
            # The layout of the OPF created by TXTZ Output
            ns = '{http://calibre.kovidgoyal.net/2009/metadata}'
            opf1 = f'''<metadata><dc-metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
            <dc:Title>T</dc:Title><dc:Language>fr</dc:Language>EXTRA</dc-metadata><x-metadata>
            <meta name="{ns}series" content="S"/><meta name="{ns}series_index" content="3"/>
            <meta name="{ns}rating" content="8.00"/></x-metadata></metadata>'''

            def archive(extra: str = '') -> io.BytesIO:
                stream = io.BytesIO()
                with ZipFile(stream, 'w') as zf:
                    zf.writestr('metadata.opf', opf1.replace('EXTRA', extra))
                return stream

            def fields(stream: io.BytesIO) -> tuple[object, ...]:
                mi = get_metadata(stream, extract_cover=False)
                return mi.languages, mi.series, mi.series_index, mi.rating

            stream = archive()
            self.assertEqual(fields(stream), (['fra'], 'S', 3, 8))
            mi = Metadata('T', ['A B'])
            mi.languages, mi.series, mi.series_index, mi.rating = ['deu'], 'New', 2, 6
            set_metadata(stream, mi)
            self.assertEqual(fields(stream), (['deu'], 'New', 2, 6))

            # Files edited before these fields could be read have them twice,
            # the values added by the edit are the current ones
            extra = '<dc:language>de</dc:language><meta name="calibre:series" content="New"/>'
            self.assertEqual(fields(archive(extra))[:2], (['deu'], 'New'))

        def test_extz_opf_extension_case(self) -> None:
            for name in ('metadata.OPF', 'Metadata.OpF'):
                with self.subTest(name=name):
                    stream = io.BytesIO()
                    with ZipFile(stream, 'w') as zf:
                        zf.writestr('nested/book.opf', opf.replace('Old title', 'Nested'))
                        zf.writestr(name, opf)
                    self.assertEqual(get_metadata(stream).title, 'Old title')
                    set_metadata(stream, Metadata('New title', ['A B']))
                    self.assertEqual(get_metadata(stream).title, 'New title')
                    with ZipFile(stream) as zf:
                        self.assertEqual(zf.namelist(), ['nested/book.opf', name])
                        self.assertIn(b'Nested', zf.read('nested/book.opf'))

            # An archive that already worked must keep using the same file.
            stream = io.BytesIO()
            with ZipFile(stream, 'w') as zf:
                zf.writestr('A.OPF', opf.replace('Old title', 'Other'))
                zf.writestr('book.opf', opf)
            self.assertEqual(get_metadata(stream).title, 'Old title')

        def test_extz_metadata_clear_fields(self) -> None:
            # Only the null fields in null_fields are removed
            o = self.roundtrip(Metadata('New title', ['A B']), null_fields=('tags', 'publisher', 'languages'))
            self.assertEqual((o.tags, o.publisher, o.languages), ([], None, []))
            self.assertEqual((o.comments, o.isbn, o.series), ('Old comments', '9780261102217', 'Old series'))

        def test_extz_metadata_clear(self) -> None:
            mi = Metadata('New title', ['A B'])
            # Null fields keep the values in the book without apply_null
            o = self.roundtrip(mi)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, ['Alpha', 'Beta'])
            self.assertEqual(o.publisher, 'Old publisher')
            self.assertEqual(o.comments, 'Old comments')
            self.assertEqual(o.languages, ['fra'])
            self.assertEqual(o.isbn, '9780261102217')
            self.assertEqual(o.series, 'Old series')
            # and are removed with apply_null
            o = self.roundtrip(mi, apply_null=True)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, [])
            self.assertIsNone(o.publisher)
            self.assertIsNone(o.comments)
            self.assertEqual(o.languages, [])
            self.assertIsNone(o.isbn)
            self.assertIsNone(o.series)

    return unittest.defaultTestLoader.loadTestsFromTestCase(Test)
