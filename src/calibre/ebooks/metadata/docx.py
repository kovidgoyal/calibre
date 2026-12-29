#!/usr/bin/env python
# License: GPLv3 Copyright: 2012, Kovid Goyal <kovid at kovidgoyal.net>

from io import BytesIO
from typing import IO, TYPE_CHECKING

from lxml import etree

from calibre.ebooks.docx.container import DOCX
from calibre.ebooks.docx.writer.container import update_doc_props, xml2str
from calibre.ebooks.metadata import null_remover
from calibre.utils.imghdr import identify
from calibre.utils.xml_parse import safe_xml_fromstring

if TYPE_CHECKING:
    import unittest
    from collections.abc import Collection

    from calibre.ebooks.metadata.book.base import Metadata


def get_cover(docx: DOCX) -> tuple[str | None, bytes] | None:
    doc = docx.document
    get = docx.namespace.get
    images = docx.namespace.XPath('//*[self::w:drawing or self::w:pict]/descendant::*[self::a:blip[@r:embed] or self::v:imagedata[@r:id]][1]')
    rid_map = docx.document_relationships[0]
    for image in images(doc):
        rid = get(image, 'r:embed') or get(image, 'r:id')
        if rid in rid_map:
            try:
                raw = docx.read(rid_map[rid])
                fmt, width, height = identify(raw)
            except Exception:
                continue
            if width < 0 or height < 0:
                continue
            if 0.8 <= height / width <= 1.8 and height * width >= 160000:
                return fmt, raw


def get_metadata(stream: IO[bytes]) -> Metadata:
    c = DOCX(stream, extract=False)
    mi = c.metadata
    try:
        cdata = get_cover(c)
    except Exception:
        cdata = None
        import traceback

        traceback.print_exc()
    c.close()
    stream.seek(0)
    if cdata is not None:
        mi.cover_data = cdata

    return mi


def register_core_properties(c: DOCX, dp_name: str, replacements: dict[str, BytesIO]) -> None:
    """
    Make sure the core properties part is declared in [Content_Types].xml and
    linked from _rels/.rels, adding the modified files to replacements. Word
    only reads core properties through the package relationship.
    """
    ns = c.namespace.namespaces
    part_name = '/' + dp_name.lstrip('/')
    ct = safe_xml_fromstring(c.read('[Content_Types].xml'))
    if not any('/' + (x.get('PartName') or '').lstrip('/').lower() == part_name.lower() for x in ct.iterchildren('{{{}}}Override'.format(ns['ct']))):
        ct.append(
            ct.makeelement(
                '{{{}}}Override'.format(ns['ct']),
                PartName=part_name,
                ContentType='application/vnd.openxmlformats-package.core-properties+xml',
            )
        )
        replacements['[Content_Types].xml'] = BytesIO(xml2str(ct))
    if c.namespace.names['DOCPROPS'] not in c.relationships:
        rels = safe_xml_fromstring(c.read('_rels/.rels'))
        rel_tag = '{{{}}}Relationship'.format(ns['pr'])
        existing_ids = {x.get('Id') for x in rels.iterchildren(rel_tag)}
        num = 1
        while f'rIdCoreProps{num}' in existing_ids:
            num += 1
        rels.append(rels.makeelement(rel_tag, Id=f'rIdCoreProps{num}', Type=c.namespace.names['DOCPROPS'], Target=part_name.lstrip('/')))
        replacements['_rels/.rels'] = BytesIO(xml2str(rels))


def set_metadata(stream: IO[bytes], mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> None:
    from calibre.utils.zipfile import safe_replace

    c = DOCX(stream, extract=False)
    try:
        dp_name, ap_name = c.get_document_properties_names()
        replacements: dict[str, BytesIO] = {}
        if dp_name is None:
            dp_name = 'docProps/core.xml'
        if c.exists(dp_name):
            cp = safe_xml_fromstring(c.read(dp_name))
        else:
            # The core properties part is optional and some DOCX producers omit it
            ns = c.namespace.namespaces
            cp = etree.Element('{{{}}}coreProperties'.format(ns['cp']), nsmap={x: ns[x] for x in 'cp dc dcterms xsi'.split()})
        register_core_properties(c, dp_name, replacements)
        try:
            ap_raw = None if ap_name is None else c.read(ap_name)
        except Exception:
            ap_raw = None
    finally:
        c.close()
    update_doc_props(cp, mi, c.namespace, apply_null=apply_null, null_fields=null_fields)
    if ap_raw is not None and ap_name is not None and (mi.publisher or null_remover(apply_null, null_fields)('publisher')):
        ap = safe_xml_fromstring(ap_raw)
        comp = ap.makeelement('{{{}}}Company'.format(c.namespace.namespaces['ep']))
        for child in tuple(ap):
            if child.tag == comp.tag:
                ap.remove(child)
        if mi.publisher:
            comp.text = mi.publisher
            ap.append(comp)
        replacements[ap_name] = BytesIO(xml2str(ap))
    stream.seek(0)
    safe_replace(stream, dp_name, BytesIO(xml2str(cp)), extra_replacements=replacements, add_missing=True)


def find_tests() -> unittest.TestSuite:
    import unittest
    from zipfile import ZipFile

    from calibre.ebooks.metadata.book.base import Metadata

    ct_tmpl = (
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '{}</Types>'
    )
    rels_tmpl = (
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '{}</Relationships>'
    )
    core_rel = (
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
    )
    app_rel = (
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
    )
    core_override = '<Override PartName="{}" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
    core = (
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>Old</dc:title><dc:subject>Kept</dc:subject></cp:coreProperties>'
    )
    document = (
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body><w:p><w:r><w:t>x</w:t></w:r></w:p></w:body></w:document>'
    )

    def make_docx(rels: str = '', override: str = '', has_core: bool = False, core: str = core, app: str | None = None, doc: str = document) -> BytesIO:
        stream = BytesIO()
        with ZipFile(stream, 'w') as zf:
            zf.writestr('[Content_Types].xml', ct_tmpl.format(override))
            zf.writestr('_rels/.rels', rels_tmpl.format(rels))
            zf.writestr('word/document.xml', doc)
            if has_core:
                zf.writestr('docProps/core.xml', core)
            if app is not None:
                zf.writestr('docProps/app.xml', app)
        stream.seek(0)
        return stream

    class TestDOCXMetadata(unittest.TestCase):
        def check(self, stream: BytesIO) -> None:
            mi = Metadata('New title', ['Some Author'])
            mi.comments = 'Some description'
            set_metadata(stream, mi)
            stream.seek(0)
            rmi = get_metadata(stream)
            self.assertEqual(rmi.title, 'New title')
            self.assertEqual(rmi.authors, ['Some Author'])
            self.assertEqual(rmi.comments, 'Some description')
            stream.seek(0)
            with ZipFile(stream) as zf:
                self.assertIsNone(zf.testzip())
                rels = zf.read('_rels/.rels').decode()
                ct = zf.read('[Content_Types].xml').decode()
                self.assertIn('docProps/core.xml', zf.namelist())
            self.assertEqual(rels.count('metadata/core-properties'), 1)
            self.assertEqual(ct.lower().count('docprops/core.xml'), 1)
            stream.seek(0)
            c = DOCX(stream, extract=False)
            self.assertEqual(c.relationships.get(c.namespace.names['DOCPROPS']), 'docProps/core.xml')
            c.close()

        def test_cover_namespace_prefixes(self) -> None:
            from calibre.ebooks.docx.names import DOCXNamespace
            from calibre.utils.img import create_canvas, image_to_data

            ns = DOCXNamespace().namespaces
            cover = image_to_data(create_canvas(400, 500), fmt='PNG')
            for picture in (
                '<x:drawing><d:graphic><d:graphicData><d:blip rel:embed="cover"/></d:graphicData></d:graphic></x:drawing>',
                '<x:pict><shape:shape><shape:imagedata rel:id="cover"/></shape:shape></x:pict>',
            ):
                doc = (
                    f'<x:document xmlns:x="{ns["w"]}" xmlns:rel="{ns["r"]}" xmlns:d="{ns["a"]}" xmlns:shape="{ns["v"]}">'
                    f'<x:body><x:p><x:r>{picture}</x:r></x:p></x:body></x:document>'
                )
                stream = make_docx(override='<Default Extension="png" ContentType="image/png"/>', doc=doc)
                with ZipFile(stream, 'a') as zf:
                    zf.writestr('word/media/cover.png', cover)
                    zf.writestr(
                        'word/_rels/document.xml.rels',
                        f'<Relationships xmlns="{ns["pr"]}"><Relationship Id="cover" Type="{ns["r"]}/image" Target="media/cover.png"/></Relationships>',
                    )
                stream.seek(0)
                self.assertEqual(get_metadata(stream).cover_data, ('png', cover))

        def test_core_properties_present(self) -> None:
            self.check(make_docx(core_rel, core_override.format('/docProps/core.xml'), has_core=True))

        def test_core_properties_missing(self) -> None:
            stream = make_docx()
            self.check(stream)
            # Writing again must not add duplicate registrations
            stream.seek(0)
            self.check(stream)

        def test_core_properties_relationship_without_part(self) -> None:
            self.check(make_docx(core_rel, core_override.format('/docProps/core.xml')))

        def test_core_properties_part_without_relationship(self) -> None:
            self.check(make_docx(has_core=True))

        def test_core_properties_override_without_leading_slash(self) -> None:
            self.check(make_docx(override=core_override.format('docProps/core.xml')))

        def test_core_properties_relationship_target_case_differs(self) -> None:
            # Must update the existing part, not add a second one differing only in case
            stream = make_docx(core_rel.replace('core.xml', 'Core.xml'), core_override.format('/docProps/core.xml'), has_core=True)
            set_metadata(stream, Metadata('New title', ['Some Author']))
            stream.seek(0)
            with ZipFile(stream) as zf:
                names = [n for n in zf.namelist() if n.lower() == 'docprops/core.xml']
                self.assertEqual(names, ['docProps/core.xml'])
                raw = zf.read('docProps/core.xml').decode()
                ct = zf.read('[Content_Types].xml').decode()
            self.assertIn('New title', raw)
            self.assertIn('Kept', raw)
            self.assertEqual(ct.lower().count('docprops/core.xml'), 1)
            stream.seek(0)
            self.assertEqual(get_metadata(stream).title, 'New title')

        def roundtrip(self, mi: Metadata, apply_null: bool = False, null_fields: Collection[str] = ()) -> Metadata:
            full_core = core.replace(
                '<dc:subject>Kept</dc:subject>',
                '<dc:subject>Subject</dc:subject><cp:keywords>Alpha, Beta</cp:keywords>'
                '<dc:description>Old comments</dc:description><dc:language>fr</dc:language>',
            )
            app = '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"><Company>Old publisher</Company></Properties>'
            stream = make_docx(core_rel + app_rel, core_override.format('/docProps/core.xml'), has_core=True, core=full_core, app=app)
            set_metadata(stream, mi, apply_null=apply_null, null_fields=null_fields)
            stream.seek(0)
            return get_metadata(stream)

        def test_docx_metadata_clear_fields(self) -> None:
            # Only the null fields in null_fields are removed
            o = self.roundtrip(Metadata('New title', ['Some Author']), null_fields=('tags', 'publisher'))
            self.assertEqual((o.tags, o.publisher), ([], None))
            self.assertEqual((o.comments, o.languages), ('Old comments', ['fra']))

        def test_docx_metadata_clear(self) -> None:
            mi = Metadata('New title', ['Some Author'])
            # Null fields keep the values in the file without apply_null
            o = self.roundtrip(mi)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, ['Subject', 'Alpha', 'Beta'])
            self.assertEqual(o.comments, 'Old comments')
            self.assertEqual(o.languages, ['fra'])
            self.assertEqual(o.publisher, 'Old publisher')
            # and are removed with apply_null
            o = self.roundtrip(mi, apply_null=True)
            self.assertEqual(o.title, 'New title')
            self.assertEqual(o.tags, [])
            self.assertIsNone(o.comments)
            self.assertEqual(o.languages, [])
            self.assertIsNone(o.publisher)
            # Fields that are not null are written
            mi.tags, mi.comments, mi.languages, mi.publisher = ['Gamma'], 'New comments', ['deu'], 'New publisher'
            o = self.roundtrip(mi, apply_null=True)
            self.assertEqual(o.tags, ['Gamma'])
            self.assertEqual(o.comments, 'New comments')
            self.assertEqual(o.languages, ['deu'])
            self.assertEqual(o.publisher, 'New publisher')
            # Unrecognized languages and und are null, not written empty
            for lang in ('xx-garbage', 'und'):
                mi.languages = [lang]
                self.assertEqual(self.roundtrip(mi).languages, ['fra'])
                self.assertEqual(self.roundtrip(mi, apply_null=True).languages, [])

        def test_docx_property_text(self) -> None:
            props = core.replace('Old', 'River<!-- note -->bank').replace(
                '<dc:subject>Kept</dc:subject>',
                '<dc:creator>Sam<!-- note -->ple Author</dc:creator><dc:subject>New<!-- note --> England</dc:subject>'
                '<cp:keywords>One;Two<?edit x?> words;Three</cp:keywords><dc:language><!-- note -->en</dc:language>',
            )
            app = (
                '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
                '<Company>Test <!-- note -->Press</Company></Properties>'
            )
            stream = make_docx(core_rel + app_rel, core_override.format('/docProps/core.xml'), has_core=True, core=props, app=app)
            mi = get_metadata(stream)
            self.assertEqual(mi.title, 'Riverbank')
            self.assertEqual(mi.authors, ['Sample Author'])
            self.assertEqual(mi.tags, ['New England', 'One', 'Two words', 'Three'])
            self.assertEqual(mi.languages, ['eng'])
            self.assertEqual(mi.publisher, 'Test Press')

        def test_docx_split_subject(self) -> None:
            props = core.replace('Kept', 'New<!-- note --> England')
            stream = make_docx(core_rel, core_override.format('/docProps/core.xml'), has_core=True, core=props)
            mi = Metadata('Updated', ['Author'])
            mi.tags = ['Another', 'New England']
            set_metadata(stream, mi)
            stream.seek(0)
            # A retained subject still comes before the keywords.
            self.assertEqual(get_metadata(stream).tags, ['New England', 'Another'])

        def test_docx_subject_read_as_tag(self) -> None:
            # A subject that is no longer a tag must not come back as one
            mi = Metadata('New title', ['Some Author'])
            mi.tags = ['Alpha', 'Gamma']
            self.assertEqual(self.roundtrip(mi).tags, ['Alpha', 'Gamma'])
            # One that still is a tag is kept and not repeated in the keywords,
            # it is read back first
            mi.tags = ['Alpha', 'Subject']
            self.assertEqual(self.roundtrip(mi).tags, ['Subject', 'Alpha'])
            mi.tags = ['Subject']
            self.assertEqual(self.roundtrip(mi).tags, ['Subject'])

    return unittest.defaultTestLoader.loadTestsFromTestCase(TestDOCXMetadata)


if __name__ == '__main__':
    import sys

    with open(sys.argv[-1], 'rb') as stream:
        print(get_metadata(stream))
